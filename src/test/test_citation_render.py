"""
引用渲染与持久化测试（Commit B）。

三层：
1. 解析与编号 —— 纯函数，锁住"每条消息独立从 1 开始、重复 id 复用序号"；
2. 无效引用 —— 本轮只区分"注册表里有 / 没有"，不写查不到数据的分支；
3. 持久化 —— 引用随消息落库、历史加载仍能渲染、老消息不崩。
"""
from __future__ import annotations

import asyncio
import unittest

from src.agent.citation_render import (
    MESSAGE_UNKNOWN,
    REASON_UNKNOWN,
    RenderedAnswer,
    citations_of,
    extract_ids,
    normalize_history_message,
    render_answer,
)
from src.agent.middlewares.citations import (
    CitationMiddleware,
    CitationRegistry,
)
from src.mcp_server.adapters import factory
from src.mcp_server.adapters.efficacy import DEFAULT_AS_OF


def run(coro):
    return asyncio.run(coro)


def _registry_with(items: list[tuple[str, dict]]) -> tuple[CitationRegistry, str]:
    """构造一个已记录若干 citation 的注册表。"""
    from src.agent.citation_policy import Citation

    registry = CitationRegistry()
    thread = "t-render"
    for cid, extra in items:
        registry.record(
            thread,
            [
                Citation(
                    id=cid,
                    kind=extra.get("kind", "record"),
                    label=extra.get("label", f"标签 {cid}"),
                    as_of=extra.get("as_of", DEFAULT_AS_OF),
                    what_if=extra.get("what_if", False),
                )
            ],
        )
    return registry, thread


class ExtractIdsTests(unittest.TestCase):
    def test_single_and_multiple(self):
        text = "结论 A [cite: item:R0103]，结论 B [cite: lot:R0103/B1, order:PO0001]。"
        self.assertEqual(
            extract_ids(text), ["item:R0103", "lot:R0103/B1", "order:PO0001"]
        )

    def test_dedupe_keeps_first_order(self):
        text = "[cite: a:1] [cite: b:2] [cite: a:1]"
        self.assertEqual(extract_ids(text), ["a:1", "b:2"])

    def test_chinese_comma_and_backtick(self):
        text = "[cite: `item:R0103`，item:R0104]"
        self.assertEqual(extract_ids(text), ["item:R0103", "item:R0104"])

    def test_empty_and_malformed_ignored(self):
        self.assertEqual(extract_ids("[cite: ]"), [])
        self.assertEqual(extract_ids("没有标记的正文"), [])
        # 未闭合的标记不算
        self.assertEqual(extract_ids("[cite: item:R0103"), [])


class RenderAnswerTests(unittest.TestCase):
    def test_numbering_starts_at_one_and_reuses_index(self):
        registry, thread = _registry_with([("item:R0103", {}), ("item:R0104", {})])
        # R0104 先出现，R0103 出现两次
        text = "甲 [cite: item:R0104] 乙 [cite: item:R0103] 丙 [cite: item:R0103]"
        rendered = render_answer(text, thread, registry=registry)

        self.assertEqual([c["id"] for c in rendered.citations],
                         ["item:R0104", "item:R0103"])
        # 每条消息独立从 1 开始
        self.assertEqual([c["index"] for c in rendered.citations], [1, 2])
        self.assertEqual(rendered.invalid, [])

    def test_numbering_is_per_message_not_per_thread(self):
        """第二次回答的编号仍从 1 开始，不接着上一轮累加。"""
        registry, thread = _registry_with([("item:R0103", {}), ("item:R0104", {})])
        first = render_answer("见 [cite: item:R0103]", thread, registry=registry)
        second = render_answer("再看 [cite: item:R0104]", thread, registry=registry)
        self.assertEqual([c["index"] for c in first.citations], [1])
        self.assertEqual([c["index"] for c in second.citations], [1])

    def test_unknown_id_is_reported_not_dropped(self):
        registry, thread = _registry_with([("item:R0103", {})])
        rendered = render_answer(
            "有据 [cite: item:R0103] 无据 [cite: item:R9999]", thread, registry=registry
        )
        self.assertEqual([c["id"] for c in rendered.citations], ["item:R0103"])
        self.assertEqual(len(rendered.invalid), 1)
        self.assertEqual(rendered.invalid[0]["id"], "item:R9999")
        self.assertEqual(rendered.invalid[0]["reason"], REASON_UNKNOWN)
        self.assertEqual(rendered.invalid[0]["message"], MESSAGE_UNKNOWN)

    def test_empty_registry_marks_unverified_not_fabricated(self):
        """注册表为空（如进程重启后恢复会话）时不能把 id 判成编造。"""
        rendered = render_answer("[cite: item:R0103]", "t-empty", registry=CitationRegistry())
        self.assertFalse(rendered.verified)
        self.assertEqual(rendered.citations, [])
        self.assertEqual(rendered.invalid, [])

    def test_to_dict_fields(self):
        registry, thread = _registry_with([("item:R0103", {"what_if": True})])
        rendered = render_answer("[cite: item:R0103]", thread, registry=registry)
        data = rendered.to_dict()
        self.assertEqual(set(data), {"citations", "invalid_citations", "citation_verified"})
        self.assertTrue(data["citations"][0]["what_if"])
        self.assertEqual(data["citations"][0]["as_of"], DEFAULT_AS_OF)
        self.assertTrue(data["citation_verified"])


class HistoryCompatTests(unittest.TestCase):
    """老消息没有 citations 字段，这是 Commit B 引入的格式变更。"""

    OLD_MESSAGE = {
        "id": "m-old",
        "role": "assistant",
        "content": "旧的回答，没有引用字段",
        "timestamp": "2026-10-01T10:00:00",
    }

    def test_old_message_gets_empty_list_and_keeps_content(self):
        normalized = normalize_history_message(self.OLD_MESSAGE)
        self.assertEqual(normalized["citations"], [])
        self.assertEqual(normalized["content"], self.OLD_MESSAGE["content"])
        self.assertNotIn("citations", self.OLD_MESSAGE, "不得就地修改原始对象")

    def test_citations_of_tolerates_missing_and_bad_types(self):
        self.assertEqual(citations_of(self.OLD_MESSAGE), [])
        self.assertEqual(citations_of({"citations": "oops"}), [])
        self.assertEqual(citations_of(None), [])
        self.assertEqual(citations_of({"citations": [{"index": 1}]}), [{"index": 1}])

    def test_rendered_message_survives_normalization(self):
        registry, thread = _registry_with([("item:R0103", {})])
        rendered = render_answer("[cite: item:R0103]", thread, registry=registry)
        message = {
            "id": "m-new",
            "role": "assistant",
            "content": "新回答 [cite: item:R0103]",
            "citations": rendered.citations,
        }
        self.assertEqual(normalize_history_message(message)["citations"], rendered.citations)


class _FakeUpdateResult:
    def __init__(self, matched=True):
        self.matched_count = 1 if matched else 0
        self.upserted_id = None


class _FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    async def update_one(self, flt, update, upsert=False):
        doc = self.docs.setdefault(flt["thread_id"], {})
        doc.update(update.get("$set", {}))
        return _FakeUpdateResult()

    async def find_one(self, flt, projection=None):
        return self.docs.get(flt["thread_id"])


class _FakeDB:
    def __init__(self):
        self.display_messages = _FakeCollection()


class PersistenceTests(unittest.TestCase):
    """持久化验收：落库 → 历史加载 → 脚注数据仍在。"""

    def setUp(self):
        from src.api_view import agent_loader as loader_module

        self.loader_module = loader_module
        self.fake_db = _FakeDB()
        self._original = loader_module.get_db
        loader_module.get_db = lambda: self.fake_db
        self.loader = loader_module.agent_loader

    def tearDown(self):
        self.loader_module.get_db = self._original

    def test_citations_round_trip(self):
        registry, thread = _registry_with(
            [("lot:R0103/B1", {"label": "甲醇 批号 B1 · 剩余 5 天"}), ("query:stock_summary", {"kind": "query"})]
        )
        rendered = render_answer(
            "共 3 个临期批次 [cite: lot:R0103/B1]，货值见总览 [cite: query:stock_summary]",
            thread,
            registry=registry,
        )
        messages = [{
            "id": "m1",
            "role": "assistant",
            "content": "共 3 个临期批次 [cite: lot:R0103/B1]，货值见总览 [cite: query:stock_summary]",
            "citations": rendered.citations,
            "invalidCitations": rendered.invalid,
            "timestamp": "2026-10-21T10:00:00",
        }]

        run(self.loader.save_display_messages(thread, messages))
        loaded = run(self.loader.get_display_messages(thread))

        self.assertEqual(len(loaded), 1)
        cites = loaded[0]["citations"]
        self.assertEqual([c["id"] for c in cites], ["lot:R0103/B1", "query:stock_summary"])
        self.assertEqual([c["index"] for c in cites], [1, 2])
        self.assertEqual(cites[0]["label"], "甲醇 批号 B1 · 剩余 5 天")
        self.assertEqual(cites[0]["as_of"], DEFAULT_AS_OF)
        self.assertIn("what_if", cites[0])

    def test_old_message_loads_without_error(self):
        thread = "t-legacy"
        run(self.loader.save_display_messages(thread, [HistoryCompatTests.OLD_MESSAGE]))

        loaded = run(self.loader.get_display_messages(thread))

        self.assertEqual(loaded[0]["content"], HistoryCompatTests.OLD_MESSAGE["content"])
        self.assertEqual(loaded[0]["citations"], [])
        # 老消息的引用清单为空 → 前端不渲染脚注区（设计稿 ④ 第 4 层）
        self.assertEqual(len(loaded[0]["citations"]), 0)

    def test_mixed_history_keeps_both_shapes(self):
        thread = "t-mixed"
        run(self.loader.save_display_messages(thread, [
            HistoryCompatTests.OLD_MESSAGE,
            {"id": "m2", "role": "assistant", "content": "新回答",
             "citations": [{"id": "item:R0103", "index": 1, "kind": "record",
                            "label": "甲醇", "as_of": DEFAULT_AS_OF, "what_if": False}]},
        ]))
        loaded = run(self.loader.get_display_messages(thread))
        self.assertEqual(loaded[0]["citations"], [])
        self.assertEqual(loaded[1]["citations"][0]["id"], "item:R0103")


class DoneEventTests(unittest.TestCase):
    """SSE done 事件必须带上引用字段。"""

    def test_done_fields_from_rendered(self):
        from src.api_view.api.chat import _citation_event_fields, sse_event

        registry, thread = _registry_with([("item:R0103", {})])
        rendered = render_answer("[cite: item:R0103] [cite: item:X]", thread, registry=registry)
        fields = _citation_event_fields(rendered)

        payload = {"thread_id": thread, "interrupted": False, **fields}
        text = sse_event("done", payload)
        self.assertTrue(text.startswith("event: done\n"))
        self.assertIn('"citations"', text)
        self.assertIn("item:R0103", text)
        self.assertIn("invalid_citations", text)
        self.assertIn("item:X", text)

    def test_done_fields_when_render_failed(self):
        from src.api_view.api.chat import _citation_event_fields

        fields = _citation_event_fields(None)
        self.assertEqual(fields["citations"], [])
        self.assertEqual(fields["invalid_citations"], [])
        self.assertFalse(fields["citation_verified"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
