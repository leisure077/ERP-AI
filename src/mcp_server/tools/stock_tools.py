"""
批次库存 MCP 工具。

    stock_warning / stock_page / stock_summary / stock_lots /
    stock_receive / stock_issue / stock_expiring

实验室语境下"库存"不是一个数字，而是带批号与效期的实物集合。可用量由
adapters.efficacy 统一判定（过期、开瓶超期不计入），本文件的查询与出库
共用同一套判定，不各写一套。
"""
import json
from typing import Optional

from fastmcp import FastMCP

from ..adapters import get_adapter
from ..adapters.efficacy import resolve_as_of


def _ok(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False, indent=2)


def register_stock_tools(mcp: FastMCP):
    """注册批次库存工具到 MCP Server。"""

    @mcp.tool()
    async def stock_warning() -> str:
        """列出可用量低于安全库存的物料缺口清单（按物料聚合，不是按批次）。

        可用量已排除已过期与开瓶超期的批次——账面有货但批次失效，仍算缺口。

        Returns:
            {"total": 缺口物料数, "as_of": 基准日,
             "records": [{sku, name, brand, spec, unit, usable_on_hand,
                          safety_stock, gap, storage, is_hazardous, ref_price}]}
        """
        adapter = get_adapter()
        rows = await adapter.list_warning_stock()
        return _ok(
            {
                "total": len(rows),
                "as_of": resolve_as_of(getattr(adapter, "as_of", None)).isoformat(),
                "records": rows,
            }
        )

    @mcp.tool()
    async def stock_page(
        current: int = 1,
        size: int = 10,
        name: Optional[str] = None,
        sku: Optional[str] = None,
        warehouse: Optional[str] = None,
    ) -> str:
        """分页查询批次库存。

        Args:
            current: 页码，从 1 开始
            size: 每页条数，默认 10
            name: 物料名称关键字（可选）
            sku: 物料编码（可选，精确匹配）
            warehouse: 仓库关键字（可选）：常温库、4℃冷库、-20℃冰箱、-80℃冰箱、危化品库

        Returns:
            {"records": [批次对象], "total": n, "current": c, "size": s,
             "pages": p, "as_of": 基准日}
        """
        adapter = get_adapter()
        page = await adapter.page_stock(
            current=current, size=size, name=name, sku=sku, warehouse=warehouse
        )
        return _ok(page.to_dict())

    @mcp.tool()
    async def stock_summary() -> str:
        """库存总览：物料数、批次数、总库存量、预警数、临期数、过期数、总货值。

        Returns:
            {"total_sku", "total_lots", "total_on_hand", "warning_count",
             "expiring_count", "expired_count", "total_value", "as_of"}
        """
        adapter = get_adapter()
        summary = await adapter.stock_summary()
        payload = summary.to_dict()
        payload["as_of"] = resolve_as_of(getattr(adapter, "as_of", None)).isoformat()
        return _ok(payload)

    @mcp.tool()
    async def stock_lots(sku: str) -> str:
        """查询单个物料编码的全部批次，按效期升序（最早到期在前）。

        每个批次带 usable / state / days_to_expiry，由统一判定逻辑给出。
        可用量合计 = 各批次 on_hand 中 usable 为 true 的部分之和。

        Args:
            sku: 物料编码，例如 R0103

        Returns:
            {"sku", "name", "lot_count", "usable_on_hand", "as_of", "records": [批次对象]}
        """
        adapter = get_adapter()
        lots = await adapter.get_stock(sku)
        if not lots:
            return _err(f"物料 {sku} 没有库存批次记录")

        as_of = resolve_as_of(getattr(adapter, "as_of", None)).isoformat()
        records = [lot.to_dict(as_of=as_of) for lot in lots]
        return _ok(
            {
                "sku": sku,
                "name": lots[0].name,
                "lot_count": len(records),
                "usable_on_hand": sum(r["on_hand"] for r in records if r["usable"]),
                "as_of": as_of,
                "records": records,
            }
        )

    @mcp.tool()
    async def stock_receive(
        sku: str,
        quantity: int,
        batch_no: Optional[str] = None,
        lot_expiry: Optional[str] = None,
        warehouse: Optional[str] = None,
    ) -> str:
        """入库（收货）。此操作会改动库存台账，需人工审批。

        Args:
            sku: 物料编码
            quantity: 入库数量，必须大于 0
            batch_no: 批号，缺省自动生成
            lot_expiry: 批次有效期，格式 yyyy-MM-dd，缺省按 365 天计算
            warehouse: 目标仓库，缺省按物料存储条件自动选择；
                危化品默认入危化品库

        Returns:
            新建的批次对象
        """
        if quantity <= 0:
            return _err("入库数量必须大于 0")
        adapter = get_adapter()
        try:
            lot = await adapter.receive_stock(
                sku=sku,
                quantity=quantity,
                warehouse=warehouse,
                batch_no=batch_no,
                lot_expiry=lot_expiry,
            )
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        except NotImplementedError as exc:
            # 本工具已走完人工审批才执行到这里，异常穿透只会让模型拿到一句堆栈、
            # 用户以为货已入。实现把 NotImplementedError 放在方法首句，保证抛出时台账未动。
            return _err(f"上游 {adapter.name} 不支持直接入库，库存台账未改动。{exc}")
        return _ok(lot.to_dict())

    @mcp.tool()
    async def stock_issue(sku: str, quantity: int) -> str:
        """出库（领用）。此操作会扣减库存台账且不可逆，需人工审批。

        扣减规则：只消耗可用批次，按效期升序先进先出。

        Args:
            sku: 物料编码
            quantity: 出库数量，必须大于 0

        Returns:
            {"sku", "name", "requested", "issued", "short",
             "consumed": [{batch_no, quantity, lot_expiry}]}
            short > 0 表示可用库存不足，实际扣减量小于请求量
        """
        if quantity <= 0:
            return _err("出库数量必须大于 0")
        adapter = get_adapter()
        try:
            result = await adapter.issue_stock(sku, quantity)
        except (KeyError, ValueError) as exc:
            return _err(str(exc))
        except NotImplementedError as exc:
            return _err(f"上游 {adapter.name} 不支持直接出库，库存台账未改动。{exc}")
        return _ok(result)

    @mcp.tool()
    async def stock_expiring(days: int = 30) -> str:
        """列出窗口内即将到期的批次（默认 30 天），按效期升序。

        已过期批次不在本工具结果中，请用 stock_lots 查看单物料的完整批次状态。

        Args:
            days: 临期窗口天数，默认 30

        Returns:
            {"days": 窗口天数, "total": 数量, "as_of": 基准日, "records": [批次对象]}
        """
        if days <= 0:
            return _err("days 必须大于 0")
        adapter = get_adapter()
        lots = await adapter.list_expiring_stock(days=days)
        as_of = resolve_as_of(getattr(adapter, "as_of", None)).isoformat()
        return _ok(
            {
                "days": days,
                "total": len(lots),
                "as_of": as_of,
                "records": [lot.to_dict(as_of=as_of) for lot in lots],
            }
        )
