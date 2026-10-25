"""`execute(timeout=...)` 必须真的生效（P6 收口第四项，`docs/AUTH_DESIGN.md` 10.11）。

被验的链是**真的**：假容器只替掉 `container.exec_run` 那一层，`_timeout_seconds` 的校验、
`execute()` 里的 argv 组装、双判据、提示文案、WARNING 日志全部跑仓库实现。
把 `execute()` 整个换成"返回 `(124, b'')` 的假沙箱"也能让断言通过，但那样没人验证
包装在不在、秒数有没有传下去 —— 和 10.10 那条"假只假到 Docker SDK"是同一个理由。

为什么要修：`Container.exec_run` 的签名里**没有 timeout**
（`Container.exec_run(self, cmd, stdout, stderr, stdin, tty, privileged, user, detach,
stream, socket, environment, workdir, demux)`，`inspect` 实测）。所以改造前
`execute(timeout=5)` 和 `execute(timeout=18000)` 行为完全相同：参数收下就丢。
宿主机侧"等一会儿不等了"只能做到放弃读取，容器里的进程照样在跑，
下次 `execute` 还会撞上同一个容器 —— 那不是超时，那只是宿主不再听。

本模块里最容易被误读的两条，各自配了前提用例：

- `test_124_without_clock_hit_is_not_reported`：命令**自己**返回 124 很常见
  （`timeout 1 sleep 2` 写在命令里就是这个码），只看退出码会天天误报；
- `test_reverse_control_exit_code_only_would_misreport`：把双判据拆回单判据，
  上面那种误报立刻出现 —— 证明"双判据"不是装饰。
"""
from __future__ import annotations

import unittest
from unittest import mock

from src.agent.backends import custom_opensandbox as co
from src.agent.backends.custom_opensandbox import CustomOpenSandbox

WORK_DIR = "/workspace"


class _FakeExecResult:
    def __init__(self, exit_code: int, stdout: bytes | None, stderr: bytes | None):
        self.exit_code = exit_code
        self.output = (stdout, stderr)


class _FakeContainer:
    """只实现 `execute()` 用到的 `exec_run`，并**原样记录整条 argv**。

    记整条而不是只记 `cmd[-1]`：本模块要验的正是 argv 的形状
    （`timeout` 是不是入口进程、秒数在第几个位置），只记末元素就把要测的东西丢掉了。
    """

    def __init__(self, exit_code: int = 0, stdout: bytes = b"", stderr: bytes | None = None):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.cmds: list[list[str]] = []
        self.raise_on_exec: BaseException | None = None

    def exec_run(self, cmd=None, demux=True, workdir=None):
        self.cmds.append(list(cmd))
        if self.raise_on_exec is not None:
            raise self.raise_on_exec
        return _FakeExecResult(self.exit_code, self.stdout, self.stderr)


class _Clock:
    """可控墙上时钟：第一次调用是起点，之后每次都返回"起点 + elapsed"。

    不用 `side_effect=[t0, t1]` 列表：多调用一次就 `StopIteration`，
    而"实现里多读了一次时钟"恰好是那种不该让用例以奇怪方式炸掉的改动。
    """

    def __init__(self, elapsed: float):
        self.elapsed = elapsed
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        if self.calls == 1:
            return 1000.0
        return 1000.0 + self.elapsed


def _sandbox(
    *,
    exit_code: int = 0,
    stdout: bytes = b"",
    stderr: bytes | None = None,
    default_timeout: int = 4242,
) -> CustomOpenSandbox:
    """`__new__` 造壳：`__init__` 会真连 Docker。

    默认超时刻意用 4242（远离 30/120/60 这些常见的真值），
    这样"硬编码了某个默认值"的写法在断言里一定会露出来。
    """
    sb = object.__new__(CustomOpenSandbox)
    sb._container = _FakeContainer(exit_code=exit_code, stdout=stdout, stderr=stderr)
    sb._client = None
    sb._work_dir = WORK_DIR
    sb._default_timeout = default_timeout
    return sb


def _run(sb: CustomOpenSandbox, command: str = "echo hi", *, timeout=None, elapsed: float = 0.2):
    """跑一次 execute，时钟固定为 `elapsed` 秒，日志被替换成 Mock 以便断言。"""
    logger = mock.Mock()
    with mock.patch.object(co.time, "monotonic", _Clock(elapsed)), \
            mock.patch.object(co, "sandbox_logger", logger):
        resp = sb.execute(command, timeout=timeout)
    return resp, logger


class TestTimeoutIsReallyWired(unittest.TestCase):
    """包装必须在 argv 里，且秒数来自这次调用。"""

    def test_argv_shape_is_exact(self):
        """整条 argv 精确比对，不用 `assertIn`。

        只断言"argv 里有 timeout"放得过三种真错：`timeout` 被放到末尾
        （那就不是入口进程，信号没人发）、`-k` 和秒数位置颠倒、`bash -c` 的命令
        被拆成多个 argv 元素（元字符会被再解析一次）。整条比对一次挡掉全部。
        """
        sb = _sandbox()
        _run(sb, "echo hi", timeout=7)
        argv = sb._container.cmds[0]
        self.assertEqual(
            argv,
            ["timeout", "-k", str(co.TIMEOUT_KILL_GRACE_SECONDS), "7",
             "bash", "-c", f"cd {WORK_DIR} && echo hi"],
        )

    def test_timeout_is_the_entry_process_not_a_wrapper_at_the_end(self):
        """`timeout` 必须是 argv[0]：它是 PID 1 的替身，才收得到容器里的进程组。"""
        sb = _sandbox()
        _run(sb, timeout=7)
        argv = sb._container.cmds[0]
        self.assertEqual(argv[0], "timeout")
        self.assertEqual(argv[4:6], ["bash", "-c"])

    def test_command_with_metacharacters_stays_a_single_argv_element(self):
        """命令文本里的 `;` `|` 反引号 `$()` 不会被这层包装再解析一次。

        传的是 argv 列表而不是拼好的字符串，所以 `timeout` 的介入对命令文本透明。
        这条一旦拆掉包装反而看不出来（旧实现也只有 bash -c），它守的是**未来**
        有人把 argv 改成 f-string 拼接（那会把 shell 注入面重新打开）。
        """
        nasty = "echo a; rm -rf /tmp/x | tee /tmp/y `id` $(whoami)"
        sb = _sandbox()
        _run(sb, nasty, timeout=7)
        argv = sb._container.cmds[0]
        self.assertEqual(len(argv), 7, f"命令被拆开了：{argv}")
        self.assertTrue(argv[-1].endswith(nasty))
        self.assertEqual(argv[-1].count(nasty), 1)

    def test_none_uses_the_instance_default_not_a_literal(self):
        """`timeout=None` 走实例默认值（`BaseSandbox.execute` 的契约）。"""
        sb = _sandbox(default_timeout=4242)
        _run(sb, timeout=None)
        self.assertEqual(sb._container.cmds[0][3], "4242")

    def test_explicit_timeout_overrides_instance_default(self):
        sb = _sandbox(default_timeout=4242)
        _run(sb, timeout=7)
        self.assertEqual(sb._container.cmds[0][3], "7")

    def test_kill_grace_comes_from_the_constant(self):
        """`-k` 的补刀宽限与常量同源：改了常量而 argv 没跟上就会静默退化成默认 5 秒。"""
        sb = _sandbox()
        _run(sb, timeout=7)
        argv = sb._container.cmds[0]
        self.assertEqual(argv[1], "-k")
        self.assertEqual(argv[2], str(co.TIMEOUT_KILL_GRACE_SECONDS))


class TestInvalidTimeoutIsRejectedLoudly(unittest.TestCase):
    """参数错了就报错，不要"静默当成没传"——那正是本轮修的病。"""

    def test_zero_and_negative_raise_and_issue_no_command(self):
        for bad in (0, -1, -3600):
            with self.subTest(timeout=bad):
                sb = _sandbox()
                with self.assertRaises(ValueError):
                    _run(sb, timeout=bad)
                self.assertEqual(sb._container.cmds, [],
                                 "参数都没通过，却已经把命令发出去了")

    def test_bool_is_rejected_even_though_it_is_an_int_subclass(self):
        """`isinstance(True, int)` 为真 —— 放过它等于把 `timeout=True` 解释成 1 秒。"""
        for bad in (True, False):
            with self.subTest(timeout=bad):
                sb = _sandbox()
                with self.assertRaises(ValueError):
                    _run(sb, timeout=bad)
                self.assertEqual(sb._container.cmds, [])

    def test_non_numeric_is_rejected(self):
        for bad in ("30", [30], object()):
            with self.subTest(timeout=type(bad).__name__):
                sb = _sandbox()
                with self.assertRaises(ValueError):
                    _run(sb, timeout=bad)

    def test_zero_from_instance_default_is_also_rejected(self):
        """构造期不校验，所以"默认值填了 0"必须在第一次 execute 时炸出来。"""
        sb = _sandbox(default_timeout=0)
        with self.assertRaises(ValueError):
            _run(sb, timeout=None)
        self.assertEqual(sb._container.cmds, [])

    def test_float_seconds_are_truncated_not_rejected(self):
        """浮点按整秒截断（`docker` 侧只认整数），不因为 7.9 就整单拒绝。"""
        sb = _sandbox()
        _run(sb, timeout=7.9)
        self.assertEqual(sb._container.cmds[0][3], "7")


class TestTwoConditionsBothRequired(unittest.TestCase):
    """判据 = 退出码 ∈ {124, 137} **且** 墙上时钟到点。少一条就误报或漏报。"""

    def test_124_with_clock_hit_is_reported(self):
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE, stdout=b"partial")
        resp, logger = _run(sb, timeout=7, elapsed=7.0)
        self.assertIn("[已超时]", resp.output)
        self.assertTrue(logger.warning.called, "超时没打 WARNING：日志才是排查第一手")

    def test_other_nonzero_codes_are_not_reported_even_with_clock_hit(self):
        """其它非零码不是这层包装发的，不许冒充超时。"""
        for code in (1, 2, 127, 130, 143):
            with self.subTest(exit_code=code):
                sb = _sandbox(exit_code=code)
                resp, logger = _run(sb, timeout=7, elapsed=7.0)
                self.assertNotIn("[已超时]", resp.output)
                self.assertFalse(logger.warning.called)

    def test_124_without_clock_hit_is_not_reported(self):
        """**命令自己返回 124** 的场景：`timeout 1 sleep 2` 就写在用户的命令里。

        只看退出码的实现会把这条当成"我超时了"，然后给调用方一段"进程已被杀掉"的
        假说明 —— 而进程是按命令自己的意图被杀掉的，跟本次预算无关。
        """
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE, stdout=b"user-level timeout hit")
        resp, logger = _run(sb, timeout=7, elapsed=0.2)
        self.assertEqual(resp.output, "user-level timeout hit")
        self.assertFalse(logger.warning.called)

    def test_exit_137_with_clock_hit_mentions_sigkill_and_oom(self):
        sb = _sandbox(exit_code=co.TIMEOUT_KILLED_EXIT_CODE)
        resp, _ = _run(sb, timeout=7, elapsed=8.0)
        notice = resp.output
        self.assertIn("[已超时]", notice)
        self.assertIn("SIGKILL", notice)
        self.assertIn("OOM", notice, "137 也可能来自 OOM，文案不能只说自己补的刀")

    def test_success_after_a_long_run_is_not_reported(self):
        """时钟到点但命令成功了（跑满了预算才返回 0）—— 不是超时。"""
        sb = _sandbox(exit_code=0, stdout=b"done")
        resp, logger = _run(sb, timeout=7, elapsed=99.0)
        self.assertEqual(resp.output, "done")
        self.assertFalse(logger.warning.called)

    def test_clock_tolerance_boundary(self):
        """容差是 `seconds - 1`：晚 1 秒以内仍算到点，晚 2 秒以上就不算。

        没有容差会被容器调度抖动打成误报；容差放宽到"接近预算就算"又会把
        "跑得快但返回 124"的普通失败算成超时。两侧都钉住。
        """
        for elapsed, expect in ((6.0, True), (7.0, True), (5.9, False), (0.1, False)):
            with self.subTest(elapsed=elapsed):
                sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
                resp, _ = _run(sb, timeout=7, elapsed=elapsed)
                self.assertEqual("[已超时]" in resp.output, expect)

    def test_one_second_budget_counts_any_124_as_timeout(self):
        """预算 1 秒时 `max(seconds-1, 0)` = 0，任何 124 都算到点。

        这是**刻意**的：1 秒预算下"命令自己返回 124"与"被我们杀掉"在时钟上
        无法区分，宁可多报一次也不漏报（漏报的代价是进程还在容器里跑）。
        把这条写成用例，是为了让将来"顺手把容差改小"的人知道这是取舍不是疏忽。
        """
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
        resp, _ = _run(sb, timeout=1, elapsed=0.05)
        self.assertIn("[已超时]", resp.output)


class TestNoticeIsActionable(unittest.TestCase):
    """提示要能独立回答三件事：多少秒、谁杀的、怎么改。"""

    def test_seconds_in_the_notice_come_from_the_call(self):
        for seconds in (7, 9, 1800):
            with self.subTest(seconds=seconds):
                sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
                resp, _ = _run(sb, timeout=seconds, elapsed=float(seconds))
                self.assertIn(f"{seconds} 秒", resp.output)

    def test_notice_says_it_is_not_the_command_own_exit(self):
        """非零码本身不解释自己（和 10.10 截断提示同一个理由）。"""
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
        resp, _ = _run(sb, timeout=7, elapsed=7.0)
        self.assertIn("exec_run", resp.output)
        self.assertIn("不是命令自己返回", resp.output)
        self.assertIn("容器里被杀掉", resp.output)

    def test_notice_lists_the_way_out(self):
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
        resp, _ = _run(sb, timeout=7, elapsed=7.0)
        self.assertIn("更大的 timeout", resp.output)

    def test_notice_comes_after_the_output(self):
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE, stdout=b"line1\nline2")
        resp, _ = _run(sb, timeout=7, elapsed=7.0)
        self.assertTrue(resp.output.startswith("line1"))
        self.assertGreater(resp.output.index("[已超时]"), resp.output.index("line2"))

    def test_truncation_and_timeout_both_survive(self):
        """同一份输出既超限又超时：两个标记都要在，谁都不能吃掉谁。

        两者是先后 append 的，顺序反了或用了 `=` 覆盖，就会静默少一条 ——
        而少的那条恰好是调用方判断"要不要信这份内容"的依据。
        """
        cap = co.EXECUTE_OUTPUT_CAP_CHARS
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE, stdout=b"a" * (cap + 1))
        resp, _ = _run(sb, timeout=7, elapsed=7.0)
        self.assertTrue(resp.truncated)
        self.assertIn(co.EXECUTE_TRUNCATION_MARKER.strip(), resp.output)
        self.assertIn("[已超时]", resp.output)
        self.assertGreater(resp.output.index("[已超时]"),
                           resp.output.index(co.EXECUTE_TRUNCATION_MARKER.strip()))


class TestNoRegressionOnTheOldPaths(unittest.TestCase):
    """本轮只加包装，不改既有的退出码/异常/日志形状。"""

    def test_exit_code_is_passed_through_untouched(self):
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
        resp, _ = _run(sb, timeout=7, elapsed=7.0)
        self.assertEqual(resp.exit_code, co.TIMEOUT_EXIT_CODE,
                         "超时也不该被改写成 -1：-1 在本项目里已经表示'没连上/执行失败'")

    def test_not_timed_out_has_no_notice_and_no_warning(self):
        sb = _sandbox(exit_code=0, stdout=b"hi")
        resp, logger = _run(sb)
        self.assertEqual(resp.output, "hi")
        self.assertFalse(logger.warning.called)

    def test_warning_truncates_the_command_to_200_chars(self):
        """日志里只留前 200 字符：长命令会把日志冲垮，而日志是要人看的。"""
        sb = _sandbox(exit_code=co.TIMEOUT_EXIT_CODE)
        long_cmd = "echo " + "x" * 500
        _, logger = _run(sb, long_cmd, timeout=7, elapsed=7.0)
        message = logger.warning.call_args[0][0]
        self.assertIn(long_cmd[:200], message)
        self.assertNotIn(long_cmd[200:], message)

    def test_warning_quotes_seconds_and_exit_code(self):
        sb = _sandbox(exit_code=co.TIMEOUT_KILLED_EXIT_CODE)
        _, logger = _run(sb, timeout=7, elapsed=9.0)
        message = logger.warning.call_args[0][0]
        self.assertIn("7s", message)
        self.assertIn("137", message)

    def test_exec_exception_still_returns_minus_one(self):
        """异常路径不动：`[执行错误]` + -1（既有调用方按这个判据走）。"""
        sb = _sandbox()
        sb._container.raise_on_exec = RuntimeError("docker daemon down")
        resp, _ = _run(sb, timeout=7)
        self.assertEqual(resp.exit_code, -1)
        self.assertIn("[执行错误]", resp.output)

    def test_disconnected_sandbox_returns_early_without_touching_timeout(self):
        """没连上容器时先返回，不该因为 timeout 参数校验而抛异常。"""
        sb = _sandbox()
        sb._container = None
        resp = sb.execute("echo hi", timeout=0)
        self.assertEqual(resp.exit_code, -1)
        self.assertIn("沙箱未连接", resp.output)


class TestReverseControl(unittest.TestCase):
    """进程内反向对照：证明上面的断言不是恒真的。

    落盘反向对照（真把源码改掉再跑）在 `docs/AUTH_DESIGN.md` 10.11 的表里，
    这里是它的离线替身：同样两条判据，喂给"改造前的形状"必须不成立。
    """

    def test_reverse_control_old_argv_fails_the_shape_assertion(self):
        old_argv = ["bash", "-c", f"cd {WORK_DIR} && echo hi"]
        expected = ["timeout", "-k", str(co.TIMEOUT_KILL_GRACE_SECONDS), "7",
                    "bash", "-c", f"cd {WORK_DIR} && echo hi"]
        self.assertNotEqual(old_argv, expected, "旧形状居然能通过 —— 这条用例测不到东西")
        self.assertNotEqual(old_argv[0], "timeout")

    def test_reverse_control_exit_code_only_would_misreport(self):
        """"只看退出码"的朴素判据必须误报，否则双判据等于没写。"""
        def naive(exit_code: int, elapsed: float) -> bool:
            return exit_code in (co.TIMEOUT_EXIT_CODE, co.TIMEOUT_KILLED_EXIT_CODE)

        def shipped(exit_code: int, elapsed: float, seconds: int) -> bool:
            return naive(exit_code, elapsed) and elapsed >= max(seconds - 1, 0)

        # 命令自己返回 124、跑得很快 —— 朴素判据说超时，实现的判据说不是。
        self.assertTrue(naive(co.TIMEOUT_EXIT_CODE, 0.2))
        self.assertFalse(shipped(co.TIMEOUT_EXIT_CODE, 0.2, 7))

    def test_reverse_control_no_wrapper_means_no_timeout_at_all(self):
        """没有包装时，`timeout` 参数连到达容器层的路径都没有。

        这条钉住的是"为什么必须改 argv"：真实的 `Container.exec_run` 参数表里
        没有 timeout，所以除了把它写进命令，没有第二条落地路径。
        验的是**真的 docker SDK 签名**，不是本模块的假容器 —— 假容器是我写的，
        拿它证明"没有 timeout 形参"等于自证。
        """
        import inspect

        from docker.models.containers import Container

        params = inspect.signature(Container.exec_run).parameters
        self.assertNotIn(
            "timeout", params,
            "docker SDK 若新增了 timeout 形参，本节的前提就变了 —— 请重写 10.11 而不是删这条",
        )
        self.assertIn("cmd", params)


if __name__ == "__main__":
    unittest.main()
