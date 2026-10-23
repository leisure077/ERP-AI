"""
grader 结构化输出路径的回归测试。

背景：DeepSeek 的模型档案标了 ``structured_output: True``，但 /chat/completions
只接受 ``response_format={"type":"json_object"}``；传 ``json_schema`` 会 400。
LangChain 的 agent factory 按 profile 选择策略，于是评审器每次都抛异常——
而 RubricMiddleware 会吞掉它，表现是"跑完了、但 review_decision 恒为 None"。

这里只测纯逻辑（不联网）：profile 被降级、没有该标记的模型原样返回。
"""
from __future__ import annotations

import unittest

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from src.agent.main_agent import _grader_model


class _WithProfile(FakeListChatModel):
    """带 profile 的假模型，模拟 ChatDeepSeek 的能力声明。"""

    profile: dict = {"structured_output": True, "tool_calling": True}


class GraderModelTests(unittest.TestCase):
    def test_profile_flag_is_downgraded(self):
        model = _WithProfile(responses=["ok"])
        grader = _grader_model(model)

        self.assertFalse(grader.profile["structured_output"])
        # 其他能力不能被顺手改掉
        self.assertTrue(grader.profile["tool_calling"])
        # 原对象不受影响，避免污染主模型
        self.assertTrue(model.profile["structured_output"])

    def test_model_without_profile_is_returned_as_is(self):
        model = FakeListChatModel(responses=["ok"])
        self.assertIs(_grader_model(model), model)

    def test_downgrade_is_idempotent(self):
        model = _WithProfile(responses=["ok"])
        once = _grader_model(model)
        twice = _grader_model(once)
        self.assertFalse(twice.profile["structured_output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
