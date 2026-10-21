"""
MCP 工具分组 Bean。

将 MCP 工具按用途分给两个子Agent：analyst_tools（只读分析）与 order_tools（采购单写入）。

匹配规则见 subagents/loader.py：精确名 > 分组前缀 > 子串兜底。这里的模式
全部写成精确工具名，避免 order_ / item_ 这类前缀把不该给的工具也匹配进去
（子串兜底存在权限误匹配风险，见 README 的已知限制）。

权限原则：库存出入库（stock_receive / stock_issue）不分配给任何子Agent，
只由主 Agent 直接调用，避免子Agent 在委派链路中静默改动库存台账。
"""
from typing import List

from langchain_core.tools import BaseTool

# 分析子Agent：全部只读
ANALYST_TOOL_PATTERNS = [
    # 供应商
    "supplier_search",
    "supplier_page",
    "supplier_get",
    # 物料主数据
    "item_search",
    "item_page",
    "item_get",
    "item_by_supplier",
    "item_price_compare",
    # 批次库存（只读）
    "stock_warning",
    "stock_page",
    "stock_summary",
    "stock_lots",
    "stock_expiring",
    # 采购单（只读）
    "order_search_lines",
    "order_statistics",
    "order_page",
    "order_get",
    # 通用
    "generate_chart",
    "web_search",
]

# 采购单子Agent：采购单写入 + 必要的主数据查询
ORDER_TOOL_PATTERNS = [
    "order_create",
    "order_update",
    "order_set_status",
    "order_get",
    "order_page",
    "request_order_info",
    "item_get",
    "item_search",
    "supplier_search",
    "supplier_get",
]


def classify_tools(all_tools: List[BaseTool]) -> dict:
    """将工具按用途分类"""
    tool_map = {t.name: t for t in all_tools}

    analyst_tools = []
    order_tools = []

    for pattern in ANALYST_TOOL_PATTERNS:
        for name, tool in tool_map.items():
            if pattern in name and tool not in analyst_tools:
                analyst_tools.append(tool)

    for pattern in ORDER_TOOL_PATTERNS:
        for name, tool in tool_map.items():
            if pattern in name and tool not in order_tools:
                order_tools.append(tool)

    return {
        "analyst_tools": analyst_tools,
        "order_tools": order_tools,
        "all_tools": all_tools,
    }
