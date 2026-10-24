"""SSRF 守卫（`net_guard`）的回归测试：地址范围、逐跳重定向、体积与类型预算。

来源：`docs/AUTH_DESIGN.md` 7.2/7.3。这里全部离线跑 —— 不发一个真请求，靠两个注入点：
`assert_public_url(resolver=...)` 把 DNS 结果造出来，`safe_get(transport=...)` 把
HTTP 栈换成 `httpx.MockTransport`。这两个是**依赖注入**，不是策略开关：被替换的
只有"解析"和"传输"，判定逻辑一行没动，所以下面每一条都能在原实现上复现。

靶子规矩（与前几轮相同）：只描述形态，不放可直接复制的攻击请求串；
需要"读到东西"的证据时用仓库内的 canary，不用 `.env` 之类的真实文件。
"""
from __future__ import annotations

import ast
import gzip
import io
import ipaddress
import socket
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from src.agent.net_guard import (
    ALLOWED_PORTS,
    GITHUB_ALLOWED_HOSTS,
    MAX_REDIRECTS,
    DisallowedContentType,
    ResponseTooLarge,
    SsrfBlocked,
    archive_signature,
    assert_public_url,
    content_type_is_text,
    is_public_ip,
    is_tar_family,
    safe_get,
)

WEB_FETCH_SRC = Path(__file__).resolve().parents[1] / "agent" / "tools" / "web_fetch.py"

PUBLIC_IP = "93.184.216.34"        # 公网形态示例（example.com 的历史地址，仅作数据用）
PUBLIC_IP_2 = "185.199.108.153"


def fake_resolver(table: dict[str, list[str]]):
    """按表解析：未知域名按 NXDOMAIN 处理（真实 DNS 的常见失败形态之一）。"""

    def resolve(host, port, type=0):  # noqa: A002 - 形参名要跟 getaddrinfo 一致
        if host not in table:
            raise socket.gaierror(f"Name or service not known: {host!r}")
        return [
            (socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET,
             socket.SOCK_STREAM, 0, "", (ip, port or 80))
            for ip in table[host]
        ]

    return resolve


def validating(table: dict[str, list[str]]):
    """把"真实校验 + 假解析"包成 safe_get 需要的 validator 形状。"""
    resolver = fake_resolver(table)

    def validator(url, *, allowed_hosts=None):
        return assert_public_url(url, allowed_hosts=allowed_hosts, resolver=resolver)

    return validator


class RecordingStream(httpx.SyncByteStream):
    """被真正读过才置位 —— 用来证明 3xx 一个字节都没读。"""

    def __init__(self, body: bytes, counter: dict):
        self._body = body
        self._counter = counter

    def __iter__(self):
        self._counter["iterated"] = self._counter.get("iterated", 0) + len(self._body)
        yield self._body


class TestPublicIpPredicate(unittest.TestCase):
    """`is_global` 口径本身：漏哪一类网段就当场红。"""

    def test_non_global_shapes(self):
        for raw in (
            "127.0.0.1", "127.5.5.5", "10.1.2.3", "172.16.0.9", "192.168.0.1",
            "169.254.169.254", "100.64.0.1", "0.0.0.0",
            "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1",
        ):
            with self.subTest(raw=raw):
                self.assertFalse(is_public_ip(raw))

    def test_global_and_garbage(self):
        for raw in (PUBLIC_IP, PUBLIC_IP_2, "2606:2800:220:1:248:1893:25c8:1946"):
            with self.subTest(raw=raw):
                self.assertTrue(is_public_ip(raw))
        for raw in ("", "999.1.1.1", "localhost"):
            with self.subTest(raw=raw):
                self.assertFalse(is_public_ip(raw), "非 IP 形态必须当拒处理")


class TestAssertPublicUrl(unittest.TestCase):
    """单跳校验的全部判定分支。"""

    def test_rejects_private_literals_before_dns(self):
        # 每种写法都是同一条回环地址的另一种拼法；resolver 抛错来证明**没走 DNS**。
        def boom(host, port, type=0):
            raise AssertionError(f"字面量形态不该走 DNS：{host!r}")

        bad = [
            "http://127.0.0.1/x",
            "http://127.1/x",
            "http://[::1]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://10.0.0.8/x",
            "http://172.19.3.4/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.1.2/x",
            "http://0.0.0.0/x",
            "http://localhost/x",
            "http://anything.localhost/x",
            "http://metadata.google.internal/x",
        ]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(SsrfBlocked):
                    assert_public_url(url, resolver=boom)

    def test_numeric_forms_are_blocked_before_dns(self):
        # `127.1` / `2130706433` / `0x7f000001` 都不是合法的 ipaddress 字面量，
        # 会走"当域名解析"那条路；现在在 DNS 之前就拒，不依赖解析器认不认缩写形态。
        def boom(host, port, type=0):
            raise AssertionError(f"数字形态不该走 DNS：{host!r}")

        for url in ("http://2130706433/x", "http://0x7f000001/x", "http://0177.0.0.1/x",
                    "http://127.1/x", "http://2130706434/x"):
            with self.subTest(url=url):
                with self.assertRaises(SsrfBlocked):
                    assert_public_url(url, resolver=boom)

    def test_alphanumeric_domain_still_goes_through_dns(self):
        # 收紧判据的代价边界：含字母的域名不能被误伤（`d3.ir` 全是"数字+点+字母"里
        # 合法的那一类，只有一位是数字）。
        resolver = fake_resolver({"d3.ir": [PUBLIC_IP]})
        self.assertEqual(assert_public_url("http://d3.ir/x", resolver=resolver),
                         "http://d3.ir/x")

    def test_rejects_port_scheme_userinfo_and_empty_host(self):
        cases = [
            ("http://example.com:8000/x", "端口"),
            ("http://127.0.0.1:9000/sse", "端口"),
            ("http://example.com:27017/", "端口（Mongo 的 HTTP 探针实测返回 200）"),
            ("http://example.com:8443/x", "端口"),
            ("file:///etc/passwd", "scheme"),
            ("http:///x", "空主机"),
            ("http://good.example@127.0.0.1/x", "userinfo"),
            ("https://user:pw@example.com/x", "userinfo 一律拒，即便目标是公网"),
        ]
        for url, why in cases:
            with self.subTest(url=url, why=why):
                with self.assertRaises(SsrfBlocked):
                    assert_public_url(url, resolver=fake_resolver({"example.com": [PUBLIC_IP]}))

    def test_allows_public_shapes(self):
        resolver = fake_resolver({"good.example": [PUBLIC_IP], "api.example": [PUBLIC_IP_2]})
        for url in (
            "http://good.example/x",
            "https://api.example:443/y",
            f"http://{PUBLIC_IP}/z",
            "https://good.example",
        ):
            with self.subTest(url=url):
                self.assertEqual(assert_public_url(url, resolver=resolver), url,
                                 "合格 URL 必须原样返回，不做改写")

    def test_domain_with_public_and_loopback_records_is_rejected(self):
        # "一条公网一条回环"是最省事的绕过写法：任一条不合格就整条拒。
        resolver = fake_resolver({"dual.example": [PUBLIC_IP, "127.0.0.1"]})
        with self.assertRaises(SsrfBlocked):
            assert_public_url("http://dual.example/x", resolver=resolver)

    def test_resolution_failure_is_rejected_not_allowed_through(self):
        # fail closed：解析失败/无结果都当拒绝。旧写法在这里会"异常被吞掉后放行"，
        # 那是最隐蔽的一种失效 —— 它不会让任何功能测试变红。
        with self.assertRaises(SsrfBlocked):
            assert_public_url("http://nx.example/x", resolver=fake_resolver({}))

        def empty(host, port, type=0):
            return []

        with self.assertRaises(SsrfBlocked):
            assert_public_url("http://empty.example/x", resolver=empty)

        def blow_up(host, port, type=0):
            raise UnicodeError("label empty or too long")

        with self.assertRaises(SsrfBlocked):
            assert_public_url("http://xn--.example/x", resolver=blow_up)

    def test_max_redirects_is_pinned_at_three(self):
        """常量红线：A5 反向对照证明"只按常量写断言"挡不住有人把 3 改成 20。"""
        self.assertEqual(MAX_REDIRECTS, 3)

    def test_two_public_records_is_allowed(self):
        resolver = fake_resolver({"dual.example": [PUBLIC_IP, PUBLIC_IP_2]})
        self.assertEqual(
            assert_public_url("http://dual.example/x", resolver=resolver),
            "http://dual.example/x",
        )

    def test_github_host_whitelist(self):
        resolver = fake_resolver({
            "codeload.github.com": [PUBLIC_IP],
            "evil.example.com": [PUBLIC_IP],
        })
        # 白名单只对 install_skill 生效：合法 GitHub 主机通过，公网上的其它域名拒绝。
        self.assertEqual(
            assert_public_url("https://codeload.github.com/a/b/zip/refs/heads/main",
                              allowed_hosts=GITHUB_ALLOWED_HOSTS, resolver=resolver),
            "https://codeload.github.com/a/b/zip/refs/heads/main",
        )
        with self.assertRaises(SsrfBlocked):
            assert_public_url("https://evil.example.com/x.zip",
                              allowed_hosts=GITHUB_ALLOWED_HOSTS, resolver=resolver)
        # 不带白名单时（web_fetch 那一档）同一个公网域名是允许的 —— 两档互不影响。
        self.assertTrue(
            assert_public_url("https://evil.example.com/x.zip", resolver=resolver)
        )

    def test_ip_literal_cannot_satisfy_the_whitelist(self):
        resolver = fake_resolver({})
        with self.assertRaises(SsrfBlocked):
            assert_public_url(f"http://{PUBLIC_IP}/x.zip",
                              allowed_hosts=GITHUB_ALLOWED_HOSTS, resolver=resolver)

    def test_non_http_scheme_rejected_even_when_host_and_port_are_public(self):
        # A10 反向对照发现的空档：`file:///etc/passwd` 会因为"没有主机名"被别的规则挡掉，
        # 于是" scheme 检查被删"这条路测不到东西。这里给 scheme 检查配一个**只有它**能拦的例子：
        # host 是公网域名、端口是 443，唯独 scheme 不是 http/https。
        resolver = fake_resolver({"good.example": [PUBLIC_IP]})
        for url in ("ws://good.example/x", "feed://good.example/x",
                    "gopher://good.example:443/x", "ftp://good.example:443/x"):
            with self.subTest(url=url):
                with self.assertRaises(SsrfBlocked):
                    assert_public_url(url, resolver=resolver)

    def test_allowed_ports_constant_is_exactly_80_443(self):
        self.assertEqual(set(ALLOWED_PORTS), {80, 443})


class TestContentTypeWhitelist(unittest.TestCase):
    def test_text_forms(self):
        for ct in ("text/plain", "text/html; charset=utf-8", "application/json",
                   "application/yaml", "application/feed+json", "application/rss+xml"):
            with self.subTest(ct=ct):
                self.assertTrue(content_type_is_text(ct))

    def test_binary_forms(self):
        for ct in ("", "application/octet-stream", "image/png", "application/zip",
                   "application/pdf", "application/x-executable"):
            with self.subTest(ct=ct):
                self.assertFalse(content_type_is_text(ct))


class TestArchiveSignature(unittest.TestCase):
    def test_signatures(self):
        cases = {
            b"PK\x03\x04" + b"\x00" * 20: "zip",
            b"PK\x05\x06" + b"\x00" * 20: "zip",
            b"\x1f\x8b\x08\x00rest": "tar.gzip",
            b"BZh91AY&SYrest": "tar.bzip2",
            b"\xfd7zXZ\x00rest": "tar.xz",
        }
        for data, expected in cases.items():
            with self.subTest(data=data[:8]):
                self.assertEqual(archive_signature(data), expected)

    def test_plain_tar_ustar_at_offset_257(self):
        data = b"\x00" * 257 + b"ustar" + b"\x00" * 40
        self.assertEqual(archive_signature(data), "tar")

    def test_unrecognized_and_short_inputs(self):
        for data in (b"", b"<html>hi</html>", b"#!/bin/sh\necho hi\n", b"PK\x03"):
            with self.subTest(data=data):
                self.assertIsNone(archive_signature(data))

    def test_tar_family_dispatch(self):
        for sig in ("tar", "tar.gzip", "tar.bzip2", "tar.xz"):
            with self.subTest(sig=sig):
                self.assertTrue(is_tar_family(sig))
        self.assertFalse(is_tar_family("zip"))


class TestSafeGetHopValidation(unittest.TestCase):
    """逐跳校验：`follow_redirects=True` 挡不住的两级跳转，这里必须挡得住。"""

    def _client_factory(self, routes):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            key = str(request.url)
            if key not in routes:
                raise AssertionError(f"不该请求 {key}（未在校验后放行）")
            return routes[key]

        return handler, calls

    def test_every_redirect_hop_is_validated(self):
        hops: list[str] = []

        def validator(url, *, allowed_hosts=None):
            hops.append(url)
            parsed = urlsplit(url)
            if parsed.hostname in ("127.0.0.1", "10.0.0.1"):
                raise SsrfBlocked(f"非公网 {parsed.hostname}")
            return url

        handler, calls = self._client_factory({
            f"http://{PUBLIC_IP}/start": httpx.Response(
                302, headers={"location": f"http://{PUBLIC_IP}/second"}),
            f"http://{PUBLIC_IP}/second": httpx.Response(
                302, headers={"location": "http://10.0.0.1/internal"}),
        })
        with self.assertRaises(SsrfBlocked):
            safe_get(f"http://{PUBLIC_IP}/start", max_bytes=1000,
                     validator=validator, transport=httpx.MockTransport(handler))
        # 第三跳被校验过，因而根本没发出去 —— 旧写法（follow_redirects=True）会拿到 200。
        self.assertEqual(hops, [f"http://{PUBLIC_IP}/start", f"http://{PUBLIC_IP}/second",
                                "http://10.0.0.1/internal"])
        self.assertEqual(calls, [f"http://{PUBLIC_IP}/start", f"http://{PUBLIC_IP}/second"])

    def test_legitimate_three_hop_chain_still_succeeds(self):
        # 收紧不能把功能堵死：合法路径实测 1 跳（GitHub 页面 → codeload），
        # 这里连给 3 跳仍然要拿到最终内容。
        handler, calls = self._client_factory({
            f"http://{PUBLIC_IP}/1": httpx.Response(302, headers={"location": "/2"}),
            f"http://{PUBLIC_IP}/2": httpx.Response(302, headers={"location": "/3"}),
            f"http://{PUBLIC_IP}/3": httpx.Response(302, headers={"location": "/4"}),
            f"http://{PUBLIC_IP}/4": httpx.Response(200, headers={"content-type": "text/plain"},
                                                    content=b"done"),
        })
        response = safe_get(f"http://{PUBLIC_IP}/1", max_bytes=1000,
                            validator=lambda url, *, allowed_hosts=None: url,
                            transport=httpx.MockTransport(handler))
        self.assertEqual(response.text, "done")
        self.assertEqual(len(calls), 4)

    def test_relative_location_is_joined_then_validated(self):
        hops: list[str] = []

        def validator(url, *, allowed_hosts=None):
            hops.append(url)
            return url

        handler, _ = self._client_factory({
            f"http://{PUBLIC_IP}/a/b": httpx.Response(302, headers={"location": "../c"}),
            f"http://{PUBLIC_IP}/c": httpx.Response(200, content=b"ok"),
        })
        response = safe_get(f"http://{PUBLIC_IP}/a/b", max_bytes=1000,
                            validator=validator, transport=httpx.MockTransport(handler))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(hops, [f"http://{PUBLIC_IP}/a/b", f"http://{PUBLIC_IP}/c"])

    def test_redirect_loop_hits_hop_cap(self):
        hops: list[str] = []

        def validator(url, *, allowed_hosts=None):
            hops.append(url)
            return url

        handler, calls = self._client_factory({
            f"http://{PUBLIC_IP}/loop": httpx.Response(302, headers={"location": "/loop"}),
        })
        with self.assertRaises(SsrfBlocked):
            safe_get(f"http://{PUBLIC_IP}/loop", max_bytes=1000, validator=validator,
                     transport=httpx.MockTransport(handler))
        self.assertEqual(len(hops), MAX_REDIRECTS + 1)
        # 语义与 httpx 的 max_redirects 一致："最多跟 3 跳"= 最多发 4 个请求，
        # 第 4 个响应若是 3xx 就拒，不再发第 5 个。
        self.assertEqual(len(calls), MAX_REDIRECTS + 1,
                         "跳数上限同时也是请求数上限")

    def test_3xx_body_is_never_read(self):
        counter: dict = {}
        handler, _ = self._client_factory({
            f"http://{PUBLIC_IP}/r": httpx.Response(
                302, headers={"location": "/final", "content-type": "application/octet-stream"},
                stream=RecordingStream(b"m" * 5000, counter)),
            f"http://{PUBLIC_IP}/final": httpx.Response(
                200, headers={"content-type": "text/plain"}, content=b"hello"),
        })
        # require_text=True：3xx 那一跳的 Content-Type 是空的/二进制都不该拦，
        # 拦了就等于把正常跳转判成"类型不合格"。
        response = safe_get(f"http://{PUBLIC_IP}/r", max_bytes=1000, require_text=True,
                            validator=lambda url, *, allowed_hosts=None: url,
                            transport=httpx.MockTransport(handler))
        self.assertEqual(response.text, "hello")
        self.assertNotIn("iterated", counter, "重定向响应体被读过")

    def test_real_validator_blocks_dns_rebinding_shape(self):
        # 第一跳解析到公网，第二跳同名主机解析到回环：校验发生在连接之前，
        # 用的是生产同一个 `assert_public_url`，只把 DNS 换成假表。
        handler, calls = self._client_factory({
            "http://good.example/": httpx.Response(
                302, headers={"location": "http://rebind.example/x"}),
        })
        with self.assertRaises(SsrfBlocked):
            safe_get("http://good.example/", max_bytes=1000,
                     validator=validating({"good.example": [PUBLIC_IP],
                                           "rebind.example": ["127.0.0.1"]}),
                     transport=httpx.MockTransport(handler))
        self.assertEqual(calls, ["http://good.example/"])

    def test_headers_are_passed_and_no_final_url_rewrite(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, content=b"ok")

        response = safe_get(f"http://{PUBLIC_IP}/x", max_bytes=1000,
                            headers={"User-Agent": "ERP-Agent/1.0"},
                            validator=lambda url, *, allowed_hosts=None: url,
                            transport=httpx.MockTransport(handler))
        self.assertEqual(seen["ua"], "ERP-Agent/1.0")
        self.assertEqual(str(response.request.url), f"http://{PUBLIC_IP}/x")


class TestSafeGetBudget(unittest.TestCase):
    """体积上限与类型白名单：实测 73MB/s 的无限流和撒谎的 Content-Length 都要拦住。"""

    def test_declared_content_length_over_cap_is_rejected_early(self):
        # 类型/预算判定都发生在读体之前：响应体一个字节都不该进内存。
        counter: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-length": "100000"},
                stream=RecordingStream(b"x" * 100_000, counter),
            )

        with self.assertRaises(ResponseTooLarge):
            safe_get(f"http://{PUBLIC_IP}/big", max_bytes=100,
                     validator=lambda url, *, allowed_hosts=None: url,
                     transport=httpx.MockTransport(handler))
        self.assertNotIn("iterated", counter, "Content-Length 已超标却读了响应体")

    def test_lying_content_length_is_caught_while_streaming(self):
        # 头部说 10 字节，实际给 200KB：累计读取才是真上限。
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-length": "10"},
                                  content=b"x" * 200_000)

        with self.assertRaises(ResponseTooLarge):
            safe_get(f"http://{PUBLIC_IP}/lie", max_bytes=5000,
                     validator=lambda url, *, allowed_hosts=None: url,
                     transport=httpx.MockTransport(handler))

    def test_body_within_cap_is_returned(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"abc")

        response = safe_get(f"http://{PUBLIC_IP}/ok", max_bytes=5000, require_text=True,
                           validator=lambda url, *, allowed_hosts=None: url,
                           transport=httpx.MockTransport(handler))
        self.assertEqual(response.content, b"abc")

    def test_gzip_encoded_response_is_decoded_exactly_once(self):
        # 真机抓 example.com 实测到的缺陷（不是假想）：`iter_bytes()` 已经把 gzip 解开了，
        # 而我们把原样头部塞回新 Response，调用方再取 `.text` 时 httpx 会**第二次**解压，
        # 报 `Error -3 while decompressing data: incorrect header check`
        # —— 等于任何开压缩的站点都抓不了（旧写法 httpx.get 不会，因为它内部就剥过一次）。
        payload = "<html><body>hello 世界</body></html>".encode("utf-8")
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=1) as gz:
            gz.write(payload)
        wire = buf.getvalue()
        self.assertGreater(len(wire), 0)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/html",
                                                "content-encoding": "gzip"}, content=wire)

        response = safe_get(f"http://{PUBLIC_IP}/gz", max_bytes=5000, require_text=True,
                           validator=lambda url, *, allowed_hosts=None: url,
                           transport=httpx.MockTransport(handler))
        self.assertNotIn("content-encoding", response.headers,
                         "响应体已解码，头部却还声明着编码 —— 调用方会再解一次")
        self.assertIn("hello 世界", response.text)

    def test_cap_applies_to_decoded_bytes_not_wire_bytes(self):
        # 上限卡的是**进内存的那份**：40KB 文本压成几 KB 传输，仍然要按 40KB 记账，
        # 否则 gzip 就成了绕开体积上限的现成办法（与归档那侧同一个理由）。
        payload = b"y" * (200 * 1024)
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
            gz.write(payload)
        wire = buf.getvalue()
        self.assertLess(len(wire), 20 * 1024, "压缩后应远小于上限，否则测不到'按解码记账'")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/plain",
                                                "content-encoding": "gzip"}, content=wire)

        with self.assertRaises(ResponseTooLarge):
            safe_get(f"http://{PUBLIC_IP}/gzbig", max_bytes=64 * 1024,
                     validator=lambda url, *, allowed_hosts=None: url,
                     transport=httpx.MockTransport(handler))

    def test_binary_content_type_never_enters_memory(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "application/octet-stream"},
                                  content=b"Z" * 10)

        with self.assertRaises(DisallowedContentType):
            safe_get(f"http://{PUBLIC_IP}/bin", max_bytes=5000, require_text=True,
                     validator=lambda url, *, allowed_hosts=None: url,
                     transport=httpx.MockTransport(handler))

    def test_non_200_shapes_pass_through_for_caller_message(self):
        for status in (403, 404, 500):
            with self.subTest(status=status):
                def handler(request: httpx.Request, _s=status) -> httpx.Response:
                    return httpx.Response(_s, headers={"content-type": "text/plain"},
                                          content=b"nope")

                response = safe_get(f"http://{PUBLIC_IP}/e", max_bytes=5000,
                                    validator=lambda url, *, allowed_hosts=None: url,
                                    transport=httpx.MockTransport(handler))
                self.assertEqual(response.status_code, status)


class TestSingleEgress(unittest.TestCase):
    """防回归：两个出口之外不许再有直连 HTTP 的写法。

    守卫只在"每个调用点都过它"时才成立，所以这层用 AST 盯住调用点本身 ——
    用文本 grep 会被注释里的引文误判（前几轮真的红过一次）。
    """

    def test_web_fetch_has_no_direct_httpx_egress(self):
        tree = ast.parse(WEB_FETCH_SRC.read_text(encoding="utf-8"))
        offenders: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id == "httpx" and func.attr in ("get", "post", "Client", "AsyncClient"):
                offenders.append(f"{func.attr}@{node.lineno}")
            for kw in node.keywords:
                if kw.arg == "follow_redirects" and isinstance(kw.value, ast.Constant) \
                        and kw.value.value is True:
                    offenders.append(f"follow_redirects=True@{node.lineno}")
        self.assertEqual(offenders, [], f"web_fetch 里出现了绕过 safe_get 的出口：{offenders}")

    def test_web_fetch_routes_egress_through_safe_get(self):
        tree = ast.parse(WEB_FETCH_SRC.read_text(encoding="utf-8"))
        call_sites = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "safe_get"
        ]
        self.assertGreaterEqual(len(call_sites), 2,
                                "web_fetch 与 install_skill 各需一处 safe_get")

    def test_two_tools_are_pinned_to_their_own_tier(self):
        """两档口径分别钉住：`web_fetch` 通用拒内网，`install_skill` 再加 GitHub 白名单。

        这是分档决策（文档 7.7 第 1 条）唯一的防回归点 —— 白名单一旦被人在调用点上删掉，
        `install_skill` 就退化成"任意主机下载"，而功能测试全都还是绿的。
        """
        tree = ast.parse(WEB_FETCH_SRC.read_text(encoding="utf-8"))
        tiers = {}
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef):
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == "safe_get":
                    kwargs = {kw.arg: kw for kw in node.keywords}
                    self.assertIn("max_bytes", kwargs,
                                  f"{func.name} 的 safe_get 没传 max_bytes（体积上限被绕过）")
                    tiers[func.name] = {
                        name: (ast.unparse(kw.value) if (kw := kwargs.get(name)) else None)
                        for name in ("max_bytes", "allowed_hosts", "require_text")
                    }
        self.assertEqual(
            tiers.get("web_fetch"),
            {"max_bytes": "MAX_WEB_FETCH_BYTES", "allowed_hosts": None,
             "require_text": "True"},
            "web_fetch 那一档：4MB + 文本白名单 + 不设主机白名单")
        self.assertEqual(
            tiers.get("install_skill"),
            {"max_bytes": "MAX_DOWNLOAD_BYTES", "allowed_hosts": "GITHUB_ALLOWED_HOSTS",
             "require_text": None},
            "install_skill 那一档：20MB + GitHub 四主机白名单")


if __name__ == "__main__":
    unittest.main()
