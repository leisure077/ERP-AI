"""
中间件：业务规则前置校验。

在工具真正执行前跑一遍适用于该工具的规则：
    block —— 直接拦截，返回错误消息给模型，工具不执行
    warn  —— 放行，并在工具结果后追加提示

为什么放在 MCP 工具层之上而不是工具内部
--------------------------------------
工具是"手"，负责取数与写数；业务策略是会变的（危化资质要求、安全库存口径、
审批分级）。把它们混在工具里，会导致每次调整策略都要改工具签名与测试。
这里用中间件承载策略，工具保持无状态、可单独测试。

为什么不用 HITL 替代
--------------------
HITL 是"让人来决定"，覆盖的是金额与不可逆操作；本中间件是"规则直接判定"，
覆盖的是**没有判断空间**的硬约束（无资质就是不能买）。两者互补：
规则先自动拦掉明确违规，剩下的才轮到人审。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from ..business_rules import BusinessRuleEngine, Violation
from ..log_utils import middleware_logger

BLOCK_PREFIX = "【业务规则拦截】本次工具调用未执行。"
WARN_PREFIX = "【业务规则提示】"


def _format(violations: List[Violation]) -> str:
    return "\n".join(f"- [{v.rule_id}] {v.message}" for v in violations)


def _run_sync(coro):
    """在同步钩子里执行异步逻辑。

    正常情况下 Agent 走 ainvoke/astream，用的是 awrap_tool_call。
    同步路径只在测试或同步调用时出现；若此时已有事件循环，就换到独立线程执行，
    避免 "This event loop is already running" 死锁。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class BusinessRulesMiddleware(AgentMiddleware):
    """工具调用前的业务规则校验。"""

    name = "business_rules"

    def __init__(self, engine: Optional[BusinessRuleEngine] = None):
        self.engine = engine if engine is not None else BusinessRuleEngine.from_config()

    # -- 内部 ---------------------------------------------------------

    @staticmethod
    def _tool_name(request: Any) -> str:
        tool_call = getattr(request, "tool_call", None) or {}
        name = tool_call.get("name")
        if name:
            return str(name)
        tool = getattr(request, "tool", None)
        return str(getattr(tool, "name", "") or "")

    @staticmethod
    def _tool_args(request: Any) -> Dict[str, Any]:
        tool_call = getattr(request, "tool_call", None) or {}
        args = tool_call.get("args")
        return args if isinstance(args, dict) else {}

    @staticmethod
    def _blocked_message(request: Any, blocked: List[Violation]) -> ToolMessage:
        tool_call = getattr(request, "tool_call", None) or {}
        content = f"{BLOCK_PREFIX}\n{_format(blocked)}\n请按上述要求调整后重试；若无法满足，请如实告知用户原因。"
        return ToolMessage(
            content=content,
            tool_call_id=str(tool_call.get("id") or ""),
            name=tool_call.get("name"),
            status="error",
        )

    @staticmethod
    def _append_warnings(result: Any, warnings: List[Violation]) -> Any:
        # Command 表示中断（例如等待人工审批），此时不注入文本
        if not isinstance(result, ToolMessage):
            return result

        suffix = f"\n\n{WARN_PREFIX}\n{_format(warnings)}"
        content = result.content
        if isinstance(content, str):
            content = content + suffix
        elif isinstance(content, list):
            content = [*content, {"type": "text", "text": suffix}]
        else:
            return result

        return ToolMessage(
            content=content,
            tool_call_id=result.tool_call_id,
            name=result.name,
            status=result.status,
        )

    async def _guard(self, request: Any, handler) -> Any:
        name = self._tool_name(request)
        if not self.engine.active_rule_ids(name):
            return await handler(request)

        violations = await self.engine.evaluate(name, self._tool_args(request))
        blocked = self.engine.blocking(violations)
        if blocked:
            middleware_logger.info(
                f"Business rules blocked {name}: {[v.rule_id for v in blocked]}"
            )
            return self._blocked_message(request, blocked)

        result = await handler(request)
        warnings = self.engine.warnings(violations)
        if warnings:
            middleware_logger.info(
                f"Business rules warned {name}: {[v.rule_id for v in warnings]}"
            )
            return self._append_warnings(result, warnings)
        return result

    # -- 框架钩子 -----------------------------------------------------

    def wrap_tool_call(self, request, handler):
        return _run_sync(self._guard(request, handler))

    async def awrap_tool_call(self, request, handler):
        return await self._guard(request, handler)
