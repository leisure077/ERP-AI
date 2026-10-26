"""上传通道 + 沙箱后门：三条必须同时成立的事实。

`docs/AUTH_DESIGN.md` 10.13。

1. **反向对照**：加固容器的 rootfs 只读，`put_archive`（旧路径）必须失败。
   这条不是为了证明"旧代码写得烂"，而是为了证明**新路径不是在重复旧路径**——
   如果哪天有人把上传改回 `put_archive`，这条会先红，而且红得能看懂。
2. **正向**：`write_bytes_via_exec` 在同一台只读容器上必须成功，且**逐字节一致**。
   只断言"没抛异常"是不够的：半截文件同样不抛异常。
3. **可执行**：把代码写进去之后，容器里必须能真的跑起来 —— 否则"上传成功"只是
   把字节搬过去，不构成"沙箱可用"。

第 4 组离线用例（不需要 Docker）钉住分块逻辑本身：块大小不许超过 Linux 单参数上限、
拼接必须无损、长度校验失败必须抛。

最后一组是"后门"：`_acquire_managed_sandbox` 拿不到沙箱时必须抛，不许退到 LocalShell
（宿主执行模型代码）。
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import tarfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from src.agent.backends import custom_opensandbox as co
from src.agent.backends.custom_opensandbox import (
    EXEC_UPLOAD_CHUNK_CHARS,
    LINUX_MAX_ARG_STRLEN,
    CustomOpenSandbox,
    write_bytes_via_exec,
)


# ============================================================
# 离线：分块通道本身
# ============================================================
class _Resp:
    def __init__(self, exit_code: int = 0, output: str = ""):
        self.exit_code = exit_code
        self.output = output


class _ExecFilesystem:
    """只实现 `write_bytes_via_exec` 用到的那几条 shell，语义按容器里的真实行为。

    它不是"假沙箱"，而是"假文件系统"：命令字符串要真被解析成 追加/解码/统计，
    否则"分块无损"这件事根本没被验证。
    """

    def __init__(self, *, fail_base64_check: bool = False, corrupt_wc: bool = False,
                 fail_decode: bool = False):
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.fail_base64_check = fail_base64_check
        self.corrupt_wc = corrupt_wc
        self.fail_decode = fail_decode

    def execute(self, command: str, *, timeout=None):
        self.commands.append(command)
        if "command -v base64" in command:
            return _Resp(1 if self.fail_base64_check else 0, "")
        if command.startswith("mkdir -p"):
            return _Resp(0, "")
        if command.startswith(": >"):
            self.files[command.split(": > ", 1)[1].strip("'")] = b""
            return _Resp(0, "")
        if command.startswith("printf '%s'"):
            body, target = command.split(" >> ", 1)
            chunk = body.split("'%s' '", 1)[1].rsplit("'", 1)[0]
            self.files.setdefault(target.strip("'"), b"")
            self.files[target.strip("'")] += chunk.encode()
            return _Resp(0, "")
        if command.startswith("wc -c <"):
            path = command.split("< ", 1)[1].strip("'")
            size = len(self.files.get(path, b""))
            if self.corrupt_wc:
                size += 1
            return _Resp(0, str(size))
        if command.startswith("base64 -d"):
            src, dst = command.split("base64 -d ", 1)[1].split(" > ", 1)
            if self.fail_decode:
                return _Resp(1, "base64: invalid input")
            self.files[dst.strip("'")] = base64.b64decode(self.files[src.strip("'")])
            return _Resp(0, "")
        if command.startswith("rm -f"):
            self.files.pop(command.split("rm -f ", 1)[1].strip("'"), None)
            return _Resp(0, "")
        # bootstrap 里那些"不验证也算过"的命令：解包、拷 skills、统计
        if command.startswith("tar -xzf") or "cp -r" in command:
            return _Resp(0, "")
        if command.startswith("find ") or command.startswith("du -sh"):
            return _Resp(0, "0")
        return _Resp(127, f"unsupported: {command[:60]}")


class TestChunkedTransportOffline(unittest.TestCase):
    def test_binary_payload_survives_round_trip(self):
        data = os.urandom(200_000)          # 随机二进制：文本样本掩盖不了编码错误
        fs = _ExecFilesystem()
        write_bytes_via_exec(fs, "/workspace/zz_payload.bin", data)
        self.assertEqual(fs.files["/workspace/zz_payload.bin"], data)

    def test_no_chunk_exceeds_the_linux_argv_limit(self):
        data = os.urandom(200_000)
        fs = _ExecFilesystem()
        write_bytes_via_exec(fs, "/workspace/zz_payload.bin", data)

        writes = [c for c in fs.commands if c.startswith("printf '%s'")]
        self.assertGreater(len(writes), 1, "样本太小，测不到分块")
        self.assertLessEqual(EXEC_UPLOAD_CHUNK_CHARS, LINUX_MAX_ARG_STRLEN // 2,
                             "块大小取到上限一半以上就没有余量了")
        for command in writes:
            with self.subTest(len=len(command)):
                self.assertLessEqual(len(command), LINUX_MAX_ARG_STRLEN,
                                     "单条命令超过 Linux 的 MAX_ARG_STRLEN，会 E2BIG")

    def test_chunk_count_matches_payload(self):
        data = os.urandom(EXEC_UPLOAD_CHUNK_CHARS * 2)   # base64 后正好 3 块
        fs = _ExecFilesystem()
        write_bytes_via_exec(fs, "/workspace/zz.bin", data)
        writes = [c for c in fs.commands if c.startswith("printf '%s'")]
        expected = -(-len(base64.b64encode(data)) // EXEC_UPLOAD_CHUNK_CHARS)
        self.assertEqual(len(writes), expected)

    def test_empty_payload_is_allowed_and_creates_empty_file(self):
        fs = _ExecFilesystem()
        write_bytes_via_exec(fs, "/workspace/empty.bin", b"")
        self.assertEqual(fs.files["/workspace/empty.bin"], b"")

    def test_length_mismatch_raises_instead_of_reporting_success(self):
        fs = _ExecFilesystem(corrupt_wc=True)
        with self.assertRaises(IOError) as ctx:
            write_bytes_via_exec(fs, "/workspace/zz.bin", b"abc")
        self.assertIn("长度不符", str(ctx.exception))

    def test_missing_base64_is_reported(self):
        fs = _ExecFilesystem(fail_base64_check=True)
        with self.assertRaises(IOError) as ctx:
            write_bytes_via_exec(fs, "/workspace/zz.bin", b"abc")
        self.assertIn("base64", str(ctx.exception))

    def test_decode_failure_is_reported(self):
        fs = _ExecFilesystem(fail_decode=True)
        with self.assertRaises(IOError) as ctx:
            write_bytes_via_exec(fs, "/workspace/zz.bin", b"abc")
        self.assertIn("解码", str(ctx.exception))

    def test_relative_path_is_rejected(self):
        fs = _ExecFilesystem()
        with self.assertRaises(ValueError):
            write_bytes_via_exec(fs, "workspace/zz.bin", b"abc")


# ============================================================
# 真容器：反向对照 + 正向 + 可执行
# ============================================================
def _running_sandbox_container() -> str | None:
    """挑一个运行中的 `erp-sandbox*`。走 CLI，理由同 `test_skill_command_quoting`。"""
    if shutil.which("docker") is None:
        return None
    out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                         capture_output=True, text=True, encoding="utf-8", timeout=20)
    if out.returncode != 0:
        return None
    names = sorted(n for n in out.stdout.splitlines() if n.startswith("erp-sandbox"))
    return names[0] if names else None


def _readonly_rootfs(container: str) -> bool:
    out = subprocess.run(
        ["docker", "inspect", container, "--format", "{{.HostConfig.ReadonlyRootfs}}"],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    return out.stdout.strip().lower() == "true"


class _CliSandbox:
    """`docker exec` 的最小沙箱替身（只用 `execute`）。

    刻意**不走 Docker SDK**：全量发现式跑时 `test_sandbox_ownership` 会在进程内把
    docker 客户端替换掉（它要证明下载工具不该自己连 Docker），补丁会泄漏到后面的模块，
    于是 `docker.from_env()` 变成 Mock —— 那正是 `test_skill_command_quoting`
    改成 CLI 路线的原因。这里沿用同一套判据：子进程不受进程内补丁影响。
    """

    def __init__(self, container: str):
        self.container = container

    def execute(self, command: str, *, timeout=None):
        # 命令走 **stdin**（`sh -s`），不走 argv：Windows 的 CreateProcess 对整条命令行
        # 有 32767 字符上限，而这里要传的正是几万字符的 base64 块（实测 WinError 206）。
        # 生产链路走 Docker SDK（HTTP），没有这个限制；受限的只是测试这一层。
        proc = subprocess.run(
            ["docker", "exec", "-i", self.container, "sh", "-s"],
            input=command, capture_output=True, text=True, timeout=timeout or 60,
            encoding="utf-8", errors="replace",
        )
        return _Resp(proc.returncode, (proc.stdout or "") + (proc.stderr or ""))


class TestRealContainerUpload(unittest.TestCase):
    """这些用例只在"有运行中的加固容器"时跑；没有就跳过并说明原因。"""

    @classmethod
    def setUpClass(cls):
        cls.name = _running_sandbox_container()
        if cls.name is None:
            raise unittest.SkipTest("没有运行中的 erp-sandbox* 容器（Docker 未启动？）")
        if not _readonly_rootfs(cls.name):
            raise unittest.SkipTest(f"{cls.name} 的 rootfs 不是只读，本节前提不成立")
        cls.sandbox = _CliSandbox(cls.name)
        cls.tag = uuid.uuid4().hex[:8]

    def tearDown(self):
        self.sandbox.execute(
            f"rm -f /workspace/zz_up_{self.tag}* /tmp/zz_up_{self.tag}*"
        )

    def test_reverse_control_put_archive_fails_on_readonly_rootfs(self):
        """旧路径必须炸 —— 否则"新通道"就只是重复劳动。

        用 `docker cp` 触发同一条 archive 链路（`docker cp` 内部就是 `put_archive`），
        这样不需要 SDK，也不会被上面的进程内补丁干扰。
        """
        local = Path(__file__).resolve().parents[2] / ".tmp" / f"zz_up_{self.tag}.txt"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"x")
        try:
            proc = subprocess.run(
                ["docker", "cp", str(local), f"{self.name}:/tmp/zz_up_{self.tag}.txt"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
        finally:
            local.unlink(missing_ok=True)

        self.assertNotEqual(proc.returncode, 0, "docker cp 竟然成功了 —— 容器还是只读的吗？")
        self.assertIn("read-only", (proc.stderr or "").lower(),
                      f"期望只读错误，实际：{(proc.stderr or '')[:200]}")

    def test_write_bytes_via_exec_succeeds_and_is_byte_exact(self):
        payload = os.urandom(150_000)
        target = f"/workspace/zz_up_{self.tag}.bin"
        write_bytes_via_exec(self.sandbox, target, payload)

        expected = __import__("hashlib").sha256(payload).hexdigest()
        got = self.sandbox.execute(
            f"python3 -c \"import hashlib;print(hashlib.sha256(open('{target}','rb').read()).hexdigest())\""
        ).output.strip()
        self.assertEqual(got, expected)
        self.assertFalse(
            self.sandbox.execute(f"test -f {target}.b64 && echo left").output.strip(),
            "暂存文件没清掉",
        )

    def test_uploaded_code_actually_runs_in_the_container(self):
        """上传成功 ≠ 沙箱可用。这条把"能跑"单独钉住。"""
        script = f"/workspace/zz_up_{self.tag}.py"
        write_bytes_via_exec(
            self.sandbox, script,
            b"import platform, sys\nprint('UPSTREAM', platform.python_version(), sys.version_info.major)\n",
        )
        resp = self.sandbox.execute(f"python3 {script}")
        self.assertEqual(resp.exit_code, 0, resp.output)
        self.assertIn("UPSTREAM 3.", resp.output)


# ============================================================
# 后门：拿不到沙箱就必须抛
# ============================================================
class TestNoLocalShellBackdoor(unittest.TestCase):
    def _ctx(self):
        from src.agent.schema import ProcurementContext
        return ProcurementContext()

    def test_sandbox_acquisition_failure_raises(self):
        from src.agent import main_agent as ma
        from src.agent.backends import sandbox_manager as sm

        with mock.patch.object(sm.sandbox_manager, "get_sandbox",
                               side_effect=RuntimeError("docker 没起")):
            with self.assertRaises(RuntimeError) as ctx:
                ma._acquire_managed_sandbox(self._ctx())
        message = str(ctx.exception)
        self.assertIn("拒绝在宿主机执行", message)
        self.assertIn("LocalShell", message, "报错要指明被移除的那个后门，否则下次又被加回来")

    def test_bootstrap_failure_raises(self):
        from src.agent import main_agent as ma
        from src.agent.backends import sandbox_manager as sm

        class _Fake:
            container_name = "fake"
        with mock.patch.object(sm.sandbox_manager, "get_sandbox", return_value=_Fake()), \
                mock.patch.object(ma, "bootstrap_sandbox", side_effect=RuntimeError("上传失败")):
            with self.assertRaises(RuntimeError):
                ma._acquire_managed_sandbox(self._ctx())

    def test_local_shell_is_gone_from_main_agent(self):
        """AST 级守卫：`LocalShellBackend` 不许再作为**代码**出现在 main_agent 里。

        用 AST 而不是文本匹配：注释里提到它是有价值的（说明为什么删的），
        文本匹配会把解释也判成违规，最后逼着人删掉解释 —— 那才是真损失。
        """
        import ast

        source = Path(__file__).resolve().parents[1] / "agent" / "main_agent.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))

        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                used |= {alias.name for alias in node.names}

        self.assertNotIn("LocalShellBackend", used,
                         "LocalShellBackend 又回到 main_agent 了 —— 那就是宿主机执行的后门")


class TestMemoryPromptPath(unittest.TestCase):
    """记忆守则不能再走 `memory=`：那条路依赖 archive API，而 tmpfs 上的文件它读不到。"""

    @staticmethod
    def _main_agent_module():
        from src.agent import main_agent as ma
        return ma

    def test_agents_md_prompt_reads_the_real_file(self):
        ma = self._main_agent_module()
        text = ma._agents_md_prompt()
        self.assertIn("Agent 全局操作手册", text)
        self.assertGreater(len(text), 500, "AGENTS.md 只有几行说明没读到，或文件被截断")

    def test_memory_kwarg_is_not_passed_to_create_deep_agent(self):
        """AST 守卫：`memory=` 一旦被加回来，每次请求都会 404（10.13 的实测）。"""
        import ast

        source = Path(__file__).resolve().parents[1] / "agent" / "main_agent.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "create_deep_agent"]
        self.assertEqual(len(calls), 1, "找不到 create_deep_agent 调用")
        kwargs = {kw.arg for kw in calls[0].keywords}
        self.assertNotIn("memory", kwargs,
                         "memory= 走的是 archive API，在 tmpfs 上必然 404；改用提示词注入")

    def test_bootstrap_no_longer_uploads_agents_md(self):
        """上传 AGENTS.md 也没意义：写进去了也没人读得到（get_archive 看不到 tmpfs）。"""
        fs = _ExecFilesystem()
        self._main_agent_module().bootstrap_sandbox(fs)
        self.assertNotIn("/workspace/AGENTS.md", fs.files)


if __name__ == "__main__":
    unittest.main()
