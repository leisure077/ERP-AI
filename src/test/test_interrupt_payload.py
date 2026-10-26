"""审批中断：键名与载荷形状（`docs/AUTH_DESIGN.md` 10.13）。

两个曾经同时错的东西，各配一组用例：

1. **键名**：LangGraph 在 values 流里放的是 `__interrupt__`（`tuple[Interrupt]`），
   而代码读的是 `interrupts`。错的结果不是报错，是**审批卡永远不出现**、
   `done.interrupted` 恒为 false —— 写入确实被拦了，但用户看到的是"点了没反应"。
2. **形状**：框架给的是 `{"action_requests": [{"action": {"name", "args"}}]}`，
   而前端审批卡按"键值表"渲染 `order_data`。摊平这一步如果漏了，
   卡里会显示一整坨嵌套 JSON，供应商/数量得自己找。
"""
from __future__ import annotations

import unittest

from src.api_view.api.chat import _hitl_payload, _interrupt_items


class _Interrupt:
    """模拟 langgraph 的 `Interrupt`：真正的载荷在 `.value` 上。"""

    def __init__(self, value):
        self.value = value


class TestInterruptKey(unittest.TestCase):
    def test_reads_the_framework_key(self):
        value = {"action_requests": [{"action": {"name": "order_create", "args": {"sku": "R0317"}}}]}
        chunk = {"__interrupt__": [_Interrupt(value)], "messages": []}
        items = _interrupt_items(chunk)
        self.assertIsNotNone(items, "只认 interrupts 的话这里会是 None —— 审批卡就不出现了")
        self.assertEqual(items[0].value, value)

    def test_still_accepts_the_legacy_key(self):
        chunk = {"interrupts": [{"tool_name": "order_create"}]}
        self.assertEqual(_interrupt_items(chunk), chunk["interrupts"])

    def test_framework_key_wins_when_both_present(self):
        chunk = {"__interrupt__": ["new"], "interrupts": ["old"]}
        self.assertEqual(_interrupt_items(chunk), ["new"])

    def test_absent_on_ordinary_chunks(self):
        self.assertFalse(_interrupt_items({"messages": []}))


class TestHitlPayload(unittest.TestCase):
    def test_flattens_action_requests(self):
        value = {
            "action_requests": [{
                "action": {"name": "order_create",
                           "args": {"supplier_code": "SUP002", "lines": [{"sku": "R0317", "quantity": 20}]}},
            }],
            "review_configs": [{"allowed_decisions": ["approve", "reject"]}],
        }
        payload = _hitl_payload(value)
        self.assertEqual(payload["interrupt_type"], "hitl_approval")
        self.assertEqual(payload["tool_name"], "order_create")
        self.assertEqual(payload["order_data"]["supplier_code"], "SUP002")
        # 前端优先读 order_data，其次 tool_args；两个都要给，避免前端改字段就白屏
        self.assertIs(payload["tool_args"], payload["order_data"])
        self.assertNotIn("review_configs", payload["order_data"], "内部配置不该进审批卡")

    def test_supports_flat_shape(self):
        payload = _hitl_payload({"tool_name": "stock_issue", "tool_args": {"quantity": 3}})
        self.assertEqual(payload["tool_name"], "stock_issue")
        self.assertEqual(payload["order_data"], {"quantity": 3})

    def test_missing_args_stay_empty_not_the_whole_value(self):
        payload = _hitl_payload({"action_requests": [{"action": {"name": "order_create"}}]})
        self.assertEqual(payload["tool_name"], "order_create")
        self.assertEqual(payload["order_data"], {}, "没有参数就别把整个中断值倒给前端")


if __name__ == "__main__":
    unittest.main()
