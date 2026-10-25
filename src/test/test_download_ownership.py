"""P5：下载归属（按身份分根）+ 下载根移出源码树。

守的四件事，每件都在改动前真实成立过：

1. **跨用户读取**。读取点 `/api/download/{filename}` 不要身份，落盘根是扁平的
   `download/`，所以 A 只要知道 B 的文件名就能取走 B 的文件（同名覆盖实测过：
   同一根内两次 `safe_child("report.csv")` 返回同一个路径，落盘 1 个文件、内容是最后一次）。
   现在根是 `data/downloads/{user_id}/`，文件名只在那一个目录里解析。
2. **本地回退的跨用户读取**。`ERP_LOCAL_FALLBACK_DIR` 未设置时回退根**等于下载根**；
   移根之后整根里是所有用户的目录，不跟着下沉就等于一边修 HTTP 面的越权、
   一边在工具面新开一个越权（A 的回退分支可以把 `u_B/report.csv` 复制成自己的链接）。
3. **下载根在源码树里**。`src/download` 会被打包、被 `git add -A`、被同事整个拷走。
4. **`../` 逃逸**（用户点名要的那一条）。P0 的两条双保险继续生效，
   而且本轮多了"跨用户形态"这一类：已认证为 A 去要 B 的真实文件名，
   必须 404，且与"文件不存在"**同码** —— 用 403 区分就是替枚举者确认"B 的文件确实存在"。

关于 patch 的一条实现约束（P2 踩过，这里再钉一遍）：`web_main` / `dsf` / `docgen` 都是
`from ..download_paths import user_download_root` 这种**按名导入**，patch 源模块里的名字
对它们无效。所以对照要打在**使用方命名空间**上，每条对照都写清了打的是哪一个。

靶子一律是测试自己造的 canary，不拿 `.env` 之类的真实敏感文件做例子（与 P0/P2 同一口径）。
"""
from __future__ import annotations

import ast
import hashlib
import inspect
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.agent import download_paths as paths
from src.agent.backends import sandbox_holder
from src.agent.backends.sandbox_holder import set_sandbox
from src.agent.tools import document_generator as docgen
from src.agent.tools import download_sandbox_file as dsf
from src.agent.tools.download_sandbox_file import download_sandbox_file
from src.api_view import agent_loader as agent_loader_module
from src.api_view import auth as auth_module
from src.api_view import web_main
from src.api_view.auth import COOKIE_NAME
from src.api_view.web_main import app

from .test_sandbox_ownership import ProbeSandbox

#: 模块**未被 patch 时**的真实默认根，用于源码树隔离那条结构性断言。
#: 必须在 import 期取一次：测试里会把 `download_paths.DOWNLOAD_DIR` 换成 tmp。
DEFAULT_DOWNLOAD_DIR = paths.DOWNLOAD_DIR

REPO_ROOT = paths.REPO_ROOT


# ---------------------------------------------------------------- 脚手架


class IdentityClient:
    """一个"浏览器"：带固定 cookie 的 TestClient。"""

    def __init__(self, user_id: str, token: str):
        self.user_id = user_id
        self.client = TestClient(app)
        self.client.cookies.set(COOKIE_NAME, token)

    def get(self, filename: str):
        return self.client.get(f"/api/download/{filename}")


class OwnershipTestCase(unittest.TestCase):
    """公共脚手架：tmp 下载根 + 不碰 Mongo 的身份签发。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # resolve() 一次：路由那边算根时走的是 `(DOWNLOAD_DIR / uid).resolve()`，
        # 用例里拼的 self.root 必须是同一个已归一形态，否则比较会假红。
        self.root = (Path(self.tmp.name) / "data" / "downloads").resolve()
        # `user_download_root` 在**调用时**读模块全局 `DOWNLOAD_DIR`，
        # 所以这一处 patch 同时换掉了写入根、回退根和 HTTP 读取根的**基数**。
        # 注意必须显式 start()：`patch.object(...)` 只是构造上下文管理器，
        # 直接把 `.stop` 挂到 addCleanup 上等于什么都没 patch（第一次跑就踩到了：
        # 用例全部打在真实的 data/downloads 上，红得毫无道理）。
        root_patch = patch.object(paths, "DOWNLOAD_DIR", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        # ContextVar 必须清空：`get_sandbox(user_id)` 在上下文有绑定时会**无视** user_id，
        # 上一个测试留下的绑定会让"按身份取沙箱"这条判据整个失效（P2 同样处理过）。
        token = sandbox_holder._request_sandbox.set(None)
        self.addCleanup(sandbox_holder._request_sandbox.reset, token)

        # 身份层：`resolve_identity` 会打三个 loader 方法 + 一次 _new_user_id。
        # 全部换成内存实现 —— 离线回归不许依赖数据库在跑（与 test_identity_http 同一约束）。
        self.sessions: dict[str, str] = {}          # token hash -> user_id
        self.pending_ids: deque[str] = deque()      # 接下来要签出的身份 id
        loader = agent_loader_module.agent_loader
        for p in (
            patch.object(loader, "lookup_auth_session", self._lookup),
            patch.object(loader, "create_auth_session", self._create),
            patch.object(loader, "purge_expired_auth_sessions", AsyncMock()),
            patch.object(agent_loader_module, "get_db", lambda: None),
            patch.object(auth_module, "_new_user_id", self._next_id),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def _lookup(self, token_hash: str):
        return self.sessions.get(token_hash)

    async def _create(self, token_hash: str, user_id: str):
        self.sessions[token_hash] = user_id

    def _next_id(self) -> str:
        if self.pending_ids:
            return self.pending_ids.popleft()
        return "u_fresh_visitor"

    def as_identity(self, user_id: str) -> IdentityClient:
        """造一个已持有该身份的客户端：直接把 token 摘要写进假 session 表。

        为什么不走"第一次请求自动签身份、靠浏览器记住 cookie"：实测返回
        `FileResponse` 的路由拿不到依赖注入里 Set-Cookie 的响应头（fastapi 0.143.0，
        成因写在 `web_main.download_file` 的 docstring），那条路只能验"全新访客什么都拿不到"
        （本文件确实有一条这么测），验不了两个已有身份之间的隔离。
        """
        token = f"token-{user_id}"
        self.sessions[hashlib.sha256(token.encode("utf-8")).hexdigest()] = user_id
        return IdentityClient(user_id, token)

    def put_file(self, user_id: str, name: str, data: bytes = b"mine") -> Path:
        target = self.root / user_id / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def as_user(self, user_id: str):
        """把工具的"当前请求身份"换掉（ContextVar 的替身，与 P2 同一手法）。"""
        return patch.object(dsf, "get_current_user_id", return_value=user_id)

    def no_sandbox(self):
        """强制走本地回退分支：归属测试要测的是宿主机那一步。"""
        return patch.object(dsf, "_current_sandbox", lambda: None)

    def register(self, user_id: str, sandbox) -> None:
        set_sandbox(sandbox, user_id=user_id)
        self.addCleanup(set_sandbox, None, user_id)


# ---------------------------------------------------------------- 1. 身份段的形态


class TestSingleSegmentForm(OwnershipTestCase):
    """`user_id` 能不能当一个路径段：只看形态，不用格式白名单。"""

    def test_accepts_every_id_shape_actually_in_the_database(self):
        # 库里真实存在过的身份（服务端签发 + 探针 + 归档桶 + 测试身份）。
        # 按 `^u_[0-9a-f]{12}$` 判会当场拒掉后面几个 —— 那既误伤合法身份，
        # 又把"格式像"当成"安全"，是两件错事。
        for uid in ("u_4234d291e643", "review_probe_user", "sandbox_cache",
                    "local_archive", "user-mine", "default_user", "user-001"):
            with self.subTest(uid=uid):
                self.assertTrue(paths.is_safe_single_segment(uid))

    def test_rejects_every_separator_and_escape_shape(self):
        for uid in ("", "..", ".", "../u_victim", "u_a/u_b", "u_a\\u_b",
                    "/etc", "C:", "C:\\x", "u_a\x00b", " u_a", "u_a ", "u_a."):
            with self.subTest(uid=uid):
                self.assertFalse(paths.is_safe_single_segment(uid), f"{uid!r} 不该被当合法段")

    def test_the_explicit_dot_dot_line_is_not_the_load_bearing_rule(self):
        """落盘对照 C5 的结论要留在这里，否则下次有人把三条当成一条删。

        把 `download_paths.py` 里 `if name in (".", "..")` 那一行删掉后，46 项守卫
        **全绿** —— 因为拒掉 `.`/`..` 的其实是"结尾点/首尾空格"那条（`".." .rstrip(".")`
        是空串），越出总根的形态还另有 resolve 后归属那条兜。
        这不是守卫没牙，而是**这条防线内部还有三条**：所以这里断言的是"是哪一条在起作用"，
        而不是"那一行在起作用"。对照 C6/C7 再分别废掉整条规则一和规则一+二，
        红项数 4 / 6，两条各自都有归属。
        """
        for uid in (".", ".."):
            self.assertNotEqual(uid, uid.rstrip("."),
                                f"{uid!r} 是靠'结尾点'那条被拒的，不是靠显式名单")
            self.assertFalse(paths.is_safe_single_segment(uid))
            self.assertIsNone(paths.user_download_root(uid))

    def test_single_segment_rule_is_tighter_than_the_multi_segment_one(self):
        # 两条规则的关系要钉住：多段变体本来就逐段拒 `..`，单段变体额外拒分隔符。
        # 有人"顺手统一成一个函数"时，这条会提醒他两者判据不同。
        self.assertTrue(paths.is_safe_relative_path("a/b"))
        self.assertFalse(paths.is_safe_single_segment("a/b"))
        self.assertFalse(paths.is_safe_relative_path("a/../b"))
        self.assertFalse(paths.is_safe_single_segment("a/../b"))


class TestUserDownloadRoot(OwnershipTestCase):
    """根怎么算、什么时候拒绝、拒绝时盘上必须什么都没有。"""

    def test_root_is_the_identity_directory_under_the_download_root(self):
        self.assertEqual(paths.user_download_root("u_alice"),
                         (self.root / "u_alice").resolve())

    def test_bad_identity_yields_none_and_creates_nothing(self):
        """反向对照⑤（进程内）：`..` 形态的身份既拿不到根，也不许在盘上留目录。"""
        for uid in ("..", "../u_victim", "u_a/u_b", "u_a\\u_b", "", "C:"):
            with self.subTest(uid=uid):
                self.assertIsNone(paths.user_download_root(uid))
        self.assertEqual(list(self.root.iterdir()) if self.root.exists() else [], [],
                         "被拒的身份在盘上留下了目录")
        # 更关键的是总根的**上一级**没被造出来：`..` 形态一旦放过，写的就是 tmp 根。
        self.assertFalse((Path(self.tmp.name) / "u_victim").exists())

    def test_user_download_root_does_not_mkdir(self):
        self.assertEqual(paths.user_download_root("u_ghost"), (self.root / "u_ghost").resolve())
        self.assertFalse((self.root / "u_ghost").exists(),
                         "算根顺带建目录 → 任何探测请求都能在盘上留痕，读取点尤其不能这样")

    def test_fallback_root_follows_the_identity_by_default(self):
        """决策二：回退根跟着下沉，而不是留在整根。"""
        self.assertEqual(paths.user_fallback_root("u_alice"),
                         paths.user_download_root("u_alice"))
        self.assertIsNone(paths.user_fallback_root(".."),
                          "身份不合法时回退根必须是 None（拒绝），不能回落到整根")
        self.assertNotEqual(paths.user_fallback_root("u_alice"), self.root.resolve(),
                            "回退根又等于所有用户的目录了 —— A 可以把 B 的文件复制成自己的链接")

    def test_ops_override_is_still_honoured(self):
        override = Path(self.tmp.name) / "ops_root"
        with patch.object(paths, "FALLBACK_OVERRIDE", override):
            self.assertEqual(paths.user_fallback_root("u_alice"), override)
        # 默认必须是 None，否则 per-user 那条永远不生效。
        self.assertIsNone(paths.FALLBACK_OVERRIDE)

    def test_flat_root_is_not_reachable_by_default_arguments(self):
        """`safe_child` / `safe_local_source` 的 root 参数不再有默认值。

        def 期绑定的默认根是这个模块踩过的坑（P2 的 test_sandbox_ownership 注释里记着）：
        patch 模块变量对它无效，而 P5 之后"用了哪个根"必须能在调用处一眼看到。
        """
        for fn in (paths.safe_child, paths.safe_local_source):
            param = inspect.signature(fn).parameters["root"]
            self.assertIs(param.default, inspect.Parameter.empty,
                          f"{fn.__name__} 又有了默认根：调用方可以不带身份就落盘/读取")


# ---------------------------------------------------------------- 2. 源码树隔离


class TestRootOutsideSourceTree(OwnershipTestCase):
    """移根这件事也要有守卫，否则下一次有人把默认值改回 src/ 就前功尽弃。"""

    def test_default_root_lives_under_data_not_under_src(self):
        self.assertEqual(DEFAULT_DOWNLOAD_DIR, (REPO_ROOT / "data" / "downloads").resolve())
        self.assertFalse(str(DEFAULT_DOWNLOAD_DIR).startswith(str(REPO_ROOT / "src")),
                         f"下载根 {DEFAULT_DOWNLOAD_DIR} 又回到源码树里了")

    def test_default_root_is_gitignored(self):
        """运行期目录必须被忽略。这条读的是 `.gitignore` 的规则行，不是扫源码文本。"""
        lines = {
            line.strip()
            for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        self.assertIn("data/downloads/", lines,
                      "新的下载根没进 .gitignore：data/ 里的用户产物会被 git add -A 带走")

    def test_the_root_can_be_relocated_without_touching_ownership(self):
        """总根必须仍可由 `ERP_DOWNLOAD_DIR` 换（部署位置是运维决定，不是代码决定）。"""
        tree = ast.parse(inspect.getsource(paths))
        env_keys = {
            node.args[0].value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "get_env"
            and node.args and isinstance(node.args[0], ast.Constant)
        }
        self.assertIn("ERP_DOWNLOAD_DIR", env_keys,
                      "总根不再可换：测试与部署只能写死仓库里的目录")
        self.assertIn("ERP_LOCAL_FALLBACK_DIR", env_keys,
                      "运维覆盖回退根那条口子被堵死了 —— 跨目录取文件的合法场景没出路")


# ---------------------------------------------------------------- 3. 三个写入点


class TestWritePointsUseOwnRoot(OwnershipTestCase):
    """写入点必须各写各的目录：少改一处，那一处就是洞。"""

    def test_sandbox_branch_writes_into_the_caller_identity_dir(self):
        mine = ProbeSandbox("mine")
        mine.add("/workspace/out.csv", b"my-row")
        self.register("u_alice", mine)

        with self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/out.csv",
                                                "filename": "out.csv"})
        self.assertIn("✅ 文件已从沙箱下载", out)
        self.assertEqual((self.root / "u_alice" / "out.csv").read_bytes(), b"my-row")
        self.assertFalse((self.root / "out.csv").exists(), "又写回扁平根了")

    def test_local_fallback_branch_writes_into_the_caller_identity_dir(self):
        own = self.root / "u_alice"
        own.mkdir(parents=True, exist_ok=True)
        (own / "host.txt").write_text("from host", encoding="utf-8")

        with self.no_sandbox(), self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "host.txt",
                                                "filename": "copied.txt"})
        self.assertIn("✅ 文件已下载", out)
        self.assertEqual((own / "copied.txt").read_text(encoding="utf-8"), "from host")

    def test_local_fallback_refuses_another_identitys_file(self):
        """决策二的工具面版本：B 的文件在盘上真实存在，A 的回退分支也不许读它。

        `remote_path` 是模型给的字符串。回退根下沉以后，"u_bob/ledger.csv" 在 A 的根下
        解析不到（那正是隔离的语义），绝对路径形态也被归属检查挡掉。
        """
        bob_file = self.put_file("u_bob", "ledger.csv", b"bob-only")

        for raw in ("u_bob/ledger.csv", str(bob_file), "../data/downloads/u_bob/ledger.csv"):
            with self.subTest(raw=raw), self.no_sandbox(), self.as_user("u_alice"):
                out = download_sandbox_file.invoke({"remote_path": raw,
                                                    "filename": "stolen.csv"})
            self.assertIn("文件下载失败", out)
            self.assertFalse((self.root / "u_alice" / "stolen.csv").exists(),
                             "回退根没跟着身份下沉：A 把 B 的文件复制成了自己的下载链接")

    def test_refusal_message_names_the_callers_own_root(self):
        """拒绝消息要说清**本人**的根在哪，否则模型只能猜路径反复试。"""
        with self.no_sandbox(), self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "/etc/passwd"})
        self.assertIn(str((self.root / "u_alice").resolve()), out)
        self.assertNotIn(f"只允许读取 {self.root.resolve()} 内", out,
                         "拒绝消息在报整根（所有用户的目录），等于教模型去猜别人的路径")

    def test_document_generator_fallback_writes_into_the_caller_identity_dir(self):
        with patch.object(docgen, "get_sandbox", lambda: None), \
                patch.object(docgen, "get_current_user_id", return_value="u_alice"):
            out = docgen._write_to_sandbox_or_local("report.csv", "a,b\n1,2\n", "T", "CSV")
        self.assertIn("✅ 文档生成成功", out)
        self.assertEqual((self.root / "u_alice" / "report.csv").read_text(encoding="utf-8"),
                         "a,b\n1,2\n")

    def test_unusable_identity_refuses_instead_of_falling_back_to_the_flat_root(self):
        """拿不到身份时**不许**退回扁平根：那等于"没有身份的人共享一个公共目录"。"""
        for uid in ("..", "", "u_a/b"):
            with self.subTest(uid=uid), self.no_sandbox(), self.as_user(uid):
                out = download_sandbox_file.invoke({"remote_path": "/workspace/x.csv",
                                                    "filename": "x.csv"})
            self.assertIn("身份不可用", out)
            self.assertFalse((self.root / "x.csv").exists(), "退回了扁平根")

        with patch.object(docgen, "get_sandbox", lambda: None), \
                patch.object(docgen, "get_current_user_id", return_value=".."):
            out = docgen._write_to_sandbox_or_local("r.csv", "x\n", "T", "CSV")
        self.assertIn("身份不可用", out)
        self.assertFalse((self.root / "r.csv").exists())

    def test_links_are_relative_so_they_carry_no_host_or_port(self):
        """三处链接都是 `/api/download/...`：写死 host 会让换端口的部署全变死链，
        实测本机 `localhost` 还先解析到 `::1`（后端只听 127.0.0.1，靠客户端回落才通）。"""
        with patch.object(docgen, "get_sandbox", lambda: None), \
                patch.object(docgen, "get_current_user_id", return_value="u_alice"):
            out = docgen._write_to_sandbox_or_local("rel.csv", "x\n", "T", "CSV")
        self.assertIn("下载链接: /api/download/rel.csv", out)
        self.assertNotIn("localhost:8000", out)

        mine = ProbeSandbox("mine")
        mine.add("/workspace/rel.png", b"png")
        self.register("u_alice", mine)
        with self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/rel.png",
                                                "filename": "rel.png"})
        self.assertIn("下载链接: /api/download/rel.png", out)
        self.assertNotIn("localhost:8000", out)

    def test_no_writer_uses_the_flat_root(self):
        """结构性检查（AST）：两个写入模块里每一次 `safe_child` 都显式交根，
        而且交的不是 `DOWNLOAD_DIR` 本身。

        用 AST 不用文本 grep：这两个模块的注释里就写着 `DOWNLOAD_DIR`，
        按文本扫会把解释当成违规。
        """
        for module in (docgen, dsf):
            tree = ast.parse(inspect.getsource(module))
            calls = [n for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "safe_child"]
            self.assertTrue(calls, f"{module.__name__} 不再调 safe_child 了？净化规则被绕过")
            for call in calls:
                self.assertGreaterEqual(len(call.args), 2,
                                        f"{module.__name__}:{call.lineno} 没显式交根")
                self.assertNotIn("DOWNLOAD_DIR", ast.dump(call.args[1]),
                                 f"{module.__name__}:{call.lineno} 把扁平根当成了写入根")


# ---------------------------------------------------------------- 4. HTTP 面归属


class TestHttpOwnership(OwnershipTestCase):
    """真实路由 + 真实净化：浏览器点下载链接走的就是这条路。"""

    def test_owner_can_download_own_file(self):
        self.put_file("u_alice", "chart.png", b"\x89PNG-mine")
        resp = self.as_identity("u_alice").get("chart.png")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"\x89PNG-mine")

    def test_another_identity_cannot_download_it_even_with_the_real_name(self):
        """用户点名的场景：A 知道 B 的真实文件名，也拿不到。"""
        self.put_file("u_bob", "quarterly-ledger.csv", b"bob-only")
        self.assertEqual(self.as_identity("u_bob").get("quarterly-ledger.csv").status_code, 200,
                         "B 自己都拿不到，这条用例就失效了")

        resp = self.as_identity("u_alice").get("quarterly-ledger.csv")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"bob-only", resp.content)

    def test_cross_identity_miss_and_missing_file_share_one_status(self):
        """跨用户与"根本不存在"必须同码：403 等于确认"B 的文件确实存在"。"""
        self.put_file("u_bob", "ledger.csv", b"bob-only")
        alice = self.as_identity("u_alice")
        cross, missing = alice.get("ledger.csv"), alice.get("no_such_file_at_all.csv")
        self.assertEqual(cross.status_code, missing.status_code)
        self.assertEqual(missing.status_code, 404)

    def test_same_name_in_two_identity_dirs_does_not_collide(self):
        """P5 前实测的"同名覆盖"现在只可能发生在同一身份内部（决策三：保持覆盖）。"""
        self.put_file("u_alice", "report.csv", b"alice-row")
        self.put_file("u_bob", "report.csv", b"bob-row")
        self.assertEqual(self.as_identity("u_alice").get("report.csv").content, b"alice-row")
        self.assertEqual(self.as_identity("u_bob").get("report.csv").content, b"bob-row")

    def test_overwrite_within_one_identity_is_kept(self):
        # 决策三选"保持覆盖"：同一身份内同名就是更新，语义与 P5 之前一致。
        self.put_file("u_alice", "report.csv", b"v1")
        self.put_file("u_alice", "report.csv", b"v2")
        self.assertEqual(self.as_identity("u_alice").get("report.csv").content, b"v2")

    def test_dot_dot_shapes_are_still_blocked_with_an_identity(self):
        """用户点名的反向对照：`../` 逃逸形态必须被拦下，带上身份也一样。

        P0 的两条双保险（形态 + resolve 后归属）在这里继续生效，而且现在多了一层：
        跨用户形态（带 `/` 的两段名）在第 1 条就被拒。
        """
        self.put_file("u_bob", "ledger.csv", b"bob-only")
        alice = self.as_identity("u_alice")
        for raw in ("..%5c..%5cdata%5cdownloads%5cu_bob%5cledger.csv",
                    "..%2fu_bob%2fledger.csv",
                    "u_bob%2fledger.csv",
                    "..%2f..%2f.env",
                    "..%5czz_canary.txt"):
            resp = alice.client.get(f"/api/download/{raw}")
            with self.subTest(raw=raw):
                self.assertEqual(resp.status_code, 404, f"{raw} 居然过了")
                self.assertNotIn(b"bob-only", resp.content)

    def test_two_segment_url_hits_no_file(self):
        """URL 里塞两段（`/api/download/u_bob/ledger.csv`）不该命中任何文件。

        `{filename}` 是 `[^/]+`，多一段根本不匹配这条路由 → 404。
        这条断言同时钉住"路由形状没被人改成 `{user_id}/{filename}`"（决策一的 B 方案：
        那会把身份 id 写进 URL，进浏览器历史、代理日志和后端访问日志）。
        """
        self.put_file("u_bob", "ledger.csv", b"bob-only")
        self.assertEqual(self.as_identity("u_alice").client.get(
            "/api/download/u_bob/ledger.csv").status_code, 404)
        # 路由模板本身也钉住：URL 里只有 filename 一个占位，身份不进 URL（决策一 A）。
        templates = {getattr(r, "path", "") for r in app.routes}
        self.assertIn("/api/download/{filename}", templates)
        self.assertFalse([t for t in templates if t.startswith("/api/download/")
                          and "{user_id}" in t],
                         "多了一条把身份 id 写进 URL 的下载路由")

    def test_cookie_less_request_sees_nothing_and_leaks_nothing(self):
        """全新访客（无 cookie）自动签身份：他的根是空的，所以什么都下载不到。

        零登录 UX 与归属的交接点就在这儿 —— 签身份这件事本身不构成越权，
        因为**根**跟着新身份走。本用例刻意不断言 Set-Cookie：实测返回 FileResponse
        的路由拿不到依赖里注入的 cookie（成因见 web_main.download_file 的 docstring），
        那是"新访客每次重签"这一小代价的成因，不是安全属性。
        """
        self.put_file("u_bob", "ledger.csv", b"bob-only")
        resp = TestClient(app).get("/api/download/ledger.csv")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"bob-only", resp.content)

    def test_a_file_left_in_the_flat_root_is_not_reachable(self):
        """扁平根里遗留的文件不再可达：写入点已不接受"整根"，读取点也不。

        P5 换根时旧根实测 0 个文件、历史消息 0 条含下载链接，所以这条不是迁移兼容，
        而是"别指望旧位置还能读"。
        """
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "legacy.csv").write_bytes(b"legacy")
        self.assertEqual(self.as_identity("u_alice").get("legacy.csv").status_code, 404)


# ---------------------------------------------------------------- 5. 反向对照（进程内）


class TestReverseControlsInProcess(OwnershipTestCase):
    """每条防线单独拆掉时，对应的绿灯用例必须红，并且能指认是哪条规则炸的。

    对照只**替换根的算法**，不另写一份判断 —— 另写一份就不是对照，是守卫的镜像。
    patch 打在使用方命名空间上（见模块头那条按名导入的约束）。
    """

    def test_control_flat_root_reproduces_the_pre_p5_cross_user_read(self):
        """对照①：读写两处同时退回扁平根 → B 经工具落盘的文件被 A 下载走。

        这就是 P5 之前的真实状态（两个调用点共用一个扁平 `download/`，读取点不要身份），
        所以这条对照同时验了两件事：用例打在的是**真实路由 + 真实工具**，
        以及"隔离"确实只由那一个根算法提供。
        """
        flat = lambda uid: self.root.resolve()
        mine = ProbeSandbox("bob")
        mine.add("/workspace/ledger.csv", b"victim-data")
        self.register("u_bob", mine)

        with patch.object(dsf, "user_download_root", flat), self.as_user("u_bob"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/ledger.csv",
                                                "filename": "ledger.csv"})
        self.assertIn("✅ 文件已从沙箱下载", out)
        self.assertTrue((self.root / "ledger.csv").exists(), "对照没真的写到扁平根")

        with patch.object(web_main, "user_download_root", flat):
            got = self.as_identity("u_alice").get("ledger.csv")
        self.assertEqual(got.status_code, 200, "扁平根下 A 取走了 B 的文件，而用例没报出来")
        self.assertEqual(got.content, b"victim-data")
        # 恢复真代码后同一条请求必须 404 —— 说明上面那次 200 是拆防线拆出来的，不是环境造成的。
        self.assertEqual(self.as_identity("u_alice").get("ledger.csv").status_code, 404)

    def test_control_route_stops_resolving_the_per_user_root(self):
        """对照①的读取点单独版本：只把读取根换成整根。

        与上一条分开设是因为两处的改法不同（写入 helper / 路由里的调用），
        只拆一处也能看到后果：扁平根里已有的文件对**任何**身份可见。
        """
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "shared.csv").write_bytes(b"shared-data")
        baseline = self.as_identity("u_alice").get("shared.csv")
        self.assertEqual(baseline.status_code, 404, "基线就能读到扁平根，这条对照失去意义")

        with patch.object(web_main, "user_download_root", lambda uid: self.root.resolve()):
            got = self.as_identity("u_alice").get("shared.csv")
        self.assertEqual(got.status_code, 200,
                         "读取点退回扁平根而用例仍绿：归属断言没打在真实路由上")
        self.assertEqual(got.content, b"shared-data")

    def test_control_writer_falls_back_to_the_flat_root(self):
        """对照①（写入点）：`dsf` 里把根换成整根 → A 自己的下载链接就断了。

        写入端退回扁平根时读侧仍按身份拼根，所以可见后果是"A 取不到刚生成的文件"
        （功能红）而不是"B 取到 A 的文件"（安全红）—— 两个方向都由这一处保证：
        写和读必须是同一个根，否则归属就是假的。
        """
        mine = ProbeSandbox("mine")
        mine.add("/workspace/out.csv", b"my-row")
        self.register("u_alice", mine)

        with patch.object(dsf, "user_download_root", lambda uid: self.root.resolve()), \
                self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "/workspace/out.csv",
                                                "filename": "out.csv"})
        self.assertIn("✅ 文件已从沙箱下载", out)
        self.assertTrue((self.root / "out.csv").exists(), "对照没真的写到扁平根")
        self.assertEqual(self.as_identity("u_alice").get("out.csv").status_code, 404,
                         "写入端退回扁平根却没被任何用例发现")

    def test_control_fallback_root_not_sinking_exposes_the_neighbour_dir(self):
        """对照②：回退根留在整根 → A 能把 B 的文件复制进自己的目录并拿到链接。"""
        self.put_file("u_bob", "ledger.csv", b"victim-data")
        with self.no_sandbox(), self.as_user("u_alice"):
            baseline = download_sandbox_file.invoke({"remote_path": "u_bob/ledger.csv",
                                                     "filename": "stolen.csv"})
        self.assertIn("文件下载失败", baseline, "基线就没挡住，这条对照失去意义")

        with patch.object(dsf, "user_fallback_root", lambda uid: self.root.resolve()), \
                self.no_sandbox(), self.as_user("u_alice"):
            out = download_sandbox_file.invoke({"remote_path": "u_bob/ledger.csv",
                                                "filename": "stolen.csv"})
        self.assertIn("✅ 文件已下载", out, "回退根不下沉时这条**应该**读得到（对照要红）")
        self.assertEqual((self.root / "u_alice" / "stolen.csv").read_bytes(), b"victim-data")

    def test_control_dropping_the_form_check_still_cannot_escape(self):
        """对照⑤：只拆第 1 条（形态检查），第 2 条（resolve 后归属）必须仍然拒。

        这是 P0"双保险"在身份段上的复验：`..` 形态即便放过形态关，
        也仍然被 `is_relative_to` 挡在总根之外。
        """
        with patch.object(paths, "is_safe_single_segment", lambda name: True):
            self.assertIsNone(paths.user_download_root("../u_victim"),
                              "归属那条没兜住：第 1 条被拆后越出总根的段应当返回 None")
            # 总根内的一段仍然放过 —— 说明返回 None 是"越界"造成的，不是函数被 patch 坏了
            self.assertEqual(paths.user_download_root("u_alice"),
                             (self.root / "u_alice").resolve())

    def test_control_read_root_and_write_root_must_be_the_same_function(self):
        """对照④（简化版）：清单/代码错位的根因是"读写用了两套算法"。

        做法是把读取点的 `user_download_root` 换成另一个合法但**不同**的根
        （按身份反过来拼 `u_` 前缀），文件写在 A 的目录、读时拼到别处 → 404。
        这条盯的不是越权而是漂移：任何人想在读取点另算一个根，用例就会红。
        """
        self.put_file("u_alice", "chart.png", b"mine")
        self.assertEqual(self.as_identity("u_alice").get("chart.png").status_code, 200)

        def other_root(uid: str) -> Path:
            return (self.root / f"mirror-{uid}").resolve()

        with patch.object(web_main, "user_download_root", other_root):
            self.assertEqual(self.as_identity("u_alice").get("chart.png").status_code, 404,
                             "读取点另算了一个根而用例仍绿")


if __name__ == "__main__":
    unittest.main(verbosity=2)
