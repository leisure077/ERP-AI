"""
MCP Server 配置模块
ERP 后端地址 + MCP 监听配置
"""
import os
from dotenv import load_dotenv

# 加载项目根目录 .env # 加载项目根目录 .env（MCP Server 独立运行，需要自己加载）
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '..', '.env'))

# 上游 ERP 地址。切换 Adapter 后指向 ERPNext 站点。
ERP_BASE_URL = os.getenv("ERP_BASE_URL", "http://localhost:8081")

# 上游实现选择：mock（默认，固定种子数据）| erpnext（真实站点）
ERP_ADAPTER = os.getenv("ERP_ADAPTER", "mock").strip().lower()

# ERPNext token 认证凭据。仅 ERP_ADAPTER=erpnext 时需要，不要提交 Git。
ERP_API_KEY = os.getenv("ERP_API_KEY", "")
ERP_API_SECRET = os.getenv("ERP_API_SECRET", "")

# MCP Server 监听配置
MCP_HOST = os.getenv("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.getenv("MCP_PORT", "9000"))

# HTTP 客户端配置
HTTP_TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "30"))
HTTP_MAX_CONNECTIONS = int(os.getenv("HTTP_MAX_CONNECTIONS", "20"))
