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
                    "supplier_code": item.supplier_code,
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
                    {"supplier_code": "SUP001", "lines": [{"sku": "NOT-EXIST", "quantity": 1}]}
                )
            )

    def test_set_order_status_validates(self):
        order_no = self.adapter.orders[0].order_no
        with self.assertRaises(ValueError):
            run(self.adapter.set_order_status(order_no, "不知道的状态"))

    def test_set_order_status_roundtrip(self):
        order_no = self.adapter.orders[0].order_no
        order = run(self.adapter.set_order_status(order_no, OrderStatus.APPROVED))
        self.assertEqual(order.status, OrderStatus.APPROVED)
        again = run(self.adapter.get_order(order_no))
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
                {"supplier_code": item.supplier_code, "lines": [{"sku": item.sku, "quantity": 1}]}
            )
        )
        self.assertEqual(len(other.orders), 45)


class TestAdapterInterfaceAlignment(unittest.TestCase):
    """两个实现必须满足同一组接口，否则切换时会出漏实现的方法。"""

    def test_both_implement_all_abstract_methods(self):
        from src.mcp_server.adapters.base import ErpAdapter
        from src.mcp_server.adapters.erpnext_adapter import ERPNextAdapter

        # 先钉住接口本身非空，否则下面的断言恒真
        self.assertGreater(len(ErpAdapter.__abstractmethods__), 0)
        for cls in (MockAdapter, ERPNextAdapter):
            # 不能用 dir()：抽象方法由基类继承而来，dir() 里永远都在，
            # 真漏了实现也会通过。__abstractmethods__ 只留下确实没实现的那些。
            self.assertEqual(
                cls.__abstractmethods__, frozenset(), f"{cls.__name__} 缺少实现"
            )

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


class TestToolContract(unittest.TestCase):
    """工具层契约测试。

    与上面的 Adapter 测试不同，这里走 MCP 工具层（mcp.call_tool），
    验证的是"模型实际看到什么"，即表 A 登记的键名与口径隔离。

    每个用例前重置 Adapter 单例，避免写操作互相污染。
    """

    # 表 A 登记的 Consumable 返回键名。新增或删除字段时这里必须同步，
    # 否则说明代码与字段对照表已经脱节。
    EXPECTED_ITEM_KEYS = {
        "item_id",
        "sku",
        "name",
        "category",
        "brand",
        "catalog_no",
        "spec",
        "unit",
        "ref_price",
        "safety_stock",
        "supplier_id",
        "supplier_name",
        "supplier_code",
        "cas_no",
        "purity",
        "grade",
        "storage",
        "storage_label",
        "hazard_class",
        "hazard_label",
        "is_hazardous",
    }

    def setUp(self):
        from src.mcp_server.adapters import factory

        factory.reset_adapter()
        from src.mcp_server.server_main import mcp

        self._mcp = mcp

    def call(self, name: str, args: dict | None = None) -> dict:
        import json

        result = run(self._mcp.call_tool(name, args or {}))
        return json.loads(result.content[0].text)

    @staticmethod
    def _pick_multi_lot_sku(adapter, min_total: int = 3) -> str:
        """挑一个至少有两个可用批次、且可用总量足够的物料。"""
        for item in adapter.consumables:
            usable = [
                lot for lot in adapter.lots
                if lot.sku == item.sku and lot_state(lot, as_of=DEFAULT_AS_OF)["usable"]
            ]
            if len(usable) >= 2 and sum(lot.on_hand for lot in usable) >= min_total:
                return item.sku
        raise unittest.SkipTest("数据集中没有满足条件的多批次物料")

    def test_stock_issue_matches_stock_lots_prefix(self):
        """出库扣减的批次，必须等于 stock_lots 中可用批次按效期排序的前 N 个。

        这条测试的意义在于钉死"查询与出库共用 efficacy.py"：
        一旦有人给出库另写一套可用性判断或另一套排序，这里立刻失败。
        """
        from src.mcp_server.adapters import get_adapter

        adapter = get_adapter()
        sku = self._pick_multi_lot_sku(adapter)

        lots = self.call("stock_lots", {"sku": sku})["records"]
        usable = sorted(
            (r for r in lots if r["usable"]), key=lambda r: r["lot_expiry"]
        )
        self.assertGreaterEqual(len(usable), 2)

        # 故意跨越第一个批次，强制校验跨批次扣减
        quantity = usable[0]["on_hand"] + 1

        expected: list[str] = []
        remaining = quantity
        for record in usable:
            if remaining <= 0:
                break
            # 与 adapter.issue_stock 保持一致：on_hand 为 0 的批次跳过、不记入扣减明细
            take = min(record["on_hand"], remaining)
            if take <= 0:
                continue
            expected.append(record["batch_no"])
            remaining -= take

        result = self.call("stock_issue", {"sku": sku, "quantity": quantity})
        consumed = [c["batch_no"] for c in result["consumed"]]

        self.assertEqual(result["short"], 0)
        self.assertEqual(consumed, expected, f"实际扣减批次 {consumed} 与预期 {expected} 不一致")

    def test_item_get_keys_match_contract(self):
        """item_get 返回的键名必须与表 A 登记的一致。"""
        from src.mcp_server.adapters import get_adapter

        sku = get_adapter().consumables[0].sku
        payload = self.call("item_get", {"sku": sku})

        self.assertNotIn("error", payload)
        actual = set(payload)
        self.assertEqual(
            actual,
            self.EXPECTED_ITEM_KEYS,
            "多出: %s / 缺少: %s"
            % (sorted(actual - self.EXPECTED_ITEM_KEYS), sorted(self.EXPECTED_ITEM_KEYS - actual)),
        )
        self.assertEqual(payload["sku"], sku)

    def test_item_get_unknown_sku_returns_error(self):
        payload = self.call("item_get", {"sku": "NOT-EXIST"})
        self.assertIn("error", payload)

    def test_price_compare_is_ref_price_only(self):
        """比价只认 ref_price，不因某品牌批次全部过期而改变结果。"""
        from src.mcp_server.adapters import get_adapter
        from src.mcp_server.adapters.efficacy import DEFAULT_AS_OF as AS_OF

        before = self.call("item_price_compare", {"name_or_cas": "甲醇"})
        self.assertGreaterEqual(before["count"], 2)
        self.assertTrue(all("ref_price" in r for r in before["records"]))

        # 把最便宜那个品牌的全部批次改成已过期，模拟"该品牌批次全废"
        adapter = get_adapter()
        cheapest_sku = before["cheapest"]["sku"]
        affected = [lot for lot in adapter.lots if lot.sku == cheapest_sku]
        self.assertTrue(affected)
        for lot in affected:
            lot.opened_at = None
            lot.opened_expiry = None
            lot.lot_expiry = "2025-01-01"  # 早于基准日，必然过期

        # 库存侧确认已失效
        lots_after = self.call("stock_lots", {"sku": cheapest_sku})
        self.assertEqual(lots_after["usable_on_hand"], 0)

        after = self.call("item_price_compare", {"name_or_cas": "甲醇"})

        self.assertEqual(
            [r["ref_price"] for r in before["records"]],
            [r["ref_price"] for r in after["records"]],
            "比价结果受库存效期影响，口径隔离被破坏",
        )
        self.assertEqual(before["cheapest"]["sku"], after["cheapest"]["sku"])
        self.assertEqual(before["price_spread_pct"], after["price_spread_pct"])

    def test_no_integer_id_as_tool_input(self):
        """回归守卫：任何工具入参都不允许再出现整型主键。

        为什么单独立这条：入参改自然键是一次性动作，但后续新增工具很容易
        顺手再写 supplier_id——一旦回潮，工具口径与 citation 口径（code / sku /
        order_no）就重新分叉，而且不会报错，只会让模型偶尔查空。
        """
        forbidden = {"supplier_id", "order_id", "item_id", "lot_id", "consumable_id"}
        tools = run(self._mcp.list_tools())
        offenders = {}
        for tool in tools:
            props = set((tool.parameters or {}).get("properties", {}))
            hit = props & forbidden
            if hit:
                offenders[tool.name] = sorted(hit)
        self.assertEqual(offenders, {}, f"这些工具仍在用整型 id 作入参: {offenders}")


class TestUnsupportedWritePath(unittest.TestCase):
    """ERPNext 尚未实现的写操作必须收敛成工具层错误，不能穿透 MCP 边界。

    为什么单独立这条：stock_receive / stock_issue / order_set_status 都要人工审批，
    而审批发生在执行之前。改造前 NotImplementedError 不在工具的 except 里，模型只
    拿到一句异常文本，用户却已经点了"同意入库"——台账没动，也没人说得清。
    """

    def setUp(self):
        from src.mcp_server.adapters import factory

        factory.reset_adapter()
        self.addCleanup(factory.reset_adapter)

    def call(self, name: str, args: dict) -> dict:
        import json

        from src.mcp_server.server_main import mcp

        result = run(mcp.call_tool(name, args))
        return json.loads(result.content[0].text)

    def _erpnext(self):
        from src.mcp_server.adapters import set_adapter
        from src.mcp_server.adapters.erpnext_adapter import ERPNextAdapter

        # 端口 1 连不上：一旦真发出请求，用例就以连接错误失败，不会静默通过
        adapter = ERPNextAdapter("http://127.0.0.1:1", "key", "secret")
        self.addCleanup(lambda: run(adapter.aclose()))
        set_adapter(adapter)
        return adapter

    def test_receive_and_issue_refuse_before_first_request(self):
        """拒绝发生在发第一个请求之前，所以"台账未动"这句承诺是站得住的。"""
        adapter = self._erpnext()
        with self.assertRaises(NotImplementedError):
            run(adapter.receive_stock(sku="ANY", quantity=1))
        with self.assertRaises(NotImplementedError):
            run(adapter.issue_stock("ANY", 1))

    def test_stock_tools_return_error_payload(self):
        adapter = self._erpnext()
        for name, args in (
            ("stock_receive", {"sku": "ANY", "quantity": 1}),
            ("stock_issue", {"sku": "ANY", "quantity": 1}),
        ):
            payload = self.call(name, args)
            self.assertIn("error", payload, f"{name} 未返回错误对象: {payload}")
            self.assertIn("库存台账未改动", payload["error"])
            self.assertIn(adapter.name, payload["error"])

    def test_order_status_refuses_undrivable_transition(self):
        """已收货由 Purchase Receipt 驱动，拒绝时不得提交任何单据变更。"""
        from unittest.mock import AsyncMock, patch

        from src.mcp_server.adapters.dto import OrderStatus

        adapter = self._erpnext()
        order = build_dataset()["orders"][0]
        with patch.object(adapter, "get_order", AsyncMock(return_value=order)), \
                patch.object(adapter, "_submit", AsyncMock()) as submit, \
                patch.object(adapter._client, "post", AsyncMock()) as post:
            payload = self.call(
                "order_set_status",
                {"order_no": order.order_no, "status": OrderStatus.RECEIVED},
            )
            self.assertIn("error", payload)
            self.assertIn("采购单状态未变更", payload["error"])
            submit.assert_not_called()
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
