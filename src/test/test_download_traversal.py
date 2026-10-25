"""下载路径穿越与 CORS 来源的回归测试。

来源：2026-10-23 的实测取证 —— `/api/download/<跳目录形态>` 能在**无任何凭据**的情况下
读到下载根之外的文件（Windows 上反斜杠也是路径分隔符），而 `allow_origins=["*"]` +
`allow_credentials=True` 会把任意 Origin 原样回声。

这里刻意用仓库外的临时 canary 文件做靶子，而不是拿 `.env` 之类的真实敏感文件当例子：
测试要钉的是"越不出下载根"这件事，靶子里有什么内容与安全结论无关，没必要把
"某某密钥可以被读走"这种可用攻击路径写进 Git。

P5（2026-10-25）之后这个文件只守**穿越**这一件事：
- `safe_child` / `safe_local_source` 的 `root` 变成必填参数（不再有"默认下载根"），
  所以这里的用例自己造 tmp 根并把根交进去；
- 下载根不再是 `src/download` 而是 `data/downloads/{user_id}/`，
  canary 位置从"根的上一级（src/）"改为"总根的上一级"；
- `/api/download` 现在有身份依赖，HTTP 用例必须复用 `test_download_ownership`
  的内存身份脚手架 —— 离线回归不许依赖数据库在跑。之所以**复用**而不是在这里
  再写一份 patch：两处各自 monkey-patch 身份层，将来 `resolve_identity` 一改形状，
  就会有一处静默失效（打到 Mongo 上、或者干脆谁都判成同一个身份）。
  "跨身份拿不到文件"这类归属语义在 `test_download_ownership.py` 里；本文件的
  HTTP 用例只证明"带着身份也越不出根"。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from src.agent.download_paths import safe_child
from src.api_view.web_main import ALLOWED_ORIGINS, app

from .test_download_ownership import OwnershipTestCase

CANARY_TEXT = "canary-must-not-be-readable-via-download-api"


class TestSafeChildUnit(unittest.TestCase):
    """第 1 条形态规则与第 2 条归属规则各自能挡住什么。

    这里不 patch 全局根：`root` 是**参数**，用例直接把自己的 tmp 根交进去，
    这样"两个根之间的差别"本身就是被测对象（P5 之前它是个默认参数，看不见）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = (Path(self.tmp.name) / "downloads" / "u_alice").resolve()
        self.root.mkdir(parents=True)

    def test_accepts_plain_names(self):
        for name in ("chart.png", "report_2026.md", "a.csv", "1.2.3.4.json"):
            with self.subTest(name=name):
                target = safe_child(name, self.root)
                self.assertIsNotNone(target)
                self.assertEqual(target.name, name)
                self.assertTrue(target.is_relative_to(self.root))

    def test_target_lands_in_the_passed_root_not_a_global_one(self):
        """归属由**参数**决定：换一个根就该落到另一个地方，且总根之外什么都没有。"""
        other = (self.root.parent / "u_bob").resolve()
        other.mkdir()
        self.assertEqual(safe_child("x.csv", other), other / "x.csv")
        self.assertEqual(safe_child("x.csv", self.root), self.root / "x.csv")
        self.assertFalse(list(self.root.parent.parent.glob("x.csv")))

    def test_rejects_every_traversal_shape(self):
        # 正斜杠 / 反斜杠 / 混用 / 绝对路径 / 双重编码解出来的字符形态
        bad = [
            "../secret.txt",
            "..\\secret.txt",
            "../%5csecret.txt",
            "..\\..\\..\\x.txt",
            "sub/dir/x.txt",
            "C:\\Windows\\win.ini",
            "/etc/passwd",
            "..",
            ".",
            "",
            "x/../../y",
        ]
        for name in bad:
            with self.subTest(name=name):
                self.assertIsNone(safe_child(name, self.root), f"{name!r} 不该被接受")

    def test_link_inside_root_pointing_outside_is_rejected(self):
        """根内一个指向根外的链接：形态过关，第 2 条（resolve 后归属）必须兜住。

        与 `test_sandbox_ownership.TestLocalFallbackRoot.test_rejects_link_escaping_root`
        同一手法（符号链接失败就用 `mklink /J` 目录联接兜），差别只在被验的函数：
        那条验"从宿主机读"（`safe_local_source`），这条验"往下载目录写"（`safe_child`）
        —— 两侧各自的第 2 条规则都得独立钉住。

        链接名必须保持**单段**：多段名（`leak_dir/x.csv`）在第 1 条就被拒，那样这条用例
        测到的是形态规则而不是归属规则。目录联接只能指向目录，所以后备用的是"链接到
        根外某个目录"，对第 2 条来说等价 —— 判据始终是 resolve 之后还在不在根内。
        """
        outside_dir = Path(self.tmp.name) / "outside"
        outside_dir.mkdir()
        (outside_dir / "leaked.csv").write_bytes(b"not-yours")
        link = self.root / "leak"
        first_error: OSError | None = None
        try:
            link.symlink_to(outside_dir / "leaked.csv")
        except OSError as exc:
            first_error = exc
        # `symlink_to` 在受限文件系统/沙箱里会**静默不生效**：不抛异常，也不建文件。
        # "没抛异常"不等于"链接建成了"，所以必须复核一次 —— 否则这条用例会在
        # "链接根本不存在"的情况下断言失败，看起来像守卫漏了，其实是环境没给它靶子。
        if not link.is_symlink():
            if sys.platform != "win32":
                raise first_error or AssertionError(f"符号链接没建成：{link}")
            # 非提权进程建不了符号链接（WinError 1314）；目录联接不需要提权，
            # resolve() 同样会穿过它，所以拿它做后备而不是 skip。
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside_dir)],
                capture_output=True,
            )
            if done.returncode != 0 or not link.exists():
                self.skipTest(
                    f"本环境既不能建符号链接也不能建目录联接：{first_error!r}"
                )
        self.assertIsNone(safe_child("leak", self.root),
                          "跟着链接解析后已经出了根，归属那条没兜住")
        # 反向对照：同一个根、同一个函数，普通单段名必须仍然放过 ——
        # 否则上面那次 None 可能只是函数被环境搞坏了，而不是规则起了作用。
        self.assertEqual(safe_child("plain.csv", self.root), self.root / "plain.csv")


class TestDownloadRouteOverHTTP(OwnershipTestCase):
    """必须走真实 HTTP 栈：路由匹配与百分号解码发生在这一层，单测函数挡不住这类问题。"""

    def setUp(self):
        super().setUp()
        # canary 放在**总根**的上一级（tmp/data/zz_canary.txt），即"越出总根一步"的最小距离。
        # P5 之前它放在 `src/`（当时的根是 src/download）；换了根，靶子位置必须一起换，
        # 否则测的就不再是"越出根一步"而是"落在别人的目录里"。
        self.canary = self.root.parent / "zz_canary.txt"
        self.alice = self.as_identity("u_alice")

    def _write_canary_outside_root(self):
        self.root.parent.mkdir(parents=True, exist_ok=True)
        self.canary.write_text(CANARY_TEXT, encoding="utf-8")
        self.addCleanup(self.canary.unlink, missing_ok=True)

    def test_legitimate_file_still_downloads(self):
        """防的是穿越，不是把功能关掉 —— 正常文件必须仍然能取到。"""
        target = self.put_file("u_alice", "zz_legit_chart.png", b"\x89PNG-canary")
        resp = self.alice.get("zz_legit_chart.png")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"\x89PNG-canary")
        self.assertTrue(target.exists())

    def test_traversal_forms_cannot_reach_parent_dir(self):
        self._write_canary_outside_root()
        # 同一个 canary 的几种跳法：反斜杠是本轮实测真正能过路由的那一种。
        # canary 在总根上一级，所以既给"跨一级"的形态，也给"跨两级"（先跳出身份目录、
        # 再跳出总根）的形态 —— P5 之后真正危险的是后者。
        for path in (
            "/api/download/..%5czz_canary.txt",
            "/api/download/..%2fzz_canary.txt",
            "/api/download/..%5c..%5czz_canary.txt",
            "/api/download/..%2f..%2f..%2fzz_canary.txt",
            "/api/download/..\\zz_canary.txt",
            "/api/download/%2e%2e%5czz_canary.txt",
        ):
            with self.subTest(path=path):
                resp = self.alice.client.get(path)
                self.assertNotEqual(resp.status_code, 200, f"{path} 读到了下载根之外的文件")
                self.assertNotIn(CANARY_TEXT, resp.text)

    def test_missing_and_illegal_share_one_status(self):
        """非法形态与不存在都返回 404：用 400 区分等于告诉探测者哪种写法过了。"""
        self._write_canary_outside_root()
        illegal = self.alice.client.get("/api/download/..%5czz_canary.txt")
        missing = self.alice.client.get("/api/download/no_such_file.png")
        self.assertEqual(illegal.status_code, missing.status_code)
        self.assertEqual(missing.status_code, 404)

    def test_route_rejects_absolute_path(self):
        self._write_canary_outside_root()
        resp = self.alice.client.get(f"/api/download/{self.canary.resolve()}")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(CANARY_TEXT, resp.text)


class TestCorsOrigins(unittest.TestCase):
    """回声任意 Origin + 带凭据是被实测确认过的错误组合。"""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_allowed_origins_are_pinned(self):
        self.assertEqual(
            set(ALLOWED_ORIGINS),
            {"http://localhost:3000", "http://127.0.0.1:3000"},
            "来源白名单必须只含本机前端两种写法；新增来源要显式改代码并说明理由",
        )
        self.assertNotIn("*", ALLOWED_ORIGINS)

    def test_foreign_origin_gets_no_cors_headers(self):
        resp = self.client.get("/health", headers={"Origin": "http://evil.example.com"})
        self.assertEqual(resp.status_code, 200)
        # 真正决定浏览器放不放行的是 Allow-Origin：它缺失，跨源读取就被拒。
        self.assertIsNone(resp.headers.get("access-control-allow-origin"))
        # Starlette 在 allow_credentials=True 时仍会无条件带上 Allow-Credentials
        # （它只在 Allow-Origin 匹配时才一起生效）。这里断言"不会被回声成任意源"，
        # 而不是假装这个头不存在 —— 断言写过头只会让测试在正确的代码上变红。
        self.assertNotIn(
            resp.headers.get("access-control-allow-origin", ""),
            ("*", "http://evil.example.com"),
        )

    def test_listed_origin_is_allowed_with_credentials(self):
        for origin in ALLOWED_ORIGINS:
            with self.subTest(origin=origin):
                resp = self.client.get("/health", headers={"Origin": origin})
                self.assertEqual(resp.headers.get("access-control-allow-origin"), origin)
                self.assertEqual(resp.headers.get("access-control-allow-credentials"), "true")


if __name__ == "__main__":
    unittest.main(verbosity=2)
