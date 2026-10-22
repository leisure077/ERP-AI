"""
引用详情解析测试（Commit D）。

不启动 FastAPI：解析逻辑与取数逻辑都在 citation_resolver 里，
只依赖适配层，因此可以离线直接测。
"""
from __future__ import annotations

import asyncio
import unittest

from src.api_view.citation_resolver import (
    REASON_BAD_ID,
    REASON_NOT_FOUND,
    REASON_NOT_RESOLVABLE,
    parse_citation_id,
    resolve_citation,
)
from src.mcp_server.adapters import factory
from src.mcp_server.adapters.efficacy import DEFAULT_AS_OF
from src.mcp_server.adapters.mock_adapter import MockAdapter


def run(coro):
    return asyncio.run(coro)


class ParseTests(unittest.TestCase):
    def test_supplier(self):
        self.assertEqual(
            parse_citation_id("supplier:SUP001"), {"kind": "supplier", "code": "SUP001"}
        )

    def test_item(self):
        self.assertEqual(parse_citation_id("item:R0103"), {"kind": "item", "sku": "R0103"})

    def test_lot_with_slash(self):
        self.assertEqual(
            parse_citation_id("lot:R0103/B202610010001"),
            {"kind": "lot", "sku": "R0103", "batch_no": "B202610010001"},
        )

    def test_order(self):
        self.assertEqual(
            parse_citation_id("order:PO0046"), {"kind": "order", "order_no": "PO0046"}
        )

    def test_order_line(self):
        self.assertEqual(
            parse_citation_id("order:PO0046#line:2"),
            {"kind": "order_line", "order_no": "PO0046", "line_no": 2},
        )

    def test_query_is_recognised_but_not_resolvable(self):
        self.assertEqual(parse_citation_id("query:stock_summary"), {"kind": "query"})

    def test_malformed(self):
        for bad in ("", "item", "unknown:R1", "lot:R0103", "order:PO0046#line:x"):
            self.assertIsNone(parse_citation_id(bad), bad)


class ResolveTests(unittest.TestCase):
    def setUp(self):
        factory.reset_adapter()
        self.adapter = MockAdapter()
        factory.set_adapter(self.adapter)

    def tearDown(self):
        factory.reset_adapter()

    def test_item_found(self):
        item = self.adapter.consumables[0]
        result = run(resolve_citation(f"item:{item.sku}"))

        self.assertTrue(result["found"])
        self.assertEqual(result["kind"], "item")
        self.assertEqual(result["data"]["sku"], item.sku)
        self.assertEqual(result["as_of"], DEFAULT_AS_OF)

    def test_lot_found_and_reports_current_state(self):
        lot = self.adapter.lots[0]
        result = run(resolve_citation(f"lot:{lot.sku}/{lot.batch_no}"))

        self.assertTrue(result["found"])
        self.assertEqual(result["data"]["batch_no"], lot.batch_no)
        # 当前状态字段必须由 efficacy 统一判定后带出，前端不再自己算
        for key in ("usable", "state", "days_to_expiry"):
            self.assertIn(key, result["data"])

    def test_lot_removed_reports_not_found(self):
        lot = self.adapter.lots[0]
        lot.on_hand = 0
        self.adapter.lots.remove(lot)

        result = run(resolve_citation(f"lot:{lot.sku}/{lot.batch_no}"))

        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], REASON_NOT_FOUND)
        self.assertIn("已不存在", result["message"])

    def test_supplier_found(self):
        supplier = self.adapter.suppliers[0]
        result = run(resolve_citation(f"supplier:{supplier.code}"))

        self.assertTrue(result["found"])
        self.assertEqual(result["data"]["code"], supplier.code)

    def test_order_found(self):
        order = self.adapter.orders[0]
        result = run(resolve_citation(f"order:{order.order_no}"))

        self.assertTrue(result["found"])
        self.assertEqual(result["data"]["order_no"], order.order_no)

    def test_order_line_found(self):
        order = next(o for o in self.adapter.orders if len(o.lines) >= 1)
        result = run(resolve_citation(f"order:{order.order_no}#line:1"))

        self.assertTrue(result["found"])
        self.assertEqual(result["line"]["line_no"], 1)
        self.assertEqual(result["line"]["sku"], order.lines[0].sku)
        # 同时返回整单，抽屉里能看到上下文
        self.assertEqual(result["data"]["order_no"], order.order_no)

    def test_order_line_out_of_range(self):
        order = self.adapter.orders[0]
        total = len(order.lines)
        result = run(resolve_citation(f"order:{order.order_no}#line:{total + 5}"))

        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], REASON_NOT_FOUND)
        self.assertIn(f"当前共 {total} 行", result["message"])
        # 整单仍然返回，便于前端展示"原本要看的单还在，只是这行没了"
        self.assertEqual(result["data"]["order_no"], order.order_no)

    def test_unknown_order(self):
        result = run(resolve_citation("order:PO_NOPE"))
        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], REASON_NOT_FOUND)

    def test_query_not_resolvable(self):
        result = run(resolve_citation("query:stock_summary"))
        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], REASON_NOT_RESOLVABLE)
        self.assertIn("没有对应的单条记录", result["message"])

    def test_bad_id(self):
        result = run(resolve_citation("garbage"))
        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], REASON_BAD_ID)

    def test_resolve_is_read_only(self):
        """详情接口只读：解析前后库存与订单不得变化。"""
        lot = self.adapter.lots[0]
        before = (
            sum(l.on_hand for l in self.adapter.lots),
            len(self.adapter.orders),
        )
        run(resolve_citation(f"lot:{lot.sku}/{lot.batch_no}"))
        run(resolve_citation(f"order:{self.adapter.orders[0].order_no}"))
        after = (
            sum(l.on_hand for l in self.adapter.lots),
            len(self.adapter.orders),
        )
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
