"""监听地址 / 回环绑定防回归测试。

为什么必须从**源码文本**读，而不是 import 之后看模块属性：
`server_config.MCP_HOST`、`agent.config.MCP_SERVER_URL` 的值取决于当台机器上有没有
`.env`、`.env` 里写了什么。本机 .env 里曾经就是 `MCP_SERVER_URL=http://localhost:9000`
—— 代码默认值改对了也没用，运行时照样是裸 localhost。import 版本的断言会随环境绿或红，
恰好放过的就是这类问题；解析字面量则钉的是"仓库里声明的默认值"，与谁的本地配置无关。

对照的真实教训：MCP 网关无鉴权却绑 0.0.0.0，等于把 order_create / stock_issue 交给同
网段任意设备，而且审批（HITL）在 agent 中间件层、不在 MCP 层，直连网关根本不经审批。
这个状态可以无声存在任意久 —— 没有任何一条测试会因为绑了 0.0.0.0 而变红。

注意本文件的边界：绑回环只是**收窄攻击面，不是鉴权**。它不保证本机进程不能调用；
history / citations / download 的鉴权与归属已由 P1/P5 补上（cookie 身份 + 目录即归属），
但那是另一套机制，与这里的监听地址断言互不替代 —— 把 host 设成 0.0.0.0 依然会让
零登录签发变成"谁来都发一个身份"的开放口（成因与决策见 docs/AUTH_DESIGN.md 第 5 节）。
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = ROOT / ".env.example"
ENV_LOCAL = ROOT / ".env"

# 绑到这些地址等于对所有网卡可达
WILD_BINDS = {"0.0.0.0", "::", ""}


def _py_literal(relpath: str, pattern: str, label: str) -> str:
    """从源码里取一个字符串字面量，取不到就失败（宁可比改动更严格）。"""
    text = (ROOT / relpath).read_text(encoding="utf-8")
    m = re.search(pattern, text)
    if not m:
        raise AssertionError(f"{relpath} 里找不到 {label} 的字面量，形态变了要先看懂再改测试")
    return m.group(1)


def _dotenv_value(relpath: Path, key: str) -> str | None:
    if not relpath.exists():
        return None
    for line in relpath.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip()
    return None


class TestServerBindAddress(unittest.TestCase):
    """两个服务进程都只应绑 IPv4 回环。"""

    def test_mcp_host_defaults_to_loopback(self):
        default = _py_literal(
            "src/mcp_server/server_config.py",
            r'os\.getenv\(\s*"MCP_HOST"\s*,\s*"([^"]*)"',
            'MCP_HOST 默认值',
        )
        self.assertNotIn(
            default,
            WILD_BINDS,
            "MCP 网关无鉴权，绑全网卡会把写操作工具暴露给同网段任意设备，"
            "而 HITL 审批在 agent 层，直连 MCP 完全绕过",
        )
        self.assertEqual(default, "127.0.0.1")

    def test_api_host_defaults_to_loopback(self):
        default = _py_literal(
            "src/api_view/web_main.py",
            r'uvicorn\.run\([^)]*host=["\']([^"\']+)["\']',
            'uvicorn host',
        )
        self.assertNotIn(
            default,
            WILD_BINDS,
            "绑全网卡就把剩下的无鉴权面（MCP 网关）暴露给同网段；"
            "/api/history 已由 P1 按身份限会话、/api/download 已由 P5 按身份限根，"
            "但零登录签发的口子仍然只在回环上成立（见 docs/AUTH_DESIGN.md 第 5 节决策一）",
        )
        self.assertEqual(default, "127.0.0.1")


class TestClientUrlIsIPv4(unittest.TestCase):
    """客户端 URL 的 host 不许是裸 localhost。

    服务只监听 IPv4 回环后，裸 localhost 一旦解析成 ::1 就必然连不上；而表现是
    agent 启动失败、后端一条日志都没有。同一个坑 frontend/next.config.ts 已经踩过
    并用注释钉住了，别再在 Python 侧重复一遍。
    """

    SOURCES = (
        ("src/agent/config.py", r'get_env\(\s*"MCP_SERVER_URL"\s*,\s*"([^"]*)"'),
        ("src/test/test_mcp.py", r'os\.getenv\(\s*"MCP_SERVER_URL"\s*,\s*"([^"]*)"'),
    )

    def test_declared_defaults_use_numeric_loopback(self):
        for relpath, pattern in self.SOURCES:
            with self.subTest(relpath=relpath):
                url = _py_literal(relpath, pattern, "MCP_SERVER_URL 默认值")
                host = urlsplit(url).hostname
                self.assertNotEqual(
                    host,
                    "localhost",
                    f"{relpath} 的 MCP_SERVER_URL 用了裸 localhost，"
                    f"与只监听 127.0.0.1 的网关存在 IPv6 解析风险",
                )
                self.assertEqual(host, "127.0.0.1", f"{relpath} 默认值应为 {url}")

    def test_env_example_matches(self):
        value = _dotenv_value(ENV_EXAMPLE, "MCP_SERVER_URL")
        self.assertIsNotNone(value, ".env.example 应当给出 MCP_SERVER_URL 示例")
        self.assertNotEqual(urlsplit(value or "").hostname, "localhost")

    def test_env_example_declares_mcp_host(self):
        """监听地址要有一份可抄的样例，否则下次换机器部署只能靠读源码。"""
        value = _dotenv_value(ENV_EXAMPLE, "MCP_HOST")
        self.assertIsNotNone(value, ".env.example 应显式声明 MCP_HOST")
        self.assertNotIn((value or "").strip(), WILD_BINDS)

    @unittest.skipUnless(ENV_LOCAL.exists(), "本机没有 .env，走代码默认值")
    def test_local_env_does_not_regress(self):
        """本地 .env 是实际生效的那一份，它写 localhost 时改代码默认值无效。

        .env 不进 git，所以对别人来说这条会跳过；对本机它是唯一的真相来源。
        """
        value = _dotenv_value(ENV_LOCAL, "MCP_SERVER_URL")
        if value is None:
            return
        self.assertNotEqual(
            urlsplit(value).hostname,
            "localhost",
            "本机 .env 的 MCP_SERVER_URL 是裸 localhost：它覆盖代码默认值，"
            "请把 .env 改成 http://127.0.0.1:9000",
        )
        host = _dotenv_value(ENV_LOCAL, "MCP_HOST")
        self.assertNotIn(
            (host or "").strip(),
            WILD_BINDS - {""},
            "本机 .env 显式把 MCP_HOST 设成了全网卡",
        )


class TestFrontendDevBind(unittest.TestCase):
    """前端 dev server 也必须只绑回环。

    `next dev` 不带 `-H` 时监听的是 **0.0.0.0:3000**，而 `next.config.ts` 把 `/api/*`
    rewrite 到 `127.0.0.1:8000` —— 等于替后端开了一张可达的网卡。同网段的设备打过来时
    不需要知道任何凭证：后端在无 cookie 时自动签身份（P1 的既定取舍），于是它连上就能领到
    一个身份、进而采纳那批未认领的历史会话。绑回环是 P1"只有本机能连 8000"这个前提的一部分，
    少收口一处（3000）就等于把另一处（8000）的收口绕开了。
    """

    SCRIPTS = ("dev", "dev:webpack", "start")

    def _scripts(self) -> dict:
        pkg = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
        return pkg["scripts"]

    def test_dev_and_start_pin_numeric_loopback(self):
        scripts = self._scripts()
        for name in self.SCRIPTS:
            with self.subTest(script=name):
                cmd = scripts.get(name)
                self.assertIsNotNone(cmd, f"frontend/package.json 缺少 scripts.{name}")
                m = re.search(r"-H\s+(\S+)", cmd or "")
                self.assertIsNotNone(
                    m,
                    f"scripts.{name} 没有 -H：next 默认绑 0.0.0.0，"
                    "同网段可经 /api rewrite 打到后端并领到一个身份",
                )
                self.assertEqual(m.group(1), "127.0.0.1")

    def test_docs_do_not_teach_a_wild_dev_command(self):
        """文档代码块里直接敲的 next dev 必须带 -H，否则照着文档做就是错的。

        只扫 ``` 围栏里的命令，正文里提到 `next dev` 的句子不算命令。
        只扫 README 与 DEV_SETUP：`npm run dev` 这种引用脚本的写法不用管，
        -H 已经在脚本里并由上一条测试钉住；CHECKLIST 是历史记录，不在守护范围。
        """
        for relpath in ("README.md", "docs/DEV_SETUP.md"):
            text = (ROOT / relpath).read_text(encoding="utf-8")
            in_block = False
            for lineno, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("```"):
                    in_block = not in_block
                    continue
                if not in_block or "next dev" not in line or "npm run dev" in line:
                    continue
                with self.subTest(file=relpath, line=lineno):
                    self.assertIn(
                        "-H 127.0.0.1",
                        line,
                        f"{relpath}:{lineno} 的 dev 命令没有 -H 127.0.0.1："
                        "`next dev` 不带 -H 时绑 0.0.0.0",
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
