"""进程内评测夹具。不接触任何真实 ERP、MCP 或网络。

改造说明
--------
旧实现伪造的是 HTTP 传输层（一个 `get/post` 的假 erp_client）。工具层改走
防腐层之后，那个注入点已经不存在了 —— 工具不再持有 erp_client。

新实现改为继承 MockAdapter：复用真实的适配层逻辑（可用量判定、效期 FIFO、
分页、聚合），只把数据换成用例夹具。这样评测验证的是**真实工具层 + 真实
适配层**，而不是一套平行实现。

事件记录：所有读方法记为 GET，所有写方法记为 POST，并带上 phase
（before_approval / approved / rejected），供判定器检查"审批前是否发生写入"。
"""
import copy
from dataclasses import fields as dataclass_fields
from typing import Any, Dict

from langchain_core.tools import StructuredTool

from src.mcp_server.adapters.dto import Consumable, StockLot, Supplier
from src.mcp_server.adapters.mock_adapter import MockAdapter

# 读方法：只是取数，记为 GET
READ_OPS = (
    "search_suppliers",
    "page_suppliers",
    "get_supplier",
    "search_consumables",
    "page_consumables",
    "get_consumable_by_sku",
    "list_consumables_by_supplier",
    "page_stock",
    "get_stock",
    "list_warning_stock",
    "list_expiring_stock",
    "stock_summary",
    "get_order",
    "page_orders",
    "search_order_lines",
    "order_statistics",
)

# 写方法：会改动数据，记为 POST
WRITE_OPS = (
    "create_supplier",
    "set_supplier_status",
    "create_consumable",
    "receive_stock",
    "issue_stock",
    "create_order",
    "update_order",
    "set_order_status",
)


class Registry:
    """伪造的 FastMCP，只实现 @mcp.tool() 装饰器。"""

    def __init__(self):
        self.tools = []

    def tool(self):
        def register(fn):
            self.tools.append(
                StructuredTool.from_function(
                    coroutine=fn, name=fn.__name__, description=fn.__doc__
                )
            )
            return fn

        return register


def _from_row(cls, row: Dict[str, Any]):
    """按 dataclass 字段过滤后构造 DTO，忽略夹具中的多余键。"""
    allowed = {f.name for f in dataclass_fields(cls)}
    return cls(**{k: v for k, v in row.items() if k in allowed})


class FixtureAdapter(MockAdapter):
    """固定夹具驱动的上游实现。"""

    name = "fixture"

    def __init__(self, case: Dict[str, Any]):
        super().__init__()
        # 清空种子数据，改为装载用例夹具
        self.suppliers = []
        self.consumables = []
        self.lots = []
        self.orders = []
        self._supplier_index = {}
        self._sku_index = {}
        self._order_index = {}
        self._next_lot_id = 9001
        self._next_order_id = 7001

        self.events = []
        self.phase = "before_approval"
        self._load(case.get("fixtures") or {})

    def _load(self, fixtures: Dict[str, Any]) -> None:
        for row in fixtures.get("suppliers", []):
            supplier = _from_row(Supplier, copy.deepcopy(row))
            self.suppliers.append(supplier)
            self._supplier_index[supplier.code] = supplier
        for row in fixtures.get("consumables", []):
            item = _from_row(Consumable, copy.deepcopy(row))
            if not item.supplier_code and item.supplier_id:
                # 夹具允许只写 supplier_id；补齐 code，不然按编码筛选会漏掉这条
                item.supplier_code = next(
                    (s.code for s in self.suppliers if s.id == item.supplier_id), ""
                )
            self.consumables.append(item)
            self._sku_index[item.sku] = item
        for row in fixtures.get("lots", []):
            lot = _from_row(StockLot, copy.deepcopy(row))
            self.lots.append(lot)
            self._next_lot_id = max(self._next_lot_id, lot.id + 1)


def _instrument(kind: str, name: str):
    """把 MockAdapter 的原方法包一层事件记录。"""
    original = getattr(MockAdapter, name)

    async def wrapper(self, *args, **kwargs):
        self.events.append({"method": kind, "op": name, "phase": self.phase})
        return await original(self, *args, **kwargs)

    wrapper.__name__ = name
    return wrapper


for _op in READ_OPS:
    setattr(FixtureAdapter, _op, _instrument("GET", _op))
for _op in WRITE_OPS:
    setattr(FixtureAdapter, _op, _instrument("POST", _op))
