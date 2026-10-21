"""
上游 ERP 防腐层。

对外只暴露 get_adapter() 与领域模型，调用方不应直接 import 具体实现类。
"""
from .base import ErpAdapter
from .dto import (
    Consumable,
    HazardClass,
    OrderLine,
    OrderStatus,
    Page,
    PurchaseOrder,
    StockLot,
    StockSummary,
    Storage,
    Supplier,
    SupplierStatus,
)
from .efficacy import DEFAULT_AS_OF, EXPIRING_WINDOW_DAYS, lot_state
from .factory import get_adapter, reset_adapter, set_adapter

__all__ = [
    "ErpAdapter",
    "get_adapter",
    "reset_adapter",
    "set_adapter",
    "Consumable",
    "Supplier",
    "StockLot",
    "PurchaseOrder",
    "OrderLine",
    "Page",
    "StockSummary",
    "Storage",
    "HazardClass",
    "OrderStatus",
    "SupplierStatus",
    "lot_state",
    "DEFAULT_AS_OF",
    "EXPIRING_WINDOW_DAYS",
]
