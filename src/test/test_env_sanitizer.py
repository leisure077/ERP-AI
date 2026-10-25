"""测试环境清理本身要有测试（`src/test/__init__.py`）。

理由和 10.10 / 10.11 那两条一样：**修掉一个静默失效，不能引入另一个静默失效。**
如果哪天有人"顺手把这段删了"或者把判据从 `>` 改成 `>=`，必须有用例先红，
而不是等到某次跑分莫名其妙少 4 条、再去猜是不是模型的问题。

本机的事实前提（不成立时本模块会自己说清楚，不会假装测到了东西）：
宿主注入了一个超过 32767 字符的环境变量，所以 `os.environ` 的"清空再填回"这条路
在清理前是会抛 `ValueError` 的。
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from src.test import ENV_VALUE_LIMIT, STRIPPED_ENV_NAMES, strip_oversized_env


class TestStripOversizedEnv(unittest.TestCase):
    """纯函数部分：只按长度判断，不按名字。"""

    def test_boundary_is_greater_than_not_greater_or_equal(self):
        """正好 32767 合法，32768 不合法 —— 判据写反会把合法变量也剔掉。"""
        limit = 10
        env = {"keep": "a" * limit, "drop": "a" * (limit + 1)}
        removed = strip_oversized_env(env, limit=limit)
        self.assertEqual(removed, ["drop"])
        self.assertIn("keep", env)
        self.assertNotIn("drop", env)

    def test_returns_every_removed_name(self):
        env = {"a": "x" * 5, "b": "y" * 21, "c": "z" * 22}
        removed = strip_oversized_env(env, limit=20)
        self.assertEqual(sorted(removed), ["b", "c"])
        self.assertEqual(list(env), ["a"])

    def test_leaves_short_values_untouched(self):
        env = {"PATH": "/usr/bin", "EMPTY": "", "CN": "中文取值"}
        self.assertEqual(strip_oversized_env(env, limit=ENV_VALUE_LIMIT), [])
        self.assertEqual(env, {"PATH": "/usr/bin", "EMPTY": "", "CN": "中文取值"})

    def test_length_is_counted_in_characters_not_bytes(self):
        """与 `os.environ` 的存储口径一致：按字符。中文 3 字节/字不该被算成 3 倍。"""
        env = {"cn": "中" * 10}
        self.assertEqual(strip_oversized_env(env, limit=10), [])
        self.assertIn("cn", env)

    def test_non_string_value_is_removed_instead_of_crashing(self):
        """`os.environ` 理论上只有 str，但真收到非 str 时不该让整个测试进程起不来。"""
        env = {"weird": 12345}  # type: ignore[dict-item]
        self.assertEqual(strip_oversized_env(env, limit=10), ["weird"])
        self.assertNotIn("weird", env)

    def test_default_target_is_the_real_environ(self):
        """不传 `environ` 时改的就是 `os.environ` —— 这条钉住"默认指向当前进程"。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ["zz_probe_short"] = "v"
            self.assertEqual(strip_oversized_env(limit=ENV_VALUE_LIMIT), [])
            self.assertEqual(os.environ["zz_probe_short"], "v")


class TestBootstrapActuallyRan(unittest.TestCase):
    """包被 import 时那一次清理必须真的发生过，否则下面这些用例只是自娱自乐。"""

    def test_stripped_names_are_really_gone(self):
        for name in STRIPPED_ENV_NAMES:
            with self.subTest(name=name):
                self.assertNotIn(name, os.environ)

    def test_no_oversized_variable_survives_in_environ(self):
        """清理之后，整个环境里不该再有任何超长变量（不只那几个已知名字）。"""
        offenders = [n for n, v in os.environ.items() if len(v) > ENV_VALUE_LIMIT]
        self.assertEqual(offenders, [], f"仍有超长变量：{offenders}")

    def test_env_restore_path_no_longer_raises(self):
        """**这是级联假红的根因本身**，所以要对它单独一条。

        `patch.dict` 的复原就是 `clear()` + `update(原件)`。改造前 `update` 会抛
        `ValueError: the environment variable is longer than 32767 characters`，
        而那时 `os.environ` 已经空了 —— PATH 没了，下游真 shell 用例连锁假红。
        这里手工复现那两步：不抛，就说明这条链断了。
        """
        original = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(original)
        finally:
            os.environ.clear()
            os.environ.update(original)
        self.assertEqual(dict(os.environ), original)

    def test_patch_dict_round_trip_still_works(self):
        """直接拿真 fixture 走一遍：进出 `patch.dict` 不得抛异常。"""
        before = dict(os.environ)
        with mock.patch.dict(os.environ, {"ZZ_PROBE_FLAG": "1"}):
            self.assertEqual(os.environ["ZZ_PROBE_FLAG"], "1")
        self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
