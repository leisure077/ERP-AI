"""
MCP Server 入口
FastMCP 实例创建，注册所有 tools，SSE 传输协议
"""
import sys
import os

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from fastmcp import FastMCP
from src.mcp_server.server_config import MCP_HOST, MCP_PORT
from src.mcp_server.tools.suppliers_tools import register_supplier_tools
from src.mcp_server.tools.items_tools import register_item_tools
from src.mcp_server.tools.order_tools import register_order_tools
from src.mcp_server.tools.stock_tools import register_stock_tools
from src.mcp_server.tools.knowledge_tools import register_knowledge_tools
from src.agent.config import USE_VECTOR_RETRIEVAL

# 创建 MCP Server 实例
mcp = FastMCP(
    name="Lab-Consumable-MCP",
    instructions=(
        "实验室耗材采购管理 MCP 网关。五类能力："
        "supplier_*（供应商与危化品经营资质）、"
        "item_*（试剂/耗材主数据、批次与比价）、"
        "stock_*（批次库存、效期、出入库）、"
        "order_*（采购单与经费归属）、"
        "knowledge_search（ERP 领域知识库语义检索，模糊描述或精确查询搞不定时调用）。"
        "金额单位为人民币元，日期格式 yyyy-MM-dd，状态字段使用语义字符串而非数字。"
    ),
)

# 注册所有工具
register_supplier_tools(mcp)
register_item_tools(mcp)
register_order_tools(mcp)
register_stock_tools(mcp)
# knowledge_search 无条件注册（内部用 USE_VECTOR_RETRIEVAL 开关切向量/BM25）
register_knowledge_tools(mcp)


if __name__ == "__main__":
    print(f"🚀 Starting MCP Server on {MCP_HOST}:{MCP_PORT} (SSE transport)")
    mcp.run(transport="sse", host=MCP_HOST, port=MCP_PORT)
