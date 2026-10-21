"""
采购单 MCP 工具。

    order_create / order_update / order_page / order_get /
    order_search_lines / order_statistics / order_set_status

明细行使用结构化参数（Pydantic 模型）而不是 JSON 字符串：让字段名与说明直接
出现在工具 schema 里，模型不需要靠 docstring 猜格式，也不需要手工转义 JSON。
"""
import json
from typing import List, Optional

from fastmcp import FastMCP
from pydantic import BaseModel, Field

from ..adapters import get_adapter
from ..adapters.dto import OrderStatus


class OrderLineInput(BaseModel):
    """采购单明细行。"""

    sku: str = Field(description="物料编码，例如 R0103")
    quantity: int = Field(description="采购数量，必须 >= 1")
    unit_price: Optional[float] = Field(
        default=None, description="单价（元）。留空则取该物料的参考价 ref_price"
    )


def _ok(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False, indent=2)


def _line_payload(lines: List[OrderLineInput]) -> List[dict]:
    return [
        {"sku": line.sku, "quantity": line.quantity, "unit_price": line.unit_price}
        for line in lines
    ]


def register_order_tools(mcp: FastMCP):
    """注册采购单工具到 MCP Server。"""

    @mcp.tool()
    async def order_create(
        supplier_id: int,
        lines: List[OrderLineInput],
        project_code: Optional[str] = None,
        funding_source: Optional[str] = None,
        expected_date: Optional[str] = None,
        remark: Optional[str] = None,
    ) -> str:
        """创建采购单。订单号由系统自动生成，不需要也不应该由调用方编造。

        Args:
            supplier_id: 供应商 ID（必填）
            lines: 明细行列表（必填，至少一行）。每行含 sku、quantity、unit_price(可选)
            project_code: 课题编号，例如 KT-2026-014
            funding_source: 经费来源，例如 国家自然科学基金
            expected_date: 期望到货日期，格式 yyyy-MM-dd
            remark: 备注

        Returns:
            新建的采购单对象；创建后状态为 pending（待审批）
        """
        if not lines:
            return _err("采购单至少需要一条明细行")
        for idx, line in enumerate(lines):
            if line.quantity < 1:
                return _err(f"第 {idx + 1} 行 quantity 必须 >= 1")
            if line.unit_price is not None and line.unit_price <= 0:
                return _err(f"第 {idx + 1} 行 unit_price 必须 > 0")

        adapter = get_adapter()
        try:
            order = await adapter.create_order(
                {
                    "supplier_id": supplier_id,
                    "lines": _line_payload(lines),
                    "project_code": project_code,
                    "funding_source": funding_source,
                    "expected_date": expected_date,
                    "remark": remark,
                }
            )
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        return _ok(order.to_dict())

    @mcp.tool()
    async def order_update(
        order_id: int,
        lines: Optional[List[OrderLineInput]] = None,
        project_code: Optional[str] = None,
        funding_source: Optional[str] = None,
        expected_date: Optional[str] = None,
        remark: Optional[str] = None,
    ) -> str:
        """修改采购单的内容（明细、课题、经费、期望到货、备注）。

        只改内容，不改状态。状态流转请用 order_set_status。

        Args:
            order_id: 采购单 ID（必填）
            lines: 新的明细行列表。传入即整体替换原明细
            project_code: 课题编号
            funding_source: 经费来源
            expected_date: 期望到货日期，格式 yyyy-MM-dd
            remark: 备注

        Returns:
            修改后的采购单对象
        """
        payload = {
            "project_code": project_code,
            "funding_source": funding_source,
            "expected_date": expected_date,
            "remark": remark,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        if lines is not None:
            if not lines:
                return _err("lines 不能为空列表；如需清空明细请改用订单取消")
            for idx, line in enumerate(lines):
                if line.quantity < 1:
                    return _err(f"第 {idx + 1} 行 quantity 必须 >= 1")
            payload["lines"] = _line_payload(lines)

        adapter = get_adapter()
        try:
            order = await adapter.update_order(order_id, payload)
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        if not order:
            return _err(f"未找到采购单: {order_id}")
        return _ok(order.to_dict())

    @mcp.tool()
    async def order_page(
        current: int = 1,
        size: int = 10,
        order_no: Optional[str] = None,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
    ) -> str:
        """分页查询采购单列表，按创建日期倒序。

        Args:
            current: 页码，从 1 开始
            size: 每页条数，默认 10
            order_no: 订单号关键字（可选）
            status: 状态（可选）：draft 草稿、pending 待审批、approved 已批准、
                shipped 已发货、received 已收货、completed 已完成、cancelled 已取消。
                注意是语义字符串，不是数字
            start_date: 创建日期起，yyyy-MM-dd
            end_date: 创建日期止，yyyy-MM-dd
            supplier_id: 供应商 ID（可选）

        Returns:
            {"records": [采购单对象], "total": n, "current": c, "size": s,
             "pages": p, "as_of": 基准日}
        """
        if status is not None and status not in OrderStatus.ALL:
            return _err(f"status 只能是 {list(OrderStatus.ALL)} 之一，收到: {status}")
        adapter = get_adapter()
        page = await adapter.page_orders(
            current=current,
            size=size,
            order_no=order_no,
            status=status,
            start_date=start_date,
            end_date=end_date,
            supplier_id=supplier_id,
        )
        return _ok(page.to_dict())

    @mcp.tool()
    async def order_get(
        order_id: Optional[int] = None,
        order_no: Optional[str] = None,
    ) -> str:
        """按订单 ID 或订单号获取采购单详情（含明细行）。二者至少提供一个。

        Args:
            order_id: 采购单 ID
            order_no: 订单号，例如 PO0046

        Returns:
            采购单对象（含 lines 明细）
        """
        if order_id is None and not order_no:
            return _err("必须提供 order_id 或 order_no 之一")

        adapter = get_adapter()
        if order_id is not None:
            order = await adapter.get_order(order_id)
            if not order:
                return _err(f"未找到采购单 ID: {order_id}")
            return _ok(order.to_dict())

        page = await adapter.page_orders(order_no=order_no, size=200)
        exact = [o for o in page.records if o.order_no == order_no]
        if not exact:
            return _err(f"未找到订单号: {order_no}")
        return _ok(exact[0].to_dict())

    @mcp.tool()
    async def order_search_lines(
        item_name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> str:
        """检索历史采购明细，可按物料名称与时间范围过滤。

        Args:
            item_name: 物料名称关键字（可选）
            start_date: 创建日期起，yyyy-MM-dd
            end_date: 创建日期止，yyyy-MM-dd

        Returns:
            {"total": 条数, "records": [{line_no, order_no, order_id, created_at, status,
             supplier_name, project_code, sku, name, brand, quantity,
             unit_price, amount}]}
            line_no 是明细行号（1 起），用于行级引用（order:PO0046#line:2）
        """
        adapter = get_adapter()
        rows = await adapter.search_order_lines(
            name=item_name, start_date=start_date, end_date=end_date
        )
        return _ok({"total": len(rows), "records": rows})

    @mcp.tool()
    async def order_statistics(
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> str:
        """采购统计：单量、总金额、均价、状态分布、按经费来源汇总。

        Args:
            start_date: 创建日期起，yyyy-MM-dd
            end_date: 创建日期止，yyyy-MM-dd

        Returns:
            {"order_count", "total_amount", "avg_amount",
             "by_status": {状态: {count, amount}}, "by_funding_source": {来源: 金额}}
        """
        adapter = get_adapter()
        stats = await adapter.order_statistics(start_date=start_date, end_date=end_date)
        return _ok(stats)

    @mcp.tool()
    async def order_set_status(order_id: int, status: str) -> str:
        """流转采购单状态。此操作影响单据生命周期，需人工审批。

        只改状态，不改内容。修改明细请用 order_update。

        Args:
            order_id: 采购单 ID
            status: 目标状态：draft、pending、approved、shipped、
                received、completed、cancelled

        Returns:
            变更后的采购单对象
        """
        if status not in OrderStatus.ALL:
            return _err(f"status 只能是 {list(OrderStatus.ALL)} 之一，收到: {status}")
        adapter = get_adapter()
        try:
            order = await adapter.set_order_status(order_id, status)
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        if not order:
            return _err(f"未找到采购单: {order_id}")
        return _ok(order.to_dict())
