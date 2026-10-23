"""业务规则引擎与拦截中间件的离线测试。

不调用真实模型，也不依赖 MCP Server：直接用 MockAdapter 的种子数据驱动规则，
再用一个假 request + handler 验证中间件是否真的拦住了工具调用。

重点覆盖三件事：
1. 规则判定正确（该拦的拦、该放的放）
2. 失败时 fail-open 且告警可见（不静默放行）
3. 中间件在 block / warn / 无关工具 三条路径上的行为差异
"""
import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from langchain_core.messages import ToolMessage

from src.agent.business_rules import (
    BusinessRuleEngine,
    RuleSpec,
    SEVERITY_BLOCK,
    SEVERITY_WARN,
)
from src.agent.middlewares.business_rules import BusinessRulesMiddleware
from src.mcp_server.adapters import reset_adapter, set_adapter
from src.mcp_server.adapters.mock_adapter import MockAdapter
from src.mcp_server.adapters.efficacy import lot_state


def run(coro):
    return asyncio.run(coro)


class _Request:
    """最小化的 ToolCallRequest 替身。"""

    def __init__(self, name, args, call_id="call-1"):
        self.tool_call = {"name": name, "args": args, "id": call_id}
        self.tool = None
        self.state = {}


def _supplier_map(adapter):
    return {s.id: s for s in adapter.suppliers}


def _usable(adapter, sku):
    base = adapter.as_of
    return sum(
        lot.on_hand for lot in adapter.lots
        if lot.sku == sku and lot_state(lot, as_of=base)["usable"]
    )


def _licensed_item(adapter):
    """找一个"供应商有危化资质"的物料，用于绕开 block 规则、单独验证 warn。"""
    by_id = _supplier_map(adapter)
    for item in adapter.consumables:
        supplier = by_id.get(item.supplier_id)
        if supplier is not None and supplier.hazard_license:
            return supplier, item
    return None


class EngineConfigTests(unittest.TestCase):
    def test_loads_default_config(self):
        engine = BusinessRuleEngine.from_config()
        self.assertTrue(engine.enabled)
        self.assertEqual(
            {s.id for s in engine.specs},
            {"hazard_supplier_license", "stock_issue_within_usable", "duplicate_purchase_window"},
        )

    def test_applies_to_mapping(self):
        engine = BusinessRuleEngine.from_config()
        self.assertEqual(
            engine.active_rule_ids("order_create"),
            ["hazard_supplier_license", "duplicate_purchase_window"],
        )
        self.assertEqual(engine.active_rule_ids("stock_issue"), ["stock_issue_within_usable"])
        self.assertEqual(engine.active_rule_ids("item_get"), [])

    def test_missing_config_degrades_to_empty_engine(self):
        engine = BusinessRuleEngine.from_config(Path("不存在的路径.yaml"))
        self.assertFalse(engine.enabled)
        self.assertEqual(engine.specs, [])

    def test_unknown_rule_id_is_ignored(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.yaml"
            path.write_text(
                yaml.safe_dump(
                    {
                        "enabled": True,
                        "rules": [
                            {"id": "hazard_supplier_license", "applies_to": ["order_create"]},
                            {"id": "not_implemented_rule", "applies_to": ["order_create"]},
                        ],
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            engine = BusinessRuleEngine.from_config(path)
        self.assertEqual([s.id for s in engine.specs], ["hazard_supplier_license"])

    def test_global_switch_disables_all(self):
        engine = BusinessRuleEngine.from_config()
        engine.enabled = False
        self.assertEqual(engine.active_rule_ids("order_create"), [])
        self.assertEqual(run(engine.evaluate("order_create", {"supplier_code": "SUP001"})), [])


class HazardLicenseRuleTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)
        self.engine = BusinessRuleEngine.from_config()

    def tearDown(self):
        reset_adapter()

    def _find_gap(self):
        """找一个"危化品物料 + 无资质供应商"的组合。"""
        by_id = _supplier_map(self.adapter)
        for item in self.adapter.consumables:
            if not item.hazard_class:
                continue
            supplier = by_id.get(item.supplier_id)
            if supplier is not None and not supplier.hazard_license:
                return supplier, item
        return None

    def test_blocks_when_supplier_has_no_license(self):
        gap = self._find_gap()
        if gap is None:
            self.skipTest("数据集中没有该组合")
        supplier, item = gap
        violations = run(
            self.engine.evaluate(
                "order_create",
                {"supplier_code": supplier.code, "lines": [{"sku": item.sku, "quantity": 1}]},
            )
        )
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].rule_id, "hazard_supplier_license")
        self.assertEqual(violations[0].severity, SEVERITY_BLOCK)
        self.assertIn(supplier.name, violations[0].message)

    def test_allows_when_supplier_licensed(self):
        by_id = _supplier_map(self.adapter)
        for item in self.adapter.consumables:
            if not item.hazard_class:
                continue
            supplier = by_id.get(item.supplier_id)
            if supplier is not None and supplier.hazard_license:
                violations = run(
                    self.engine.evaluate(
                        "order_create",
                        {"supplier_code": supplier.code, "lines": [{"sku": item.sku, "quantity": 1}]},
                    )
                )
                self.assertEqual(violations, [])
                return
        self.skipTest("没有『危化品 + 有资质供应商』组合")

    def test_non_hazardous_item_not_blocked(self):
        by_id = _supplier_map(self.adapter)
        for item in self.adapter.consumables:
            if item.hazard_class:
                continue
            supplier = by_id.get(item.supplier_id)
            if supplier is not None and not supplier.hazard_license:
                violations = run(
                    self.engine.evaluate(
                        "order_create",
                        {"supplier_code": supplier.code, "lines": [{"sku": item.sku, "quantity": 1}]},
                    )
                )
                # 非危化品不受危化资质约束（重复采购规则可能给出 warn，允许存在）
                self.assertFalse(
                    [v for v in violations if v.rule_id == "hazard_supplier_license"]
                )
                return
        self.skipTest("没有『非危化品 + 无资质供应商』组合")


class StockIssueRuleTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)
        self.engine = BusinessRuleEngine.from_config()
        self.sku = next(
            c.sku for c in self.adapter.consumables if _usable(self.adapter, c.sku) >= 1
        )

    def tearDown(self):
        reset_adapter()

    def test_blocks_when_exceeding_usable(self):
        usable = _usable(self.adapter, self.sku)
        violations = run(self.engine.evaluate("stock_issue", {"sku": self.sku, "quantity": usable + 1}))
        self.assertEqual([v.rule_id for v in violations], ["stock_issue_within_usable"])
        self.assertEqual(violations[0].severity, SEVERITY_BLOCK)
        self.assertIn(str(usable), violations[0].message)

    def test_allows_within_usable(self):
        usable = _usable(self.adapter, self.sku)
        self.assertEqual(run(self.engine.evaluate("stock_issue", {"sku": self.sku, "quantity": usable})), [])

    def test_ignores_invalid_quantity(self):
        self.assertEqual(run(self.engine.evaluate("stock_issue", {"sku": self.sku, "quantity": 0})), [])

    def test_unknown_sku_delegated_to_tool(self):
        self.assertEqual(run(self.engine.evaluate("stock_issue", {"sku": "NOT-EXIST", "quantity": 1})), [])


class DuplicatePurchaseRuleTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)
        self.engine = BusinessRuleEngine.from_config()
        # 用有资质的供应商，避免危化资质规则同时命中，把本组测试局限在重复采购上
        picked = _licensed_item(self.adapter)
        if picked is None:
            self.skipTest("没有具备危化资质的供应商，无法隔离该规则")
        self.supplier, self.item = picked

    def tearDown(self):
        reset_adapter()

    def test_warns_when_order_in_flight(self):
        run(
            self.adapter.create_order(
                {"supplier_code": self.item.supplier_code, "lines": [{"sku": self.item.sku, "quantity": 1}]}
            )
        )
        violations = run(
            self.engine.evaluate(
                "order_create",
                {"supplier_code": self.item.supplier_code, "lines": [{"sku": self.item.sku, "quantity": 1}]},
            )
        )
        dup = [v for v in violations if v.rule_id == "duplicate_purchase_window"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0].severity, SEVERITY_WARN)
        self.assertIn(self.item.sku, dup[0].message)

    def test_no_warning_for_unrelated_sku(self):
        violations = run(
            self.engine.evaluate(
                "order_create",
                {"supplier_code": self.item.supplier_code, "lines": [{"sku": self.item.sku, "quantity": 1}]},
            )
        )
        self.assertEqual([v for v in violations if v.rule_id == "duplicate_purchase_window"], [])


class FailOpenTests(unittest.TestCase):
    """规则自身出错时必须放行但留下可见告警。"""

    def setUp(self):
        reset_adapter()

    def tearDown(self):
        reset_adapter()

    def test_rule_exception_becomes_visible_warning(self):
        class BrokenAdapter(MockAdapter):
            async def get_supplier(self, supplier_code):
                raise RuntimeError("adapter down")

        set_adapter(BrokenAdapter())
        engine = BusinessRuleEngine.from_config()
        violations = run(
            engine.evaluate("order_create", {"supplier_code": "SUP001", "lines": [{"sku": "R0103", "quantity": 1}]})
        )
        self.assertTrue(violations)
        self.assertEqual(violations[0].severity, SEVERITY_WARN)
        self.assertIn("未能执行", violations[0].message)
        # 关键：不是 block，不会把工具调用卡死
        self.assertEqual(engine.blocking(violations), [])


class MiddlewareTests(unittest.TestCase):
    def setUp(self):
        reset_adapter()
        self.adapter = MockAdapter()
        set_adapter(self.adapter)
        self.middleware = BusinessRulesMiddleware()
        self.calls = []

    def tearDown(self):
        reset_adapter()

    def _handler(self, content="ok"):
        async def handler(request):
            self.calls.append(request.tool_call["name"])
            return ToolMessage(content=content, tool_call_id=request.tool_call["id"], name=request.tool_call["name"])
        return handler

    def test_blocks_and_skips_handler(self):
        sku = next(c.sku for c in self.adapter.consumables if _usable(self.adapter, c.sku) >= 0)
        usable = _usable(self.adapter, sku)
        request = _Request("stock_issue", {"sku": sku, "quantity": usable + 5})
        result = run(self.middleware.awrap_tool_call(request, self._handler()))
        self.assertEqual(self.calls, [], "被拦截时不应执行工具")
        self.assertIsInstance(result, ToolMessage)
        self.assertEqual(result.status, "error")
        self.assertIn("业务规则拦截", result.content)
        self.assertIn("stock_issue_within_usable", result.content)

    def test_allows_and_records_call(self):
        request = _Request("stock_issue", {"sku": "NOT-EXIST", "quantity": 1})
        result = run(self.middleware.awrap_tool_call(request, self._handler("done")))
        self.assertEqual(self.calls, ["stock_issue"])
        self.assertEqual(result.content, "done")

    def test_warn_passes_through_and_appends_notice(self):
        picked = _licensed_item(self.adapter)
        if picked is None:
            self.skipTest("没有具备危化资质的供应商")
        supplier, item = picked
        run(
            self.adapter.create_order(
                {"supplier_code": supplier.code, "lines": [{"sku": item.sku, "quantity": 1}]}
            )
        )
        request = _Request("order_create", {"supplier_code": supplier.code, "lines": [{"sku": item.sku, "quantity": 1}]})
        result = run(self.middleware.awrap_tool_call(request, self._handler('{"ok": true}')))
        self.assertEqual(self.calls, ["order_create"], "warn 不应阻止工具执行")
        self.assertIn('{"ok": true}', result.content)
        self.assertIn("业务规则提示", result.content)
        self.assertIn("duplicate_purchase_window", result.content)

    def test_block_takes_priority_over_warn(self):
        """同时命中 block 与 warn 时，必须拦截，不能只提示。"""
        item = self.adapter.consumables[0]
        run(
            self.adapter.create_order(
                {"supplier_code": item.supplier_code, "lines": [{"sku": item.sku, "quantity": 1}]}
            )
        )
        violations = run(
            self.middleware.engine.evaluate(
                "order_create",
                {"supplier_code": item.supplier_code, "lines": [{"sku": item.sku, "quantity": 1}]},
            )
        )
        severities = {v.severity for v in violations}
        if severities != {SEVERITY_BLOCK, SEVERITY_WARN}:
            self.skipTest("该样本未同时命中两类规则")
        request = _Request("order_create", {"supplier_code": item.supplier_code, "lines": [{"sku": item.sku, "quantity": 1}]})
        result = run(self.middleware.awrap_tool_call(request, self._handler("should-not-run")))
        self.assertEqual(self.calls, [])
        self.assertEqual(result.status, "error")

    def test_unrelated_tool_untouched(self):
        request = _Request("item_get", {"sku": "R0103"})
        result = run(self.middleware.awrap_tool_call(request, self._handler("raw")))
        self.assertEqual(result.content, "raw")
        self.assertEqual(self.middleware.engine.active_rule_ids("item_get"), [])

    def test_sync_hook_works_outside_event_loop(self):
        request = _Request("item_get", {"sku": "R0103"})
        result = self.middleware.wrap_tool_call(request, self._handler("sync-ok"))
        self.assertEqual(result.content, "sync-ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
