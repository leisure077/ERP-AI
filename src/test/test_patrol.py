"""主动巡检的口径一致性测试。

最重要的一条：同一 as_of 下，巡检报告的临期计数必须等于 stock_expiring 工具
返回的条数。对不上说明巡检自己另写了一套判定，属于 bug。

同时验证：
- 缺口计数与 stock_warning 工具一致
- 失效批次只统计 efficacy 给出的 expired / opened_expired
- 在途超期只取 pending / approved，且要求 expected_date < as_of
- summary 与各分节长度自洽
"""
import asyncio
import json
import unittest

from src.jobs.patrol import OVERDUE_STATUSES, patrol, render_text
from src.mcp_server.adapters import reset_adapter, set_adapter
from src.mcp_server.adapters.efficacy import DEFAULT_AS_OF, lot_state
from src.mcp_server.adapters.mock_adapter import MockAdapter
from evals.business.fixture import FixtureAdapter


def run(coro):
    return asyncio.run(coro)


def _call_tool(name, args=None):
    from src.mcp_server.server_main import mcp

    result = run(mcp.call_tool(name, args or {}))
    return json.loads(result.content[0].text)


_SUPPLIER = {"id": 1, "code": "S001", "name": "测试供应商", "status": "active",
             "credit_rating": "A", "hazard_license": "TEST-WH-001"}
_ITEM = {"id": 1, "sku": "T0001", "name": "测试试剂", "category": "试剂",
         "brand": "测试品牌", "catalog_no": "T-0001", "spec": "500mL", "unit": "瓶",
         "ref_price": 10.0, "safety_stock": 5, "supplier_id": 1,
         "storage": "ambient"}


def _bare_adapter():
    """没有订单、没有批次的干净适配器，用于隔离验证超期筛选。"""
    adapter = FixtureAdapter({"fixtures": {
        "suppliers": [_SUPPLIER],
        "consumables": [_ITEM],
        "lots": [],
    }})
    return adapter


class ExpiringParityTests(unittest.TestCase):
    """核心断言：巡检与工具必须同源。"""

    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)

    def tearDown(self):
        reset_adapter()

    def test_expiring_count_equals_stock_expiring_tool(self):
        report = run(patrol())
        payload = _call_tool("stock_expiring", {"days": 30})

        # 先确保不是空集，避免 0 == 0 的假通过
        self.assertGreater(payload["total"], 0, "样本中没有临期批次，该断言失去意义")
        self.assertEqual(
            report["summary"]["expiring_batches"],
            payload["total"],
            "巡检与 stock_expiring 工具的临期计数不一致 —— 说明存在第二套判定逻辑",
        )
        self.assertEqual(report["as_of"], payload["as_of"])

    def test_expiring_count_equals_adapter_method(self):
        report = run(patrol())
        lots = run(self.adapter.list_expiring_stock(days=30))
        self.assertEqual(report["summary"]["expiring_batches"], len(lots))

    def test_expiring_records_all_within_window(self):
        report = run(patrol())
        for row in report["expiring_batches"]:
            self.assertIsNotNone(row["days_to_expiry"])
            self.assertLessEqual(row["days_to_expiry"], 30)
            self.assertGreaterEqual(row["days_to_expiry"], 0)


class StockGapParityTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)

    def tearDown(self):
        reset_adapter()

    def test_gap_count_equals_stock_warning_tool(self):
        report = run(patrol())
        payload = _call_tool("stock_warning")
        self.assertGreater(payload["total"], 0, "样本中没有缺口，该断言失去意义")
        self.assertEqual(report["summary"]["stock_gaps"], payload["total"])
        self.assertEqual(report["as_of"], payload["as_of"])

    def test_gap_rows_use_usable_quantity(self):
        report = run(patrol())
        for row in report["stock_gaps"]:
            self.assertLess(row["usable_on_hand"], row["safety_stock"])
            self.assertEqual(row["gap"], row["safety_stock"] - row["usable_on_hand"])


class ExpiredAssetTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)

    def tearDown(self):
        reset_adapter()

    def test_only_expired_states_counted(self):
        report = run(patrol())
        expected = sum(
            1 for lot in self.adapter.lots
            if lot_state(lot, as_of=DEFAULT_AS_OF)["state"] in ("expired", "opened_expired")
        )
        self.assertGreater(expected, 0)
        self.assertEqual(report["summary"]["expired_batches"], expected)

        for row in report["expired_batches"]:
            self.assertIn(row["state"], ("expired", "opened_expired"))

    def test_does_not_overlap_with_expiring(self):
        """临期与失效是两个互斥集合，同一批次不应同时出现。"""
        report = run(patrol())
        expiring_keys = {(r["sku"], r["batch_no"]) for r in report["expiring_batches"]}
        expired_keys = {(r["sku"], r["batch_no"]) for r in report["expired_batches"]}
        self.assertEqual(expiring_keys & expired_keys, set())


class OverdueOrderTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = _bare_adapter()
        set_adapter(self.adapter)

    def tearDown(self):
        reset_adapter()

    def _order(self, expected_date, status):
        return run(
            self.adapter.create_order({
                "supplier_code": "S001",
                "lines": [{"sku": "T0001", "quantity": 1}],
                "expected_date": expected_date,
                "status": status,
            })
        )

    def test_includes_pending_and_approved_overdue(self):
        self._order("2026-01-01", "pending")
        self._order("2026-09-30", "approved")
        report = run(patrol())
        self.assertEqual(report["summary"]["overdue_orders"], 2)
        statuses = {row["status"] for row in report["overdue_orders"]}
        self.assertEqual(statuses, set(OVERDUE_STATUSES))

    def test_excludes_shipped_and_completed(self):
        self._order("2026-01-01", "shipped")
        self._order("2026-01-01", "completed")
        self._order("2026-01-01", "cancelled")
        report = run(patrol())
        self.assertEqual(report["summary"]["overdue_orders"], 0)

    def test_excludes_future_expected_date(self):
        self._order("2026-12-31", "pending")
        report = run(patrol())
        self.assertEqual(report["summary"]["overdue_orders"], 0)

    def test_boundary_equal_to_as_of_is_not_overdue(self):
        """expected_date 恰好等于基准日不算超期（严格要求 <）。"""
        self._order(DEFAULT_AS_OF, "pending")
        report = run(patrol())
        self.assertEqual(report["summary"]["overdue_orders"], 0)

    def test_days_overdue_computed(self):
        self._order("2026-09-21", "pending")
        report = run(patrol())
        self.assertEqual(report["overdue_orders"][0]["days_overdue"], 10)


class ReportShapeTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        set_adapter(MockAdapter())

    def tearDown(self):
        reset_adapter()

    def test_summary_matches_sections(self):
        report = run(patrol())
        s = report["summary"]
        self.assertEqual(s["expiring_batches"], len(report["expiring_batches"]))
        self.assertEqual(s["expired_batches"], len(report["expired_batches"]))
        self.assertEqual(s["stock_gaps"], len(report["stock_gaps"]))
        self.assertEqual(s["overdue_orders"], len(report["overdue_orders"]))
        self.assertEqual(
            s["total_findings"],
            s["expiring_batches"] + s["expired_batches"] + s["stock_gaps"] + s["overdue_orders"],
        )

    def test_default_as_of_is_not_what_if(self):
        report = run(patrol())
        self.assertEqual(report["as_of"], DEFAULT_AS_OF)
        self.assertFalse(report["what_if"])

    def test_explicit_other_as_of_flags_what_if(self):
        report = run(patrol(as_of="2026-12-01"))
        self.assertEqual(report["as_of"], "2026-12-01")
        self.assertTrue(report["what_if"])

    def test_render_text_contains_headline(self):
        text = render_text(run(patrol()))
        self.assertIn("实验室耗材巡检", text)
        self.assertIn(DEFAULT_AS_OF, text)

    def test_patrol_is_read_only(self):
        """巡检只读：跑完之后库存与订单必须一字不变。"""
        from src.mcp_server.adapters import get_adapter

        adapter = get_adapter()
        before = (
            sum(lot.on_hand for lot in adapter.lots),
            tuple(lot.batch_no for lot in adapter.lots),
            len(adapter.orders),
        )
        run(patrol())
        after = (
            sum(lot.on_hand for lot in adapter.lots),
            tuple(lot.batch_no for lot in adapter.lots),
            len(adapter.orders),
        )
        self.assertEqual(before, after, "巡检改动了数据，违反只读约束")


if __name__ == "__main__":
    unittest.main(verbosity=2)
