"""
Adapter 工厂 —— 按配置选择上游实现。

上层代码只依赖 ErpAdapter 抽象接口，通过这个工厂拿到具体实现。
从 mock 切到 erpnext 只需要在 .env 里改一行，不需要改动任何工具、
提示词或 Agent 代码 —— 这正是防腐层想要的效果。
"""
from __future__ import annotations

from typing import Optional

from .base import ErpAdapter

_adapter: Optional[ErpAdapter] = None


def get_adapter(force: bool = False) -> ErpAdapter:
    """获取 Adapter 单例。

    Args:
        force: 强制重建。测试与热重载场景下使用。

    Raises:
        ValueError: 配置了未知的实现名，或缺省 ERPNext 凭据。
    """
    global _adapter
    if _adapter is not None and not force:
        return _adapter

    # 局部导入，避免 mock 模式也依赖 httpx 等 erpnext 侧依赖
    from ..server_config import ERP_ADAPTER, ERP_API_KEY, ERP_API_SECRET, ERP_BASE_URL

    if ERP_ADAPTER == "mock":
        from .mock_adapter import MockAdapter

        _adapter = MockAdapter()
    elif ERP_ADAPTER == "erpnext":
        if not ERP_API_KEY or not ERP_API_SECRET:
            raise ValueError(
                "ERP_ADAPTER=erpnext 需要提供 ERP_API_KEY 与 ERP_API_SECRET，"
                "请在项目根目录 .env 中配置（不要提交到 Git）。"
            )
        from .erpnext_adapter import ERPNextAdapter

        _adapter = ERPNextAdapter(
            base_url=ERP_BASE_URL, api_key=ERP_API_KEY, api_secret=ERP_API_SECRET
        )
    else:
        raise ValueError(f"未知的 ERP_ADAPTER: {ERP_ADAPTER}，可选值为 mock / erpnext")

    return _adapter


def reset_adapter() -> None:
    """清空单例，下次 get_adapter() 重新构建。"""
    global _adapter
    _adapter = None


def set_adapter(adapter: ErpAdapter) -> None:
    """注入指定实现，绕过环境变量。

    这是评测与测试的正式接缝：业务评测需要把工具层接到固定数据的夹具上，
    而工具层是通过 get_adapter() 取实现的。直接改 _adapter 也能达到目的，
    但那是私有变量，改名就会静默失效；这里给出一个明确支持的入口。

    生产代码不要调用它。
    """
    global _adapter
    _adapter = adapter
