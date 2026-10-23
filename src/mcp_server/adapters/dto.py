"""
领域 DTO —— 实验室耗材管理的内部数据模型。

这一层是防腐层（Anti-Corruption Layer）的核心契约。

设计约束：本文件中出现的每个字段名都必须是业务语义，不允许出现任何
上游 ERP 的字段黑话（例如 ERPNext 的 item_code / actual_qty / warehouse /
docstatus，或原 Java ERP 的 partId / currentQuantity / orderNumber）。

上层 Agent、系统提示词、子 Agent 只认识这里的模型。更换上游系统时，
只需要重写 adapters/ 下的实现类，本文件与上层代码保持不动。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------------
# 枚举常量（字符串而非裸数字，避免模型误解状态码）
# --------------------------------------------------------------------------


class Storage:
    """存储条件。决定该条目可以放在哪个仓库。"""

    AMBIENT = "ambient"  # 常温
    CHILLED = "chilled"  # 2~8℃
    FROZEN = "frozen"  # -20℃
    ULTRA = "ultra"  # -80℃

    ALL = (AMBIENT, CHILLED, FROZEN, ULTRA)

    LABEL = {
        AMBIENT: "常温",
        CHILLED: "2~8℃",
        FROZEN: "-20℃",
        ULTRA: "-80℃",
    }


class HazardClass:
    """危险化学品分类。None 表示该条目非危化品。"""

    FLAMMABLE = "flammable"  # 易燃
    CORROSIVE = "corrosive"  # 腐蚀
    TOXIC = "toxic"  # 有毒
    OXIDIZER = "oxidizer"  # 氧化剂

    LABEL = {
        FLAMMABLE: "易燃",
        CORROSIVE: "腐蚀",
        TOXIC: "有毒",
        OXIDIZER: "氧化剂",
    }


class OrderStatus:
    """采购单状态。

    注意：这里刻意不使用数字状态码。ERPNext 的 docstatus（0 草稿 / 1 已提交 /
    2 已取消）与原 Java ERP 的 0~4 语义完全不同，若直接把数字暴露给模型，
    模型几乎必然交叉误解。统一用语义字符串，由 Adapter 负责翻译。
    """

    DRAFT = "draft"  # 草稿
    PENDING = "pending"  # 待审批
    APPROVED = "approved"  # 已批准
    SHIPPED = "shipped"  # 已发货
    RECEIVED = "received"  # 已收货
    COMPLETED = "completed"  # 已完成
    CANCELLED = "cancelled"  # 已取消

    ALL = (DRAFT, PENDING, APPROVED, SHIPPED, RECEIVED, COMPLETED, CANCELLED)

    LABEL = {
        DRAFT: "草稿",
        PENDING: "待审批",
        APPROVED: "已批准",
        SHIPPED: "已发货",
        RECEIVED: "已收货",
        COMPLETED: "已完成",
        CANCELLED: "已取消",
    }


class SupplierStatus:
    ACTIVE = "active"
    INACTIVE = "inactive"

    LABEL = {ACTIVE: "合作中", INACTIVE: "已停止"}


# --------------------------------------------------------------------------
# 实体模型
# --------------------------------------------------------------------------


@dataclass
class Supplier:
    """试剂 / 耗材供应商。对应 ERPNext 的 Supplier。"""

    id: int
    code: str  # 供应商编码
    name: str
    contact: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    credit_rating: Optional[str] = None  # A / B / C / D
    status: str = SupplierStatus.ACTIVE
    hazard_license: Optional[str] = None  # 危化品经营许可证编号，None = 无资质
    authorized_brands: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "supplier_id": self.id,
            "code": self.code,
            "name": self.name,
            "contact": self.contact,
            "phone": self.phone,
            "email": self.email,
            "address": self.address,
            "credit_rating": self.credit_rating,
            "status": self.status,
            "status_label": SupplierStatus.LABEL.get(self.status, self.status),
            # 规则引擎依赖此字段：无危化品资质的供应商不得供应危化品
            "hazard_license": self.hazard_license,
            "authorized_brands": list(self.authorized_brands),
        }


@dataclass
class Consumable:
    """试剂 / 耗材条目。对应 ERPNext 的 Item（Item Group = Consumable / Reagent）。"""

    id: int
    sku: str  # 内部物料编码
    name: str
    category: str  # 试剂 / 耗材 / 防护用品 / 仪器配件
    brand: str
    catalog_no: str  # 原厂货号，比价时按货号对齐
    spec: str  # 规格，如 500mL
    unit: str  # 计量单位：瓶 / 盒 / 支 / 包
    ref_price: float  # 参考单价（元）
    safety_stock: int  # 安全库存
    supplier_id: int
    supplier_name: str = ""
    supplier_code: str = ""  # 供应商编码，工具入参与引用锚点都用它，不用 supplier_id
    cas_no: Optional[str] = None
    purity: Optional[str] = None  # 纯度，如 ≥99.5%
    grade: Optional[str] = None  # 级别：AR / GR / 色谱纯 / 分子生物学级
    storage: str = Storage.AMBIENT
    hazard_class: Optional[str] = None  # None 表示非危化品

    def to_dict(self) -> Dict[str, Any]:
        return {
            "item_id": self.id,
            "sku": self.sku,
            "name": self.name,
            "category": self.category,
            "brand": self.brand,
            "catalog_no": self.catalog_no,
            "spec": self.spec,
            "unit": self.unit,
            "ref_price": round(self.ref_price, 2),
            "safety_stock": self.safety_stock,
            "supplier_id": self.supplier_id,
            "supplier_name": self.supplier_name,
            "supplier_code": self.supplier_code,
            "cas_no": self.cas_no,
            "purity": self.purity,
            "grade": self.grade,
            "storage": self.storage,
            "storage_label": Storage.LABEL.get(self.storage, self.storage),
            "hazard_class": self.hazard_class,
            "hazard_label": HazardClass.LABEL.get(self.hazard_class, "") if self.hazard_class else None,
            "is_hazardous": self.hazard_class is not None,
        }


@dataclass
class StockLot:
    """批次库存。对应 ERPNext 的 Bin + Batch。

    实验室场景里"库存"不是一个数字，而是一批批带效期的实物。同一 SKU
    可能有多个批次，效期不同、开瓶状态不同，可用量必须逐批判断。
    """

    id: int
    sku: str
    name: str
    warehouse: str
    location: str  # 库位，如 -80℃冰箱-A 架-2 层
    on_hand: int  # 账面库存
    batch_no: str
    lot_expiry: str  # 有效期 yyyy-MM-dd
    supplier_name: str = ""
    storage: str = Storage.AMBIENT
    opened_at: Optional[str] = None  # 开瓶日期
    opened_expiry: Optional[str] = None  # 开瓶后失效日期

    def to_dict(self, as_of: Optional[str] = None) -> Dict[str, Any]:
        from .efficacy import lot_state  # 局部导入，避免循环依赖

        state = lot_state(self, as_of=as_of)
        return {
            "lot_id": self.id,
            "sku": self.sku,
            "name": self.name,
            "warehouse": self.warehouse,
            "location": self.location,
            "on_hand": self.on_hand,
            "batch_no": self.batch_no,
            "lot_expiry": self.lot_expiry,
            "supplier_name": self.supplier_name,
            "storage": self.storage,
            "storage_label": Storage.LABEL.get(self.storage, self.storage),
            "opened_at": self.opened_at,
            "opened_expiry": self.opened_expiry,
            "days_to_expiry": state["days_to_expiry"],
            "usable": state["usable"],
            "state": state["state"],
            "state_label": state["state_label"],
        }


@dataclass
class OrderLine:
    """采购明细行。"""

    sku: str
    name: str
    quantity: int
    unit_price: float

    def amount(self) -> float:
        return round(self.quantity * self.unit_price, 2)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sku": self.sku,
            "name": self.name,
            "quantity": self.quantity,
            "unit_price": round(self.unit_price, 2),
            "amount": self.amount(),
        }


@dataclass
class PurchaseOrder:
    """采购单。对应 ERPNext 的 Purchase Order（可由 Material Request 转化而来）。"""

    id: int
    order_no: str
    supplier_id: int
    supplier_name: str
    lines: List[OrderLine]
    total_amount: float
    status: str
    created_at: str
    expected_date: str
    project_code: Optional[str] = None  # 课题编号，实验室场景的经费归属
    funding_source: Optional[str] = None  # 经费来源
    remark: Optional[str] = None
    supplier_code: str = ""  # 供应商编码，工具入参用它，不用 supplier_id

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.id,
            "order_no": self.order_no,
            "supplier_id": self.supplier_id,
            "supplier_name": self.supplier_name,
            "supplier_code": self.supplier_code,
            "lines": [line.to_dict() for line in self.lines],
            "total_amount": round(self.total_amount, 2),
            "status": self.status,
            "status_label": OrderStatus.LABEL.get(self.status, self.status),
            "created_at": self.created_at,
            "expected_date": self.expected_date,
            "project_code": self.project_code,
            "funding_source": self.funding_source,
            "remark": self.remark,
        }


@dataclass
class StockSummary:
    """库存总览。"""

    total_sku: int
    total_lots: int
    total_on_hand: int
    warning_count: int
    expiring_count: int
    expired_count: int
    total_value: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_sku": self.total_sku,
            "total_lots": self.total_lots,
            "total_on_hand": self.total_on_hand,
            "warning_count": self.warning_count,
            "expiring_count": self.expiring_count,
            "expired_count": self.expired_count,
            "total_value": round(self.total_value, 2),
        }


@dataclass
class Page:
    """分页结果。保持与原项目一致的返回形状，避免上层改动分页语义。"""

    records: List[Any]
    total: int
    current: int
    size: int

    @property
    def pages(self) -> int:
        if self.size <= 0:
            return 0
        return (self.total + self.size - 1) // self.size

    def to_dict(self, as_of: Optional[str] = None) -> Dict[str, Any]:
        from .efficacy import resolve_as_of

        items: List[Any] = []
        for record in self.records:
            if isinstance(record, StockLot):
                items.append(record.to_dict(as_of=as_of))
            elif hasattr(record, "to_dict"):
                items.append(record.to_dict())
            else:
                items.append(record)
        return {
            "records": items,
            "total": self.total,
            "current": self.current,
            "size": self.size,
            "pages": self.pages,
            # 分页结果必须带上数据基准日：模型看到"临期 N 个"要知道相对哪天算的，
            # 否则会拿系统当天重算，与数据集口径冲突。
            "as_of": resolve_as_of(as_of).isoformat(),
        }
