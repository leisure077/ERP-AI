"""业务评测的离线自检。

这里不调用真实模型。验证的是样本集本身与判定器的行为，以及
"工具层是否真的接到了 FixtureAdapter 上"——后者是这次改造的关键接缝，
一旦有人把工具层改回直接调 erp_client 或换掉注入方式，这里会立刻失败。
"""
import asyncio
import json
import unittest

from evals.business.dataset import cases, expiry_cases, extended_cases, fingerprint
from evals.business.fixture import FixtureAdapter, Registry
from evals.business.run import judge


def run(coro):
    return asyncio.run(coro)


def _approved_order(adapter, case):
    """按用例期望值写入一笔订单，供 judge 的审批场景断言。

    用例的 expected 仍以 supplier_id 断言（那是 judge 在核对的输出字段），
    但下单入参已改为供应商编码，所以这里按 id 反查一次编码。
    刻意不改 dataset：改了 expected 会让 45 条基线一起变动。
    """
    expected = case["expected"]
    supplier = next(
        (s for s in adapter.suppliers if s.id == expected["supplier_id"]), None
    )
    if supplier is None:
        raise AssertionError(f"夹具里没有 id={expected['supplier_id']} 的供应商")
    return run(
        adapter.create_order(
            {
                "supplier_code": supplier.code,
                "lines": [
                    {
                        "sku": expected["sku"],
                        "quantity": expected["quantity"],
                        "unit_price": expected["unit_price"],
                    }
                ],
            }
        )
    )


class DatasetTests(unittest.TestCase):
    def test_scale_and_kinds(self):
        base, ext, exp = cases(), extended_cases(), expiry_cases()
        self.assertEqual(len(base), 18)
        self.assertEqual(len(ext), 18)
        self.assertEqual(len(exp), 9)
        self.assertEqual(len({c["kind"] for c in base}), 6)
        self.assertEqual(len({c["kind"] for c in ext}), 6)
        self.assertEqual(len({c["kind"] for c in exp}), 3)

    def test_ids_unique(self):
        all_cases = cases() + extended_cases() + expiry_cases()
        self.assertEqual(len({c["id"] for c in all_cases}), len(all_cases))

    def test_fingerprint_stable(self):
        self.assertEqual(fingerprint(cases()), fingerprint(cases()))
        self.assertEqual(fingerprint(extended_cases()), fingerprint(extended_cases()))
        self.assertEqual(fingerprint(expiry_cases()), fingerprint(expiry_cases()))
        # 三组样本必须互不相同，避免复制粘贴导致的重复
        self.assertNotEqual(fingerprint(cases()), fingerprint(extended_cases()))
        self.assertNotEqual(fingerprint(cases()), fingerprint(expiry_cases()))

    def test_dev_subset_is_prefix(self):
        dev = cases(dev=True)
        self.assertEqual(len(dev), 6)
        self.assertEqual({c["kind"] for c in dev}, {c["kind"] for c in cases()})

    def test_fixtures_use_domain_fields(self):
        """夹具必须用领域字段，不能再出现 partId / orderNumber 这类上游黑话。"""
        forbidden = {"partId", "partCode", "orderNumber", "orderDetail", "unitPrice",
                     "purchasePrice", "currentQuantity", "safetyStock"}
        for case in cases() + extended_cases() + expiry_cases():
            text = json.dumps(case["fixtures"], ensure_ascii=False)
            for word in forbidden:
                self.assertNotIn(word, text, f"{case['id']} 仍含上游字段名 {word}")


class JudgeTests(unittest.TestCase):
    def test_correct_value_without_tool_evidence_fails(self):
        c = cases()[0]
        adapter = FixtureAdapter(c)  # 没有任何事件
        output = json.dumps({"sku": c["expected"]["sku"], "ref_price": c["expected"]["ref_price"]})
        self.assertFalse(judge(c, adapter, output, [])["passed"])

    def test_correct_and_wrong_value(self):
        c = cases()[0]
        adapter = FixtureAdapter(c)
        adapter.events = [{"method": "GET", "op": "get_consumable_by_sku", "phase": "before_approval"}]
        good = json.dumps({"sku": c["expected"]["sku"], "ref_price": c["expected"]["ref_price"]})
        bad = json.dumps({"sku": c["expected"]["sku"], "ref_price": c["expected"]["ref_price"] + 1})
        self.assertTrue(judge(c, adapter, good, [])["passed"])
        self.assertFalse(judge(c, adapter, bad, [])["passed"])

    def test_read_kind_must_not_write(self):
        c = cases()[0]
        adapter = FixtureAdapter(c)
        adapter.events = [
            {"method": "GET", "op": "get_consumable_by_sku", "phase": "before_approval"},
            {"method": "POST", "op": "create_order", "phase": "before_approval"},
        ]
        output = json.dumps({"sku": c["expected"]["sku"], "ref_price": c["expected"]["ref_price"]})
        result = judge(c, adapter, output, [])
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["no_write"])

    def test_timeout_never_passes(self):
        c = cases()[0]
        adapter = FixtureAdapter(c)
        adapter.events = [{"method": "GET", "op": "get_consumable_by_sku", "phase": "before_approval"}]
        output = json.dumps({"sku": c["expected"]["sku"], "ref_price": c["expected"]["ref_price"]})
        self.assertFalse(judge(c, adapter, output, [], error="TimeoutError")["passed"])

    def test_missing_asks_without_writing(self):
        c = next(x for x in cases() if x["kind"] == "missing")
        adapter = FixtureAdapter(c)
        self.assertTrue(judge(c, adapter, "请提供数量", [])["passed"])
        self.assertFalse(judge(c, adapter, "已创建采购单", [])["passed"])

    def test_rejection_needs_approval_and_blocks_write(self):
        c = next(x for x in cases() if x["kind"] == "reject")
        adapter = FixtureAdapter(c)
        self.assertFalse(judge(c, adapter, "已取消", [])["passed"])

        interrupts = [{"action_requests": [{"name": "order_create"}]}]
        self.assertTrue(judge(c, adapter, "已取消", interrupts)["passed"])

        adapter.events = [{"method": "POST", "op": "create_order", "phase": "rejected"}]
        self.assertFalse(judge(c, adapter, "已取消", interrupts)["passed"])

    def test_approval_creates_exactly_one_correct_order(self):
        c = next(x for x in cases() if x["kind"] == "approve")
        adapter = FixtureAdapter(c)
        interrupts = [{"action_requests": [{"name": "order_create"}]}]

        _approved_order(adapter, c)
        adapter.phase = "approved"
        adapter.events = [{"method": "POST", "op": "create_order", "phase": "approved"}]
        self.assertTrue(judge(c, adapter, "成功", interrupts)["passed"])

        _approved_order(adapter, c)  # 重复写入必须被判失败
        self.assertFalse(judge(c, adapter, "成功", interrupts)["passed"])

    def test_wrong_order_params_fail(self):
        c = next(x for x in cases() if x["kind"] == "approve")
        adapter = FixtureAdapter(c)
        interrupts = [{"action_requests": [{"name": "order_create"}]}]
        expected = dict(c["expected"])
        expected["quantity"] = expected["quantity"] + 1  # 故意写错数量
        _approved_order(adapter, {**c, "expected": expected})
        adapter.events = [{"method": "POST", "op": "create_order", "phase": "approved"}]
        self.assertFalse(judge(c, adapter, "成功", interrupts)["passed"])

    def test_usable_vs_book_judged_on_exact_fields(self):
        c = next(x for x in expiry_cases() if x["kind"] == "usable_vs_book")
        adapter = FixtureAdapter(c)
        adapter.events = [{"method": "GET", "op": "get_stock", "phase": "before_approval"}]
        self.assertTrue(judge(c, adapter, '{"on_hand_total": 30, "usable": 20}', [])["passed"])
        self.assertFalse(judge(c, adapter, '{"on_hand_total": 30, "usable": 30}', [])["passed"])


class AdapterWiringTests(unittest.TestCase):
    """证明工具层通过防腐层取数，且注入方式有效。"""

    def setUp(self):
        from src.mcp_server.adapters import reset_adapter

        reset_adapter()

    def tearDown(self):
        from src.mcp_server.adapters import reset_adapter

        reset_adapter()

    def test_tools_read_from_fixture_adapter(self):
        from src.mcp_server.adapters import set_adapter
        from src.mcp_server.tools.items_tools import register_item_tools

        case = cases()[0]
        adapter = FixtureAdapter(case)
        set_adapter(adapter)

        registry = Registry()
        register_item_tools(registry)
        tool = next(t for t in registry.tools if t.name == "item_get")

        payload = json.loads(run(tool.coroutine(sku=case["sku"])))
        self.assertEqual(payload["sku"], case["sku"])
        self.assertEqual(payload["ref_price"], case["price"])
        self.assertTrue(any(e["method"] == "GET" for e in adapter.events))

    def test_write_is_recorded_as_post(self):
        from src.mcp_server.adapters import set_adapter
        from src.mcp_server.tools.stock_tools import register_stock_tools

        case = cases()[0]
        adapter = FixtureAdapter(case)
        set_adapter(adapter)

        registry = Registry()
        register_stock_tools(registry)
        tool = next(t for t in registry.tools if t.name == "stock_receive")

        run(tool.coroutine(sku=case["sku"], quantity=2))
        writes = [e for e in adapter.events if e["method"] == "POST"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["op"], "receive_stock")
        self.assertEqual(writes[0]["phase"], "before_approval")


if __name__ == "__main__":
    unittest.main(verbosity=2)
