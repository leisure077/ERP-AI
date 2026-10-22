"""
ERPNextAdapter —— 对接真实 ERPNext 站点的实现。

状态：按 ERPNext v15 的 REST 契约编写，**尚未联调**，默认不启用。
启用方式见 factory.py。切换前请用真实站点跑一遍冒烟，尤其是自定义字段
（CAS 号、危化品分类、课题编号）在标准 ERPNext 中并不存在，需要先在
Item / Purchase Order 上创建同名自定义字段，否则下列映射取不到值。

字段翻译表（ERPNext → 本系统）
------------------------------
    Item.item_code          → Consumable.sku
    Item.item_name          → Consumable.name
    Item.standard_rate      → Consumable.ref_price
    Item.safety_stock       → Consumable.safety_stock
    Item.cas_no             → Consumable.cas_no        (自定义字段)
    Item.hazard_class       → Consumable.hazard_class  (自定义字段)
    Item.storage_condition  → Consumable.storage       (自定义字段)
    Bin.actual_qty          → StockLot.on_hand
    Batch.expiry_date       → StockLot.lot_expiry
    PO.name                 → PurchaseOrder.order_no
    PO.docstatus            → PurchaseOrder.status（见 _map_order_status）

为什么要翻译 docstatus
----------------------
ERPNext 的 docstatus 只有三个值：0 草稿 / 1 已提交 / 2 已取消。它表达的
是"单据工作流阶段"，而采购进度（已发货、已收货）存在另一个 status 字段里。
两个字段需要组合才能判断真实进度，直接把 docstatus 丢给模型必然误判。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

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
from .efficacy import is_expiring_soon

# ERPNext 站点地址与凭据，来自环境变量（见 server_config.py）
DEFAULT_TIMEOUT = 30


def stable_id(kind: str, *parts: Any) -> int:
    """由业务主键派生稳定的整型 id。

    为什么不能用内置 ``hash()``
    -------------------------
    Python 的字符串哈希**逐进程加盐**（受 PYTHONHASHSEED 影响）。用它算 id 的后果是：
    进程重启后同一张单据得到不同的 id，而 ``get_order(id)`` 之类的查询会**静默返回空**——
    没有异常、没有日志，只是"查不到"。这类故障排查成本极高，所以不能用。

    这里改为 sha256 前 8 字节：
    - 跨进程、跨机器一致（纯内容派生，不依赖任何运行时状态）
    - 64 位空间，1 万条记录的碰撞概率约 5e-12，实际可忽略
    - 与 ``kind`` 一起参与派生，避免"供应商 X"和"物料 X"撞成同一个 id

    注意：这仍不是"可反查"的 id——拿到整数无法还原出单据名。
    需要按业务键取数的路径请走 ``get_consumable_by_sku`` 这类自然键方法。
    """
    key = "\x1f".join([kind, *(str(p) for p in parts)])
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")


class ERPNextAdapter(ErpAdapter):
    """ERPNext REST 实现。"""

    name = "erpnext"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_secret: str,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> None:
        if not base_url:
            raise ValueError("ERPNext base_url 不能为空")
        self.base_url = base_url.rstrip("/")
        # ERPNext 使用 token 认证：Authorization: token <api_key>:<api_secret>
        self._headers = {
            "Authorization": f"token {api_key}:{api_secret}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=self._headers, timeout=httpx.Timeout(timeout)
        )
        self.as_of: Optional[str] = None  # None 表示使用数据基准日

    # ------------------------------------------------------------------
    # 底层 REST 封装
    # ------------------------------------------------------------------

    async def _list(
        self,
        doctype: str,
        fields: List[str],
        filters: Optional[List[List[Any]]] = None,
        limit_start: int = 0,
        limit_page_length: int = 20,
        order_by: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "fields": json.dumps(fields, ensure_ascii=False),
            "limit_start": limit_start,
            "limit_page_length": limit_page_length,
        }
        if filters:
            # ERPNext 的 filters 是 JSON 字符串数组，不是普通查询参数
            params["filters"] = json.dumps(filters, ensure_ascii=False)
        if order_by:
            params["order_by"] = order_by

        resp = await self._client.get(f"/api/resource/{quote(doctype)}", params=params)
        resp.raise_for_status()
        return resp.json().get("data") or []

    async def _count(self, doctype: str, filters: Optional[List[List[Any]]] = None) -> int:
        """ERPNext 分页响应不含总数，必须单独取一次 count。这是它的一个已知约束。"""
        payload: Dict[str, Any] = {"doctype": doctype}
        if filters:
            payload["filters"] = filters
        resp = await self._client.post(
            "/api/method/frappe.client.get_count", json=payload
        )
        resp.raise_for_status()
        return int(resp.json().get("message") or 0)

    async def _get(self, doctype: str, name: str) -> Dict[str, Any]:
        resp = await self._client.get(f"/api/resource/{quote(doctype)}/{quote(name)}")
        resp.raise_for_status()
        return resp.json().get("data") or {}

    async def _create(self, doctype: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = await self._client.post(f"/api/resource/{quote(doctype)}", json=payload)
        resp.raise_for_status()
        return resp.json().get("data") or {}

    async def _update(self, doctype: str, name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = await self._client.put(
            f"/api/resource/{quote(doctype)}/{quote(name)}", json=payload
        )
        resp.raise_for_status()
        return resp.json().get("data") or {}

    async def _submit(self, doctype: str, name: str) -> Dict[str, Any]:
        """提交单据（docstatus 0 → 1）。"""
        resp = await self._client.post(
            f"/api/resource/{quote(doctype)}/{quote(name)}/submit"
        )
        resp.raise_for_status()
        return resp.json().get("data") or {}

    # ------------------------------------------------------------------
    # 字段翻译
    # ------------------------------------------------------------------

    @staticmethod
    def _map_storage(value: Optional[str]) -> str:
        mapping = {
            "ambient": Storage.AMBIENT,
            "常温": Storage.AMBIENT,
            "chilled": Storage.CHILLED,
            "2~8℃": Storage.CHILLED,
            "frozen": Storage.FROZEN,
            "-20℃": Storage.FROZEN,
            "ultra": Storage.ULTRA,
            "-80℃": Storage.ULTRA,
        }
        return mapping.get((value or "").strip(), Storage.AMBIENT)

    @staticmethod
    def _map_order_status(docstatus: Optional[int], status: Optional[str]) -> str:
        """docstatus 表达工作流阶段，status 表达采购进度，两者需组合判断。"""
        if docstatus == 2:
            return OrderStatus.CANCELLED
        if docstatus == 0:
            return OrderStatus.DRAFT
        progress = (status or "").strip()
        mapping = {
            "Draft": OrderStatus.DRAFT,
            "To Receive and Bill": OrderStatus.APPROVED,
            "To Receive": OrderStatus.SHIPPED,
            "To Bill": OrderStatus.RECEIVED,
            "Completed": OrderStatus.COMPLETED,
            "Cancelled": OrderStatus.CANCELLED,
        }
        return mapping.get(progress, OrderStatus.PENDING)

    def _to_supplier(self, row: Dict[str, Any]) -> Supplier:
        return Supplier(
            id=stable_id("supplier", row.get("name") or ""),
            code=row.get("name") or "",
            name=row.get("supplier_name") or row.get("name") or "",
            contact=row.get("contact_person"),
            phone=row.get("mobile_no") or row.get("phone"),
            email=row.get("email_id"),
            address=row.get("address"),
            credit_rating=row.get("custom_credit_rating"),
            status=SupplierStatus.INACTIVE if row.get("disabled") else SupplierStatus.ACTIVE,
            hazard_license=row.get("custom_hazard_license"),
            authorized_brands=(row.get("custom_authorized_brands") or "").split(",")
            if row.get("custom_authorized_brands")
            else [],
        )

    def _to_consumable(self, row: Dict[str, Any]) -> Consumable:
        return Consumable(
            id=stable_id("item", row.get("item_code") or ""),
            sku=row.get("item_code") or "",
            name=row.get("item_name") or row.get("item_code") or "",
            category=row.get("item_group") or "未分类",
            brand=row.get("brand") or "未标注",
            catalog_no=row.get("custom_catalog_no") or row.get("item_code") or "",
            spec=row.get("custom_spec") or row.get("description") or "",
            unit=row.get("stock_uom") or "件",
            ref_price=float(row.get("standard_rate") or 0.0),
            safety_stock=int(row.get("safety_stock") or 0),
            # 与 Supplier.id 用同一套派生规则：这样 item.supplier_id == supplier.id，
            # 按供应商筛选才可能命中。此前写死 0 会让筛选永远为空。
            supplier_id=stable_id("supplier", row["custom_default_supplier"])
            if row.get("custom_default_supplier")
            else 0,
            supplier_name=row.get("custom_default_supplier") or "",
            cas_no=row.get("custom_cas_no"),
            purity=row.get("custom_purity"),
            grade=row.get("custom_grade"),
            storage=self._map_storage(row.get("custom_storage_condition")),
            hazard_class=row.get("custom_hazard_class"),
        )

    def _to_lot(self, bin_row: Dict[str, Any], batch_row: Optional[Dict[str, Any]] = None) -> StockLot:
        batch = batch_row or {}
        return StockLot(
            id=stable_id(
                "lot",
                bin_row.get("item_code"),
                bin_row.get("warehouse"),
                batch.get("name", ""),
            ),
            sku=bin_row.get("item_code") or "",
            name=bin_row.get("item_name") or bin_row.get("item_code") or "",
            warehouse=bin_row.get("warehouse") or "",
            location=bin_row.get("warehouse") or "",
            on_hand=int(bin_row.get("actual_qty") or 0),
            batch_no=batch.get("batch_id") or batch.get("name") or "",
            lot_expiry=(batch.get("expiry_date") or "")[:10],
            supplier_name=bin_row.get("custom_default_supplier") or "",
            storage=self._map_storage(bin_row.get("custom_storage_condition")),
            opened_at=batch.get("custom_opened_at"),
            opened_expiry=batch.get("custom_opened_expiry"),
        )

    def _to_order(self, row: Dict[str, Any]) -> PurchaseOrder:
        lines = [
            OrderLine(
                sku=item.get("item_code") or "",
                name=item.get("item_name") or "",
                quantity=int(item.get("qty") or 0),
                unit_price=float(item.get("rate") or 0.0),
            )
            for item in (row.get("items") or [])
        ]
        return PurchaseOrder(
            id=stable_id("order", row.get("name") or ""),
            order_no=row.get("name") or "",
            # 同上：与 Supplier.id 同源，否则按供应商筛订单永远筛不出结果
            supplier_id=stable_id("supplier", row["supplier"])
            if row.get("supplier")
            else 0,
            supplier_name=row.get("supplier") or "",
            lines=lines,
            total_amount=float(row.get("grand_total") or 0.0),
            status=self._map_order_status(row.get("docstatus"), row.get("status")),
            created_at=(row.get("transaction_date") or "")[:10],
            expected_date=(row.get("schedule_date") or "")[:10],
            project_code=row.get("custom_project_code"),
            funding_source=row.get("custom_funding_source"),
            remark=row.get("remarks"),
        )

    # ------------------------------------------------------------------
    # 接口实现
    # ------------------------------------------------------------------

    async def search_suppliers(self, keyword: str, limit: int = 20) -> List[Supplier]:
        rows = await self._list(
            "Supplier",
            ["name", "supplier_name", "contact_person", "mobile_no", "email_id", "disabled",
             "custom_credit_rating", "custom_hazard_license", "custom_authorized_brands"],
            filters=[["supplier_name", "like", f"%{keyword}%"]] if keyword else None,
            limit_page_length=limit,
        )
        return [self._to_supplier(row) for row in rows]

    async def page_suppliers(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        status: Optional[str] = None,
        credit_rating: Optional[str] = None,
    ) -> Page:
        filters: List[List[Any]] = []
        if name:
            filters.append(["supplier_name", "like", f"%{name}%"])
        if status == SupplierStatus.INACTIVE:
            filters.append(["disabled", "=", 1])
        elif status == SupplierStatus.ACTIVE:
            filters.append(["disabled", "=", 0])
        if credit_rating:
            filters.append(["custom_credit_rating", "=", credit_rating])

        limit_start = (max(1, current) - 1) * size
        rows = await self._list(
            "Supplier",
            ["name", "supplier_name", "contact_person", "mobile_no", "email_id", "disabled",
             "custom_credit_rating", "custom_hazard_license", "custom_authorized_brands"],
            filters=filters or None,
            limit_start=limit_start,
            limit_page_length=size,
        )
        total = await self._count("Supplier", filters or None)
        return Page(
            records=[self._to_supplier(row) for row in rows],
            total=total,
            current=current,
            size=size,
        )

    async def get_supplier(self, supplier_id: int) -> Optional[Supplier]:
        # 领域模型用整数 ID，ERPNext 用单据名做主键，这里需要一次名称解析。
        # 注意：整型 id 不可反查，只能扫描比对——数据量大时应改为按 code 直接取，
        # 或者维护一张稳定的 name → id 映射表。1000 条之外的项目这里查不到。
        rows = await self._list("Supplier", ["name"], limit_page_length=1000)
        for row in rows:
            if stable_id("supplier", row.get("name") or "") == supplier_id:
                return self._to_supplier(await self._get("Supplier", row["name"]))
        return None

    async def create_supplier(self, payload: Dict[str, Any]) -> Supplier:
        doc = {
            "supplier_name": payload["name"],
            "supplier_type": payload.get("supplier_type") or "Company",
            "supplier_group": payload.get("supplier_group") or "实验室耗材",
            "contact_person": payload.get("contact"),
            "mobile_no": payload.get("phone"),
            "email_id": payload.get("email"),
            "custom_credit_rating": payload.get("credit_rating"),
            "custom_hazard_license": payload.get("hazard_license"),
        }
        created = await self._create("Supplier", doc)
        return self._to_supplier(created)

    async def set_supplier_status(self, supplier_id: int, status: str) -> Optional[Supplier]:
        supplier = await self.get_supplier(supplier_id)
        if not supplier:
            return None
        await self._update("Supplier", supplier.code, {"disabled": 1 if status == SupplierStatus.INACTIVE else 0})
        return await self.get_supplier(supplier_id)

    async def search_consumables(self, keyword: str, limit: int = 20) -> List[Consumable]:
        rows = await self._list(
            "Item",
            ["item_code", "item_name", "item_group", "brand", "stock_uom", "standard_rate",
             "safety_stock", "description", "custom_cas_no", "custom_catalog_no",
             "custom_spec", "custom_purity", "custom_grade", "custom_storage_condition",
             "custom_hazard_class", "custom_default_supplier"],
            filters=[["item_name", "like", f"%{keyword}%"]] if keyword else None,
            limit_page_length=limit,
        )
        return [self._to_consumable(row) for row in rows]

    async def page_consumables(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        storage: Optional[str] = None,
        supplier_id: Optional[int] = None,
        hazard_only: bool = False,
    ) -> Page:
        fields = [
            "item_code", "item_name", "item_group", "brand", "stock_uom", "standard_rate",
            "safety_stock", "description", "custom_cas_no", "custom_catalog_no",
            "custom_spec", "custom_purity", "custom_grade", "custom_storage_condition",
            "custom_hazard_class", "custom_default_supplier",
        ]
        filters: List[List[Any]] = []
        if name:
            filters.append(["item_name", "like", f"%{name}%"])
        if category:
            filters.append(["item_group", "=", category])
        if brand:
            filters.append(["brand", "=", brand])
        if hazard_only:
            filters.append(["custom_hazard_class", "is", "set"])

        limit_start = (max(1, current) - 1) * size
        rows = await self._list(
            "Item", fields, filters=filters or None, limit_start=limit_start, limit_page_length=size
        )
        items = [self._to_consumable(row) for row in rows]

        # 存储条件是自定义字段，ERPNext 不支持在 filters 里做值映射，放到内存过滤
        if storage:
            items = [c for c in items if c.storage == storage]
        if supplier_id is not None:
            items = [c for c in items if c.supplier_id == supplier_id]

        total = await self._count("Item", filters or None)
        return Page(records=items, total=total, current=current, size=size)

    async def get_consumable(self, consumable_id: int) -> Optional[Consumable]:
        # 按整型 id 取物料需要扫描比对（id 不可反查）。能用 sku 的路径请走
        # get_consumable_by_sku——那是 O(1) 的直接取数。
        rows = await self._list("Item", ["item_code"], limit_page_length=1000)
        for row in rows:
            if stable_id("item", row.get("item_code") or "") == consumable_id:
                return self._to_consumable(await self._get("Item", row["item_code"]))
        return None

    async def get_consumable_by_sku(self, sku: str) -> Optional[Consumable]:
        return self._to_consumable(await self._get("Item", sku))

    async def list_consumables_by_supplier(
        self, supplier_id: int, limit: int = 50
    ) -> List[Consumable]:
        """按供应商取物料。

        整型 id 不可反查，因此先用一次 Supplier 名称扫描把它还原成供应商名，
        再按 Item.custom_default_supplier 做服务端过滤（该字段是本项目的自定义字段）。

        此前这里直接返回前 ``limit`` 条物料、完全没用 supplier_id——
        表现是"有数据、但都是别家供应商的"，比返回空更难发现。
        """
        supplier_rows = await self._list("Supplier", ["name"], limit_page_length=1000)
        supplier_name = next(
            (
                row.get("name")
                for row in supplier_rows
                if stable_id("supplier", row.get("name") or "") == supplier_id
            ),
            None,
        )
        if not supplier_name:
            return []

        rows = await self._list(
            "Item",
            ["item_code", "item_name", "item_group", "brand", "stock_uom", "standard_rate",
             "safety_stock", "custom_cas_no", "custom_storage_condition", "custom_hazard_class",
             "custom_default_supplier"],
            filters=[["custom_default_supplier", "=", supplier_name]],
            limit_page_length=limit,
        )
        return [self._to_consumable(row) for row in rows]

    async def create_consumable(self, payload: Dict[str, Any]) -> Consumable:
        # ERPNext 以 item_code 作主键，缺省时按 "SKU-<时间戳>" 生成，避免与现有编码冲突。
        sku = payload.get("sku") or f"SKU-{int(time.time())}"
        doc = {
            "item_code": sku,
            "item_name": payload["name"],
            "item_group": payload.get("category") or "实验室耗材",
            "stock_uom": payload.get("unit") or "件",
            "is_stock_item": 1,
            "standard_rate": float(payload.get("ref_price") or 0.0),
            "safety_stock": int(payload.get("safety_stock") or 0),
            "brand": payload.get("brand"),
            "description": payload.get("spec"),
            # 以下为自定义字段，需先在 Item 上创建同名字段
            "custom_catalog_no": payload.get("catalog_no"),
            "custom_cas_no": payload.get("cas_no"),
            "custom_purity": payload.get("purity"),
            "custom_grade": payload.get("grade"),
            "custom_storage_condition": payload.get("storage") or Storage.AMBIENT,
            "custom_hazard_class": payload.get("hazard_class"),
        }
        doc = {k: v for k, v in doc.items() if v is not None}
        created = await self._create("Item", doc)
        return self._to_consumable(created)

    async def page_stock(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        sku: Optional[str] = None,
        warehouse: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> Page:
        filters: List[List[Any]] = []
        if sku:
            filters.append(["item_code", "=", sku])
        if warehouse:
            filters.append(["warehouse", "like", f"%{warehouse}%"])

        limit_start = (max(1, current) - 1) * size
        bins = await self._list(
            "Bin",
            ["item_code", "warehouse", "actual_qty", "item_name"],
            filters=filters or None,
            limit_start=limit_start,
            limit_page_length=size,
        )
        lots = [self._to_lot(row) for row in bins]
        if name:
            needle = name.strip().lower()
            lots = [lot for lot in lots if needle in lot.name.lower()]
        total = await self._count("Bin", filters or None)
        return Page(records=lots, total=total, current=current, size=size)

    async def get_stock(self, sku: str, as_of: Optional[str] = None) -> List[StockLot]:
        bins = await self._list(
            "Bin", ["item_code", "warehouse", "actual_qty", "item_name"],
            filters=[["item_code", "=", sku]],
        )
        batches = await self._list(
            "Batch", ["name", "batch_id", "item", "expiry_date", "custom_opened_at", "custom_opened_expiry"],
            filters=[["item", "=", sku]],
        )
        batch_by_item = {b.get("item"): b for b in batches}
        return [self._to_lot(row, batch_by_item.get(row.get("item_code"))) for row in bins]

    async def list_warning_stock(self, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
        # ERPNext 没有"可用库存"概念，安全库存对比需要逐 Bin 计算后聚合
        bins = await self._list(
            "Bin", ["item_code", "warehouse", "actual_qty", "item_name"], limit_page_length=1000
        )
        aggregated: Dict[str, int] = {}
        for row in bins:
            key = row.get("item_code") or ""
            aggregated[key] = aggregated.get(key, 0) + int(row.get("actual_qty") or 0)

        items = await self._list(
            "Item", ["item_code", "item_name", "brand", "stock_uom", "standard_rate", "safety_stock"],
            limit_page_length=1000,
        )
        rows: List[Dict[str, Any]] = []
        for item in items:
            code = item.get("item_code") or ""
            on_hand = aggregated.get(code, 0)
            safety = int(item.get("safety_stock") or 0)
            if on_hand < safety:
                rows.append(
                    {
                        "sku": code,
                        "name": item.get("item_name") or code,
                        "brand": item.get("brand"),
                        "spec": item.get("description") or "",
                        "unit": item.get("stock_uom"),
                        "usable_on_hand": on_hand,
                        "safety_stock": safety,
                        "gap": safety - on_hand,
                        "ref_price": float(item.get("standard_rate") or 0.0),
                    }
                )
        rows.sort(key=lambda r: r["gap"], reverse=True)
        return rows

    async def list_expiring_stock(
        self, days: int = 30, as_of: Optional[str] = None
    ) -> List[StockLot]:
        batches = await self._list(
            "Batch",
            ["name", "batch_id", "item", "expiry_date", "custom_opened_at", "custom_opened_expiry"],
            limit_page_length=1000,
        )
        bins = await self._list(
            "Bin", ["item_code", "warehouse", "actual_qty", "item_name"], limit_page_length=1000
        )
        bin_by_item = {b.get("item_code"): b for b in bins}

        lots = [
            self._to_lot(bin_by_item.get(b.get("item"), {}), b)
            for b in batches
            if b.get("item") in bin_by_item
        ]
        return [lot for lot in lots if is_expiring_soon(lot, days=days, as_of=as_of)]

    async def stock_summary(self, as_of: Optional[str] = None) -> StockSummary:
        bins = await self._list(
            "Bin", ["item_code", "actual_qty"], limit_page_length=1000
        )
        items = await self._list(
            "Item", ["item_code", "standard_rate"], limit_page_length=1000
        )
        price_by_code = {i.get("item_code"): float(i.get("standard_rate") or 0.0) for i in items}
        total_value = sum(
            int(row.get("actual_qty") or 0) * price_by_code.get(row.get("item_code"), 0.0)
            for row in bins
        )
        warning = await self.list_warning_stock(as_of=as_of)
        expiring = await self.list_expiring_stock(as_of=as_of)
        return StockSummary(
            total_sku=len({row.get("item_code") for row in bins}),
            total_lots=len(bins),
            total_on_hand=sum(int(row.get("actual_qty") or 0) for row in bins),
            warning_count=len(warning),
            expiring_count=len(expiring),
            expired_count=0,  # 需按 expiry_date < 今日统计，标准 Batch 无开瓶超期概念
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
        # 真实入库须走 Purchase Receipt，直接改 Bin 会绕过库存台账。
        # 这里保留 Bin 直改实现仅为接口对齐，生产应改为创建 Purchase Receipt 并提交。
        raise NotImplementedError(
            "ERPNext 入库请走 Purchase Receipt 单据，禁止直接改写 Bin。"
            "实现见 _create('Purchase Receipt', ...) + _submit()。"
        )

    async def issue_stock(self, sku: str, quantity: int) -> Dict[str, Any]:
        raise NotImplementedError(
            "ERPNext 出库请走 Stock Entry（Material Issue），实现见 _create('Stock Entry', ...)。"
        )

    async def create_order(self, payload: Dict[str, Any]) -> PurchaseOrder:
        supplier = await self.get_supplier(payload["supplier_id"])
        doc: Dict[str, Any] = {
            "supplier": supplier.code if supplier else payload.get("supplier_code"),
            "transaction_date": payload.get("created_at"),
            "schedule_date": payload.get("expected_date"),
            "custom_project_code": payload.get("project_code"),
            "custom_funding_source": payload.get("funding_source"),
            "remarks": payload.get("remark"),
            "items": [
                {
                    "item_code": line["sku"],
                    "qty": int(line["quantity"]),
                    "rate": float(line.get("unit_price") or 0.0),
                }
                for line in payload.get("lines") or []
            ],
        }
        created = await self._create("Purchase Order", doc)
        return self._to_order(created)

    async def update_order(
        self, order_id: int, payload: Dict[str, Any]
    ) -> Optional[PurchaseOrder]:
        order_name = payload.get("order_no")
        if not order_name:
            raise ValueError("ERPNext 需要单据名（order_no）才能更新，不支持纯数字 ID")
        doc: Dict[str, Any] = {}
        if "lines" in payload:
            doc["items"] = [
                {"item_code": line["sku"], "qty": int(line["quantity"]),
                 "rate": float(line.get("unit_price") or 0.0)}
                for line in payload["lines"]
            ]
        for src, dst in (
            ("project_code", "custom_project_code"),
            ("funding_source", "custom_funding_source"),
            ("remark", "remarks"),
            ("expected_date", "schedule_date"),
        ):
            if src in payload:
                doc[dst] = payload[src]
        updated = await self._update("Purchase Order", order_name, doc)
        return self._to_order(updated)

    async def page_orders(
        self,
        current: int = 1,
        size: int = 10,
        order_no: Optional[str] = None,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
    ) -> Page:
        filters: List[List[Any]] = []
        if order_no:
            filters.append(["name", "like", f"%{order_no}%"])
        if start_date:
            filters.append(["transaction_date", ">=", start_date])
        if end_date:
            filters.append(["transaction_date", "<=", end_date])

        limit_start = (max(1, current) - 1) * size
        rows = await self._list(
            "Purchase Order",
            ["name", "supplier", "transaction_date", "schedule_date", "grand_total",
             "status", "docstatus", "custom_project_code", "custom_funding_source", "remarks"],
            filters=filters or None,
            limit_start=limit_start,
            limit_page_length=size,
            order_by="transaction_date desc",
        )
        orders = [self._to_order(row) for row in rows]
        if status:
            orders = [o for o in orders if o.status == status]
        if supplier_id is not None:
            orders = [o for o in orders if o.supplier_id == supplier_id]
        total = await self._count("Purchase Order", filters or None)
        return Page(records=orders, total=total, current=current, size=size)

    async def get_order(self, order_id: int) -> Optional[PurchaseOrder]:
        # 同上：能用 order_no 时优先走自然键，这里仅作兼容
        rows = await self._list("Purchase Order", ["name"], limit_page_length=1000)
        for row in rows:
            if stable_id("order", row.get("name") or "") == order_id:
                return self._to_order(await self._get("Purchase Order", row["name"]))
        return None

    async def search_order_lines(
        self,
        name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        filters: List[List[Any]] = []
        if start_date:
            filters.append(["transaction_date", ">=", start_date])
        if end_date:
            filters.append(["transaction_date", "<=", end_date])
        rows = await self._list(
            "Purchase Order",
            ["name", "supplier", "transaction_date", "status", "docstatus", "custom_project_code"],
            filters=filters or None,
            limit_page_length=200,
        )
        result: List[Dict[str, Any]] = []
        for row in rows:
            detail = await self._get("Purchase Order", row["name"])
            for line_no, item in enumerate(detail.get("items") or [], start=1):
                if name and name.strip().lower() not in (item.get("item_name") or "").lower():
                    continue
                result.append(
                    {
                        # 与 MockAdapter 对齐：行级引用需要 1 起的行号锚点
                        "line_no": line_no,
                        "order_no": row.get("name"),
                        "created_at": row.get("transaction_date"),
                        "status": self._map_order_status(row.get("docstatus"), row.get("status")),
                        "supplier_name": row.get("supplier"),
                        "project_code": row.get("custom_project_code"),
                        "sku": item.get("item_code"),
                        "name": item.get("item_name"),
                        "quantity": int(item.get("qty") or 0),
                        "unit_price": float(item.get("rate") or 0.0),
                        "amount": float(item.get("amount") or 0.0),
                    }
                )
        return result

    async def order_statistics(
        self, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        filters: List[List[Any]] = []
        if start_date:
            filters.append(["transaction_date", ">=", start_date])
        if end_date:
            filters.append(["transaction_date", "<=", end_date])
        rows = await self._list(
            "Purchase Order",
            ["name", "grand_total", "status", "docstatus", "custom_funding_source"],
            filters=filters or None,
            limit_page_length=1000,
        )
        by_status: Dict[str, Dict[str, Any]] = {}
        by_funding: Dict[str, float] = {}
        total = 0.0
        for row in rows:
            amount = float(row.get("grand_total") or 0.0)
            total += amount
            status = self._map_order_status(row.get("docstatus"), row.get("status"))
            bucket = by_status.setdefault(status, {"count": 0, "amount": 0.0})
            bucket["count"] += 1
            bucket["amount"] = round(bucket["amount"] + amount, 2)
            key = row.get("custom_funding_source") or "未指定"
            by_funding[key] = round(by_funding.get(key, 0.0) + amount, 2)

        count = len(rows)
        return {
            "order_count": count,
            "total_amount": round(total, 2),
            "avg_amount": round(total / count, 2) if count else 0.0,
            "by_status": by_status,
            "by_funding_source": by_funding,
        }

    async def set_order_status(self, order_id: int, status: str) -> Optional[PurchaseOrder]:
        order = await self.get_order(order_id)
        if not order:
            return None
        if status == OrderStatus.APPROVED:
            # 提交单据：docstatus 0 → 1，ERPNext 的"批准"就是 submit
            await self._submit("Purchase Order", order.order_no)
        elif status == OrderStatus.CANCELLED:
            await self._client.post(
                f"/api/resource/Purchase Order/{quote(order.order_no)}/cancel"
            )
        else:
            # 收货、完成等进度由 Purchase Receipt 驱动，采购单本身没有对应接口
            raise NotImplementedError(
                f"ERPNext 不支持直接把采购单置为 {status}，"
                f"该进度由 Purchase Receipt 单据驱动。"
            )
        return self._to_order(await self._get("Purchase Order", order.order_no))

    async def aclose(self) -> None:
        await self._client.aclose()
