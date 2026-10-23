"""下载路径穿越与 CORS 来源的回归测试。

来源：2026-10-23 的实测取证 —— `/api/download/<跳目录形态>` 能在**无任何凭据**的情况下
读到下载根之外的文件（Windows 上反斜杠也是路径分隔符），而 `allow_origins=["*"]` +
`allow_credentials=True` 会把任意 Origin 原样回声。

这里刻意用仓库内的临时 canary 文件做靶子，而不是拿 `.env` 之类的真实敏感文件当例子：
测试要钉的是"越不出下载根"这件事，靶子里有什么内容与安全结论无关，没必要把
"某某密钥可以被读走"这种可用攻击路径写进 Git。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from src.agent.download_paths import DOWNLOAD_DIR, safe_child
from src.api_view.web_main import ALLOWED_ORIGINS, app

# canary 放在下载根的**上一级**（src/），即"越出根一步"的最小距离
CANARY = DOWNLOAD_DIR.parent / "zz_canary.txt"
CANARY_TEXT = "canary-must-not-be-readable-via-download-api"


class TestSafeChildUnit(unittest.TestCase):
    """第 1 条形态规则与第 2 条归属规则各自能挡住什么。"""

    def test_accepts_plain_names(self):
        for name in ("chart.png", "report_2026.md", "a.csv", "1.2.3.4.json"):
            with self.subTest(name=name):
                target = safe_child(name)
                self.assertIsNotNone(target)
                self.assertEqual(target.name, name)
                self.assertTrue(target.is_relative_to(DOWNLOAD_DIR.resolve()))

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
                self.assertIsNone(safe_child(name), f"{name!r} 不该被接受")


class TestDownloadRouteOverHTTP(unittest.TestCase):
    """必须走真实 HTTP 栈：路由匹配与百分号解码发生在这一层，单测函数挡不住这类问题。"""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        if CANARY.exists():
            CANARY.unlink()

    def _write_canary_outside_root(self):
        CANARY.write_text(CANARY_TEXT, encoding="utf-8")
        self.addCleanup(lambda: CANARY.unlink(missing_ok=True))

    def test_legitimate_file_still_downloads(self):
        """防的是穿越，不是把功能关掉 —— 正常文件必须仍然能取到。"""
        name = "zz_legit_chart.png"
        target = DOWNLOAD_DIR / name
        target.write_bytes(b"\x89PNG-canary")
        self.addCleanup(target.unlink, missing_ok=True)
        resp = self.client.get(f"/api/download/{name}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"\x89PNG-canary")

    def test_traversal_forms_cannot_reach_parent_dir(self):
        self._write_canary_outside_root()
        # 同一个 canary 的三种跳法：反斜杠是本轮实测真正能过路由的那一种
        for path in (
            "/api/download/..%5czz_canary.txt",
            "/api/download/..%2fzz_canary.txt",
            "/api/download/..\\zz_canary.txt",
            "/api/download/%2e%2e%5czz_canary.txt",
        ):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertNotEqual(resp.status_code, 200, f"{path} 读到了下载根之外的文件")
                self.assertNotIn(CANARY_TEXT, resp.text)

    def test_missing_and_illegal_share_one_status(self):
        """非法形态与不存在都返回 404：用 400 区分等于告诉探测者哪种写法过了。"""
        self._write_canary_outside_root()
        illegal = self.client.get("/api/download/..%5czz_canary.txt")
        missing = self.client.get("/api/download/no_such_file.png")
        self.assertEqual(illegal.status_code, missing.status_code)
        self.assertEqual(missing.status_code, 404)

    def test_route_rejects_absolute_path(self):
        resp = self.client.get(f"/api/download/{CANARY.resolve()}")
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
