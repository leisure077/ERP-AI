"""`read_file` 文本截断必须可见（P6 收口第三项，`docs/AUTH_DESIGN.md` 10.10）。

被验的这条链是**真的**：假容器只替掉 `container.exec_run`，
`execute()` 里那个字符上限、`truncated` 标志、`read_file` 的检查、`edit_file` 的拒绝写回
全都跑仓库里的实现。把 `execute()` 整个换成"返回定长字符串的假沙箱"也能让断言通过，
但那样就没人验证上限在不在、标志有没有传到读侧 —— 和 P4 那条
"合成 spec 会吞掉'接线在不在'"是同一个坑，所以这里坚持只假到 Docker SDK 那一层。

为什么要修：`cat` 一个超限文件时 **exit_code 仍然是 0**，"命令成功"不等于"读到全文"。
旧实现把 `resp.truncated` 丢掉、只往上抛文本，于是：

1. 调用方（常常是模型）拿到残缺文件却看不出差别，基于半份内容继续判断；
2. `edit_file` 这类读-改-写会把残缺内容整文件覆盖回去 —— 那不是"读到截断"，
   那是**静默销毁文件其余部分**；而且旧写法里 `old_text not in content` 这个检查
   拦不住它：要替换的片段正好在保留的那一段里时，命中了才真的丢数据。

第 2 条是本模块最重的用例，专门配了一条 `test_truncated_read_would_destroy_the_tail`
把"前提成立"钉住，免得那条守卫被当成可有可无的兜底。
"""
from __future__ import annotations

import re
import unittest
from unittest import mock

from src.agent.backends import custom_opensandbox as co
from src.agent.backends.custom_opensandbox import CustomOpenSandbox


class _FakeExecResult:
    def __init__(self, exit_code: int, stdout: bytes | None, stderr: bytes | None):
        self.exit_code = exit_code
        self.output = (stdout, stderr)


class _FakeContainer:
    """只实现 `execute()` 用到的 `exec_run`，stdout 由用例决定。

    记录命令是为了能断言"没有发出写回命令"：光看异常说明不了守卫有没有真的挡住
    `write_file`（旧代码可是一路走到写回的）。
    """

    def __init__(self, stdout: bytes = b"", exit_code: int = 0):
        self.stdout = stdout
        self.exit_code = exit_code
        self.cmds: list[str] = []

    def exec_run(self, cmd=None, demux=True, workdir=None):
        self.cmds.append(cmd[-1])
        return _FakeExecResult(self.exit_code, self.stdout, None)


def _sandbox(stdout: bytes = b"", exit_code: int = 0) -> CustomOpenSandbox:
    """`__new__` 造壳：`__init__` 会真连 Docker，这里只需要 execute 那条链。"""
    sb = object.__new__(CustomOpenSandbox)
    sb._container = _FakeContainer(stdout=stdout, exit_code=exit_code)
    sb._client = None
    sb._work_dir = "/workspace"
    sb._default_timeout = 30
    return sb


def _over_cap_payload() -> bytes:
    cap = co.EXECUTE_OUTPUT_CAP_CHARS
    return b"a" * (cap + 1)


class TestTruncationIsVisible(unittest.TestCase):
    """超限读取必须在返回值里看得见，而不是只有 execute 内部知道。"""

    def test_small_file_returns_exact_text_and_no_notice(self):
        logger = mock.Mock()
        sb = _sandbox(stdout=b"hello\nworld\n")
        with mock.patch.object(co, "sandbox_logger", logger):
            out = sb.read_file("/workspace/a.txt")
        self.assertEqual(out, "hello\nworld\n")
        self.assertFalse(logger.warning.called, "没截断却报警告 = 警告很快会被忽略")

    def test_over_cap_appends_notice_with_path_and_remedies(self):
        cap = co.EXECUTE_OUTPUT_CAP_CHARS
        sb = _sandbox(stdout=_over_cap_payload())
        out = sb.read_file("/workspace/big.md")

        with self.subTest(rule="保留的部分仍然是原文开头，不能被提示挤掉"):
            self.assertTrue(out.startswith("a" * cap))
        with self.subTest(rule="裸标记还在（兼容既有调用方）"):
            self.assertIn(co.EXECUTE_TRUNCATION_MARKER.strip(), out)
        with self.subTest(rule="有明确的中文提示"):
            self.assertIn("[截断警告]", out)
        with self.subTest(rule="提示里带路径，多个文件混读时能归属"):
            self.assertIn("/workspace/big.md", out)
        with self.subTest(rule="给出可执行的补救路径"):
            self.assertIn("read_file_bytes", out)
            self.assertIn("sed -n", out)
        with self.subTest(rule="警告在正文之后，不是插在正文中间"):
            self.assertGreater(out.index("[截断警告]"), out.index(co.EXECUTE_TRUNCATION_MARKER.strip()))

    def test_boundary_is_exactly_the_same_cap_as_execute(self):
        """上限这条比较是 `>` 不是 `>=`：正好等于上限的读取不该报警。

        这条同时钉住"读侧判断和写侧砍点用的是同一个常量" —— 如果哪天
        `read_file` 里自己写了一个更大的阈值，边界两侧都会露出来。
        """
        cap = co.EXECUTE_OUTPUT_CAP_CHARS
        for n, expect_notice in ((cap - 1, False), (cap, False), (cap + 1, True)):
            with self.subTest(chars=n):
                out = _sandbox(stdout=b"a" * n).read_file("/workspace/x.txt")
                self.assertEqual("[截断警告]" in out, expect_notice)

    def test_notice_quotes_the_cap_that_actually_cut_the_text(self):
        """提示里的数字必须就是真实砍点，不能是抄来的字面量。

        测法：从提示文本里把"前 N 个字符"抠出来，和**实际保留的长度**对比。
        砍点在 `execute()` 里，文案在 `_read_file_truncation_notice()` 里，
        两处只要有一处改了上限而另一处没跟上，这条就红。
        """
        sb = _sandbox(stdout=_over_cap_payload())
        out = sb.read_file("/workspace/big.md")
        retained = out.split(co.EXECUTE_TRUNCATION_MARKER)[0]
        claimed = int(re.search(r"前 ([\d,]+) 个字符", out).group(1).replace(",", ""))
        self.assertEqual(len(retained), claimed, "提示声称保留了多少字符，和实际保留的长度不一致")
        self.assertEqual(claimed, co.EXECUTE_OUTPUT_CAP_CHARS)

    def test_cap_counts_characters_not_bytes(self):
        """中文按 1 字符计：文案说"个字符"是准确的，用例把这一点也钉住。

        `errors="replace"` 之后是 str 长度比较，所以 15 万 UTF-8 字节的中文
        （5 万字）不该报警；反过来 10 万零 1 个汉字虽然体积 300KB，仍然在第
        100_000 个**字符**处被砍。谁要把这里改成字节口径，第一条 subTest 就会红，
        那时要连文案一起改。
        """
        cap = co.EXECUTE_OUTPUT_CAP_CHARS
        half = ("数" * (cap // 2)).encode("utf-8")
        self.assertGreater(len(half), cap, "构造不成立：这条要的是字节数已超上限")
        self.assertNotIn("[截断警告]", _sandbox(stdout=half).read_file("/workspace/zh.txt"))

        many = ("数" * (cap + 1)).encode("utf-8")
        out = _sandbox(stdout=many).read_file("/workspace/zh.txt")
        self.assertIn("[截断警告]", out)
        self.assertIn("个字符", out)
        self.assertNotIn("个字节", out, "文案口径必须和实现一致：砍点按字符算")
        self.assertEqual(len(out.split(co.EXECUTE_TRUNCATION_MARKER)[0]), cap)

    def test_warning_also_goes_to_the_log(self):
        """只写在返回值里不够：读的人可能是模型，日志才是排查时的第一手。"""
        logger = mock.Mock()
        sb = _sandbox(stdout=_over_cap_payload())
        with mock.patch.object(co, "sandbox_logger", logger):
            sb.read_file("/workspace/big.log")
        self.assertTrue(logger.warning.called)
        self.assertIn("/workspace/big.log", " ".join(str(a) for a in logger.warning.call_args_list))

    def test_cat_inherits_the_notice(self):
        sb = _sandbox(stdout=_over_cap_payload())
        self.assertIn("[截断警告]", sb.cat("/workspace/big.md"))


class TestEditFileRefusesTruncatedRead(unittest.TestCase):
    """读-改-写的写回侧：截断读取必须拒绝，一条命令都不发。"""

    def test_refuses_and_emits_no_write_command(self):
        sb = _sandbox(stdout=_over_cap_payload())
        with self.assertRaises(IOError) as ctx:
            sb.edit_file("/workspace/big.md", "aaa", "bbb")
        msg = str(ctx.exception)
        self.assertIn("拒绝编辑", msg)
        self.assertIn("/workspace/big.md", msg)
        self.assertIn("read_file_bytes", msg, "拒绝之外还得给出路，否则调用方只会重试")
        # 只发了 cat 那一条；mkdir / echo 写回都没发生
        self.assertEqual(len(sb._container.cmds), 1, f"守卫之后还发出了写回命令: {sb._container.cmds}")
        self.assertIn("cat ", sb._container.cmds[0])

    def test_normal_edit_still_works(self):
        sb = _sandbox(stdout=b"hello world\n")
        result = sb.edit_file("/workspace/a.txt", "world", "there")
        self.assertIn("OK:", result)
        self.assertEqual(len(sb._container.cmds), 3, "cat + mkdir + echo 写回")

    def test_error_exit_still_raises_filenotfound(self):
        """守卫不能改变原有失败形状：非零退出仍然是 FileNotFoundError，不是 IOError。"""
        sb = _sandbox(stdout=b"cat: no such file\n", exit_code=1)
        for name, call in (
            ("read_file", lambda: sb.read_file("/workspace/missing.txt")),
            ("edit_file", lambda: sb.edit_file("/workspace/missing.txt", "a", "b")),
            ("cat", lambda: sb.cat("/workspace/missing.txt")),
        ):
            with self.subTest(method=name):
                with self.assertRaises(FileNotFoundError):
                    call()

    def test_truncated_read_would_destroy_the_tail(self):
        """把"为什么需要上面那条守卫"的前提钉死。

        旧 `edit_file` 是 `content = read_file(path)` → 检查 `old_text in content` →
        `write_file` 整文件覆盖。这条用例不走 `edit_file`，它直接拿**超限读取的结果**
        去演一遍旧逻辑的判断条件：要替换的片段确实命中了（所以旧代码不会报任何错），
        而内容尾部带着提示和裸标记 —— 也就是说旧实现会写回一个"前 10 万字符 + 一段
        警告文字"的文件，原文其余部分从此消失。
        """
        payload = b"".join(f"{i:06d}|data\n".encode() for i in range(20_000))
        self.assertGreater(len(payload), co.EXECUTE_OUTPUT_CAP_CHARS)
        sb = _sandbox(stdout=payload)
        content = sb.read_file("/workspace/rows.txt")

        self.assertIn("[截断警告]", content, "前提不成立：这次读取没被截断")
        self.assertIn("000001|data", content, "前提不成立：要替换的片段不在保留段里")
        self.assertNotIn("019999|data", content,
                         "前提不成立：尾部其实读到了，那'销毁其余部分'就无从谈起")
        # 旧逻辑的判据完全通得过 —— 它没有任何一处能发现自己要写回的是残缺内容。
        self.assertTrue("000001|data" in content)


if __name__ == "__main__":
    unittest.main()
