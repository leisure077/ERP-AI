"""容器侧技能面守卫（P6 决策一 A + 决策二 A，`docs/AUTH_DESIGN.md` 第 10 节）。

这一轮做的事是**纯减法**：删掉容器里那份自带下载的 `download_skill.py`，删掉那份
"把远端脚本直接管道进解释器"的安装手册，让技能安装只剩宿主 `install_skill` 这一条路
（P3 已加固，见 7.8）。所以这里的守卫全部是**结构性**的 —— 它们不验证"下载被拦住了"，
而是验证"第二条下载路不存在、而且谁也不能悄悄把它建回来"。

五层：

- **S1（AST）**：`src/skills/**/*.py` 里每个出站/执行原语都必须出现在**显式清单**里。
  清单为真相是沿用 P4 的口径：技能脚本确实是有意存在的业务功能（两个 web 抓取技能
  自己 `requests.get`），所以不能写成"一律禁止"——那样今天就是红的。清单负责的是
  **新增一个带原语的文件必须当场红**、**已声明文件多出一种能力也红**。
  用 AST 不用文本 grep：本模块 S3 那条规则的正常表述里就会出现被禁的词。
- **S2（结构 + 小节定位）**：`skill-management/SKILL.md` 的安装一节必须指向
  `install_skill`，不得再把仓库内脚本写成下载入口。按标题切块而不是整文件字符串比。
- **S3（文本匹配，唯一允许的一处）**：技能目录的 `.md` 不得出现"管道进解释器"形态。
  这里针对的是**给人/模型读的说明文本**，不是执行路径，所以不存在被拆字符绕过的问题 ——
  与 10.2 决策二里"不给 `execute` 加命令白名单"的理由正好是一体两面。
- **S4**：`SkillsSyncMiddleware` 真正上传进容器的文件集合（清单为真相）。
  这条证明"删了宿主仓里的文件 = 容器里也没有"，而不是只改了本地目录。
- **S7**：`execute` 在册且**不经 HITL**这件事必须有记录、且与代码一致。
  它测的是"漂移"不是"拦截" —— 谁给 `execute` 加了审批，或把审批名单改了，都得同步这张清单。

反向对照见 10.4 的 S1/S2/S3/S4/S7 行；每条的异常文案都带规则名与文件路径，
红的时候能直接指认是哪条规则炸的。
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from src.agent.config import INTERRUPT_OPTIONAL_TOOLS, INTERRUPT_REQUIRED_TOOLS

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


# ---------------------------------------------------------------------------
# 规则：出站 / 执行原语（S1）
# ---------------------------------------------------------------------------

# 规则名 -> 匹配方式。命中后写进集合的是**规则名**，失败信息因此可归属。
_NET_MODULES = {
    "urllib.request": "net:urllib.request",
    "http.client": "net:http.client",
    "socket": "net:socket",
    "requests": "net:requests",
    "httpx": "net:httpx",
    "aiohttp": "net:aiohttp",
    "ftplib": "net:ftplib",
}
_EXEC_MODULES = {
    "subprocess": "exec:subprocess",
    "os.system": "exec:os.system",
    "os.popen": "exec:os.popen",
}
_EXEC_BUILTINS = {"eval", "exec", "compile", "__import__", "os.system", "os.popen"}

# 显式清单：技能目录里**已知**带出站/执行原语的文件及其能力集合。
# 两个 web 技能是业务功能（抓供应商页面），它们的出网面归容器加固管（10.2 决策三），
# 本轮不删；这里钉的是"除此之外谁也不能自带网络"。
SKILL_PRIMITIVE_MANIFEST: dict[str, frozenset[str]] = {
    "procurement/web-content-fetcher/fetcher.py": frozenset({"net:requests", "exec:subprocess"}),
    "procurement/web-scraper/scraper.py": frozenset({"net:requests", "exec:subprocess"}),
}

# 被 P6 删掉的东西。留着显式清单而不是只测"文件不存在"：
# 放回任何一个都会当场红，且报出的是"本轮删除的那条"，不是模糊的存在性判断。
REMOVED_IN_P6 = (
    "main/skill-management/download_skill.py",
    "pdf-image-text-extractor.md",
)


def _scan_primitives(source: str) -> set[str]:
    """AST 扫描一个 .py 源文本，返回命中的规则名集合。"""
    tree = ast.parse(source)
    hit: set[str] = set()

    def add_dotted(dotted: str) -> None:
        for mod, rule in _NET_MODULES.items():
            if dotted == mod or dotted.startswith(mod + "."):
                hit.add(rule)
        for mod, rule in _EXEC_MODULES.items():
            if dotted == mod or dotted.startswith(mod + "."):
                hit.add(rule)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add_dotted(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                add_dotted(node.module)
        elif isinstance(node, ast.Call):
            dotted = ast.unparse(node.func)
            add_dotted(dotted)
            head = dotted.split(".")[0]
            if head in _EXEC_BUILTINS:
                hit.add(f"exec:{head}")
    return hit


def _skill_py_files() -> list[Path]:
    return sorted(
        p for p in SKILLS_DIR.rglob("*.py")
        if "__pycache__" not in p.parts and p.suffix not in {".pyc", ".pyo"}
    )


class TestSkillScriptPrimitives(unittest.TestCase):
    """S1：技能脚本的出站/执行能力只能来自显式清单。"""

    def test_no_undeclared_primitive(self):
        for path in _skill_py_files():
            rel = path.relative_to(SKILLS_DIR).as_posix()
            with self.subTest(skill_file=rel):
                found = _scan_primitives(path.read_text(encoding="utf-8"))
                allowed = SKILL_PRIMITIVE_MANIFEST.get(rel, frozenset())
                extra = sorted(found - allowed)
                self.assertEqual(
                    extra, [],
                    f"技能脚本 {rel} 自带出站/执行原语 {extra}，但不在 P6 清单里。"
                    f"技能目录会同步进沙箱 /skills/，这里多一条网络出口就等于绕开 "
                    f"install_skill 的宿主守卫（docs/AUTH_DESIGN.md 10.1.1、10.3）。",
                )

    def test_manifest_has_no_drift(self):
        """清单里声明过的能力必须真的还在代码里 —— 删了功能也要从清单里删。"""
        for rel, declared in sorted(SKILL_PRIMITIVE_MANIFEST.items()):
            path = SKILLS_DIR / rel
            with self.subTest(skill_file=rel):
                self.assertTrue(path.is_file(), f"清单声明了 {rel}，文件却已不存在，请同步清单")
                found = set(_scan_primitives(path.read_text(encoding="utf-8")))
                self.assertEqual(
                    found, set(declared),
                    f"{rel} 的实际原语 {sorted(found)} 与清单 {sorted(declared)} 不一致",
                )

    def test_removed_files_stay_removed(self):
        for rel in REMOVED_IN_P6:
            with self.subTest(removed=rel):
                self.assertFalse(
                    (SKILLS_DIR / rel).exists(),
                    f"{rel} 是被 P6 删除的第二条下载/执行路（原因见 docs/AUTH_DESIGN.md 10.3），"
                    f"要恢复必须先改设计稿口径",
                )

    def test_canary_rules_fire_individually(self):
        """S1 自己的靶子：三种形态各归各的规则，不是同一条兜底。"""
        cases = {
            "net:urllib.request": "import urllib.request\nurllib.request.urlretrieve(u, p)\n",
            "net:requests": "import requests\nrequests.get(u)\n",
            "exec:subprocess": "import subprocess\nsubprocess.check_call([1])\n",
            "exec:eval": "eval(expr)\n",
        }
        for rule, src in cases.items():
            with self.subTest(rule=rule):
                self.assertIn(rule, _scan_primitives(src))


# ---------------------------------------------------------------------------
# 规则：说明文档里的指令面（S2 / S3）
# ---------------------------------------------------------------------------

_PIPE_TO_INTERPRETER = re.compile(
    r"\|\s*(?:sudo\s+)?(?:bash|sh|zsh|dash|python3?|perl|ruby|node)\b"
)
_SELF_FETCH_SCRIPT = re.compile(r"python[3]?\s+\S*\.py\s+--url\b")


def _md_files() -> list[Path]:
    return sorted(SKILLS_DIR.rglob("*.md"))


def _section(text: str, title_keyword: str) -> str:
    """按标题切块：返回 title_keyword 命中的那个小节正文（到下一个同级标题为止）。"""
    lines = text.splitlines()
    out: list[str] = []
    level = None
    for line in lines:
        if line.startswith("#"):
            current_level = len(line) - len(line.lstrip("#"))
            if level is None and title_keyword in line:
                level = current_level
                continue
            if level is not None and current_level <= level:
                break
            continue
        if level is not None:
            out.append(line)
    return "\n".join(out)


class TestSkillInstructionSurface(unittest.TestCase):
    """S2：安装技能的指令只能指向 install_skill 工具。"""

    SKILL_MD = SKILLS_DIR / "main" / "skill-management" / "SKILL.md"

    def test_install_section_points_to_the_host_tool(self):
        text = self.SKILL_MD.read_text(encoding="utf-8")
        section = _section(text, "安装技能")
        self.assertTrue(section.strip(), "找不到『### 1. 安装技能』小节，生命周期说明被改坏了")
        with self.subTest(rule="指向 install_skill"):
            self.assertIn("install_skill", section)
        with self.subTest(rule="不得指向仓库内下载脚本"):
            self.assertNotIn("download_skill.py", section)
        with self.subTest(rule="不得出现自取网络的命令行形态"):
            self.assertIsNone(
                _SELF_FETCH_SCRIPT.search(section),
                "安装小节里又出现了『用仓库内脚本带 --url 下载』的命令行 —— 那是第二条出口",
            )

    def test_frontmatter_still_valid(self):
        text = self.SKILL_MD.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---"), "SKILL.md 必须有 YAML frontmatter")
        head = text.split("---", 2)[1]
        for field in ("name", "description", "scope"):
            with self.subTest(field=field):
                self.assertIn(field, head)

    def test_no_pipe_to_interpreter_in_any_skill_doc(self):
        """S3：技能目录 .md 不得含管道进解释器的指令（教唆面）。"""
        offenders = []
        for path in _md_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _PIPE_TO_INTERPRETER.search(line):
                    offenders.append(f"{path.relative_to(SKILLS_DIR).as_posix()}:{number}")
        self.assertEqual(
            offenders, [],
            "技能说明里出现『把远端脚本直接管道进解释器』的指令形态（命中的文件:行号见上）。"
            "这些文件会同步进容器 /skills/ 且可被 read_file 直接取到，"
            "见 docs/AUTH_DESIGN.md 10.1.4",
        )


# ---------------------------------------------------------------------------
# 规则：真正上传进容器的文件集合（S4）
# ---------------------------------------------------------------------------

# 清单为真相：容器 /skills/ 下应有的文件（不含 __pycache__，同步时会被跳过）。
EXPECTED_SYNCED_FILES = (
    "main/skill-management/SKILL.md",
    "procurement/chart_params.md",
    "procurement/inventory-optimizer/SKILL.md",
    "procurement/price-comparison/SKILL.md",
    "procurement/procurement-analysis/SKILL.md",
    "procurement/report-generator/SKILL.md",
    "procurement/supplier-analysis/SKILL.md",
    "procurement/supplier-price-urls/SKILL.md",
    "procurement/web-content-fetcher/SKILL.md",
    "procurement/web-content-fetcher/fetcher.py",
    "procurement/web-scraper/SKILL.md",
    "procurement/web-scraper/scraper.py",
)


class _RecordingBackend:
    """内存假后端：只记录同步中间件写了什么、删了什么。"""

    generation = 1

    def __init__(self):
        self.written: dict[str, str] = {}
        self.removed: list[str] = []

    def write_file(self, path: str, content) -> None:
        self.written[path] = content if isinstance(content, str) else "<bytes>"

    def rm(self, path: str) -> None:
        self.removed.append(path)


class TestSkillsSyncUploadSet(unittest.TestCase):
    """S4：删掉宿主仓里的文件，容器里也不该再有。"""

    def _sync(self) -> set[str]:
        from src.agent.middlewares.skills_sync import SkillsSyncMiddleware

        backend = _RecordingBackend()
        SkillsSyncMiddleware(skills_dir=SKILLS_DIR, sandbox_backend=backend).sync_now()
        return {p[len("/skills/"):] for p in backend.written}

    def test_upload_set_matches_manifest(self):
        uploaded = self._sync()
        self.assertEqual(
            sorted(uploaded), list(EXPECTED_SYNCED_FILES),
            f"同步进容器的技能文件集合与清单不一致（{len(uploaded)} 个）。"
            f"新增技能文件是正常的事，但必须在这里显式声明 —— 因为容器里多一个可执行入口"
            f"就是多一条面（docs/AUTH_DESIGN.md 10.3）",
        )

    def test_p6_removed_paths_are_not_uploaded(self):
        uploaded = self._sync()
        for rel in REMOVED_IN_P6:
            with self.subTest(removed=rel):
                self.assertNotIn(rel, uploaded)


# ---------------------------------------------------------------------------
# 规则：执行面的审批档位（S7）
# ---------------------------------------------------------------------------

class TestExecutionApprovalSurface(unittest.TestCase):
    """S7：`execute` 在册且不经审批 —— 这个事实必须与代码一致，不能默默漂移。"""

    # 已确认接受的风险：容器内任意 shell 不经 HITL（原因与后续处理见 10.2 决策三）。
    UNAPPROVED_BUT_RECORDED = ("execute",)

    def test_execute_is_reachable(self):
        from deepagents.backends.protocol import SandboxBackendProtocol
        from src.agent.backends.custom_opensandbox import CustomOpenSandbox
        from src.agent.backends.sandbox_proxy import SandboxBackendProxy

        self.assertTrue(
            issubclass(SandboxBackendProxy, SandboxBackendProtocol)
            and hasattr(SandboxBackendProxy, "execute"),
            "沙箱后端不再实现 SandboxBackendProtocol —— 若是有意收权，请同步本测试与 10 节",
        )
        self.assertTrue(issubclass(CustomOpenSandbox, SandboxBackendProtocol))

    def test_execute_approval_state_matches_manifest(self):
        approved = set(INTERRUPT_REQUIRED_TOOLS) | set(INTERRUPT_OPTIONAL_TOOLS)
        for name in self.UNAPPROVED_BUT_RECORDED:
            with self.subTest(tool=name):
                self.assertNotIn(
                    name, approved,
                    f"{name} 现在已在 HITL 名单里 —— 好消息，但请把 docs/AUTH_DESIGN.md "
                    f"第 10 节的档位描述与这条清单一起改掉（不要让文档继续说它不经审批）",
                )

    def test_business_write_tools_stay_approved(self):
        """审批名单本身也要钉住：ERP 写操作少了任何一个就是回退。"""
        approved = set(INTERRUPT_REQUIRED_TOOLS)
        for name in ("stock_receive", "stock_issue", "order_create", "order_update"):
            with self.subTest(tool=name):
                self.assertIn(name, approved)


if __name__ == "__main__":
    unittest.main()
