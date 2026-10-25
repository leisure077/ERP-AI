"""P2：沙箱归属、宿主机回退根、shell 引号化与二进制读取通道的回归测试。

守的是四件各自独立、都曾在旧实现里成立的问题：

1. **跨租户读取**。旧实现在取不到默认容器时 `client.containers.list()` 遍历
   任意 `erp-sandbox-*` 容器，从别人的沙箱里把文件取出来做成**自己的**下载链接。
   现在只认"当前请求所属用户"的那一个沙箱，取不到就失败。
2. **沙箱不可用时的宿主机读取**。旧分支是 `Path(remote_path).exists()` +
   `shutil.copy2`，而 `remote_path` 是模型给的字符串 —— 于是一条 `/etc/passwd`
   或 `../../.env` 就能把宿主机任意文件变成一个 HTTP 下载链接。现在读取必须
   钉在一个回退根内。P2 时那个根是扁平的 `LOCAL_FALLBACK_DIR`；P5 把下载根改成
   `data/downloads/{user_id}/` 之后，回退根跟着身份下沉（不沉的话总根里就是
   所有用户的目录，等于新开一个跨用户读取面），本文件里 `self.fallback_root`
   因此是"当前这个身份自己的目录"。
3. **单引号闭合**。`execute()` 走 `bash -c`，而路径以前是 f-string 直接插进
   `cat '<path>'` 里：路径里带一个单引号就能把后半句变成命令。
4. **base64 读撑不过 73KB**。以前 `read_file_bytes` 用 `base64 '<path>'`，输出被
   `execute()` 截在 100_000 字符，而 base64 体积是原文的 4/3。实测（74752B 起）
   截断点固定落在 98717 个数据字符上，`b64decode` 稳定抛 padding 错误 ——
   是响亮失败，不是静默坏文件，但图表 PNG 正好在这个尺寸附近，下载请求就是做不成。
   现在走 Docker 的 `get_archive` tar 流，与写侧 `put_archive` 对称，
   204800B 的靶子原样取回。

靶子一律是测试自己写的 canary，不拿 `.env` 之类的真实敏感文件做例子：要钉的是
"越不出根"这件事，靶子里有什么内容与安全结论无关，没必要把可用攻击路径写进 Git。

P5（2026-10-25）改动带来的适配：根从常量变成"按身份算出来的"，所以
- patch 的对象从 `LOCAL_FALLBACK_DIR`（已删除）换成**总根** `DOWNLOAD_DIR`；
  `user_download_root` 在调用时读它，因此一处 patch 同时换掉写入根与回退根；
- 落点必须说清是**谁**的目录，`fresh_target(user_id, name)` 从此带身份参数
  （原来 `DOWNLOAD_DIR / name` 那个写法本身就是要被修掉的扁平根）；
- 归属语义（A 拿不到 B）本身归 `test_download_ownership.py`，本文件继续守 P2 那四件。
"""
from __future__ import annotations

import ast
import io
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deepagents.backends.sandbox import BaseSandbox, ExecuteResponse

from src.agent import download_paths
from src.agent.backends import sandbox_holder
from src.agent.backends.custom_opensandbox import CustomOpenSandbox
from src.agent.backends.sandbox_holder import DEFAULT_USER_ID, set_sandbox
from src.agent.download_paths import safe_local_source
from src.agent.tools import download_sandbox_file as dsf
from src.agent.tools.download_sandbox_file import download_sandbox_file, list_sandbox_files


class ProbeSandbox(BaseSandbox):
    """记录"这个沙箱有没有被读过/被下过命令"的假沙箱 —— 归属测试要的正是这个计数。"""

    def __init__(self, owner: str, healthy: bool = True, read_raises: bool = False):
        self.owner = owner
        self.healthy = healthy
        self.read_raises = read_raises
        self.reads: list[str] = []
        self.commands: list[str] = []
        self.files: dict[str, bytes] = {}

    @property
    def id(self) -> str:
        return f"probe-{self.owner}"

    def add(self, path: str, content: bytes) -> None:
        self.files[path] = content

    def ping(self) -> bool:
        return self.healthy

    def file_exists(self, path: str) -> bool:
        return path in self.files

    def read_file_bytes(self, path: str) -> bytes:
        self.reads.append(path)
        if self.read_raises:
            raise RuntimeError("模拟沙箱读取失败")
        return self.files[path]

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        self.commands.append(command)
        return ExecuteResponse(output=f"{self.owner}:/workspace", exit_code=0)

    def download_files(self, paths):  # pragma: no cover - 工具不走这个方法
        raise NotImplementedError

    def upload_files(self, files):  # pragma: no cover - 工具不走这个方法
        raise NotImplementedError


def _patch_attr(obj, name: str, value):
    m = mock.patch.object(obj, name, value)
    m.start()
    return m


class SandboxOwnershipTestCase(unittest.TestCase):
    """公共脚手架：请求上下文、注册表、per-user 回退根、以及"绝不允许连 Docker"。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # P5 之后"根"是算出来的：写入根、本地回退根、HTTP 读取根都等于 `总根/{user_id}`。
        # 所以这里 patch 的是**总根**，一个 patch 带动三处，测试里不会有"落到仓库
        # data/downloads"的残留。`user_download_root` 在调用时读模块全局，这点必须保住
        # （P2 时 `safe_child` 的根是 def 期绑定的默认参数，patch 模块变量不生效，
        # 结果写入永远打在真实下载目录上 —— 那条坑现在由"root 变必填参数"堵死）。
        self.download_root = (Path(self.tmp.name) / "data" / "downloads").resolve()
        self.addCleanup(_patch_attr(download_paths, "DOWNLOAD_DIR", self.download_root).stop)

        # 确保 ContextVar 为空：_current_sandbox 必须走"按 user_id 查注册表"那条路，
        # 而不是继承上一个测试留下的请求绑定。
        token = sandbox_holder._request_sandbox.set(None)
        self.addCleanup(sandbox_holder._request_sandbox.reset, token)

        # 旧实现走 docker SDK 扫容器。把入口换成会炸的 Mock：任何残留的扫描
        # 都会立刻可见，而不是悄悄读到宿主机上真跑着的容器。
        boom = mock.Mock(side_effect=AssertionError("不该由下载工具连接 Docker"))
        self.docker_from_env = boom
        self.addCleanup(mock.patch("docker.from_env", boom).start().stop)

    def root_for(self, user_id: str) -> Path:
        """某个身份在**当前 tmp 总根**下的目录（与 `user_download_root` 同一个算法）。"""
        return self.download_root / user_id

    def register(self, user_id: str, sandbox) -> None:
        set_sandbox(sandbox, user_id=user_id)
        self.addCleanup(set_sandbox, None, user_id)

    def as_user(self, user_id: str):
        return mock.patch.object(dsf, "get_current_user_id", return_value=user_id)

    def fresh_target(self, user_id: str, name: str) -> Path:
        """该身份目录里的一个落点。身份参数是**必填**的：P5 之后没有"公共下载目录"，
        一个不指定身份的 target 只能意味着测试在验一个已经不存在的扁平根。"""
        target = self.root_for(user_id) / name
        target.unlink(missing_ok=True)
        self.addCleanup(target.unlink, missing_ok=True)
        return target


class TestSandboxOwnership(SandboxOwnershipTestCase):
    """工具只能碰"当前请求这个用户"的沙箱。"""

    def test_no_cross_tenant_lookup_even_without_sandbox(self):
        """当前用户没有沙箱时，旧实现会去扫别人的容器；新实现必须直接失败。"""
        victim = ProbeSandbox("victim")
        victim.add("/workspace/secret.csv", b"other-tenant-data")
        self.register("user-victim", victim)

        with self.as_user("user-nobody"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/secret.csv"})

        self.assertIn("文件下载失败", out)
        self.assertEqual(victim.reads, [], "读到了别的用户的沙箱")
        self.docker_from_env.assert_not_called()

    def test_source_has_no_container_enumeration(self):
        """静态钉住：归属靠注册表，代码里不允许再出现"拿 Docker 客户端/遍历容器"。

        用 AST 而不是全文 grep：本模块的成因说明里就写着 `client.containers.list()`，
        按文本扫会把解释当成违规，下一次有人补充注释时测试就会假红。
        """
        tree = ast.parse(Path(dsf.__file__).read_text(encoding="utf-8"))
        attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        self.assertNotIn("containers", attrs, "又去访问容器集合了")
        self.assertNotIn("from_env", attrs, "下载工具不该自己连 Docker")

        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("docker", imported, "下载工具不该 import docker")

    def test_explicit_user_id_not_default_fallback(self):
        """ContextVar 为空时也要按 user_id 取，不能回落到 default_user 的注册项。"""
        mine = ProbeSandbox("mine")
        plat = ProbeSandbox("platform")
        self.register("user-mine", mine)
        self.register(DEFAULT_USER_ID, plat)

        with self.as_user("user-mine"):
            self.assertIs(dsf._current_sandbox(), mine)
        with self.as_user(DEFAULT_USER_ID):
            self.assertIs(dsf._current_sandbox(), plat)
        # 查无此人 → None，让上层走拒绝分支，而不是"那就用默认那个"
        with self.as_user("user-ghost"):
            self.assertIsNone(dsf._current_sandbox())

    def test_download_writes_own_sandbox_bytes(self):
        mine = ProbeSandbox("mine")
        mine.add("/workspace/out.csv", b"my-row")
        other = ProbeSandbox("other")
        other.add("/workspace/out.csv", b"other-row")
        self.register("user-mine", mine)
        self.register("user-other", other)

        name = "zz_p2_own_sandbox.csv"
        target = self.fresh_target("user-mine", name)

        with self.as_user("user-mine"):
            out = download_sandbox_file.invoke(
                {"remote_path": "/workspace/out.csv", "filename": name}
            )

        self.assertIn("✅ 文件已从沙箱下载", out)
        self.assertEqual(target.read_bytes(), b"my-row")
        self.assertEqual(mine.reads, ["/workspace/out.csv"])
        self.assertEqual(other.reads, [], "顺带读了别人的沙箱")

    def test_unhealthy_sandbox_is_not_used(self):
        dead = ProbeSandbox("dead", healthy=False)
        dead.add("/workspace/x.csv", b"x")
        self.register("user-dead", dead)

        with self.as_user("user-dead"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/x.csv"})

        self.assertIn("文件下载失败", out)
        self.assertEqual(dead.reads, [])

    def test_sandbox_read_failure_does_not_fall_back_to_host(self):
        """沙箱内读失败绝不降级成"那读宿主机"：那是把容器内失败变成宿主机路径探测。"""
        boom = ProbeSandbox("boom", read_raises=True)
        boom.add("/workspace/payload.txt", b"ignored")
        self.register("user-boom", boom)

        # 回退根（= user-boom 自己的目录）里真放一个**同名**文件：一旦代码降级走那条
        # 分支，它就会被复制过来。P5 之后写入根与回退根是同一个目录，所以落点文件名
        # 必须和靶子分开，否则"复制过来了"和"靶子本来就在"这两种情况长得一样。
        own = self.root_for("user-boom")
        own.mkdir(parents=True, exist_ok=True)
        (own / "payload.txt").write_bytes(b"HOST-FILE")
        target = self.fresh_target("user-boom", "zz_out_of_failure.txt")

        with self.as_user("user-boom"):
            out = download_sandbox_file.invoke(
                {"remote_path": "/workspace/payload.txt",
                 "filename": "zz_out_of_failure.txt"}
            )

        self.assertIn("从沙箱读取失败", out)
        self.assertFalse(target.exists(), "沙箱读失败后竟从宿主机取到了文件")

    def test_large_png_survives_the_whole_tool_path(self):
        """用户可见的那条路：204800B 的图必须原样落到下载目录（旧实现在这里直接报错）。"""
        payload = bytes(range(256)) * 800
        mine = ProbeSandbox("mine")
        mine.add("/workspace/chart.png", payload)
        self.register("user-mine", mine)

        name = "zz_p2_big_chart.png"
        target = self.fresh_target("user-mine", name)
        with self.as_user("user-mine"):
            out = download_sandbox_file.invoke(
                {"remote_path": "/workspace/chart.png", "filename": name}
            )

        self.assertIn("✅ 文件已从沙箱下载", out)
        self.assertEqual(target.read_bytes(), payload)

    def test_invalid_filename_still_rejected_after_ownership(self):
        """归属修好了不等于文件名规则可以松：写入端仍只接受纯文件名。"""
        mine = ProbeSandbox("mine")
        mine.add("/workspace/out.csv", b"x")
        self.register("user-mine", mine)

        with self.as_user("user-mine"):
            out = download_sandbox_file.invoke(
                {"remote_path": "/workspace/out.csv", "filename": "../zz_escape.csv"}
            )
        self.assertIn("文件名不合法", out)
        # P5 之后"越出去"的第一步是**总根**（所有用户的目录都挂在它下面），
        # 所以这里查的是 download_root 而不是它的上一级 —— 逃逸一旦成功，
        # 文件就落在别人的目录旁边，链接还能被本人取走。
        self.assertFalse((self.download_root / "zz_escape.csv").exists(),
                         "越出身份目录的文件被落在了总根里")
        self.assertFalse(list(Path(self.tmp.name).rglob("zz_escape.csv")),
                         "整个临时树里都搜到了这个文件名：逃逸其实成功了")

    def test_list_sandbox_files_only_own_and_quoted(self):
        mine = ProbeSandbox("mine")
        other = ProbeSandbox("other")
        self.register("user-mine", mine)
        self.register("user-other", other)

        tricky = "/workspace'; rm -rf /tmp/x; '"
        with self.as_user("user-mine"):
            list_sandbox_files.invoke({"path": tricky})

        self.assertEqual(len(mine.commands), 1)
        self.assertEqual(other.commands, [], "列目录列到了别人的沙箱")
        argv = shlex.split(mine.commands[0])
        self.assertEqual(argv[:2], ["ls", "-lah"])
        self.assertEqual(argv[2], tricky, "路径没被当成一个整体传下去")


class TestLocalFallbackRoot(SandboxOwnershipTestCase):
    """沙箱不可用时的宿主机读取，必须越不出**当前身份自己的**回退根。

    P5 之后回退根不是运维常量而是 `download_root/{user_id}`，所以这里的靶子分两种，
    两种都要拒：
    - `self.outside`：在总根之外（P2 当初挡的就是这一类）；
    - `self.neighbour`：在总根**之内**、别人的目录里（P5 换根之后新出现的一类，
      回退根不跟着下沉它就变成越权）。跨用户语义本身由
      `test_download_ownership.py` 守，这里只钉"回退根 = 自己的目录"这一条判据。
    """

    def setUp(self):
        super().setUp()
        self.uid = "user-local"
        self.fallback_root = self.root_for(self.uid)
        self.fallback_root.mkdir(parents=True, exist_ok=True)
        self.outside = Path(self.tmp.name) / "outside"
        self.outside.mkdir()
        (self.outside / "canary.txt").write_text("OUTSIDE-CANARY", encoding="utf-8")
        self.neighbour = self.root_for("user-neighbour")
        self.neighbour.mkdir(parents=True, exist_ok=True)
        (self.neighbour / "ledger.csv").write_text("NEIGHBOUR-DATA", encoding="utf-8")
        (self.fallback_root / "ok.txt").write_text("inside", encoding="utf-8")
        (self.fallback_root / "sub").mkdir()

    def test_accepts_only_real_file_inside_root(self):
        got = safe_local_source("ok.txt", root=self.fallback_root)
        self.assertIsNotNone(got)
        self.assertEqual(got.read_text(encoding="utf-8"), "inside")

    def test_rejects_traversal_and_absolute_shapes(self):
        bad = [
            "../outside/canary.txt",
            str(self.outside / "canary.txt"),
            "../user-neighbour/ledger.csv",
            str(self.neighbour / "ledger.csv"),
            "..\\..\\windows\\win.ini",
            "/etc/passwd",
            "C:\\Windows\\win.ini",
            "sub",  # 目录不是"一个文件"
            "nope.txt",  # 不存在
            "",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertIsNone(safe_local_source(raw, root=self.fallback_root))

    def test_rejects_link_escaping_root(self):
        """根内一个指向根外的链接：resolve 会跟穿，归属检查必须仍然拒。"""
        link = self.fallback_root / "leak.txt"
        target = self.outside / "canary.txt"
        try:
            link.symlink_to(target)
        except OSError as exc:
            if sys.platform != "win32":
                raise
            # 非提权进程建不了符号链接（WinError 1314）；目录联接不需要提权，
            # resolve() 同样会穿过它，所以拿它做后备而不是 skip。
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(self.fallback_root / "leak_dir"), str(self.outside)],
                capture_output=True,
            )
            if done.returncode != 0:
                self.skipTest(f"本环境既不能建符号链接也不能建目录联接：{exc}")
            link = self.fallback_root / "leak_dir" / "canary.txt"
        self.assertIsNone(safe_local_source(str(link.relative_to(self.fallback_root)), root=self.fallback_root))

    def test_tool_refuses_canary_outside_root(self):
        target = self.fresh_target(self.uid, "zz_p2_canary.txt")
        with self.as_user(self.uid):
            out = download_sandbox_file.invoke(
                {
                    "remote_path": str(self.outside / "canary.txt"),
                    "filename": "zz_p2_canary.txt",
                }
            )
        self.assertIn("文件下载失败", out)
        self.assertFalse(target.exists(), "回退根之外的文件被复制进了下载目录")

    def test_tool_refuses_relative_escape(self):
        target = self.fresh_target(self.uid, "zz_p2_escape.txt")
        with self.as_user(self.uid):
            out = download_sandbox_file.invoke(
                {"remote_path": "../outside/canary.txt", "filename": "zz_p2_escape.txt"}
            )
        self.assertIn("文件下载失败", out)
        self.assertFalse(target.exists())

    def test_tool_can_read_file_inside_root(self):
        """防越界不等于把功能关掉：根内的文件仍要能取到。"""
        target = self.fresh_target(self.uid, "zz_p2_local.txt")
        with self.as_user(self.uid):
            out = download_sandbox_file.invoke({"remote_path": "ok.txt", "filename": "zz_p2_local.txt"})
        self.assertIn("✅ 文件已下载", out)
        self.assertEqual(target.read_bytes(), b"inside")

    def test_refusal_message_names_the_root(self):
        """拒绝消息要说清根在哪，否则模型只能猜路径反复试。"""
        with self.as_user(self.uid):
            out = download_sandbox_file.invoke({"remote_path": "/etc/passwd"})
        self.assertIn("文件下载失败", out)
        # 报的是**本人**的目录（P5 的口径）；报总根等于把所有用户的路径名教给模型。
        self.assertIn(str(self.fallback_root.resolve()), out)


class TestShellQuoting(unittest.TestCase):
    """每个把路径插进 `bash -c` 的方法都必须引号化。

    判据是"argv 结构不变"而不是"字符被转义了"：把恶意路径喂给同一个方法，
    它产生的命令数、每条命令的 token 数都必须和喂正常路径时一模一样。
    只要引号漏了，`;` / `$()` / 反引号 一定会多切出 token —— 这正是旧实现
    `cat '<path>'` 的失效方式（路径里一个单引号就能闭合掉整个引号）。
    """

    MALICIOUS = [
        "/workspace/a'; touch /tmp/pwned; '.txt",
        "/workspace/$(curl attacker)",
        "/workspace/x`id`.txt",
        "/workspace/a\nb.txt",
        "/workspace/..;/& ; echo hi",
        "/workspace/\\\" ; rm -rf / ; \\\"",
    ]
    BENIGN = "/workspace/report.md"

    # (用例名, 调用)；write_file 会发两条命令（父目录 + 落地），upload_directory
    # 需要一个真实本地目录，所以下面按"该方法发出的命令列表"整体比较。
    SINKS = [
        ("read_file", lambda tc, sb, p: sb.read_file(p)),
        ("cat", lambda tc, sb, p: sb.cat(p)),
        ("list_dir", lambda tc, sb, p: sb.list_dir(p)),
        ("file_exists", lambda tc, sb, p: sb.file_exists(p)),
        ("is_directory", lambda tc, sb, p: sb.is_directory(p)),
        ("mkdir", lambda tc, sb, p: sb.mkdir(p)),
        ("rm", lambda tc, sb, p: sb.rm(p)),
        ("cp-src", lambda tc, sb, p: sb.cp(p, "/workspace/dst.txt")),
        ("cp-dst", lambda tc, sb, p: sb.cp("/workspace/src.txt", p)),
        ("mv-src", lambda tc, sb, p: sb.mv(p, "/workspace/dst.txt")),
        ("mv-dst", lambda tc, sb, p: sb.mv("/workspace/src.txt", p)),
        ("glob-base", lambda tc, sb, p: sb.glob("*.py", p)),
        ("glob-pattern", lambda tc, sb, p: sb.glob(p, "/workspace")),
        ("grep-pattern", lambda tc, sb, p: sb.grep(p, "/workspace")),
        ("grep-path", lambda tc, sb, p: sb.grep("pat", p)),
        ("pip_install", lambda tc, sb, p: sb.pip_install(p)),
        ("write_file", lambda tc, sb, p: sb.write_file(p, "hi")),
        ("upload_directory", lambda tc, sb, p: sb.upload_directory(str(tc.local_dir), p)),
    ]

    class FakeContainer:
        def __init__(self):
            self.execs: list[str] = []

        def exec_run(self, cmd=None, demux=True, workdir=None):
            # execute() 传的是 ["bash", "-c", "cd <work_dir> && <command>"]
            full = cmd[-1]
            self.execs.append(full[len("cd /workspace && ") :])
            return mock.Mock(exit_code=0, output=(b"", None))

        def put_archive(self, path, data):
            raise RuntimeError("假容器不收归档")

    def setUp(self):
        self.container = self.FakeContainer()
        self.local_dir = Path(tempfile.mkdtemp())
        (self.local_dir / "a.txt").write_text("x", encoding="utf-8")
        self.addCleanup(shutil.rmtree, self.local_dir, True)
        # __init__ 会真的 docker.from_env()，这里只需要一个能记录命令的空壳
        self.sb = object.__new__(CustomOpenSandbox)
        self.sb._container = self.container
        self.sb._work_dir = "/workspace"
        self.sb._default_timeout = 30
        self.sb._client = None

    def _cmds(self, fn, path: str) -> list[list[str]]:
        self.container.execs.clear()
        fn(self, self.sb, path)
        return [shlex.split(c) for c in self.container.execs]

    def test_argv_shape_is_identical_for_every_sink(self):
        for name, fn in self.SINKS:
            benign = self._cmds(fn, self.BENIGN)
            for bad in self.MALICIOUS:
                with self.subTest(sink=name, path=bad):
                    evil = self._cmds(fn, bad)
                    self.assertEqual(
                        len(evil), len(benign), f"{name} 因为路径多发/少发了命令"
                    )
                    self.assertEqual(
                        [len(a) for a in evil],
                        [len(a) for a in benign],
                        f"{name} 的 argv 被路径切开了（引号没包住）: {evil}",
                    )

    def test_path_survives_as_one_token(self):
        """引号包住的另一面：还原后必须能原样取回这个路径，不多不少一个 token。"""
        for name, fn in self.SINKS:
            for bad in self.MALICIOUS:
                with self.subTest(sink=name, path=bad):
                    evil = self._cmds(fn, bad)
                    # write_file 的第二条、upload_directory 的 mkdir 都带完整路径，
                    # 所以这里要求"至少一条命令把它当作一个整体 token"。
                    self.assertTrue(
                        any(any(tok == bad for tok in argv) for argv in evil),
                        f"{name} 没把路径作为完整 token 传下去: {evil}",
                    )
                    for argv in evil:
                        self.assertNotIn(";", argv, f"分号脱离了引号（命令被闭合）: {argv}")

    def test_legitimate_path_still_works(self):
        self.container.execs.clear()
        self.sb.read_file("/workspace/report.md")
        self.assertEqual(self.container.execs, ["cat /workspace/report.md"])
        self.container.execs.clear()
        self.sb.glob("*.py", "/workspace")
        self.assertEqual(
            shlex.split(self.container.execs[0])[:4],
            ["find", "/workspace", "-path", "*.py"],
        )
        self.container.execs.clear()
        self.sb.write_file("/workspace/out.md", "hi")
        self.assertEqual(len(self.container.execs), 2)
        self.assertEqual(shlex.split(self.container.execs[0]), ["mkdir", "-p", "/workspace"])

    def test_read_file_bytes_does_not_use_shell_at_all(self):
        self.container.execs.clear()
        buf = io.BytesIO()
        info = tarfile.TarInfo("workspace/a.txt")
        info.size = 1
        with tarfile.open(fileobj=buf, mode="w") as tar:
            tar.addfile(info, io.BytesIO(b"t"))
        self.container.get_archive = lambda p: (iter([buf.getvalue()]), {"size": 1})
        self.assertEqual(self.sb.read_file_bytes("/workspace/a'; touch /tmp/x; '.txt"), b"t")
        self.assertEqual(self.container.execs, [], "二进制读取又走回 shell 了")



class TestReadFileBytesTarStream(unittest.TestCase):
    """tar 流读字节：不截断、不吞目录、缺失要报错。"""

    class FakeContainer:
        def __init__(self, members: list[tuple[str, bytes]] | None = None, error: Exception | None = None):
            self._members = members or []
            self._error = error

        def get_archive(self, path):
            if self._error:
                raise self._error
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                for name, data in self._members:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            raw = buf.getvalue()
            # Docker 实际返回分块迭代器，这里同样按块给，顺带验证拼接写对了
            half = len(raw) // 2
            return iter([raw[:half], raw[half:]]), {"size": len(raw)}

    @staticmethod
    def _sb(container) -> CustomOpenSandbox:
        sb = object.__new__(CustomOpenSandbox)
        sb._container = container
        sb._work_dir = "/workspace"
        sb._default_timeout = 30
        sb._client = None
        return sb

    def test_large_png_is_not_truncated(self):
        payload = bytes(range(256)) * 800  # 204800B，正好落在旧实现的静默截断区
        self.assertGreater(len(payload), 100_000)
        sb = self._sb(self.FakeContainer([("workspace/chart.png", payload)]))
        got = sb.read_file_bytes("/workspace/chart.png")
        self.assertEqual(got, payload)
        self.assertEqual(len(got), len(payload), "tar 流读取被截断了")

    def test_directory_tar_is_rejected(self):
        sb = self._sb(
            self.FakeContainer([("workspace/a.txt", b"a"), ("workspace/b.txt", b"b")])
        )
        with self.assertRaises(IsADirectoryError):
            sb.read_file_bytes("/workspace")

    def test_missing_path_raises_file_not_found(self):
        sb = self._sb(self.FakeContainer(error=RuntimeError("404 page not found")))
        with self.assertRaises(FileNotFoundError):
            sb.read_file_bytes("/workspace/nope.bin")

    def test_disconnected_backend_raises_instead_of_returning_empty(self):
        sb = self._sb(None)
        with self.assertRaises(FileNotFoundError):
            sb.read_file_bytes("/workspace/a.bin")

    def test_download_files_reuses_the_tar_path(self):
        payload = b"\x89PNG small"
        sb = self._sb(self.FakeContainer([("workspace/a.png", payload)]))
        got = sb.download_files(["/workspace/a.png"])
        self.assertEqual(got[0].content, payload)
        self.assertIsNone(got[0].error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
