"""
主动巡检。

定位
----
对话式 Agent 是"被动问答"：用户不问，系统就不说话。实验室的实际节奏不是这样——
试剂会悄悄过期，缺口只有到用的时候才发现。巡检把四类异常主动算出来，
用结构化报告呈现，可作为每日早报。

口径来源（重要）
----------------
本模块**不实现任何判定逻辑**，只做聚合与呈现：

    临期批次   ← adapter.list_expiring_stock(days=30)
                 与 stock_expiring 工具调用同一个适配层方法，
                 内部用 efficacy.days_to_expiry，阈值 30 天，无第二套实现
    失效批次   ← adapter.page_stock() 后按 efficacy.lot_state 的 state 字段分类
                 只读 state，不重新判断日期
    安全库存缺口 ← adapter.list_warning_stock()
                 与 stock_warning 工具同源（可用量 vs safety_stock）
    在途超期单 ← adapter.page_orders(status=...) 后按 expected_date < as_of 过滤
                 这是本模块唯一新增的筛选条件（现有工具没有该维度）

为什么坚持复用
--------------
如果巡检自己按到期日重算一遍，就会出现"巡检说 12 个临期、工具说 15 个"这种
互相矛盾的结果。口径一旦分叉，用户不知道信哪个，整套数据也就失去可信度。
`test_patrol.py` 里有一条强断言：同一 as_of 下巡检的临期计数必须等于
stock_expiring 工具返回的条数，对不上即视为 bug。

关于 as_of
----------
默认取适配层的 as_of（MockAdapter 为固定的数据基准日），这样巡检结果与工具
完全一致、可复现。传入显式 as_of 属于"假设某一时点"的推演模式，此时结果
**有意**与工具当前口径不同，报告中会标注。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..mcp_server.adapters import get_adapter
from ..mcp_server.adapters.dto import OrderStatus
from ..mcp_server.adapters.efficacy import (
    EXPIRING_WINDOW_DAYS,
    STATE_EXPIRED,
    STATE_OPENED_EXPIRED,
    lot_state,
    resolve_as_of,
)
from ..agent.log_utils import agent_logger

# 临期窗口：与 stock_expiring 工具的默认值保持一致
EXPIRING_DAYS = EXPIRING_WINDOW_DAYS

# 在途超期只看这两个状态。
# 注意与 business_rules 的 OPEN_STATUSES 不同：那里把 shipped 也算在途用于查重，
# 这里只看"还没发货却已过期望日期"的单，shipped 说明已在路上，不属于超期未发。
OVERDUE_STATUSES = (OrderStatus.PENDING, OrderStatus.APPROVED)

# 分页取全量的上限。数据量超过时需要改为真正的翻页遍历。
_FETCH_ALL_SIZE = 5000


def _lot_brief(lot, as_of: str) -> Dict[str, Any]:
    state = lot_state(lot, as_of=as_of)
    return {
        "sku": lot.sku,
        "name": lot.name,
        "batch_no": lot.batch_no,
        "warehouse": lot.warehouse,
        "on_hand": lot.on_hand,
        "lot_expiry": lot.lot_expiry,
        "days_to_expiry": state["days_to_expiry"],
        "state": state["state"],
        "state_label": state["state_label"],
    }


def _order_brief(order, as_of: str) -> Dict[str, Any]:
    return {
        "order_no": order.order_no,
        "supplier_name": order.supplier_name,
        "status": order.status,
        "status_label": OrderStatus.LABEL.get(order.status, order.status),
        "expected_date": order.expected_date,
        "created_at": order.created_at,
        "total_amount": round(order.total_amount, 2),
        "project_code": order.project_code,
        "days_overdue": _days_overdue(order.expected_date, as_of),
    }


def _days_overdue(expected_date: Optional[str], as_of: str) -> Optional[int]:
    from ..mcp_server.adapters.efficacy import parse_date

    expected = parse_date(expected_date)
    base = parse_date(as_of)
    if expected is None or base is None:
        return None
    return (base - expected).days


async def patrol(as_of: Optional[str] = None) -> Dict[str, Any]:
    """执行一次巡检，返回结构化报告。"""
    adapter = get_adapter()
    adapter_as_of = getattr(adapter, "as_of", None)
    base = resolve_as_of(as_of if as_of is not None else adapter_as_of)
    base_iso = base.isoformat()
    # 是否属于"假设时点"推演：显式传入且与适配层基准日不同
    is_what_if = as_of is not None and str(as_of)[:10] != str(resolve_as_of(adapter_as_of))

    # ---- 1. 临期批次：与 stock_expiring 工具同一方法 ----
    expiring_lots = await adapter.list_expiring_stock(days=EXPIRING_DAYS, as_of=base_iso)
    expiring = [_lot_brief(lot, base_iso) for lot in expiring_lots]

    # ---- 2. 失效批次：只读 efficacy 给出的 state ----
    stock_page = await adapter.page_stock(current=1, size=_FETCH_ALL_SIZE, as_of=base_iso)
    expired: List[Dict[str, Any]] = []
    for lot in stock_page.records:
        state = lot_state(lot, as_of=base_iso)["state"]
        if state in (STATE_EXPIRED, STATE_OPENED_EXPIRED):
            expired.append(_lot_brief(lot, base_iso))

    # ---- 3. 安全库存缺口：与 stock_warning 工具同一方法 ----
    gaps = await adapter.list_warning_stock(as_of=base_iso)

    # ---- 4. 在途超期单 ----
    overdue: List[Dict[str, Any]] = []
    for status in OVERDUE_STATUSES:
        page = await adapter.page_orders(status=status, size=_FETCH_ALL_SIZE)
        for order in page.records:
            if not order.expected_date:
                continue
            if order.expected_date < base_iso:
                overdue.append(_order_brief(order, base_iso))
    overdue.sort(key=lambda row: row["expected_date"])

    report = {
        "as_of": base_iso,
        "what_if": is_what_if,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "thresholds": {
            "expiring_days": EXPIRING_DAYS,
            "overdue_statuses": list(OVERDUE_STATUSES),
        },
        "summary": {
            "expiring_batches": len(expiring),
            "expired_batches": len(expired),
            "stock_gaps": len(gaps),
            "overdue_orders": len(overdue),
            "total_findings": len(expiring) + len(expired) + len(gaps) + len(overdue),
        },
        "expiring_batches": expiring,
        "expired_batches": expired,
        "stock_gaps": gaps,
        "overdue_orders": overdue,
    }
    return report


def render_text(report: Dict[str, Any]) -> str:
    """把报告渲染成便于扫读的文本（供日志/早报使用）。"""
    s = report["summary"]
    lines = [
        f"实验室耗材巡检 · 基准日 {report['as_of']}",
        f"临期 {s['expiring_batches']} · 失效 {s['expired_batches']} · "
        f"缺口 {s['stock_gaps']} · 在途超期 {s['overdue_orders']}",
    ]
    if report.get("what_if"):
        lines.append("（假设时点推演，与工具当前口径不一致）")

    if report["expiring_batches"]:
        lines.append("\n【临期批次】")
        for row in report["expiring_batches"][:20]:
            lines.append(
                f"  {row['sku']} {row['name']} 批号{row['batch_no']} "
                f"剩余{row['days_to_expiry']}天（{row['lot_expiry']}）"
            )
        if len(report["expiring_batches"]) > 20:
            lines.append(f"  …… 另有 {len(report['expiring_batches']) - 20} 条")

    if report["stock_gaps"]:
        lines.append("\n【安全库存缺口】")
        for row in report["stock_gaps"][:20]:
            lines.append(
                f"  {row['sku']} {row['name']} 可用{row['usable_on_hand']} / "
                f"安全{row['safety_stock']}，缺{row['gap']}"
            )
        if len(report["stock_gaps"]) > 20:
            lines.append(f"  …… 另有 {len(report['stock_gaps']) - 20} 条")

    if report["overdue_orders"]:
        lines.append("\n【在途超期采购单】")
        for row in report["overdue_orders"][:20]:
            lines.append(
                f"  {row['order_no']} {row['supplier_name']} "
                f"{row['status_label']} 期望{row['expected_date']}，超期{row['days_overdue']}天"
            )

    if report["expired_batches"]:
        lines.append("\n【已失效批次】")
        for row in report["expired_batches"][:20]:
            lines.append(
                f"  {row['sku']} {row['name']} 批号{row['batch_no']} "
                f"{row['state_label']}（{row['lot_expiry']}，{row['on_hand']}）"
            )
        if len(report["expired_batches"]) > 20:
            lines.append(f"  …… 另有 {len(report['expired_batches']) - 20} 条")

    return "\n".join(lines)


async def patrol_and_log(as_of: Optional[str] = None) -> Dict[str, Any]:
    """跑一次巡检并写日志，返回报告。供外部调度器（cron / 定时任务）调用。"""
    report = await patrol(as_of=as_of)
    agent_logger.info(
        "Patrol finished: " + json.dumps(report["summary"], ensure_ascii=False)
    )
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="实验室耗材主动巡检")
    parser.add_argument("--as-of", default=None, help="基准日 yyyy-MM-dd，默认取适配层的 as_of")
    parser.add_argument("--out", default=None, help="把 JSON 报告写入该路径")
    parser.add_argument("--text", action="store_true", help="输出便于阅读的文本而非 JSON")
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="有异常时以退出码 1 结束，便于 cron 判断是否需要告警",
    )
    args = parser.parse_args(argv)

    try:
        report = asyncio.run(patrol(as_of=args.as_of))
    except Exception as exc:  # noqa: BLE001 - CLI 需要给出可读错误
        print(f"巡检失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    output = render_text(report) if args.text else json.dumps(report, ensure_ascii=False, indent=2)
    print(output)

    if args.out:
        from pathlib import Path

        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.fail_on_findings and report["summary"]["total_findings"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
