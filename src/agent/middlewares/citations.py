"""
中间件：工具结果打引用标记（citation）。

为什么在中间件里打，而不是在工具里
----------------------------------
工具是"取数的手"，返回纯 DTO。若让 25 个工具各自决定"这条记录该不该被引用"，
判定口径就会散在 25 处，且每次调整都要改工具签名与测试。
策略集中在 ``agent/citation_policy.py``，本中间件只负责"把策略结果写进工具结果"。

为什么工具结果里要带 citations
------------------------------
模型只能引用它看见过的东西。引用 id 必须在工具返回里出现，模型才有可能写对；
后端事后没有能力把它猜出来（猜出来就等于编造）。

会话级注册表
------------
子 Agent 的工具调用发生在子图内部，其结果不出现在主 Agent 的消息历史里。
若校验时只扫主消息，"子 Agent 引用过的 id"会被误判为编造。
因此打标时即写入按会话隔离的注册表，校验以注册表为准（见 docs/CITATION.md ③）。
注册表是进程内的：跨进程失效由 ④ 第 2 层的"跨会话"分支处理，不在这里兜。
"""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from ..citation_policy import (
    Citation,
    CitationContext,
    build_citations_detail,
)
from ..log_utils import middleware_logger
from ...mcp_server.adapters import get_adapter
from ...mcp_server.adapters.efficacy import resolve_as_of

GLOBAL_THREAD = "__global__"

# 单会话最多记住多少条 citation。注册表只用于校验，不用于渲染；
# 超出后按写入顺序淘汰最旧的，避免长会话内存无限增长。
MAX_TRACKED_PER_SESSION = 2000


class CitationRegistry:
    """会话级 citation 注册表：记录本次会话实际发出过哪些 id。"""

    def __init__(self) -> None:
        self._by_thread: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def record(self, thread_id: str, citations: List[Citation]) -> None:
        bucket = self._by_thread.setdefault(thread_id, {})
        for citation in citations:
            item = citation.to_dict()
            # 同一 id 重复出现时用最新一次覆盖：label 里的可用量/状态会变，
            # 校验只关心"这个 id 是否真的发出过"，取最新更贴近用户看到的最后状态。
            bucket[citation.id] = item
        overflow = len(bucket) - MAX_TRACKED_PER_SESSION
        if overflow > 0:
            for key in list(bucket)[:overflow]:
                del bucket[key]

    def session_ids(self, thread_id: str) -> Set[str]:
        return set(self._by_thread.get(thread_id, {}))

    def lookup(self, thread_id: str, citation_id: str) -> Optional[Dict[str, Any]]:
        return self._by_thread.get(thread_id, {}).get(citation_id)

    def clear(self, thread_id: Optional[str] = None) -> None:
        if thread_id is None:
            self._by_thread.clear()
        else:
            self._by_thread.pop(thread_id, None)


# 进程内单例：主 Agent 与子 Agent 必须写进同一张表，否则互相看不见。
SHARED_REGISTRY = CitationRegistry()


def _run_sync(coro):
    """同步钩子里执行异步逻辑，避免与已有事件循环冲突。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _thread_id(request: Any) -> str:
    runtime = getattr(request, "runtime", None)
    config = getattr(runtime, "config", None) or {}
    try:
        return str(config.get("configurable", {}).get("thread_id") or GLOBAL_THREAD)
    except AttributeError:
        return GLOBAL_THREAD


def _text_of(content: Any) -> Optional[str]:
    """取出 ToolMessage 里的文本载荷。

    MCP 工具返回的是 JSON 字符串；部分框架路径会包成 content blocks 列表，
    这里统一成字符串，非文本内容返回 None。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            block.get("text")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(t for t in texts if t) or None
    return None


class CitationMiddleware(AgentMiddleware):
    """给工具结果注入 citations 数组，并登记到会话注册表。"""

    name = "citations"

    def __init__(self, registry: Optional[CitationRegistry] = None):
        self.registry = registry if registry is not None else SHARED_REGISTRY

    # -- 内部 ---------------------------------------------------------

    @staticmethod
    def _tool_name(request: Any) -> str:
        tool_call = getattr(request, "tool_call", None) or {}
        name = tool_call.get("name")
        if name:
            return str(name)
        return str(getattr(getattr(request, "tool", None), "name", "") or "")

    @staticmethod
    def _current_as_of() -> str:
        adapter = get_adapter()
        return resolve_as_of(getattr(adapter, "as_of", None)).isoformat()

    def _tag(self, request: Any, result: Any) -> Any:
        # Command 表示中断（例如等待审批），没有工具结果可打标
        if not isinstance(result, ToolMessage):
            return result
        if getattr(result, "status", None) == "error":
            return result

        text = _text_of(result.content)
        if not text:
            return result

        # 只解析开头的 JSON 对象，保留其后的文本尾巴。
        # 业务规则中间件在 warn 时会往工具结果后追加"【业务规则提示】…"，
        # 若用 json.loads 整体解析会失败，导致 warn 场景下 citation 全部丢失。
        # 用 raw_decode 取首个对象 + 原样保留尾部，与中间件顺序解耦。
        start = len(text) - len(text.lstrip())
        try:
            payload, end = json.JSONDecoder().raw_decode(text, start)
        except (TypeError, ValueError):
            return result
        if not isinstance(payload, dict):
            return result
        trailing = text[end:]

        current_as_of = self._current_as_of()
        # 工具自带 as_of 时以它为准：那是该次查询实际使用的基准日。
        # 与当前基准日不同即说明是"假设时点"推演，标记出来供前端区分。
        payload_as_of = payload.get("as_of")
        if isinstance(payload_as_of, str) and payload_as_of:
            as_of = payload_as_of
            what_if = payload_as_of != current_as_of
        else:
            as_of = current_as_of
            what_if = False

        ctx = CitationContext(as_of=as_of, what_if=what_if)
        citations, available = build_citations_detail(
            self._tool_name(request), payload, ctx
        )
        if not citations:
            return result

        payload["citations"] = [c.to_dict() for c in citations]
        # 截断必须可发现：否则模型只引用前 50 条，而聚合数字是全量，
        # 读者会以为数据对不上。只在真的截断时出现，避免每条结果都带噪音。
        if available > len(citations):
            payload["citations_truncated"] = {
                "returned": len(citations),
                "available": available,
            }
        self.registry.record(_thread_id(request), citations)
        middleware_logger.info(
            f"Citations tagged for {self._tool_name(request)}: {len(citations)}"
        )

        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, indent=2) + trailing,
            tool_call_id=result.tool_call_id,
            name=result.name,
            status=result.status,
        )

    async def _guard(self, request: Any, handler) -> Any:
        result = await handler(request)
        try:
            return self._tag(request, result)
        except Exception as exc:  # 打标失败不得影响工具结果本身
            middleware_logger.warning(f"Citation tagging failed: {exc}")
            return result

    # -- 框架钩子 -----------------------------------------------------

    def wrap_tool_call(self, request, handler):
        return _run_sync(self._guard(request, handler))

    async def awrap_tool_call(self, request, handler):
        return await self._guard(request, handler)
