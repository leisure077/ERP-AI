"""
引用详情解析：按 citation id 取回「现在这条记录长什么样」。

为什么需要它
------------
脚注渲染只用消息里的快照，所以"记录已被删除"不会让页面报错。
但用户点开一条引用时想知道的是**现在**：这批试剂还剩多少、这张单改了没有。
两件事分开：渲染用快照（永不失败），点击才实时取数（可能查不到）。

为什么返回 200 而不是 404
------------------------
"查不到"对引用来说是一种正常结果，不是接口错误。前端要显示的是
「该记录已不存在（可能已被出库或删除）」，而不是一个 HTTP 异常；
用 200 + found=false 可以让客户端只有一条处理路径，不必区分
"网络失败"与"记录不存在"两种错误。

为什么还要解析 id 字符串
--------------------
Commit D 起 citation 会带 `target`（取数参数），但库里已有的老引用没有。
解析作为兜底存在：id 的格式是后端自己定的，解析逻辑也留在后端，
前端永远不需要知道 `lot:` 后面为什么有个斜杠。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..mcp_server.adapters import get_adapter
from ..mcp_server.adapters.efficacy import resolve_as_of

# 查不到的原因分类：前端按 reason 决定文案，不再自己猜
REASON_NOT_FOUND = "not_found"
REASON_NOT_RESOLVABLE = "not_resolvable"
REASON_BAD_ID = "bad_id"

MESSAGES = {
    REASON_NOT_FOUND: "该记录已不存在（可能已被出库或删除）",
    REASON_NOT_RESOLVABLE: "聚合结果没有对应的单条记录，无法打开详情",
    REASON_BAD_ID: "引用标识无法识别",
}

_SUPPORTED = ("supplier", "item", "lot", "order", "query")


def _fail(citation_id: str, reason: str) -> Dict[str, Any]:
    return {
        "id": citation_id,
        "found": False,
        "reason": reason,
        "message": MESSAGES[reason],
    }


def parse_citation_id(citation_id: str) -> Optional[Dict[str, Any]]:
    """把 id 解析成取数参数。无法识别时返回 None。

    支持的形状（与 citation_policy 的生成规则一一对应）：
        supplier:SUP001
        item:R0103
        lot:R0103/B202610010001
        order:PO0046
        order:PO0046#line:2
        query:*
    """
    raw = (citation_id or "").strip()
    prefix, sep, rest = raw.partition(":")
    if not sep or prefix not in _SUPPORTED or not rest:
        return None

    if prefix == "query":
        return {"kind": "query"}

    if prefix == "order":
        order_no, mark, line_part = rest.partition("#line:")
        if not mark:
            return {"kind": "order", "order_no": rest}
        line_no = int(line_part) if line_part.isdigit() else None
        if line_no is None or line_no < 1:
            return None
        return {"kind": "order_line", "order_no": order_no, "line_no": line_no}

    if prefix == "lot":
        sku, slash, batch_no = rest.partition("/")
        if not slash or not sku or not batch_no:
            return None
        return {"kind": "lot", "sku": sku, "batch_no": batch_no}

    if prefix == "supplier":
        return {"kind": "supplier", "code": rest}

    return {"kind": "item", "sku": rest}


async def resolve_citation(citation_id: str) -> Dict[str, Any]:
    """按 id 取回当前记录。找不到时返回 found=False，不抛异常。"""
    parsed = parse_citation_id(citation_id)
    if parsed is None:
        return _fail(citation_id, REASON_BAD_ID)

    kind = parsed["kind"]
    if kind == "query":
        return _fail(citation_id, REASON_NOT_RESOLVABLE)

    adapter = get_adapter()
    # 详情展示的是"当前状态"，所以基准日取适配层当前值，
    # 与 citation 里记录的 as_of 可能不同——前端据此提示"引用快照早于当前"。
    current_as_of = resolve_as_of(getattr(adapter, "as_of", None)).isoformat()

    if kind == "supplier":
        hits = await adapter.search_suppliers(parsed["code"], limit=50)
        supplier = next((s for s in hits if s.code == parsed["code"]), None)
        if supplier is None:
            return _fail(citation_id, REASON_NOT_FOUND)
        return {
            "id": citation_id,
            "kind": kind,
            "found": True,
            "as_of": current_as_of,
            "data": supplier.to_dict(),
        }

    if kind == "item":
        item = await adapter.get_consumable_by_sku(parsed["sku"])
        if item is None:
            return _fail(citation_id, REASON_NOT_FOUND)
        return {
            "id": citation_id,
            "kind": kind,
            "found": True,
            "as_of": current_as_of,
            "data": item.to_dict(),
        }

    if kind == "lot":
        lots = await adapter.get_stock(parsed["sku"])
        lot = next((l for l in lots if l.batch_no == parsed["batch_no"]), None)
        if lot is None:
            return _fail(citation_id, REASON_NOT_FOUND)
        return {
            "id": citation_id,
            "kind": kind,
            "found": True,
            "as_of": current_as_of,
            "data": lot.to_dict(as_of=current_as_of),
        }

    # order / order_line
    page = await adapter.page_orders(order_no=parsed["order_no"], size=200)
    order = next((o for o in page.records if o.order_no == parsed["order_no"]), None)
    if order is None:
        return _fail(citation_id, REASON_NOT_FOUND)

    payload: Dict[str, Any] = {
        "id": citation_id,
        "kind": kind,
        "found": True,
        "as_of": current_as_of,
        "data": order.to_dict(),
    }
    if kind == "order_line":
        line_no = parsed["line_no"]
        lines = order.lines
        # 行号越界说明明细被删减过：明确告诉前端"这一行没了"，
        # 而不是返回相邻的一行让人误以为还是原来那条。
        if line_no > len(lines):
            return {
                "id": citation_id,
                "kind": kind,
                "found": False,
                "reason": REASON_NOT_FOUND,
                "message": f"该明细行已不存在（当前共 {len(lines)} 行）",
                "data": order.to_dict(),
            }
        line = lines[line_no - 1]
        payload["line"] = {"line_no": line_no, **line.to_dict()}
    return payload
