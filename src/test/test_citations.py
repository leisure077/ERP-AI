"""
引用溯源（citation）测试。

覆盖三层：
1. 策略表 —— 每个工具该产出什么 id / kind / label / 点击目标；
2. 中间件 —— 注入了什么、登记了什么、异常情况下是否安全降级；
3. 与真实工具返回的契约 —— 直接调 MCP 工具，用真数据验证，避免策略表与工具脱节。
"""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

from langchain_core.messages import ToolMessage

from src.agent.citation_policy import (
    KIND_COMPUTED,
    KIND_QUERY,
    KIND_RECORD,
    POLICY,
    CitationContext,
    build_citations,
    supported_tools,
)
from src.agent.middlewares.citations import (
    CitationMiddleware,
    CitationRegistry,
)
from src.mcp_server.adapters import factory, get_adapter
from src.mcp_server.adapters.efficacy import DEFAULT_AS_OF, lot_state
from src.mcp_server.adapters.mock_adapter import MockAdapter


def run(coro):
    return asyncio.run(coro)


class _Request:
    """最小化的 ToolCallRequest 替身。"""

    def __init__(self, name: str, args: dict | None = None, thread_id: str = "t-cite"):
        self.tool_call = {"name": name, "args": args or {}, "id": "call-1"}
        self.tool = None
        self.state = {}
        self.runtime = SimpleNamespace(config={"configurable": {"thread_id": thread_id}})


def _ctx(as_of: str = DEFAULT_AS_OF, what_if: bool = False) -> CitationContext:
    return CitationContext(as_of=as_of, what_if=what_if)


class CitationPolicyTests(unittest.TestCase):
    """策略表本身的行为。"""

    def setUp(self):
        factory.reset_adapter()
        from src.mcp_server.server_main import mcp

        self.mcp = mcp

    def call(self, name: str, args: dict | None = None) -> dict:
        result = run(self.mcp.call_tool(name, args or {}))
        return json.loads(result.content[0].text)

    def test_policy_covers_exactly_registered_tools(self):
        """策略表必须与真实注册的 25 个工具一一对应。

        少一个 → 该工具的结果永远不会被引用；
        多一个 → 说明策略表里存在已删除工具的死条目。
        """
        registered = {t.name for t in run(self.mcp.list_tools())}
        self.assertEqual(len(registered), 25, f"工具数变了: {sorted(registered)}")
        self.assertEqual(set(supported_tools()), registered)

    def test_error_payload_yields_nothing(self):
        payload = self.call("item_get", {"sku": "NOT-EXIST"})
        self.assertIn("error", payload)
        self.assertEqual(build_citations("item_get", payload, _ctx()), [])

    def test_empty_result_yields_nothing(self):
        payload = self.call("item_search", {"keyword": "不存在的东西zzz"})
        self.assertEqual(payload["total"], 0)
        self.assertEqual(build_citations("item_search", payload, _ctx()), [])

    def test_unknown_tool_yields_nothing(self):
        self.assertEqual(build_citations("generate_chart", {"chart": {}}, _ctx()), [])

    def test_item_get_citation(self):
        adapter = get_adapter()
        item = adapter.consumables[0]
        payload = self.call("item_get", {"sku": item.sku})
        citations = build_citations("item_get", payload, _ctx())

        self.assertEqual(len(citations), 1)
        cite = citations[0]
        self.assertEqual(cite.id, f"item:{item.sku}")
        self.assertEqual(cite.kind, KIND_RECORD)
        self.assertIn(item.brand, cite.label)
        self.assertIn("¥", cite.label)
        self.assertEqual(cite.as_of, DEFAULT_AS_OF)
        self.assertFalse(cite.what_if)

    def test_lot_citation_uses_batch_no(self):
        adapter = get_adapter()
        lot = adapter.lots[0]
        payload = self.call("stock_lots", {"sku": lot.sku})
        citations = build_citations("stock_lots", payload, _ctx())

        self.assertTrue(citations)
        for cite in citations:
            self.assertTrue(cite.id.startswith(f"lot:{lot.sku}/"))
        # id 里必须是真实批号，而不是整型 lot_id
        self.assertIn(f"lot:{lot.sku}/{payload['records'][0]['batch_no']}", [c.id for c in citations])
        self.assertIn("批号", citations[0].label)

    def test_stock_warning_is_computed_with_open_target(self):
        """缺口清单是按 SKU 聚合的，不能标成 record，必须给出打开目标。"""
        payload = self.call("stock_warning")
        self.assertGreater(payload["total"], 0)
        citations = build_citations("stock_warning", payload, _ctx())

        first = citations[0]
        self.assertEqual(first.kind, KIND_COMPUTED)
        self.assertEqual(first.open, "stock_lots")
        self.assertEqual(first.open_args, {"sku": payload["records"][0]["sku"]})

        data = first.to_dict()
        self.assertEqual(data["open"], "stock_lots")
        self.assertIn("可用", data["label"])
        self.assertIn("缺口", data["label"])

    def test_stock_summary_is_query_kind(self):
        payload = self.call("stock_summary")
        citations = build_citations("stock_summary", payload, _ctx())

        self.assertEqual(len(citations), 1)
        self.assertEqual(citations[0].id, "query:stock_summary")
        self.assertEqual(citations[0].kind, KIND_QUERY)
        self.assertIn("货值", citations[0].label)
        # query 型不可点击：不带 open
        self.assertNotIn("open", citations[0].to_dict())

    def test_stock_issue_batch_and_readable_query_label(self):
        """出库既要能追溯到具体批次，聚合行也必须读得懂。"""
        adapter = get_adapter()
        sku = next(
            item.sku
            for item in adapter.consumables
            if sum(
                lot.on_hand for lot in adapter.lots
                if lot.sku == item.sku and lot_state(lot, as_of=DEFAULT_AS_OF)["usable"]
            ) >= 5
        )
        usable = sorted(
            (lot for lot in adapter.lots if lot.sku == sku and lot_state(lot, as_of=DEFAULT_AS_OF)["usable"]),
            key=lambda lot: lot.lot_expiry,
        )
        quantity = usable[0].on_hand + 1  # 强制跨两个批次

        payload = self.call("stock_issue", {"sku": sku, "quantity": quantity})
        citations = build_citations("stock_issue", payload, _ctx())

        batch_cites = [c for c in citations if c.kind == KIND_RECORD]
        query_cites = [c for c in citations if c.kind == KIND_QUERY]
        self.assertEqual(len(batch_cites), len(payload["consumed"]))
        self.assertGreaterEqual(len(batch_cites), 2)

        for cite in batch_cites:
            self.assertTrue(cite.id.startswith(f"lot:{sku}/"))

        self.assertEqual(len(query_cites), 1)
        label = query_cites[0].label
        self.assertEqual(query_cites[0].id, "query:stock_issue")
        self.assertIn(f"扣减 {len(payload['consumed'])} 批", label)
        self.assertIn(f"合计 {quantity} 单位", label)
        self.assertIn(sku, label)

    def test_price_compare_has_query_and_item_ids(self):
        payload = self.call("item_price_compare", {"name_or_cas": "甲醇"})
        citations = build_citations("item_price_compare", payload, _ctx())

        item_ids = [c.id for c in citations if c.kind == KIND_RECORD]
        query_ids = [c.id for c in citations if c.kind == KIND_QUERY]
        self.assertEqual(len(item_ids), payload["count"])
        self.assertTrue(all(i.startswith("item:") for i in item_ids))
        self.assertEqual(len(query_ids), 1)
        self.assertTrue(query_ids[0].startswith("query:price_compare:"))
        self.assertIn(payload["matched_name"], query_ids[0])

    def test_order_line_citation_uses_line_no(self):
        payload = self.call("order_search_lines", {})
        self.assertGreater(payload["total"], 0)
        record = payload["records"][0]
        self.assertIn("line_no", record, "适配层未返回 line_no，行级引用无从生成")

        citations = build_citations("order_search_lines", payload, _ctx())
        self.assertEqual(
            citations[0].id, f"order:{record['order_no']}#line:{record['line_no']}"
        )
        self.assertIn(f"第{record['line_no']}行", citations[0].label)
        self.assertIn(record["sku"], citations[0].label)

    def test_order_citation(self):
        payload = self.call("order_page", {"size": 1})
        citations = build_citations("order_page", payload, _ctx())

        self.assertTrue(citations)
        self.assertEqual(citations[0].id, f"order:{payload['records'][0]['order_no']}")
        self.assertIn(payload["records"][0]["status_label"], citations[0].label)

    def test_what_if_propagates(self):
        payload = self.call("stock_summary")
        citations = build_citations("stock_summary", payload, _ctx(what_if=True))
        self.assertTrue(citations[0].what_if)

    def test_ids_are_stable_across_calls(self):
        """同一记录反复查询，id 必须一致——否则脚注去重与回溯都失效。"""
        first = build_citations("item_page", self.call("item_page", {"size": 3}), _ctx())
        second = build_citations("item_page", self.call("item_page", {"size": 3}), _ctx())
        self.assertEqual([c.id for c in first], [c.id for c in second])

    def test_citation_carries_target_for_detail_lookup(self):
        """target 是详情接口的取数参数；缺失就只能回头解析 id 字符串。"""
        adapter = get_adapter()
        lot = adapter.lots[0]
        payload = self.call("stock_lots", {"sku": lot.sku})
        citation = build_citations("stock_lots", payload, _ctx())[0]

        self.assertEqual(
            citation.target,
            {"sku": lot.sku, "batch_no": payload["records"][0]["batch_no"]},
        )
        self.assertIn("target", citation.to_dict())

    def test_order_line_target_carries_sku_for_drift_check(self):
        payload = self.call("order_search_lines", {})
        record = payload["records"][0]
        citation = build_citations("order_search_lines", payload, _ctx())[0]

        self.assertEqual(citation.target["line_no"], record["line_no"])
        self.assertEqual(citation.target["sku"], record["sku"])
        self.assertEqual(citation.target["order_no"], record["order_no"])

    def test_query_citation_has_no_target(self):
        """聚合引用没有单条记录可取，带 target 会诱导前端去请求。"""
        citation = build_citations("stock_summary", self.call("stock_summary"), _ctx())[0]
        self.assertEqual(citation.target, {})
        self.assertNotIn("target", citation.to_dict())


class CitationMiddlewareTests(unittest.TestCase):
    """中间件的注入、登记与降级。"""

    def setUp(self):
        factory.reset_adapter()
        self.adapter = MockAdapter()
        factory.set_adapter(self.adapter)
        self.registry = CitationRegistry()
        self.middleware = CitationMiddleware(registry=self.registry)

    def _invoke(self, tool_name: str, payload: dict, *, status: str = "success",
                thread_id: str = "t-1", suffix: str = "") -> ToolMessage:
        content = json.dumps(payload, ensure_ascii=False, indent=2) + suffix

        async def handler(_request):
            return ToolMessage(
                content=content, tool_call_id="call-1", name=tool_name, status=status
            )

        return run(
            self.middleware.awrap_tool_call(
                _Request(tool_name, thread_id=thread_id), handler
            )
        )

    def test_injects_citations_and_registers(self):
        payload = {"sku": "R0103", "name": "甲醇", "lot_count": 1,
                   "usable_on_hand": 5, "as_of": DEFAULT_AS_OF,
                   "records": [{"sku": "R0103", "name": "甲醇", "batch_no": "B001",
                                "on_hand": 5, "lot_expiry": "2027-01-01",
                                "days_to_expiry": 90, "state": "normal",
                                "state_label": "正常", "usable": True}]}

        result = self._invoke("stock_lots", payload)
        data = json.loads(result.content)

        self.assertIn("citations", data)
        self.assertEqual(data["citations"][0]["id"], "lot:R0103/B001")
        self.assertEqual(data["citations"][0]["kind"], KIND_RECORD)
        self.assertIn("lot:R0103/B001", self.registry.session_ids("t-1"))

    def test_keeps_trailing_rule_notice(self):
        """业务规则 warn 会在 JSON 后追加文本，打标不能因此失效。"""
        payload = {"order_no": "PO0046", "supplier_name": "阿拉丁",
                   "total_amount": 100.0, "status": "pending",
                   "status_label": "待审批", "lines": []}
        result = self._invoke("order_create", payload, suffix="\n\n【业务规则提示】\n- [x] 重复采购")

        self.assertIn("【业务规则提示】", result.content)
        head = result.content.split("【业务规则提示】")[0]
        data = json.loads(head)
        self.assertEqual(data["citations"][0]["id"], "order:PO0046")

    def test_error_status_untouched(self):
        payload = {"sku": "R0103", "batch_no": "B001"}
        result = self._invoke("stock_lots", payload, status="error")
        self.assertNotIn("citations", json.loads(result.content))

    def test_error_payload_untouched(self):
        result = self._invoke("item_get", {"error": "未找到物料"})
        self.assertNotIn("citations", json.loads(result.content))

    def test_empty_result_untouched(self):
        result = self._invoke("item_search", {"total": 0, "records": []})
        self.assertNotIn("citations", json.loads(result.content))

    def test_non_json_content_untouched(self):
        async def handler(_request):
            return ToolMessage(content="纯文本，不是 JSON", tool_call_id="c", name="stock_lots")

        result = run(self.middleware.awrap_tool_call(_Request("stock_lots"), handler))
        self.assertEqual(result.content, "纯文本，不是 JSON")

    def test_unknown_tool_untouched(self):
        result = self._invoke("generate_chart", {"chart_url": "x"})
        self.assertNotIn("citations", json.loads(result.content))

    def test_what_if_flagged_when_payload_as_of_differs(self):
        payload = {"total_sku": 1, "total_lots": 1, "total_on_hand": 1,
                   "warning_count": 0, "expiring_count": 0, "expired_count": 0,
                   "total_value": 1.0, "as_of": "2030-01-01"}
        data = json.loads(self._invoke("stock_summary", payload).content)
        self.assertTrue(data["citations"][0]["what_if"])
        self.assertEqual(data["citations"][0]["as_of"], "2030-01-01")

    def test_registry_isolated_per_thread(self):
        payload = {"sku": "R0103", "name": "甲醇", "lot_count": 0,
                   "usable_on_hand": 0, "as_of": DEFAULT_AS_OF,
                   "records": [{"sku": "R0103", "name": "甲醇", "batch_no": "B009",
                                "on_hand": 1, "days_to_expiry": 10,
                                "state": "expiring", "state_label": "临期", "usable": True}]}
        self._invoke("stock_lots", payload, thread_id="t-a")
        self.assertIn("lot:R0103/B009", self.registry.session_ids("t-a"))
        self.assertEqual(self.registry.session_ids("t-b"), set())


class SubagentCitationWiringTests(unittest.TestCase):
    """子 Agent 必须与主 Agent 共用同一套打标能力。"""

    def test_subagent_specs_carry_citation_middleware_and_guide(self):
        from src.agent.memory.prompts import CITATION_GUIDE
        from src.agent.subagents.loader import resolve_subagent_tools

        configs = [{
            "name": "stub-analyst",
            "description": "测试用",
            "system_prompt": "你是分析助手。",
            "tools": ["item_search"],
        }]

        class _Tool:
            def __init__(self, name):
                self.name = name

        specs = resolve_subagent_tools(configs, [_Tool("item_search")])
        self.assertTrue(specs)
        spec = specs[0]
        self.assertEqual([m.name for m in spec["middleware"]], ["citations"])
        self.assertIn(CITATION_GUIDE, spec["system_prompt"])


class TruncationTests(unittest.TestCase):
    """引用被截断时必须可发现，否则引用条数与聚合数字对不上。"""

    def setUp(self):
        factory.reset_adapter()
        self.registry = CitationRegistry()
        self.middleware = CitationMiddleware(registry=self.registry)
        from src.mcp_server.server_main import mcp

        self.mcp = mcp

    def _call_through(self, name: str, args: dict) -> dict:
        async def handler(_request):
            res = await self.mcp.call_tool(name, args)
            return ToolMessage(content=res.content[0].text, tool_call_id="c1", name=name)

        out = run(self.middleware.awrap_tool_call(_Request(name, args), handler))
        return json.loads(out.content.split("【业务规则提示】")[0])

    def test_truncation_is_discoverable(self):
        data = self._call_through("stock_expiring", {"days": 30})

        self.assertGreater(data["total"], 50, "样本不足以触发截断，该断言失去意义")
        self.assertEqual(len(data["citations"]), 50)
        self.assertEqual(data["citations_truncated"]["returned"], 50)
        # available 必须等于工具给出的全量，读者据此判断引用没覆盖全
        self.assertEqual(data["citations_truncated"]["available"], data["total"])

    def test_no_truncation_field_when_complete(self):
        data = self._call_through("stock_summary", {})
        self.assertNotIn("citations_truncated", data)
        self.assertTrue(data["citations"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
