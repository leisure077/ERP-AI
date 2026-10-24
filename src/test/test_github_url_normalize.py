"""`_normalize_github_url` 的分支保留与主机不改写测试。

成因（2026-10-24 实测，记在 `docs/AUTH_DESIGN.md` 7.1 末段）：正则写成
`(?:/tree/([^/]+)(/.+))?` —— 分支组后面的路径部分是**必选**的，
于是 `https://github.com/owner/repo/tree/dev` 整体匹配不上这个可选组，
`group(3)` 为 None，分支被静默丢弃并回落到 `main`。
用户显式指定的分支没了，而工具照样返回"安装成功"，属功能缺陷而不是安全问题。

顺带把"不改写主机"这条不变量钉住：P3 的 GitHub 主机白名单是按**改写后的 URL** 判定的，
所以这个函数既不能把非 GitHub 的 URL 洗成 GitHub（那样白名单形同虚设的反面），
也不能被用来把 GitHub 页面指到别的主机。两组形态都在这里固化。
"""
from __future__ import annotations

import unittest

from src.agent.tools.web_fetch import _normalize_github_url


class TestBranchIsPreserved(unittest.TestCase):
    """本次修复的正题：/tree/<branch> 必须把 branch 带进 archive URL。"""

    def test_branch_only_url_keeps_branch(self):
        # 这就是被丢掉的那类：只给分支，不给子目录
        self.assertEqual(
            _normalize_github_url("https://github.com/pypa/sampleproject/tree/dev"),
            "https://github.com/pypa/sampleproject/archive/refs/heads/dev.zip",
        )

    def test_branch_with_subpath_keeps_first_segment(self):
        # /tree/<ref>/<path>：ref 取 tree/ 后第一段，后面的目录部分丢弃
        self.assertEqual(
            _normalize_github_url("https://github.com/o/r/tree/feature/skills/a"),
            "https://github.com/o/r/archive/refs/heads/feature.zip",
        )

    def test_main_branch_url_is_idempotent(self):
        self.assertEqual(
            _normalize_github_url("https://github.com/o/r/tree/main"),
            "https://github.com/o/r/archive/refs/heads/main.zip",
        )

    def test_repo_page_without_tree_falls_back_to_main(self):
        self.assertEqual(
            _normalize_github_url("https://github.com/o/r"),
            "https://github.com/o/r/archive/refs/heads/main.zip",
        )

    def test_http_scheme_also_normalized(self):
        self.assertEqual(
            _normalize_github_url("http://github.com/o/r/tree/stable"),
            "https://github.com/o/r/archive/refs/heads/stable.zip",
        )


class TestAlreadyArchiveUrlUnchanged(unittest.TestCase):
    """已经是压缩包形态的链接不该被再改一次。"""

    def test_zip_url_unchanged(self):
        url = "https://github.com/o/r/archive/refs/heads/dev.zip"
        self.assertEqual(_normalize_github_url(url), url)

    def test_codeload_zip_url_unchanged(self):
        url = "https://codeload.github.com/o/r/zip/refs/heads/dev"
        self.assertEqual(_normalize_github_url(url), url)

    def test_tar_gz_url_unchanged(self):
        url = "https://github.com/o/r/archive/refs/heads/dev.tar.gz"
        self.assertEqual(_normalize_github_url(url), url)


class TestHostNeverRewritten(unittest.TestCase):
    """主机名不可被这个函数改写 —— 白名单判定依赖这条不变量。"""

    def test_non_github_urls_pass_through_untouched(self):
        for url in (
            "https://evil.example.com/p/q",
            "http://127.0.0.1:8000/openapi.json",
            "http://localhost:9000/sse",
            "file:///etc/passwd",
        ):
            with self.subTest(url=url):
                self.assertEqual(_normalize_github_url(url), url)

    def test_lookalike_hosts_are_not_rewritten(self):
        # 这两类都必须"不匹配"，从而原样返回（而不是被洗成 github.com 的 archive 链接）
        for url in (
            "https://github.com.evil.com/o/r",
            "https://github.com.evil.com/o/r/tree/dev",
            "https://github.com@evil.com/o/r",
            "https://notgithub.com/o/r",
            "https://evil.com/?next=https://github.com/o/r/tree/dev",
        ):
            with self.subTest(url=url):
                self.assertEqual(_normalize_github_url(url), url)

    def test_rewritten_url_host_is_still_github(self):
        out = _normalize_github_url("https://github.com/o/r/tree/dev")
        self.assertTrue(out.startswith("https://github.com/"))


if __name__ == "__main__":
    unittest.main()
