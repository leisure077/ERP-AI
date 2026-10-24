"""SSRF 与安全下载守卫：地址范围、逐跳重定向、体积预算与类型白名单。

为什么单独一个模块（与 `download_paths.py` 同一个理由）：
`web_fetch` 与 `install_skill` 是**宿主进程**主动发 HTTP 请求的两个出口，
它们的请求从回环**内侧**发出，正好绕过前面几轮辛苦建立的"只有本机能连 8000/9000/27017"边界。
只要有任何一个调用点绕过本模块，那一处就是洞 —— 所以两个出口都必须只经 `safe_get`。

口径来自 `docs/AUTH_DESIGN.md` 第 7 节，取值由用户在 2026-10-24 确认。改数值请同时改文档 7.7。

一条明确的取舍（用户已确认）：**本轮不做 resolve-then-connect**。
也就是"校验用的那次 DNS"和"httpx 实际连接用的那次 DNS"是两次解析，理论上可被 DNS rebinding 绕过。
现在的兜底是把字面量回环形态在 DNS 之前就拒掉（挡 `localhost` / `127.*` / `[::1]` 这类脚本级写法），
并把解析失败当拒绝处理。残余风险记录在文档里，不在本模块内假装解决。
"""
from __future__ import annotations

import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

# ---- 体积与数量预算（用户 2026-10-24 确认）----
MAX_WEB_FETCH_BYTES = 4 * 1024 * 1024          # web_fetch 单次响应上限
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024          # install_skill 下载包上限
MAX_EXTRACTED_TOTAL_BYTES = 50 * 1024 * 1024   # 归档解压后所有成员合计
MAX_SINGLE_FILE_BYTES = 5 * 1024 * 1024        # 归档内单文件
MAX_ARCHIVE_MEMBERS = 200                      # 归档成员数
MAX_COMPRESSION_RATIO = 100                    # 解压后/下载前体积比，防 zip 炸弹

MAX_REDIRECTS = 3

ALLOWED_PORTS = frozenset({80, 443})

# install_skill 的来源白名单。**必须含 codeload**：实测本机 `github.com` 直连 ConnectTimeout、
# `raw.githubusercontent.com` 连接被重置（WinError 10054），只有 codeload 可达 ——
# 漏掉它等于自己把唯一能用的安装路径堵死。
GITHUB_ALLOWED_HOSTS = frozenset({
    "github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
})

# 字面量 host：在 DNS 之前就拒。除精确名外还拒 `.localhost` 结尾
# （`foo.localhost` 在多数栈上解析到 127.0.0.1，而 is_global 是解析之后才判的）。
_BLOCKED_LITERAL_HOSTS = frozenset({
    "localhost",
    "0.0.0.0",
    "::",
    "metadata.google.internal",
})

# 重定向状态码；303 也按"新 URL 重新走一遍校验"处理，语义与其他几个一致。
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# web_fetch 只允许把这几类内容送进 LLM 上下文。
# 为什么不是"截断后照发"：实测当前写法会把一份 shell 脚本原样 `response.text` 吐出来；
# 类型白名单的意义是"这不是我能处理的东西"，而不是"少给一点"。
_TEXT_CONTENT_PREFIXES = ("text/",)
_TEXT_CONTENT_TYPES = frozenset({
    "application/json",
    "application/xml",
    "application/xhtml+xml",
    "application/x-ndjson",
    "application/yaml",
    "application/x-yaml",
})

# 归档的字节签名。Content-Type 是服务器想怎么写就怎么写的，落盘逻辑看的是字节。
_ARCHIVE_SIGNATURES = (
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),   # 空 zip：只有中央目录尾
    (b"PK\x07\x08", "zip"),   # 带 spanned helper 头的 zip
    (b"\x1f\x8b", "gzip"),    # .tar.gz / .tgz
    (b"BZh", "bzip2"),        # .tar.bz2
    (b"\xfd7zXZ\x00", "xz"),  # .tar.xz
)
# tar 的魔数不在开头：POSIX 头的 ustar 在偏移 257。
_TAR_USTAR_OFFSET = 257


class SsrfBlocked(Exception):
    """目标地址/端口/host 形态或跳数不合格 —— 调用方一律当"拒绝"处理，不许退回原请求。"""


class ResponseTooLarge(Exception):
    """响应体超过预算。与 SsrfBlocked 分开，方便调用方给出准确错误。"""


class DisallowedContentType(Exception):
    """Content-Type 不在白名单内。"""


class UnsafeArchive(Exception):
    """归档不合格：成员名越界、炸弹、签名不匹配、成员数超限。"""


def is_public_ip(raw: str) -> bool:
    """单个 IP 字面量是否公网地址。

    用 `ipaddress.is_global` 而不是手写几个网段：实测它已把回环、RFC1918、
    链路本地（含 `169.254.169.254` 那个云元数据地址）、CGNAT `100.64/10`、TEST-NET、
    `::1`、`fc00::/7` 全判为非公网，而黑名单写法恰恰最容易漏后三类。
    """
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    # `::ffff:127.0.0.1` 这类 IPv4 映射形态先还原再判：按 IPv6 视角它不算回环。
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_global


def _is_numeric_form_host(host: str) -> bool:
    """host 是否"IP 的另一种写法"（十进制 / 点分缩写 / 0x 十六进制）。

    这些形态都不是合法的 `ipaddress` 字面量，会掉进"当域名解析"那条路，
    而 glibc 的 getaddrinfo 认它们（`127.1` → 127.0.0.1）。判据要窄：
    只认"每一位都是数字/点"或"0x 开头全十六进制"，否则会误伤 `d3.ir` 这类
    含字母的正常域名。
    """
    if not host:
        return False
    if host.startswith(("0x", "0X")) and len(host) > 2:
        rest = host[2:]
        return rest.isascii() and all(c in "0123456789abcdefABCDEF" for c in rest)
    if all(c.isdigit() or c == "." for c in host) and any(c.isdigit() for c in host):
        return True
    return False


def _host_and_port(parts) -> tuple[str, int]:
    scheme = (parts.scheme or "").lower()
    default_port = 443 if scheme == "https" else 80
    try:
        host = parts.hostname          # 已小写、已去方括号、已剥离 userinfo
        port = parts.port
    except ValueError:
        raise SsrfBlocked(f"端口形态非法: {parts.netloc!r}")
    return host, (port if port is not None else default_port)


def assert_public_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    resolver=socket.getaddrinfo,
) -> str:
    """校验 URL 的 scheme / userinfo / host / 端口 / 解析结果。

    不合格抛 `SsrfBlocked`；合格返回原 url（不改写，改写会让"校验过的"和"发出去的"不是同一个串）。
    `allowed_hosts` 非空时同时要求 host 在其中 —— 这是 install_skill 的 GitHub 白名单入口。

    `resolver` 是**解析器**注入点（默认真 DNS），不是策略开关：测试用它把
    "假域名解析到公网/内网"这两种结果造出来，从而在离线环境下照样跑完上面全部判定分支。
    """
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()

    if scheme not in ("http", "https"):
        raise SsrfBlocked(f"只允许 http/https，收到 {scheme or '(无 scheme)'!r}")

    # userinfo 形态（`http://合法.com@127.0.0.1/`）实际连的是 @ 后面那台，
    # 而人读起来像连合法.com —— 直接拒，不解释"看起来没问题"。
    if "@" in parts.netloc:
        raise SsrfBlocked("URL 含 userinfo，拒")

    host, port = _host_and_port(parts)
    if not host:
        raise SsrfBlocked("URL 没有主机名")
    if host in _BLOCKED_LITERAL_HOSTS or host.endswith(".localhost"):
        raise SsrfBlocked(f"字面量本机地址被拒: {host!r}")
    if port not in ALLOWED_PORTS:
        raise SsrfBlocked(f"端口 {port} 不在允许范围（只允许 80/443）")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise SsrfBlocked(f"主机 {host!r} 不在允许的下载来源里")

    # IP 字面量（含方括号形态）自己就能判，不必走 DNS。
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_ip(str(literal)):
            raise SsrfBlocked(f"目标是非公网地址 {host!r}")
        return url

    # `127.1` / `2130706433` / `0x7f000001` 都**不是**合法的 ipaddress 字面量，
    # 所以它们会掉进上面那条"当域名去解析"的路径 —— 而 glibc 的 getaddrinfo 恰恰认这些
    # 缩写形态（`127.1` 解析成 127.0.0.1）。与其赌本机解析器认不认，不如在 DNS 之前
    # 把"纯数字形态的 host"拒掉：真实下载来源里一个都没有（GitHub 四主机全是字母域名）。
    if _is_numeric_form_host(host):
        raise SsrfBlocked(f"host {host!r} 是 IP 的缩写/变形写法，不走 DNS 直接拒")

    # 域名：全部解析结果都必须是公网 IP。任一条落在内网就整条拒 ——
    # "一条公网一条回环"正是最省事的绕过写法。
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise SsrfBlocked(f"{host} 解析失败，按拒绝处理（fail closed）: {exc}")
    if not infos:
        raise SsrfBlocked(f"{host} 无解析结果，按拒绝处理")
    for info in infos:
        ip = str(info[4][0])
        if not is_public_ip(ip):
            raise SsrfBlocked(f"{host} 解析到非公网地址 {ip!r}")
    return url


def content_type_is_text(content_type: str) -> bool:
    """判断响应类型是否属于"可以进 LLM 上下文的文本"。"""
    main = (content_type or "").split(";")[0].strip().lower()
    if not main:
        return False
    if main.startswith(_TEXT_CONTENT_PREFIXES):
        return True
    if main in _TEXT_CONTENT_TYPES:
        return True
    # +json / +xml 结构后缀（如 application/feed+json）
    return main.endswith("+json") or main.endswith("+xml")


def archive_signature(data: bytes) -> str | None:
    """按字节签名识别归档类型：`zip` / `tar` / `tar.gz` / `tar.bz2` / `tar.xz`；认不出返回 None。

    调用方据此拒绝 —— 旧写法完全由 Content-Type（含 `application/octet-stream`）
    决定要不要送进解压器，等于让服务器决定我们执行哪条解压路径。
    """
    for prefix, kind in _ARCHIVE_SIGNATURES:
        if data.startswith(prefix):
            if kind == "zip":
                return "zip"
            return f"tar.{kind}"
    if len(data) >= _TAR_USTAR_OFFSET + 5 and data[_TAR_USTAR_OFFSET:_TAR_USTAR_OFFSET + 5] == b"ustar":
        return "tar"
    return None


def is_tar_family(signature: str) -> bool:
    """签名是否该交给 tarfile（含压缩形态）。"""
    return signature == "tar" or signature.startswith("tar.")


def _decoded_headers(headers: httpx.Headers) -> httpx.Headers:
    """把"已经解码过的响应体"重新包成 Response 时，必须剥掉描述**线上字节**的那几个头。

    这里读的是 `iter_bytes()` 的**解码后**字节（上限卡的正是进内存的那份），
    如果照搬 `content-encoding: gzip`，调用方拿 `.text` / `.content` 时 httpx 会对
    已解压的字节再解一次 —— 实测线上真实表现是 `Error -3 while decompressing data:
    incorrect header check`，即**任何 gzip 站点都会被抓取工具判为失败**。
    `content-length` 同理：它是压缩后的长度，留着会让"声明长度"与真实字节不一致。
    """
    drop = {"content-encoding", "content-length", "transfer-encoding"}
    return httpx.Headers([(k, v) for k, v in headers.items() if k.lower() not in drop])


def _stream_into(client: httpx.Client, url: str, *, max_bytes: int,
                 must_be_text: bool, deadline_at: float) -> httpx.Response:
    """发一次请求并按预算读回响应体，**不跟随重定向**（3xx 只回头部，一个字节都不读）。"""
    with client.stream("GET", url) as response:
        request = response.request
        status = response.status_code
        headers = response.headers

        if status in _REDIRECT_STATUSES:
            # 交给调用方去校验下一跳，这里不读体（3xx 的 Content-Type 常常是空的，
            # 拿它去套文本白名单会把正常跳转误判成"类型不合格"）。
            return httpx.Response(status_code=status, headers=headers, content=b"", request=request)

        # 先判类型再读体：类型不合格时一个字节都不该进内存。
        if must_be_text and not content_type_is_text(headers.get("content-type", "")):
            raise DisallowedContentType(
                f"响应类型 {headers.get('content-type', '(无)')!r} 不在文本白名单内"
            )

        declared = headers.get("content-length")
        if declared and declared.strip().isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge(f"Content-Length {declared} 超过上限 {max_bytes}")

        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > max_bytes:
                # 主动中断：实测服务端是 73MB/s 的无限 chunked 流，
                # 而 httpx 的 timeout 是"单次操作"超时，不累计，靠它收不住。
                raise ResponseTooLarge(f"响应体超过上限 {max_bytes}（已读 {total} 字节）")
            chunks.append(chunk)
            if time.monotonic() > deadline_at:
                raise httpx.TimeoutException("累计读取超过总时限")

        body = b"".join(chunks)

    return httpx.Response(status_code=status, headers=_decoded_headers(headers),
                          content=body, request=request)


def safe_get(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 20.0,
    headers: dict[str, str] | None = None,
    allowed_hosts: frozenset[str] | None = None,
    require_text: bool = False,
    max_redirects: int = MAX_REDIRECTS,
    validator=assert_public_url,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Response:
    """两个工具唯一的对外出口：逐跳校验地址 + 体积上限 + 类型白名单 + 总时限。

    为什么自己写跳转循环而不用 `follow_redirects=True`：
    httpx 的自动跳转**不给每一跳插钩子的机会**，实测两级 302 在旧写法下能绕回内网并拿到 200。
    代价是要自己处理相对 `Location`（`urljoin`），收益是每一跳都过一次 `validator`。

    `validator` / `transport` 是给测试留的注入点，不是策略开关：
    测试用它们证明"每一跳都真的被校验过"（记录器记下看到的每个 URL），
    以及把假靶子的逻辑主机名映射到本机端口 —— 生产调用点两个都不传，
    默认就是 `assert_public_url` + 真网络。
    """
    deadline_at = time.monotonic() + timeout
    current = url
    hops = 0

    # trust_env=False：本机代理环境变量为空，但部署环境可能非空 —— 一条会静默改变
    # "请求实际从哪儿发出"的配置不该绕过本守卫。（仓库内先例：jev_router.py:102/109）
    with httpx.Client(
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        trust_env=False,
        headers=headers or {},
        transport=transport,
    ) as client:
        while True:
            current = validator(current, allowed_hosts=allowed_hosts)

            if time.monotonic() > deadline_at:
                raise httpx.TimeoutException(f"总时限 {timeout}s 已用尽")
            response = _stream_into(
                client, current,
                max_bytes=max_bytes,
                must_be_text=require_text,
                deadline_at=deadline_at,
            )

            if response.status_code in _REDIRECT_STATUSES:
                if hops >= max_redirects:
                    # 实测不设上限时，自我指向的重定向环在 0.74s 内就能把 httpx 默认的 20 跳耗完，
                    # 所以跳数上限同时也是耗时上限。
                    # 口径与 httpx 的 `max_redirects` 一致：最多**跟** 3 跳，因此最多发 4 个请求
                    # （第 4 个响应若还是 3xx 就拒，不再发第 5 个）。
                    raise SsrfBlocked(f"重定向超过 {max_redirects} 跳")
                location = response.headers.get("location", "").strip()
                if not location:
                    raise SsrfBlocked(f"第 {hops + 1} 跳是 {response.status_code} 但没有 Location")
                current = urljoin(current, location)
                hops += 1
                continue

            return response
