"""
防腐层冒烟测试。

重点验证三件事：
1. 数据确定性 —— 两次构建必须完全一致，否则评测无法复现；
2. 领域语义正确 —— 可用库存排除过期批次、出库按效期先进先出、
   订单状态使用语义字符串而非数字；
3. 两个实现接口对齐 —— 切换 Adapter 时上层不应感知差异。

运行：python -m unittest src.test.test_adapters -v
不需要 MongoDB、Docker、DeepSeek Key 或真实 ERPNext 站点。
"""
from __future__ import annotations

import asyncio
import unittest
from typing import Any

from src.mcp_server.adapters import (
    DEFAULT_AS_OF,
    OrderStatus,
    Storage,
    get_adapter,
)
from src.mcp_server.adapters.efficacy import lot_state, resolve_as_of
from src.mcp_server.adapters.mock_adapter import MockAdapter
from src.mcp_server.adapters.seed_data import build_dataset


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class TestDatasetDeterminism(unittest.TestCase):
    """数据集必须完全确定，这是业务评测可复现的前提。"""

    def test_two_builds_identical(self):
        first = build_dataset()
        second = build_dataset()
        self.assertEqual(
            [(c.sku, c.ref_price, c.safety_stock) for c in first["consumables"]],
            [(c.sku, c.ref_price, c.safety_stock) for c in second["consumables"]],
        )
        self.assertEqual(
            [(lot.sku, lot.batch_no, lot.lot_expiry, lot.on_hand) for lot in first["lots"]],
            [(lot.sku, lot.batch_no, lot.lot_expiry, lot.on_hand) for lot in second["lots"]],
        )
        self.assertEqual(
            [(o.order_no, o.status, o.total_amount) for o in first["orders"]],
            [(o.order_no, o.status, o.total_amount) for o in second["orders"]],
        )

    def test_expected_scale(self):
        data = build_dataset()
        self.assertEqual(len(data["suppliers"]), 30)
        # 50 个基础条目 × 3 个品牌变体
        self.assertEqual(len(data["consumables"]), 150)
        self.assertGreaterEqual(len(data["lots"]), 150)
        self.assertEqual(len(data["orders"]), 45)

    def test_sku_unique(self):
        data = build_dataset()
        skus = [c.sku for c in data["consumables"]]
        self.assertEqual(len(skus), len(set(skus)))

    def test_as_of_is_fixed(self):
        """基准日固定，避免"跑一次变一次"的临期结果。"""
        self.assertEqual(DEFAULT_AS_OF, "2026-10-01")
        self.assertEqual(resolve_as_of(None).isoformat(), DEFAULT_AS_OF)


class TestBoundarySamples(unittest.TestCase):
    """数据集中必须刻意包含各类边界样本，供规则引擎与巡检验证。"""

    def setUp(self):
        self.data = build_dataset()
        self.lots = self.data["lots"]
        self.states = [lot_state(lot, as_of=DEFAULT_AS_OF)["state"] for lot in self.lots]

    def test_contains_expired_lots(self):
        self.assertIn("expired", self.states)

    def test_contains_expiring_lots(self):
        self.assertIn("expiring", self.states)

    def test_contains_opened_expired_lots(self):
        self.assertIn("opened_expired", self.states)

    def test_contains_supplier_without_hazard_license(self):
        """无危化品资质的供应商是规则引擎的关键拦截靶点。"""
        self.assertTrue(any(s.hazard_license is None for s in self.data["suppliers"]))

    def test_contains_hazardous_consumables(self):
        self.assertTrue(any(c.hazard_class for c in self.data["consumables"]))

    def test_all_storage_conditions_present(self):
        storages = {c.storage for c in self.data["consumables"]}
        for expected in (Storage.AMBIENT, Storage.CHILLED, Storage.FROZEN, Storage.ULTRA):
            self.assertIn(expected, storages)


class TestMockAdapterRead(unittest.TestCase):
    def setUp(self):
        self.adapter = MockAdapter()

    def test_page_consumables(self):
        page = run(self.adapter.page_consumables(current=2, size=10))
        self.assertEqual(page.total, 150)
        self.assertEqual(len(page.records), 10)
        self.assertEqual(page.pages, 15)
        payload = page.to_dict()
        self.assertEqual(payload["total"], 150)
        self.assertIn("storage_label", payload["records"][0])

    def test_filter_hazard_only(self):
        page = run(self.adapter.page_consumables(hazard_only=True, size=200))
        self.assertTrue(all(c.hazard_class for c in page.records))
        self.assertGreater(page.total, 0)

    def test_search_by_cas_number(self):
        hits = run(self.adapter.search_consumables("67-56-1"))
        self.assertTrue(any(c.name == "甲醇" for c in hits))

    def test_search_by_brand(self):
        hits = run(self.adapter.search_suppliers("阿拉丁"))
        self.assertTrue(any("阿拉丁" in s.name for s in hits))

    def test_usable_on_hand_excludes_expired(self):
        """账面库存不等于可用库存，过期批次必须被排除。"""
        expired = next(
            lot for lot in self.adapter.lots
            if lot_state(lot, as_of=DEFAULT_AS_OF)["state"] == "expired" and lot.on_hand > 0
        )
        total = sum(lot.on_hand for lot in self.adapter.lots if lot.sku == expired.sku)
        usable = self.adapter._usable_on_hand(expired.sku, DEFAULT_AS_OF)
        self.assertLess(usable, total)

    def test_list_expiring_stock_respects_window(self):
        lots = run(self.adapter.list_expiring_stock(days=30))
        self.assertTrue(lots)
        for lot in lots:
            days = lot_state(lot, as_of=DEFAULT_AS_OF)["days_to_expiry"]
            self.assertLessEqual(days, 30)

    def test_warning_stock_has_gap(self):
        rows = run(self.adapter.list_warning_stock())
        self.assertTrue(rows)
        for row in rows:
            self.assertLess(row["usable_on_hand"], row["safety_stock"])
            self.assertEqual(row["gap"], row["safety_stock"] - row["usable_on_hand"])

    def test_stock_summary(self):
        summary = run(self.adapter.stock_summary())
        payload = summary.to_dict()
        self.assertGreater(payload["total_lots"], 0)
        self.assertGreater(payload["total_value"], 0)
        self.assertGreater(payload["expired_count"], 0)

    def test_order_statistics(self):
        stats = run(self.adapter.order_statistics())
        self.assertEqual(stats["order_count"], 45)
        self.assertGreater(stats["total_amount"], 0)
        self.assertIn(OrderStatus.COMPLETED, stats["by_status"])


class TestMockAdapterWrite(unittest.TestCase):
    def setUp(self):
        self.adapter = MockAdapter()

    def test_create_order_defaults_to_pending(self):
        item = self.adapter.consumables[0]
        order = run(
            self.adapter.create_order(
                {
                    "supplier_id": item.supplier_id,
                    "lines": [{"sku": item.sku, "quantity": 5}],
                    "project_code": "KT-2026-014",
                }
            )
        )
        self.assertEqual(order.status, OrderStatus.PENDING)
        self.assertEqual(len(order.lines), 1)
        self.assertEqual(order.lines[0].name, item.name)
        self.assertAlmostEqual(order.total_amount, item.ref_price * 5, places=2)

    def test_create_order_rejects_unknown_sku(self):
        with self.assertRaises(KeyError):
            run(
                self.adapter.create_order(
                    {"supplier_id": 1, "lines": [{"sku": "NOT-EXIST", "quantity": 1}]}
                )
            )

    def test_set_order_status_validates(self):
        with self.assertRaises(ValueError):
            run(self.adapter.set_order_status(1, "不知道的状态"))

    def test_set_order_status_roundtrip(self):
        order = run(self.adapter.set_order_status(1, OrderStatus.APPROVED))
        self.assertEqual(order.status, OrderStatus.APPROVED)
        again = run(self.adapter.get_order(1))
        self.assertEqual(again.status, OrderStatus.APPROVED)

    def test_issue_stock_fifo_by_expiry(self):
        """出库按效期先进先出，优先消耗最早到期的可用批次。"""
        sku = self.adapter.consumables[0].sku
        candidates = sorted(
            (lot for lot in self.adapter.lots if lot.sku == sku and lot_state(lot, as_of=DEFAULT_AS_OF)["usable"]),
            key=lambda lot: lot.lot_expiry,
        )
        if not candidates:
            self.skipTest("该 SKU 无可用批次，跳过 FIFO 断言")

        earliest = candidates[0]
        before = earliest.on_hand
        result = run(self.adapter.issue_stock(sku, 1))
        self.assertEqual(result["issued"], 1)
        self.assertEqual(earliest.on_hand, before - 1)

    def test_receive_stock_appends_lot(self):
        sku = self.adapter.consumables[0].sku
        before = len(self.adapter.lots)
        lot = run(self.adapter.receive_stock(sku, 10))
        self.assertEqual(lot.on_hand, 10)
        self.assertEqual(len(self.adapter.lots), before + 1)

    def test_writes_do_not_leak_between_instances(self):
        """每个实例独立持有数据副本，测试之间不应互相污染。"""
        other = MockAdapter()
        item = self.adapter.consumables[0]
        run(
            self.adapter.create_order(
                {"supplier_id": item.supplier_id, "lines": [{"sku": item.sku, "quantity": 1}]}
            )
        )
        self.assertEqual(len(other.orders), 45)


class TestAdapterInterfaceAlignment(unittest.TestCase):
    """两个实现必须满足同一组接口，否则切换时会出漏实现的方法。"""

    def test_both_implement_all_abstract_methods(self):
        from src.mcp_server.adapters.base import ErpAdapter
        from src.mcp_server.adapters.erpnext_adapter import ERPNextAdapter

        expected = set(ErpAdapter.__abstractmethods__)
        for cls in (MockAdapter, ERPNextAdapter):
            missing = expected - set(dir(cls))
            self.assertFalse(missing, f"{cls.__name__} 缺少实现: {missing}")

    def test_mock_is_default(self):
        adapter = get_adapter()
        self.assertEqual(adapter.name, "mock")

    def test_unknown_provider_raises(self):
        import os
        from importlib import reload

        import src.mcp_server.server_config as cfg

        original = os.environ.get("ERP_ADAPTER")
        os.environ["ERP_ADAPTER"] = "不存在的实现"
        try:
            reload(cfg)
            from src.mcp_server.adapters import factory

            with self.assertRaises(ValueError):
                factory.get_adapter(force=True)
        finally:
            if original is None:
                os.environ.pop("ERP_ADAPTER", None)
            else:
                os.environ["ERP_ADAPTER"] = original
            reload(cfg)
            from src.mcp_server.adapters import factory

            factory.reset_adapter()


if __name__ == "__main__":
    unittest.main(verbosity=2)
