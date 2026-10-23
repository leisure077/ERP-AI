"""
供应商管理 MCP 工具。

    supplier_search / supplier_page / supplier_get / supplier_create / supplier_set_status

约定：所有工具只依赖 adapters 暴露的领域模型，返回 JSON 中不出现任何上游 ERP
字段名（item_code / docstatus / supplierId 等）。字段命名的唯一依据见
docs 中的字段对照表；键名与 dto.py 的 to_dict() 保持一一对应。
"""
import json
from typing import List, Optional

from fastmcp import FastMCP

from ..adapters import get_adapter
from ..adapters.dto import SupplierStatus

_VALID_STATUS = (SupplierStatus.ACTIVE, SupplierStatus.INACTIVE)


def _ok(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False, indent=2)


def register_supplier_tools(mcp: FastMCP):
    """注册供应商工具到 MCP Server。"""

    @mcp.tool()
    async def supplier_search(keyword: str, limit: int = 20) -> str:
        """按名称、供应商编码或代理品牌搜索供应商。

        Args:
            keyword: 关键字，例如"阿拉丁"、"国药"、"Supelco"
            limit: 返回条数上限，默认 20

        Returns:
            {"total": 数量, "records": [供应商对象]}
        """
        adapter = get_adapter()
        rows = await adapter.search_suppliers(keyword, limit=limit)
        return _ok({"total": len(rows), "records": [s.to_dict() for s in rows]})

    @mcp.tool()
    async def supplier_page(
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        status: Optional[str] = None,
        credit_rating: Optional[str] = None,
    ) -> str:
        """分页查询供应商列表。

        Args:
            current: 页码，从 1 开始
            size: 每页条数，默认 10
            name: 供应商名称关键字（可选）
            status: 合作状态（可选）：active=合作中，inactive=已停止。注意不是数字
            credit_rating: 信用评级（可选）：A/B/C/D

        Returns:
            {"records": [...], "total": n, "current": c, "size": s, "pages": p, "as_of": 基准日}
        """
        if status is not None and status not in _VALID_STATUS:
            return _err(f"status 只能是 {'/'.join(_VALID_STATUS)}，收到: {status}")
        adapter = get_adapter()
        page = await adapter.page_suppliers(
            current=current, size=size, name=name, status=status, credit_rating=credit_rating
        )
        return _ok(page.to_dict())

    @mcp.tool()
    async def supplier_get(supplier_code: str) -> str:
        """按供应商编码获取详情，含危化品经营资质与代理品牌。

        Args:
            supplier_code: 供应商编码，形如 SUP001。不确定时先用 supplier_search 查。
                不要传 supplier_id 那个长整数——整型 id 是内部实现细节，不作为入参。

        Returns:
            供应商对象；不存在时返回 {"error": ...}
        """
        adapter = get_adapter()
        supplier = await adapter.get_supplier(supplier_code)
        if not supplier:
            return _err(f"未找到供应商编码: {supplier_code}")
        return _ok(supplier.to_dict())

    @mcp.tool()
    async def supplier_create(
        name: str,
        code: Optional[str] = None,
        contact: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        address: Optional[str] = None,
        credit_rating: Optional[str] = None,
        hazard_license: Optional[str] = None,
        authorized_brands: Optional[List[str]] = None,
    ) -> str:
        """新建供应商主数据。

        Args:
            name: 供应商名称（必填）
            code: 供应商编码，缺省时自动生成 SUPxxx
            contact: 联系人
            phone: 联系电话
            email: 邮箱
            address: 地址
            credit_rating: 信用评级 A/B/C/D
            hazard_license: 危化品经营许可证编号。留空表示该供应商无危化品资质，
                后续不得向其采购危化品
            authorized_brands: 代理品牌列表，例如 ["Sigma-Aldrich", "Merck"]

        Returns:
            新建的供应商对象
        """
        adapter = get_adapter()
        try:
            supplier = await adapter.create_supplier(
                {
                    "name": name,
                    "code": code,
                    "contact": contact,
                    "phone": phone,
                    "email": email,
                    "address": address,
                    "credit_rating": credit_rating,
                    "hazard_license": hazard_license,
                    "authorized_brands": authorized_brands or [],
                }
            )
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        return _ok(supplier.to_dict())

    @mcp.tool()
    async def supplier_set_status(supplier_code: str, status: str) -> str:
        """启停供应商合作状态。

        Args:
            supplier_code: 供应商编码，形如 SUP001
            status: 目标状态：active=合作中，inactive=已停止

        Returns:
            变更后的供应商对象
        """
        if status not in _VALID_STATUS:
            return _err(f"status 只能是 {'/'.join(_VALID_STATUS)}，收到: {status}")
        adapter = get_adapter()
        supplier = await adapter.set_supplier_status(supplier_code, status)
        if not supplier:
            return _err(f"未找到供应商编码: {supplier_code}")
        return _ok(supplier.to_dict())
