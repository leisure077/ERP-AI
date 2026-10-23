"""
Adapter 抽象接口 —— 上游 ERP 与本系统之间的防腐层契约。

为什么需要这一层
----------------
上游系统的字段命名往往带着强烈的实现痕迹，且不同系统之间互相冲突：

    ERPNext        : item_code / actual_qty / valuation_rate / warehouse / docstatus
    原 Java ERP    : partId / currentQuantity / orderNumber / status(0~4)

如果 MCP 工具直接把这些原始 JSON 透传给模型，会产生三个后果：
  1. 系统提示词里到处是上游黑话，领域知识被实现细节污染；
  2. 换上游系统时提示词全部作废，而提示词是改造中最贵、最难验证的部分；
  3. docstatus（0 草稿 / 1 已提交 / 2 已取消）与 status(0~4) 语义冲突，
     模型几乎必然交叉误解订单状态。

因此约定：MCP 工具只依赖 dto.py 中的领域模型。Adapter 负责三件事——
字段翻译、查询语义统一、状态语义封装。

实现方式
--------
  MockAdapter      ：当前默认，读取固定种子数据，无需任何外部服务。
  ERPNextAdapter   ：按真实 /api/resource/* 契约编写，配置切换后启用。

两个实现必须满足同一组接口，切换时上层代码零改动。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from .dto import (
    Consumable,
    Page,
    PurchaseOrder,
    StockLot,
    StockSummary,
    Supplier,
)


class ErpAdapter(ABC):
    """上游 ERP 访问接口。所有方法返回 dto.py 中的领域对象。"""

    #: 实现名称，用于日志与 /health 展示
    name: str = "abstract"

    # ------------------------------------------------------------------
    # 供应商
    # ------------------------------------------------------------------

    @abstractmethod
    async def search_suppliers(self, keyword: str, limit: int = 20) -> List[Supplier]:
        """按名称关键字搜索供应商。"""

    @abstractmethod
    async def page_suppliers(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        status: Optional[str] = None,
        credit_rating: Optional[str] = None,
    ) -> Page:
        """分页查询供应商。status 使用 'active' / 'inactive'，不是 1 / 0。"""

    @abstractmethod
    async def get_supplier(self, supplier_code: str) -> Optional[Supplier]:
        """按供应商编码（如 SUP001）获取供应商详情。

        入参用自然键而非整型 id：整型 id 是实现方派生出来的，换个上游系统
        或换个派生算法就变，而供应商编码是业务方给的、跨系统稳定的。
        """

    @abstractmethod
    async def create_supplier(self, payload: Dict[str, Any]) -> Supplier:
        """新建供应商。"""

    @abstractmethod
    async def set_supplier_status(
        self, supplier_code: str, status: str
    ) -> Optional[Supplier]:
        """启停供应商合作状态。"""

    # ------------------------------------------------------------------
    # 试剂 / 耗材
    # ------------------------------------------------------------------

    @abstractmethod
    async def search_consumables(self, keyword: str, limit: int = 20) -> List[Consumable]:
        """按名称、货号或 CAS 号搜索耗材。"""

    @abstractmethod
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
        """分页查询耗材，支持分类 / 品牌 / 存储条件 / 是否危化品筛选。"""

    @abstractmethod
    async def get_consumable_by_sku(self, sku: str) -> Optional[Consumable]:
        """按内部物料编码获取耗材。"""

    @abstractmethod
    async def list_consumables_by_supplier(
        self, supplier_code: str, limit: int = 50
    ) -> List[Consumable]:
        """列出某供应商供应的全部耗材。"""

    @abstractmethod
    async def create_consumable(self, payload: Dict[str, Any]) -> Consumable:
        """新建耗材主数据。

        payload 使用领域字段（sku / name / category / brand / catalog_no /
        spec / unit / ref_price / safety_stock / supplier_id 及可选
        cas_no / purity / grade / storage / hazard_class），
        sku 缺省时由实现方生成。
        """

    # ------------------------------------------------------------------
    # 批次库存
    # ------------------------------------------------------------------

    @abstractmethod
    async def page_stock(
        self,
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        sku: Optional[str] = None,
        warehouse: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> Page:
        """分页查询批次库存。"""

    @abstractmethod
    async def get_stock(self, sku: str, as_of: Optional[str] = None) -> List[StockLot]:
        """获取某 SKU 的全部批次。"""

    @abstractmethod
    async def list_warning_stock(
        self, as_of: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """低于安全库存的 SKU 缺口清单。

        按 SKU 聚合而非按批次返回——库存是否充足要看该 SKU 的可用总量，
        单批次数字没有意义。返回结构含 sku / name / usable_on_hand /
        safety_stock / gap，与 StockLot 形状不同，故用 dict 而非 StockLot。
        """

    @abstractmethod
    async def list_expiring_stock(
        self, days: int = 30, as_of: Optional[str] = None
    ) -> List[StockLot]:
        """窗口内临期的批次。已过期批次不在此列，由巡检单独归类。"""

    @abstractmethod
    async def stock_summary(self, as_of: Optional[str] = None) -> StockSummary:
        """库存总览统计。"""

    @abstractmethod
    async def receive_stock(
        self,
        sku: str,
        quantity: int,
        warehouse: Optional[str] = None,
        batch_no: Optional[str] = None,
        lot_expiry: Optional[str] = None,
    ) -> StockLot:
        """入库（收货）。"""

    @abstractmethod
    async def issue_stock(self, sku: str, quantity: int) -> Dict[str, Any]:
        """出库（领用）。"""

    # ------------------------------------------------------------------
    # 采购单
    # ------------------------------------------------------------------

    @abstractmethod
    async def create_order(self, payload: Dict[str, Any]) -> PurchaseOrder:
        """创建采购单。payload 使用领域字段（supplier_code / lines / project_code）。"""

    @abstractmethod
    async def update_order(
        self, order_no: str, payload: Dict[str, Any]
    ) -> Optional[PurchaseOrder]:
        """更新采购单。"""

    @abstractmethod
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
        """分页查询采购单。"""

    @abstractmethod
    async def get_order(self, order_no: str) -> Optional[PurchaseOrder]:
        """按订单号获取采购单详情（含明细行）。"""

    @abstractmethod
    async def search_order_lines(
        self,
        name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """按耗材名称与时间范围检索历史采购明细。"""

    @abstractmethod
    async def order_statistics(
        self, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """采购统计：单量、金额、状态分布、按课题经费汇总。"""

    @abstractmethod
    async def set_order_status(
        self, order_no: str, status: str
    ) -> Optional[PurchaseOrder]:
        """流转采购单状态。status 使用语义字符串，不是数字。"""
