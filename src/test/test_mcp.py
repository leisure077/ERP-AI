"""
MCP Server 连接测试

验证 MCP Server 是否正常运行、25 个工具是否可调用。
这是一个手工联调脚本，不是 unittest：需要先启动 MCP Server。

    python -m src.mcp_server.server_main     # 另开终端
    python -m src.test.test_mcp
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.env_utils import load_env

load_env()

# 期望的工具分组，用于检查注册是否完整
EXPECTED_GROUPS = {
    "supplier": 5,
    "item": 6,
    "stock": 7,
    "order": 7,
}


async def test_mcp_connection():
    """测试 MCP Server 连接和工具调用。"""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    # 与 src/agent/config.py 的默认值保持一致：绑回环后 localhost 可能被解析成 ::1。
    mcp_url = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:9000")
    print(f"[1] 连接 MCP Server: {mcp_url}/sse")

    client = MultiServerMCPClient({"erp": {"url": f"{mcp_url}/sse", "transport": "sse"}})

    try:
        tools = await client.get_tools()
        print(f"[2] 获取到 {len(tools)} 个工具")

        for prefix, expected in EXPECTED_GROUPS.items():
            got = [t.name for t in tools if t.name.startswith(f"{prefix}_")]
            flag = "✓" if len(got) == expected else "⚠"
            print(f"    {flag} {prefix}_*  {len(got)}/{expected}")

        cases = [
            ("supplier_search", {"keyword": "阿拉丁", "limit": 3}),
            ("item_price_compare", {"name_or_cas": "甲醇"}),
            ("stock_warning", {}),
            ("stock_expiring", {"days": 30}),
            ("item_page", {"current": 1, "size": 3}),
        ]

        for name, args in cases:
            tool = next((t for t in tools if t.name == name), None)
            print(f"\n[3] 测试 {name} ...")
            if not tool:
                print("    ⚠ 工具未找到")
                continue
            try:
                result = await tool.ainvoke(args)
                print(f"    结果: {str(result)[:180]}")
            except Exception as exc:  # 联调脚本，打印比抛栈更有用
                print(f"    ✗ 调用失败: {exc}")

        print("\n✓ MCP 测试完成")

    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(test_mcp_connection())
