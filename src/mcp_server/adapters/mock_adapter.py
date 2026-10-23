"""
MockAdapter —— 基于固定种子数据的内存实现。

用途：在没有真实 ERP 的情况下让整条 Agent 链路可运行、可评测。
数据由 seed_data.build_dataset() 确定性生成，因此每次重启后数据一致，
评测结果可复现。

写操作（创建采购单、出入库）只修改内存副本，进程重启即还原。
这对演示与回归测试是优点，不是缺陷 —— 但需要持久化的场景请切换到
ERPNextAdapter。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from typing import Any, Dict, List, Optional

from .base import ErpAdapter
from .dto import (
    Consumable,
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
from .efficacy import DEFAULT_AS_OF, is_expiring_soon, lot_state, resolve_as_of
from .seed_data import build_dataset

# 未指定有效期时的默认效期天数
DEFAULT_SHELF_LIFE_DAYS = 365


class MockAdapter(ErpAdapter):
    """内存版上游 ERP。"""

    name = "mock"

    def __init__(self) -> None:
        self.as_of: str = DEFAULT_AS_OF
        data = build_dataset()
        self.suppliers: List[Supplier] = data["suppliers"]
        self.consumables: List[Consumable] = data["consumables"]
        self.lots: List[StockLot] = data["lots"]
        self.orders: List[PurchaseOrder] = data["orders"]
        self._next_order_id: int = data["next_order_id"]
        self._next_lot_id: int = max(lot.id for lot in self.lots) + 1

        # 主索引一律用自然键：code / sku。整型 id 只作为展示字段保留，
        # 不再有任何查询路径依赖它 —— 否则换上游系统或换派生算法就会断。
        self._supplier_index = {s.code: s for s in self.suppliers}
        self._sku_index = {c.sku: c for c in self.consumables}
        self._order_index = {o.order_no: o for o in self.orders}

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    @staticmethod
    def _paginate(items: List[Any], current: int, size: int) -> Page:
        current = max(1, current)
        size = max(1, size)
        start = (current - 1) * size
        return Page(records=items[start : start + size], total=len(items), current=current, size=size)

    def _resolve_as_of(self, as_of: Optional[str]) -> str:
        return as_of or self.as_of

    def _usable_on_hand(self, sku: str, as_of: Optional[str]) -> int:
        """某 SKU 的可用总量：只累计 usable 批次。

        这里刻意排除已过期与开瓶超期的批次 —— 账面库存不等于可用库存，
        这是实验室耗材与原项目通用零部件库存最重要的差别。
        """
        return sum(
            lot.on_hand
            for lot in self.lots
            if lot.sku == sku and lot_state(lot, as_of=self._resolve_as_of(as_of))["usable"]
        )

    def _match_consumable(self, item: Consumable, keyword: str) -> bool:
        needle = (keyword or "").strip().lower()
        if not needle:
            return True
        haystack = " ".join(
            [item.name, item.sku, item.catalog_no, item.cas_no or "", item.brand, item.category]
        ).lower()
        return needle in haystack

    # ------------------------------------------------------------------
    # 供应商
    # ------------------------------------------------------------------

    async def search_suppliers(self, keyword: str, limit: int = 20) -> List[Supplier]:
        needle = (keyword or "").strip().lower()
        if not needle:
            return self.suppliers[:limit]
        hits = [
            s
            for s in self.suppliers
            if needle in s.name.lower()
            or needle in s.code.lower()
            or any(needle in b.lower() for b in s.authorized_brands)
        ]
        return hits[:limit]

    async def page_suppliers(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        status: Optional[str] = None,
        credit_rating: Optional[str] = None,
    ) -> Page:
        items = list(self.suppliers)
        if name:
            needle = name.strip().lower()
            items = [s for s in items if needle in s.name.lower()]
        if status:
            items = [s for s in items if s.status == status]
        if credit_rating:
            items = [s for s in items if (s.credit_rating or "").upper() == credit_rating.upper()]
        return self._paginate(items, current, size)

    async def get_supplier(self, supplier_code: str) -> Optional[Supplier]:
        return self._supplier_index.get((supplier_code or "").strip().upper())

    async def create_supplier(self, payload: Dict[str, Any]) -> Supplier:
        new_id = max(s.id for s in self.suppliers) + 1
        supplier = Supplier(
            id=new_id,
            code=payload.get("code") or f"SUP{new_id:03d}",
            name=payload["name"],
            contact=payload.get("contact"),
            phone=payload.get("phone"),
            email=payload.get("email"),
            address=payload.get("address"),
            credit_rating=payload.get("credit_rating"),
            status=payload.get("status") or SupplierStatus.ACTIVE,
            hazard_license=payload.get("hazard_license"),
            authorized_brands=list(payload.get("authorized_brands") or []),
        )
        self.suppliers.append(supplier)
        self._supplier_index[supplier.code] = supplier
        return supplier

    async def set_supplier_status(self, supplier_code: str, status: str) -> Optional[Supplier]:
        supplier = self._supplier_index.get((supplier_code or "").strip().upper())
        if not supplier:
            return None
        supplier.status = status
        return supplier

    # ------------------------------------------------------------------
    # 试剂 / 耗材
    # ------------------------------------------------------------------

    async def search_consumables(self, keyword: str, limit: int = 20) -> List[Consumable]:
        hits = [c for c in self.consumables if self._match_consumable(c, keyword)]
        return hits[:limit]

    async def page_consumables(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        storage: Optional[str] = None,
        supplier_code: Optional[str] = None,
        hazard_only: bool = False,
    ) -> Page:
        items = list(self.consumables)
        if name:
            items = [c for c in items if self._match_consumable(c, name)]
        if category:
            items = [c for c in items if c.category == category]
        if brand:
            needle = brand.strip().lower()
            items = [c for c in items if needle in c.brand.lower()]
        if storage:
            items = [c for c in items if c.storage == storage]
        if supplier_code:
            code = supplier_code.strip().upper()
            items = [c for c in items if c.supplier_code == code]
        if hazard_only:
            items = [c for c in items if c.hazard_class is not None]
        return self._paginate(items, current, size)

    async def get_consumable_by_sku(self, sku: str) -> Optional[Consumable]:
        return self._sku_index.get(sku)

    async def list_consumables_by_supplier(
        self, supplier_code: str, limit: int = 50
    ) -> List[Consumable]:
        code = (supplier_code or "").strip().upper()
        hits = [c for c in self.consumables if c.supplier_code == code]
        return hits[:limit]

    async def create_consumable(self, payload: Dict[str, Any]) -> Consumable:
        new_id = max(c.id for c in self.consumables) + 1
        sku = payload.get("sku") or f"NEW{new_id:04d}"
        if sku in self._sku_index:
            raise ValueError(f"物料编码已存在: {sku}")

        supplier_code = (payload.get("supplier_code") or "").strip().upper()
        supplier = self._supplier_index.get(supplier_code)
        if supplier_code and not supplier:
            raise ValueError(f"供应商编码不存在: {supplier_code}")
        item = Consumable(
            id=new_id,
            sku=sku,
            name=payload["name"],
            category=payload.get("category") or "试剂",
            brand=payload.get("brand") or (supplier.authorized_brands[0] if supplier and supplier.authorized_brands else "未标注"),
            catalog_no=payload.get("catalog_no") or sku,
            spec=payload.get("spec") or "",
            unit=payload.get("unit") or "件",
            ref_price=float(payload.get("ref_price") or 0.0),
            safety_stock=int(payload.get("safety_stock") or 0),
            supplier_id=supplier.id if supplier else 0,
            supplier_name=supplier.name if supplier else "",
            supplier_code=supplier_code,
            cas_no=payload.get("cas_no"),
            purity=payload.get("purity"),
            grade=payload.get("grade"),
            storage=payload.get("storage") or Storage.AMBIENT,
            hazard_class=payload.get("hazard_class"),
        )
        self.consumables.append(item)
        self._sku_index[item.sku] = item
        return item

    # ------------------------------------------------------------------
    # 批次库存
    # ------------------------------------------------------------------

    async def page_stock(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        sku: Optional[str] = None,
        warehouse: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> Page:
        items = list(self.lots)
        if sku:
            items = [lot for lot in items if lot.sku == sku]
        if name:
            needle = name.strip().lower()
            items = [lot for lot in items if needle in lot.name.lower()]
        if warehouse:
            needle = warehouse.strip()
            items = [lot for lot in items if needle in lot.warehouse]
        return self._paginate(items, current, size)

    async def get_stock(self, sku: str, as_of: Optional[str] = None) -> List[StockLot]:
        """返回某 SKU 的全部批次，按效期升序。

        排序不是装饰：`stock_lots` 与 `stock_issue` 必须共用同一套排序与可用性
        判定（都来自 efficacy.py），"扣减前 N 个批次"才是一句可验证的话。
        """
        lots = [lot for lot in self.lots if lot.sku == sku]
        lots.sort(key=lambda lot: lot.lot_expiry)
        return lots

    async def list_warning_stock(self, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
        base = self._resolve_as_of(as_of)
        rows: List[Dict[str, Any]] = []
        for c in self.consumables:
            usable = self._usable_on_hand(c.sku, base)
            if usable < c.safety_stock:
                rows.append(
                    {
                        "sku": c.sku,
                        "name": c.name,
                        "brand": c.brand,
                        "spec": c.spec,
                        "unit": c.unit,
                        "usable_on_hand": usable,
                        "safety_stock": c.safety_stock,
                        "gap": c.safety_stock - usable,
                        "storage": c.storage,
                        "is_hazardous": c.hazard_class is not None,
                        "ref_price": round(c.ref_price, 2),
                    }
                )
        rows.sort(key=lambda r: r["gap"], reverse=True)
        return rows

    async def list_expiring_stock(
        self, days: int = 30, as_of: Optional[str] = None
    ) -> List[StockLot]:
        base = self._resolve_as_of(as_of)
        hits = [lot for lot in self.lots if is_expiring_soon(lot, days=days, as_of=base)]
        hits.sort(key=lambda lot: lot.lot_expiry)
        return hits

    async def stock_summary(self, as_of: Optional[str] = None) -> StockSummary:
        base = self._resolve_as_of(as_of)
        total_value = 0.0
        for lot in self.lots:
            item = self._sku_index.get(lot.sku)
            if item:
                total_value += lot.on_hand * item.ref_price

        expired = sum(1 for lot in self.lots if lot_state(lot, as_of=base)["state"] == "expired")
        expiring = sum(1 for lot in self.lots if lot_state(lot, as_of=base)["state"] == "expiring")

        return StockSummary(
            total_sku=len({lot.sku for lot in self.lots}),
            total_lots=len(self.lots),
            total_on_hand=sum(lot.on_hand for lot in self.lots),
            warning_count=len(await self.list_warning_stock(as_of=base)),
            expiring_count=expiring,
            expired_count=expired,
            total_value=round(total_value, 2),
        )

    async def receive_stock(
        self,
        sku: str,
        quantity: int,
        warehouse: Optional[str] = None,
        batch_no: Optional[str] = None,
        lot_expiry: Optional[str] = None,
    ) -> StockLot:
        if quantity <= 0:
            raise ValueError("入库数量必须大于 0")
        item = self._sku_index.get(sku)
        if not item:
            raise KeyError(f"未知物料编码: {sku}")

        if not warehouse:
            warehouse = "危化品库" if item.hazard_class else self._default_warehouse(item)

        lot = StockLot(
            id=self._next_lot_id,
            sku=item.sku,
            name=item.name,
            warehouse=warehouse,
            location=f"{warehouse}-新入库",
            on_hand=quantity,
            batch_no=batch_no or f"B{sku}{self._next_lot_id:04d}",
            lot_expiry=lot_expiry or self._offset_date(DEFAULT_SHELF_LIFE_DAYS),
            supplier_name=item.supplier_name,
            storage=item.storage,
        )
        self._next_lot_id += 1
        self.lots.append(lot)
        return lot

    async def issue_stock(self, sku: str, quantity: int) -> Dict[str, Any]:
        if quantity <= 0:
            raise ValueError("出库数量必须大于 0")
        item = self._sku_index.get(sku)
        if not item:
            raise KeyError(f"未知物料编码: {sku}")

        base = self.as_of
        # 效期先进先出：优先消耗最早到期的可用批次，这是实验室的通行做法
        candidates = sorted(
            (lot for lot in self.lots if lot.sku == sku and lot_state(lot, as_of=base)["usable"]),
            key=lambda lot: lot.lot_expiry,
        )

        remaining = quantity
        consumed: List[Dict[str, Any]] = []
        for lot in candidates:
            if remaining <= 0:
                break
            taken = min(lot.on_hand, remaining)
            if taken <= 0:
                continue
            lot.on_hand -= taken
            remaining -= taken
            consumed.append({"batch_no": lot.batch_no, "quantity": taken, "lot_expiry": lot.lot_expiry})

        return {
            "sku": sku,
            "name": item.name,
            "requested": quantity,
            "issued": quantity - remaining,
            "short": remaining,
            "consumed": consumed,
        }

    # ------------------------------------------------------------------
    # 采购单
    # ------------------------------------------------------------------

    async def create_order(self, payload: Dict[str, Any]) -> PurchaseOrder:
        supplier_code = (payload.get("supplier_code") or "").strip().upper()
        supplier = self._supplier_index.get(supplier_code)
        if not supplier:
            raise KeyError(f"未知供应商编码: {supplier_code or '(未提供)'}")

        lines: List[OrderLine] = []
        for raw in payload.get("lines") or []:
            item = self._sku_index.get(raw["sku"])
            if not item:
                raise KeyError(f"未知物料编码: {raw.get('sku')}")
            lines.append(
                OrderLine(
                    sku=item.sku,
                    name=item.name,
                    quantity=int(raw["quantity"]),
                    unit_price=float(raw.get("unit_price") or item.ref_price),
                )
            )
        if not lines:
            raise ValueError("采购单至少需要一条明细")

        order = PurchaseOrder(
            id=self._next_order_id,
            order_no=payload.get("order_no") or f"PO{self._next_order_id:05d}",
            supplier_id=supplier.id,
            supplier_name=supplier.name,
            supplier_code=supplier.code,
            lines=lines,
            total_amount=round(sum(line.amount() for line in lines), 2),
            status=payload.get("status") or OrderStatus.PENDING,
            created_at=payload.get("created_at") or self.as_of,
            expected_date=payload.get("expected_date") or self._offset_date(14),
            project_code=payload.get("project_code"),
            funding_source=payload.get("funding_source"),
            remark=payload.get("remark"),
        )
        self._next_order_id += 1
        self.orders.append(order)
        self._order_index[order.order_no] = order
        return order

    async def update_order(
        self, order_no: str, payload: Dict[str, Any]
    ) -> Optional[PurchaseOrder]:
        order = self._find_order(order_no)
        if not order:
            return None

        if "lines" in payload:
            lines: List[OrderLine] = []
            for raw in payload["lines"]:
                item = self._sku_index.get(raw["sku"])
                if not item:
                    raise KeyError(f"未知物料编码: {raw.get('sku')}")
                lines.append(
                    OrderLine(
                        sku=item.sku,
                        name=item.name,
                        quantity=int(raw["quantity"]),
                        unit_price=float(raw.get("unit_price") or item.ref_price),
                    )
                )
            order.lines = lines
            order.total_amount = round(sum(line.amount() for line in lines), 2)

        for field_name in ("project_code", "funding_source", "remark", "expected_date"):
            if field_name in payload:
                setattr(order, field_name, payload[field_name])

        # 换供应商要连带刷新 id / 名称 / 编码三个字段，否则会出现
        # supplier_code 是新供应商、supplier_id 还是旧供应商的不一致状态。
        if payload.get("supplier_code"):
            code = str(payload["supplier_code"]).strip().upper()
            supplier = self._supplier_index.get(code)
            if not supplier:
                raise KeyError(f"未知供应商编码: {code}")
            order.supplier_id = supplier.id
            order.supplier_name = supplier.name
            order.supplier_code = supplier.code
        return order

    async def page_orders(
        self,
        current: int = 1,
        size: int = 10,
        order_no: Optional[str] = None,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        supplier_code: Optional[str] = None,
    ) -> Page:
        items = list(self.orders)
        if order_no:
            needle = order_no.strip().lower()
            items = [o for o in items if needle in o.order_no.lower()]
        if status:
            items = [o for o in items if o.status == status]
        if start_date:
            items = [o for o in items if o.created_at >= start_date]
        if end_date:
            items = [o for o in items if o.created_at <= end_date]
        if supplier_code:
            code = supplier_code.strip().upper()
            items = [o for o in items if o.supplier_code == code]
        items.sort(key=lambda o: o.created_at, reverse=True)
        return self._paginate(items, current, size)

    async def get_order(self, order_no: str) -> Optional[PurchaseOrder]:
        return self._find_order(order_no)

    async def search_order_lines(
        self,
        name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for order in self.orders:
            if start_date and order.created_at < start_date:
                continue
            if end_date and order.created_at > end_date:
                continue
            for line_no, line in enumerate(order.lines, start=1):
                if name and name.strip().lower() not in line.name.lower():
                    continue
                item = self._sku_index.get(line.sku)
                rows.append(
                    {
                        # line_no 从 1 起：引用溯源需要行级锚点（order:PO0046#line:2），
                        # 缺了它无法定位到具体明细行。
                        "line_no": line_no,
                        "order_no": order.order_no,
                        "order_id": order.id,
                        "created_at": order.created_at,
                        "status": order.status,
                        "supplier_name": order.supplier_name,
                        "project_code": order.project_code,
                        "sku": line.sku,
                        "name": line.name,
                        "brand": item.brand if item else None,
                        "quantity": line.quantity,
                        "unit_price": round(line.unit_price, 2),
                        "amount": line.amount(),
                    }
                )
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows

    async def order_statistics(
        self, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        orders = list(self.orders)
        if start_date:
            orders = [o for o in orders if o.created_at >= start_date]
        if end_date:
            orders = [o for o in orders if o.created_at <= end_date]

        by_status: Dict[str, Dict[str, Any]] = {}
        by_funding: Dict[str, float] = {}
        for order in orders:
            bucket = by_status.setdefault(order.status, {"count": 0, "amount": 0.0})
            bucket["count"] += 1
            bucket["amount"] = round(bucket["amount"] + order.total_amount, 2)
            key = order.funding_source or "未指定"
            by_funding[key] = round(by_funding.get(key, 0.0) + order.total_amount, 2)

        return {
            "order_count": len(orders),
            "total_amount": round(sum(o.total_amount for o in orders), 2),
            "avg_amount": round(sum(o.total_amount for o in orders) / len(orders), 2) if orders else 0.0,
            "by_status": by_status,
            "by_funding_source": by_funding,
        }

    async def set_order_status(self, order_no: str, status: str) -> Optional[PurchaseOrder]:
        if status not in OrderStatus.ALL:
            raise ValueError(f"未知订单状态: {status}，可选值 {list(OrderStatus.ALL)}")
        order = self._find_order(order_no)
        if not order:
            return None
        order.status = status
        return order

    # ------------------------------------------------------------------
    # 私有辅助
    # ------------------------------------------------------------------

    def _find_order(self, order_no: str) -> Optional[PurchaseOrder]:
        return self._order_index.get((order_no or "").strip())

    @staticmethod
    def _default_warehouse(item: Consumable) -> str:
        return {
            Storage.AMBIENT: "常温库",
            Storage.CHILLED: "4℃冷库",
            Storage.FROZEN: "-20℃冰箱",
            Storage.ULTRA: "-80℃冰箱",
        }.get(item.storage, "常温库")

    def _offset_date(self, days: int) -> str:
        return (resolve_as_of(self.as_of) + timedelta(days=days)).strftime("%Y-%m-%d")

    def snapshot(self) -> Dict[str, Any]:
        """导出当前状态快照，供测试断言使用。"""
        return deepcopy(
            {
                "suppliers": self.suppliers,
                "consumables": self.consumables,
                "lots": self.lots,
                "orders": self.orders,
            }
        )
