"""命令引号守卫（P3 第 4 层）：`sandbox.execute` 的每个插值都必须是 `shlex.quote` 的结果。

来源：`docs/AUTH_DESIGN.md` 7.5。AST 实测的原始数字是 14 处调用 / 15 个插值项 / 0 次
`shlex.quote`，其中**只有 2 项真正攻击者可达**（`cat '{py_file}'` 与 `stat '{f}'`，
两者的入参都是容器内 `find` 打印出来的字符串 = 归档成员名）。

四层测试的落点：
1. **结构守卫（AST，不用文本 grep）**：新增一处裸插值会当场红。用 AST 是因为注释和文档里
   的引文会让文本 grep 误判（前几轮真的红过一次）。本层**不留豁免标记**（已确认）：
   将来任何"合法特例"都得改这条测试，而不是塞一个 noqa。
2. **命令语义单测**：光看"有没有引号"不够，要证明**语义没变** —— 把命令串 `shlex.split`
   复原，断言参数个数与取值都等于预期（注入串被当成一个字面参数）。
3. **真 shell 副作用对照**（Git 提供的 `sh`，离线）：旧写法的后半段真的被执行（标记文件出现），
   新写法不出现标记。
4. **真容器 e2e**（带 skipif）：有 `erp-sandbox*` 在场才跑，且刻意跳过下载段
   （7.2 的回环拦截让"本地临时 HTTP server"这个天然靶子失效）。

判据上的坑（务必记住）：**`exit=127` 不等于注入失败**。闭合引号后前半段命令已经执行，
`127` 只是拼出来的后半段找不到可执行文件 —— 所以第 3 层断言的是**副作用**，不是返回码。
"""
from __future__ import annotations

import ast
import io
import shlex
import shutil
import subprocess
import textwrap
import unittest
import zipfile
from pathlib import Path

from src.agent.tools import web_fetch as wf
from src.agent.net_guard import UnsafeArchive

WEB_FETCH_SRC = Path(__file__).resolve().parents[1] / "agent" / "tools" / "web_fetch.py"

# 注入形态的**描述**（不是可直接复制的攻击命令）：以单引号收尾再拼接的文件名。
# 靶子用仓库内的 canary 目录，理由与前几轮相同。
NASTY_PY = "x'; touch marker; echo '.py"
NASTY_STAT = 'a" $(touch marker2) `touch marker3`.txt'
# 第三条形态：**裸单引号**。只有它能让"手工包一层单引号"这种错误写法破功 ——
# `$(…)` 与反引号在单引号里不展开，所以前两条都测不到手工包引号（反向对照 C2 实测）。
NASTY_QUOTE = "q'; touch marker; echo '.txt"

SKILL_MD = "---\nname: demo\ndescription: d\n---\n# demo\n"
SKILL_DIR = "/tmp/_skill_install_demo/skill"


def _available_container() -> tuple[str | None, str]:
    """挑一个现存的 `erp-sandbox*` 容器名；没有就返回 (None, 原因)。

    走 `docker` CLI 而不是 Docker SDK：全量发现式跑时，先跑的 `test_sandbox_ownership`
    会在**进程内**替换掉 docker 客户端（它要证明下载工具不该自己连 Docker），
    这个补丁泄漏到后面的模块，SDK 路线在产线上只会得到"连不上"——于是第 4 层
    永远只在那句 skip 里，没人真跑过。CLI 子进程不受进程内补丁影响。
    不创建、不停、不删任何容器 —— 本机常驻着别人的在制工作。
    """
    if shutil.which("docker") is None:
        return None, "本机没有 docker CLI"
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=15, encoding="utf-8",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"docker ps 调用失败：{exc}"
    if out.returncode != 0:
        return None, f"docker ps 返回 {out.returncode}：{out.stderr.strip()[:120]}"
    names = sorted(n for n in out.stdout.splitlines() if n.startswith("erp-sandbox"))
    if not names:
        return None, "没有运行中的 erp-sandbox* 容器"
    probe = subprocess.run(["docker", "exec", names[0], "sh", "-c", "true"],
                           capture_output=True, text=True, timeout=30, encoding="utf-8")
    if probe.returncode != 0:
        return None, f"docker exec {names[0]} 探活失败：{probe.stderr.strip()[:120]}"
    return names[0], ""


class CliSandbox:
    """`docker exec` 的最小沙箱替身：只需要 `execute` 与 `write_file` 两个方法。

    `execute` 的返回形态对齐生产沙箱对象的 `.exit_code` / `.output`，
    这样 `_validate_skill_in_sandbox`（被测代码本身）在这条产线上走的还是同一套命令串。
    """

    def __init__(self, container: str):
        self.container = container

    def execute(self, command: str, timeout: int | None = None):
        proc = subprocess.run(
            ["docker", "exec", self.container, "sh", "-c", command],
            capture_output=True, text=True, timeout=timeout or 60,
            encoding="utf-8", errors="replace",
        )
        return _Result(proc.returncode, (proc.stdout or "") + (proc.stderr or ""))

    def write_file(self, path: str, content: str | bytes) -> str:
        # 内容走 stdin，路径整体 shlex.quote —— 反向对照那条要把带 `..` 的原样路径递进去，
        # 所以这里**不做**任何净化：它模拟的是旧代码的落盘顺序，不是新防线。
        if isinstance(content, str):
            content = content.encode("utf-8")
        parent = path.rsplit("/", 1)[0] or "/"
        self.execute(f"mkdir -p {shlex.quote(parent)}")
        subprocess.run(
            ["docker", "exec", "-i", self.container, "sh", "-c",
             f"cat > {shlex.quote(path)}"],
            input=content, capture_output=True, timeout=60,
        )
        return path


class _Result:
    def __init__(self, exit_code: int, output: str):
        self.exit_code = exit_code
        self.output = output


class FakeSandbox:
    """记录 `execute` 收到的命令串，并按命令**语义**给回可预测的输出。

    路由用 `shlex.split` 复原后再判断 —— 这样"命令拼错了"和"参数被拆开了"会当场
    表现为路由不命中，而不是静默走到默认分支。
    """

    def __init__(self, *, py_listing: str = "", file_listing: str = "",
                 py_content: str = "import os\nprint('hi')\n"):
        self.commands: list[str] = []
        self._py_listing = py_listing
        self._file_listing = file_listing
        self._py_content = py_content

    def execute(self, command: str, timeout: int | None = None) -> _Result:
        self.commands.append(command)
        argv = shlex.split(command)
        if argv[:2] == ["test", "-f"]:
            return _Result(0, "YES\n")
        if argv and argv[0] == "cat" and argv[1].endswith("SKILL.md"):
            return _Result(0, SKILL_MD)
        if argv and argv[0] == "find" and "-name" in argv:
            return _Result(0, self._py_listing)
        if argv and argv[0] == "find":
            return _Result(0, self._file_listing)
        if argv and argv[0] == "cat":
            return _Result(0, self._py_content)
        if argv and argv[0] == "stat":
            return _Result(0, "123\n")
        return _Result(0, "")


def _execute_call_sites(tree: ast.AST) -> list[ast.Call]:
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
    ]


def _is_shlex_quote_call(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "quote"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "shlex"
    )


def _quoted_interpolation_offenders(tree: ast.AST) -> tuple[int, list[str]]:
    """返回 (看到的 execute 调用点数, 不合格插值清单)。"""
    sites = _execute_call_sites(tree)
    offenders: list[str] = []
    for site in sites:
        if not site.args:
            continue
        first = site.args[0]
        if isinstance(first, ast.Constant):
            continue                      # 纯字面量命令没有插值，天然安全
        if not isinstance(first, ast.JoinedStr):
            offenders.append(
                f"{site.lineno}: 首参既不是字面量也不是 f-string（{type(first).__name__}）"
            )
            continue
        for value in first.values:
            if isinstance(value, ast.FormattedValue) and not _is_shlex_quote_call(value.value):
                offenders.append(
                    f"{site.lineno}: {ast.dump(value.value)[:70]} 未包在 shlex.quote 里"
                )
    return len(sites), offenders


class TestQuotingStructureGuard(unittest.TestCase):
    """第 1 层：结构守卫（AST）。"""

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(WEB_FETCH_SRC.read_text(encoding="utf-8"))

    def test_guard_actually_sees_the_execute_call_sites(self):
        count, _ = _quoted_interpolation_offenders(self.tree)
        self.assertGreaterEqual(count, 14,
                                f"只看到 {count} 处 execute 调用 —— 守卫的覆盖面变了，"
                                "先确认是不是写法换成了别的调用形式")

    def test_every_interpolation_in_execute_commands_is_quoted(self):
        _, offenders = _quoted_interpolation_offenders(self.tree)
        self.assertEqual(offenders, [], "未加引号的插值：\n" + "\n".join(offenders))

    def test_no_hand_written_command_substitution_in_shell_strings(self):
        # 同一条门的另一面：拼进 shell 的字符串里不许出现手写命令替换形态。
        bad: list[int] = []
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    if "$(" in value.value or "`" in value.value:
                        bad.append(node.lineno)
        self.assertEqual(bad, [], f"出现命令替换形态的行：{bad}")

    def test_manual_quote_wrapping_is_not_mistaken_for_the_guard(self):
        # 反面教材：`f"cat '{py_file}'"` 这种"手工包引号"在 AST 里同样是裸插值，
        # 会当场红。这里用一段等价代码证明守卫认的是 AST 形态，而不是文本 grep
        # —— 文本 grep 会被注释/文档里的引文误判（本仓库真的红过一次）。
        sample = textwrap.dedent('''
            import shlex
            def fake(sandbox, py_file):
                sandbox.execute(f"cat '{py_file}'")
                sandbox.execute(f"ls {py_file}")
                sandbox.execute(f"cat {shlex.quote(py_file)}")
        ''')
        _, offenders = _quoted_interpolation_offenders(ast.parse(sample))
        self.assertEqual(len(offenders), 2,
                         f"手工包引号与裸插值都应被判不合格，实际：{offenders}")


class TestCommandSemantics(unittest.TestCase):
    """第 2 层：命令语义 —— 注入串必须变成一个**字面参数**，且参数个数不变。"""

    def test_cat_with_nasty_member_name_keeps_one_argument(self):
        argv = shlex.split(f"cat {shlex.quote(NASTY_PY)}")
        self.assertEqual(argv, ["cat", NASTY_PY], "注入串必须原样成为一个参数")
        self.assertNotIn("touch", argv)

    def test_stat_with_nasty_member_name_keeps_the_path_whole(self):
        command = (
            f"stat -c%s {shlex.quote(NASTY_STAT)} 2>/dev/null "
            f"|| stat -f%z {shlex.quote(NASTY_STAT)} 2>/dev/null"
        )
        argv = shlex.split(command)
        self.assertNotIn("touch", argv, "路径被拆开并拼成了新命令")
        self.assertEqual(argv.count(NASTY_STAT), 2, "GNU/BSD 两条分支各拿到同一个完整路径")

    def test_spacey_path_stays_one_argument(self):
        # 功能面不能因为加引号而退化：带空格的路径仍然是一个参数。
        argv = shlex.split(f"cat {shlex.quote('my skill/has space.py')}")
        self.assertEqual(argv, ["cat", "my skill/has space.py"])

    def test_find_glob_quoting_keeps_pattern_literal(self):
        # `*.py` 那层引号是**给 find 的字面量**（防 bash 展开通配），不能去。
        command = f"find {shlex.quote('/tmp/skill dir')} -name '*.py' -type f 2>/dev/null"
        self.assertEqual(
            shlex.split(command),
            ["find", "/tmp/skill dir", "-name", "*.py", "-type", "f", "2>/dev/null"],
            "整条命令的参数顺序必须与旧写法一致",
        )

    def test_rm_and_mkdir_targets_are_single_arguments(self):
        self.assertEqual(
            shlex.split(f"rm -rf {shlex.quote(NASTY_PY)} 2>/dev/null || true")[:3],
            ["rm", "-rf", NASTY_PY],
        )
        self.assertEqual(
            shlex.split(f"mkdir -p {shlex.quote('/tmp/a b/skill')}"),
            ["mkdir", "-p", "/tmp/a b/skill"],
        )


class TestValidatorCommandsThroughFakeSandbox(unittest.TestCase):
    """第 2 层的实链路版本：跑真的 `_validate_skill_in_sandbox`，检查它发出去的每条命令。"""

    def _run(self, *, py_listing: str, file_listing: str) -> list[str]:
        sandbox = FakeSandbox(py_listing=py_listing, file_listing=file_listing)
        ok, msg, files = wf._validate_skill_in_sandbox(sandbox, "demo", SKILL_DIR)
        self.assertTrue(ok, f"验证应当通过（这条测的是引号不是校验规则）：{msg}")
        self.assertEqual(files, [line for line in file_listing.strip().split("\n") if line])
        return sandbox.commands

    def test_cat_arguments_are_not_word_split(self):
        nasty = f"{SKILL_DIR}/{NASTY_PY}"
        commands = self._run(py_listing=nasty, file_listing=nasty)
        cats = [c for c in commands if shlex.split(c)[0] == "cat"]
        self.assertGreaterEqual(len(cats), 2, "SKILL.md 与 .py 各应有一次 cat")
        for command in cats:
            argv = shlex.split(command)
            self.assertEqual(len(argv), 2, f"cat 只该拿到 1 个参数：{argv}")
            self.assertNotIn("touch", argv)

    def test_stat_arguments_are_not_word_split(self):
        nasty = f"{SKILL_DIR}/{NASTY_STAT}"
        commands = self._run(py_listing="", file_listing=nasty)
        stats = [c for c in commands if shlex.split(c)[0] == "stat"]
        self.assertEqual(len(stats), 1)
        argv = shlex.split(stats[0])
        self.assertNotIn("touch", argv)
        self.assertEqual(argv.count(nasty), 2)

    def test_stat_with_quote_bearing_name_stays_one_argument(self):
        # 上一条用的是 `$( )`/反引号形态：手工包一层单引号也能过（单引号内不展开），
        # 所以它抓不到"手工包引号"这种半成品修复。裸单引号才抓得到 —— 两条都要。
        nasty = f"{SKILL_DIR}/{NASTY_QUOTE}"
        commands = self._run(py_listing="", file_listing=nasty)
        stats = [c for c in commands if shlex.split(c)[0] == "stat"]
        self.assertEqual(len(stats), 1)
        argv = shlex.split(stats[0])
        self.assertNotIn("touch", argv, "参数被拆开并拼成了新命令")
        self.assertEqual(argv.count(nasty), 2, "GNU/BSD 两条分支各拿到同一个完整路径")

    def test_find_listing_pipeline_unchanged(self):
        commands = self._run(py_listing="", file_listing=f"{SKILL_DIR}/SKILL.md")
        listing = [c for c in commands if c.startswith("find")]
        self.assertEqual(listing[-1], f"find {SKILL_DIR} -type f | sort",
                         "剥掉引号后语义必须与旧写法完全一致 —— 否则是功能退化")

    def test_commands_that_are_pure_literals_stay_literals(self):
        commands = self._run(py_listing="", file_listing=f"{SKILL_DIR}/SKILL.md")
        self.assertIn(f"find {SKILL_DIR} -name '*.py' -type f 2>/dev/null", commands)


@unittest.skipIf(shutil.which("sh") is None, "本机没有 sh，跑不了真 shell 副作用对照")
class TestShellLevelSideEffect(unittest.TestCase):
    """第 3 层：真 shell 的**副作用**对照（旧写法会执行注入尾巴，新写法不会）。"""

    canary_dir = Path(__file__).resolve().parents[1] / "zz_quoting_canary"

    def setUp(self):
        self.canary_dir.mkdir(exist_ok=True)
        self._clean()

    def tearDown(self):
        self._clean()
        try:
            self.canary_dir.rmdir()
        except OSError:
            pass

    def _clean(self):
        for path in self.canary_dir.glob("*"):
            try:
                path.unlink()
            except OSError:
                pass

    def _run(self, command: str) -> subprocess.CompletedProcess:
        # 用 cwd 而不是 `cd <win 路径> &&`：Git 的 sh 会把反斜杠当转义，拼在命令里会假失败，
        # 于是"反向对照"那条会因为跑不起来而看起来像"没注入" —— 判据必须站得住。
        return subprocess.run(
            [shutil.which("sh"), "-c", command],
            cwd=str(self.canary_dir), capture_output=True, text=True, timeout=20,
        )

    def test_reverse_control_old_form_creates_the_marker(self):
        # 反向对照：先证明"旧写法确实会被注入"，否则下面那条绿灯毫无意义。
        name = "a'; touch marker; echo '.py"
        self._run(f"cat '{name}' 2>/dev/null; true")
        self.assertTrue((self.canary_dir / "marker").exists(),
                        "旧写法的副作用没有发生，说明这条对照测不到东西")

    def test_quoted_form_creates_no_marker(self):
        name = "a'; touch marker; echo '.py"
        self._run(f"cat {shlex.quote(name)} 2>/dev/null; true")
        self.assertFalse((self.canary_dir / "marker").exists(),
                         "加引号后仍创建了标记文件 = 注入成功")

    def test_validator_generated_command_creates_no_marker(self):
        # 同一条判据，但命令由 `_validate_skill_in_sandbox` 生成（不是测试手拼）——
        # 这样第 1、2 层的"结构/语义"和第 3 层的"真 shell 行为"接在同一条产线上。
        nasty = f"{SKILL_DIR}/{NASTY_PY}"
        sandbox = FakeSandbox(py_listing=nasty, file_listing=nasty)
        wf._validate_skill_in_sandbox(sandbox, "demo", SKILL_DIR)
        cats = [c for c in sandbox.commands
                if shlex.split(c)[0] == "cat" and shlex.split(c)[1] == nasty]
        self.assertEqual(len(cats), 1, f"应恰好一条读 .py 的 cat：{sandbox.commands}")
        local = cats[0].replace(SKILL_DIR, ".")
        self._run(f"{local} 2>/dev/null; true")
        self.assertFalse((self.canary_dir / "marker").exists(), "注入生效：marker")

    def test_validator_generated_stat_command_creates_no_marker(self):
        # stat 这条也要测，而且**不能**因为"Git 自带的 sh 里没有 stat"就跳过：
        # 前半段找不到可执行文件（127）不代表尾巴没执行 —— 判据是副作用，不是返回码。
        # 这正是本文件开头写下的那条坑的反面用法。
        nasty = f"{SKILL_DIR}/{NASTY_QUOTE}"
        sandbox = FakeSandbox(py_listing="", file_listing=nasty)
        wf._validate_skill_in_sandbox(sandbox, "demo", SKILL_DIR)
        stats = [c for c in sandbox.commands if shlex.split(c)[0] == "stat"]
        self.assertEqual(len(stats), 1, f"应恰好一条 stat：{sandbox.commands}")
        proc = self._run(stats[0].replace(SKILL_DIR, "."))
        self.assertFalse((self.canary_dir / "marker").exists(),
                         f"注入生效：marker（returncode={proc.returncode}，"
                         "返回码本来就不能当判据）")


class TestRealContainerE2E(unittest.TestCase):
    """第 4 层（可选，带 skipif）：真容器里的 zip-slip 落点 + 命令注入副作用。

    刻意**跳过下载段**：7.2 的回环拦截让"本地临时 HTTP server"这个天然靶子失效，
    而这一段要测的是解压与命令拼接，不是网络。容器用现成的 `erp-sandbox-warm-*`，
    只在容器 `/tmp` 下写 `zz_p3_*` 前缀的靶子文件，收尾逐个删掉（不动容器、不动镜像）。
    """

    @classmethod
    def setUpClass(cls):
        container, reason = _available_container()
        if container is None:
            # 跳过必须说清原因：静默跳过会让"这层根本没跑"被当成"这层过了"。
            raise unittest.SkipTest(f"跳过真容器对照：{reason}")
        cls.sandbox = CliSandbox(container)

    def tearDown(self):
        # 只清自己写的靶子；显式列出路径，不做通配删除。
        self.sandbox.execute(
            "rm -f /tmp/zz_p3_marker /tmp/zz_p3_escape.txt "
            "/tmp/_skill_install_p3test/skill/SKILL.md"
        )

    def test_traversal_member_rejected_before_any_write(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("repo-main/SKILL.md", SKILL_MD)
            # 形态描述：成员名往上一层再往根外跳，落点是容器的 /tmp
            zf.writestr("repo-main/../../../../tmp/zz_p3_escape.txt", "escape")
        with self.assertRaises(UnsafeArchive):
            wf._extract_archive_to_memory(buf.getvalue(), "http://x/y.zip", "application/zip")
        probe = self.sandbox.execute("test -e /tmp/zz_p3_escape.txt && echo HIT || echo MISS")
        self.assertIn("MISS", probe.output, "解压器还没放行，逃逸文件就已经落盘了")

    def test_reverse_control_old_write_path_does_escape(self):
        # 反向对照：把同一个成员名直接交给 `write_file`（= 旧代码的落盘顺序），
        # 它确实会落到根外。没有这一条，上面那条绿灯只能证明"现状没坏"，不能证明防住了。
        self.sandbox.execute("mkdir -p /tmp/_skill_install_p3test/skill")
        self.sandbox.write_file("/tmp/_skill_install_p3test/skill/../../../../tmp/zz_p3_escape.txt",
                                b"escape")
        probe = self.sandbox.execute("test -e /tmp/zz_p3_escape.txt && echo HIT || echo MISS")
        self.assertIn("HIT", probe.output,
                      "旧顺序居然没能逃逸？说明容器环境变了，上面的对照需要重新解释")

    def test_quoted_command_has_no_side_effect_but_bare_form_does(self):
        # 注入形态放在**目录名**里：单个路径分量不能含 `/`，而归档成员名的目录段
        # 正好允许引号 —— 这也是这个洞必须靠归档才能触发的原因。
        nasty_dir = "/tmp/_skill_install_p3test/zz'; touch /tmp/zz_p3_marker; echo '"
        self.sandbox.execute(f"mkdir -p {shlex.quote(nasty_dir)}")
        self.sandbox.write_file(f"{nasty_dir}/SKILL.md", b"x")

        old = self.sandbox.execute(f"cat '{nasty_dir}/SKILL.md' 2>/dev/null; true")
        marker_after_old = self.sandbox.execute(
            "test -e /tmp/zz_p3_marker && echo HIT || echo MISS")
        self.assertIn("HIT", marker_after_old.output,
                      f"旧写法的副作用没有发生（exit={old.exit_code}），对照失效")

        self.sandbox.execute("rm -f /tmp/zz_p3_marker")
        new = self.sandbox.execute(f"cat {shlex.quote(f'{nasty_dir}/SKILL.md')} 2>/dev/null; true")
        marker_after_new = self.sandbox.execute(
            "test -e /tmp/zz_p3_marker && echo HIT || echo MISS")
        self.assertIn("MISS", marker_after_new.output,
                      f"加引号后仍创建了标记文件 = 注入成功（exit={new.exit_code}）")

    def test_legit_skill_dir_still_readable_through_the_validator(self):
        # 功能面：正常路径在真容器里仍然读得到内容（引号化不能让合法包失败）。
        base = "/tmp/_skill_install_p3test/skill"
        self.sandbox.execute(f"mkdir -p {shlex.quote(base)}")
        self.sandbox.write_file(f"{base}/SKILL.md", SKILL_MD.encode())
        ok, msg, files = wf._validate_skill_in_sandbox(self.sandbox, "demo", base)
        self.assertTrue(ok, f"真容器里的合法 skill 应通过：{msg}")
        self.assertEqual(files, [f"{base}/SKILL.md"])


if __name__ == "__main__":
    unittest.main()
