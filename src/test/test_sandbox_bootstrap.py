"""运行时 bootstrap 的两条硬要求：长命令必须显式给预算，失败必须留痕。

背景（`docs/AUTH_DESIGN.md` 10.11.7）：`execute(timeout=...)` 从 P6 收口第四项起真的生效，
于是"不传"就有了具体含义——吃 `DEFAULT_EXECUTE_TIMEOUT`（120s）。而 bootstrap 里的安装步骤
原本是**不限时**的，等于这一刀顺手给它们套了 120 秒。

两个后果，各配一条用例：

1. `pip install matplotlib pandas numpy`（`--no-cache-dir`，冷启动要从网上重下）在慢链路上
   装不进 120 秒 → 必须有**自己的**预算，且不能退化成默认值；
2. 这条失败原本是半静默的：`execute()` 只打 WARNING、返回值里带 `[已超时]`，而调用方不看
   返回值 → 沙箱照常"就绪"，错误推迟到第一次画图时才以 `No module named matplotlib` 出现。
   现在失败必须由**调用方**自己记一笔。
"""
from __future__ import annotations

import unittest
from unittest import mock

from deepagents.backends import DEFAULT_EXECUTE_TIMEOUT

from src.agent.backends import sandbox_setup as ss


class _Resp:
    def __init__(self, exit_code: int = 0, output: str = ""):
        self.exit_code = exit_code
        self.output = output


class _FakeSandbox:
    """记录每次 `execute` 的 (命令, timeout)，并按下标返回预设结果。"""

    def __init__(self, *results: _Resp):
        self.results = list(results) or [_Resp()]
        self.calls: list[tuple[str, int | None]] = []

    def execute(self, command, *, timeout=None):
        self.calls.append((command, timeout))
        idx = min(len(self.calls) - 1, len(self.results) - 1)
        return self.results[idx]

    def command_matching(self, needle: str) -> tuple[str, int | None]:
        for cmd, timeout in self.calls:
            if needle in cmd:
                return cmd, timeout
        raise AssertionError(f"没有发出包含 {needle!r} 的命令：{[c for c, _ in self.calls]}")


class TestPipInstallHasItsOwnBudget(unittest.TestCase):
    def test_pip_install_passes_an_explicit_timeout(self):
        sb = _FakeSandbox(_Resp(0, "Python 3.11"), _Resp(0, "ok"))
        ss._init_python_runtime(sb)
        cmd, timeout = sb.command_matching("pip install")
        with self.subTest(rule="不能是 None（None 会退化成框架默认 120s）"):
            self.assertIsNotNone(timeout, cmd)
        with self.subTest(rule="必须引用常量，不许写字面量"):
            self.assertEqual(timeout, ss.RUNTIME_PIP_INSTALL_TIMEOUT_SECONDS)
        with self.subTest(rule="预算必须**大于**默认值，否则等于没改"):
            self.assertGreater(timeout, DEFAULT_EXECUTE_TIMEOUT)

    def test_every_install_step_passes_a_timeout(self):
        """凡是 `install` 类命令都不许吃默认值——与同文件 go/node/java/rust 的写法对齐。"""
        cases = (
            ("_init_go_runtime", "wget -q https://go.dev/dl"),
            ("_init_node_runtime", "apt-get install -y -qq nodejs"),
            ("_init_java_runtime", "default-jdk-headless"),
            ("_init_rust_runtime", "sh.rustup.rs"),
        )
        for fn_name, needle in cases:
            with self.subTest(target=fn_name):
                # 探针先回 NOT_INSTALLED，才会走到安装分支
                sb = _FakeSandbox(_Resp(0, "NOT_INSTALLED"), _Resp(0, "installed"))
                getattr(ss, fn_name)(sb)
                _, timeout = sb.command_matching(needle)
                self.assertIsNotNone(timeout, f"{fn_name} 的安装命令没传 timeout")


class TestInstallFailureIsNotSilent(unittest.TestCase):
    def test_pip_failure_logs_a_warning_with_the_exit_code(self):
        logger = mock.Mock()
        sb = _FakeSandbox(_Resp(0, "Python 3.11"), _Resp(124, "  [已超时] …"))
        with mock.patch.object(ss, "sandbox_logger", logger):
            ss._init_python_runtime(sb)
        self.assertTrue(logger.warning.called, "pip 装失败却没人记一笔 = 半静默")
        message = logger.warning.call_args[0][0]
        self.assertIn("FAILED", message)
        self.assertIn("124", message, "退出码必须进日志，否则分不清超时/断网/装不上")

    def test_pip_success_does_not_warn(self):
        """反向对照：上一条不能靠"永远 warning"通过。"""
        logger = mock.Mock()
        sb = _FakeSandbox(_Resp(0, "Python 3.11"), _Resp(0, "Successfully installed"))
        with mock.patch.object(ss, "sandbox_logger", logger):
            ss._init_python_runtime(sb)
        self.assertFalse(logger.warning.called)
        self.assertTrue(logger.info.called)

    def test_java_and_rust_failures_are_logged_too(self):
        """同类缺陷不止 pip：java/rust 原来也没有 else 分支。"""
        for fn_name in ("_init_java_runtime", "_init_rust_runtime"):
            with self.subTest(target=fn_name):
                logger = mock.Mock()
                sb = _FakeSandbox(_Resp(0, "NOT_INSTALLED"), _Resp(1, "boom"))
                with mock.patch.object(ss, "sandbox_logger", logger):
                    getattr(ss, fn_name)(sb)
                self.assertTrue(logger.warning.called, f"{fn_name} 安装失败静默")


if __name__ == "__main__":
    unittest.main()
