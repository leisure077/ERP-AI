"""
试剂 / 耗材主数据 MCP 工具。

    item_search / item_page / item_get / item_by_supplier / item_create / item_price_compare

"item" 即实验室语境下的试剂与耗材条目，对应上游 ERP 的物料主数据。
"""
import json
from typing import Optional

from fastmcp import FastMCP

from ..adapters import get_adapter
from ..adapters.dto import HazardClass, Storage


def _ok(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False, indent=2)


def register_item_tools(mcp: FastMCP):
    """注册试剂 / 耗材工具到 MCP Server。"""

    @mcp.tool()
    async def item_search(keyword: str, limit: int = 20) -> str:
        """按名称、货号、CAS 号或品牌搜索试剂 / 耗材。

        Args:
            keyword: 关键字。支持中文名、CAS 号（如 67-56-1）、原厂货号、品牌
            limit: 返回条数上限，默认 20

        Returns:
            {"total": 数量, "records": [耗材对象]}
        """
        adapter = get_adapter()
        rows = await adapter.search_consumables(keyword, limit=limit)
        return _ok({"total": len(rows), "records": [c.to_dict() for c in rows]})

    @mcp.tool()
    async def item_page(
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        storage: Optional[str] = None,
        supplier_code: Optional[str] = None,
        hazard_only: bool = False,
    ) -> str:
        """分页查询试剂 / 耗材列表。

        Args:
            current: 页码，从 1 开始
            size: 每页条数，默认 10
            name: 名称 / 货号 / CAS 号关键字（可选）
            category: 分类（可选）：试剂、耗材、防护用品、仪器配件
            brand: 品牌关键字（可选）
            storage: 存储条件（可选）：ambient=常温、chilled=2~8℃、frozen=-20℃、ultra=-80℃
            supplier_code: 供应商编码（可选），形如 SUP001
            hazard_only: 仅返回危化品，默认 false

        Returns:
            {"records": [...], "total": n, "current": c, "size": s, "pages": p, "as_of": 基准日}
        """
        if storage is not None and storage not in Storage.ALL:
            return _err(f"storage 只能是 {'/'.join(Storage.ALL)}，收到: {storage}")
        adapter = get_adapter()
        page = await adapter.page_consumables(
            current=current,
            size=size,
            name=name,
            category=category,
            brand=brand,
            storage=storage,
            supplier_code=supplier_code,
            hazard_only=hazard_only,
        )
        return _ok(page.to_dict())

    @mcp.tool()
    async def item_get(sku: str) -> str:
        """按物料编码获取试剂 / 耗材的完整信息。

        Args:
            sku: 物料编码，例如 R0103。不确定时先用 item_search 查

        Returns:
            耗材对象（含 CAS 号、纯度、级别、存储条件、危化分类等全字段）；
            不存在时返回 {"error": ...}
        """
        adapter = get_adapter()
        item = await adapter.get_consumable_by_sku(sku)
        if not item:
            return _err(f"未找到物料: {sku}")
        return _ok(item.to_dict())

    @mcp.tool()
    async def item_by_supplier(supplier_code: str, limit: int = 50) -> str:
        """列出某供应商供应的全部试剂 / 耗材。

        Args:
            supplier_code: 供应商编码，形如 SUP001
            limit: 返回条数上限，默认 50

        Returns:
            {"total": 数量, "records": [耗材对象]}
        """
        adapter = get_adapter()
        rows = await adapter.list_consumables_by_supplier(supplier_code, limit=limit)
        return _ok({"total": len(rows), "records": [c.to_dict() for c in rows]})

    @mcp.tool()
    async def item_create(
        name: str,
        supplier_code: str,
        ref_price: float,
        sku: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        catalog_no: Optional[str] = None,
        spec: Optional[str] = None,
        unit: Optional[str] = None,
        safety_stock: int = 0,
        cas_no: Optional[str] = None,
        purity: Optional[str] = None,
        grade: Optional[str] = None,
        storage: Optional[str] = None,
        hazard_class: Optional[str] = None,
    ) -> str:
        """新建试剂 / 耗材主数据。

        Args:
            name: 名称（必填），例如"甲醇"
            supplier_code: 默认供应商编码（必填），形如 SUP001
            ref_price: 参考单价，单位元（必填）
            sku: 物料编码，缺省自动生成
            category: 分类：试剂、耗材、防护用品、仪器配件
            brand: 品牌
            catalog_no: 原厂货号
            spec: 规格，例如 500mL
            unit: 计量单位：瓶、盒、支、包
            safety_stock: 安全库存，默认 0
            cas_no: CAS 号，例如 67-56-1
            purity: 纯度，例如 ≥99.5%
            grade: 级别，例如 AR、色谱纯、分子生物学级
            storage: 存储条件：ambient / chilled / frozen / ultra
            hazard_class: 危化分类：flammable=易燃、corrosive=腐蚀、toxic=有毒、
                oxidizer=氧化剂。留空表示非危化品

        Returns:
            新建的耗材对象
        """
        if ref_price < 0:
            return _err("ref_price 不能为负")
        if storage is not None and storage not in Storage.ALL:
            return _err(f"storage 只能是 {'/'.join(Storage.ALL)}，收到: {storage}")
        if hazard_class is not None and hazard_class not in HazardClass.LABEL:
            return _err(f"hazard_class 只能是 {list(HazardClass.LABEL)}，收到: {hazard_class}")

        adapter = get_adapter()
        try:
            item = await adapter.create_consumable(
                {
                    "sku": sku,
                    "name": name,
                    "category": category,
                    "brand": brand,
                    "catalog_no": catalog_no,
                    "spec": spec,
                    "unit": unit,
                    "ref_price": ref_price,
                    "safety_stock": safety_stock,
                    "supplier_code": supplier_code,
                    "cas_no": cas_no,
                    "purity": purity,
                    "grade": grade,
                    "storage": storage,
                    "hazard_class": hazard_class,
                }
            )
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        return _ok(item.to_dict())

    @mcp.tool()
    async def item_price_compare(name_or_cas: str, limit: int = 20) -> str:
        """对比同一试剂 / 耗材在多个品牌间的参考价。

        口径说明：本工具只比较物料主数据中的参考单价（ref_price），
        **不含批次效期折算**。某品牌的批次即使全部过期，其 ref_price 仍参与比较，
        结果不受库存状况影响。需要看批次可用量请用 stock_lots / stock_expiring。

        Args:
            name_or_cas: 物料名称、CAS 号或货号关键字，例如"甲醇"、"67-56-1"
            limit: 最多返回多少个品牌，默认 20

        Returns:
            {"query":..., "matched_name":..., "spec":..., "count":...,
             "cheapest": {...}, "most_expensive": {...}, "price_spread_pct":...,
             "records": [{sku, brand, catalog_no, supplier_name, ref_price,
                          is_cheapest, delta_vs_cheapest}]}
        """
        adapter = get_adapter()
        hits = await adapter.search_consumables(name_or_cas, limit=200)
        if not hits:
            return _err(f"未找到匹配的物料: {name_or_cas}")

        # 同一试剂往往以 (名称, 规格) 唯一确定一组可比条目。
        # 取命中最多的一组，避免关键字顺带匹配到无关品牌。
        groups = {}
        for item in hits:
            groups.setdefault((item.name, item.spec), []).append(item)
        matched_key = max(groups, key=lambda k: len(groups[k]))
        group = groups[matched_key]
        if len(group) < 2:
            return _err(
                f"『{matched_key[0]} {matched_key[1]}』只找到 1 个品牌，无法比价"
            )

        ordered = sorted(group, key=lambda c: c.ref_price)[:limit]
        cheapest = ordered[0]
        dearest = ordered[-1]
        spread = (
            round((dearest.ref_price - cheapest.ref_price) / cheapest.ref_price * 100, 2)
            if cheapest.ref_price > 0
            else None
        )

        def brief(item):
            return {
                "sku": item.sku,
                "brand": item.brand,
                "catalog_no": item.catalog_no,
                "ref_price": round(item.ref_price, 2),
            }

        return _ok(
            {
                "query": name_or_cas,
                "matched_name": matched_key[0],
                "spec": matched_key[1],
                "count": len(ordered),
                "cheapest": brief(cheapest),
                "most_expensive": brief(dearest),
                "price_spread_pct": spread,
                "records": [
                    {
                        "sku": item.sku,
                        "brand": item.brand,
                        "catalog_no": item.catalog_no,
                        "supplier_id": item.supplier_id,
                        "supplier_name": item.supplier_name,
                        "ref_price": round(item.ref_price, 2),
                        "is_cheapest": item.sku == cheapest.sku,
                        "delta_vs_cheapest": round(item.ref_price - cheapest.ref_price, 2),
                    }
                    for item in ordered
                ],
            }
        )
