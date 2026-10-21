"""
批次可用性判定。

实验室耗材场景下，"账面上有库存"和"这批能用"是两件事：
- 超过有效期的批次不能用于实验；
- 已开瓶且超过开瓶效期的批次同样失效（开瓶效期通常远短于原厂效期）。

这套判定被库存查询、规则引擎、主动巡检三处共用，因此单独成模块。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, Optional

# 数据基准日。种子数据全部以该日期为锚点生成，使效期、临期、订单账期
# 在任何机器、任何时间运行都得到一致结果。这是评测可复现的前提。
DEFAULT_AS_OF = "2026-10-01"

# 临期预警窗口（天）
EXPIRING_WINDOW_DAYS = 30

# 批次状态
STATE_EXPIRED = "expired"
STATE_EXPIRING = "expiring"
STATE_OPENED_EXPIRED = "opened_expired"
STATE_OK = "ok"

STATE_LABEL = {
    STATE_EXPIRED: "已过期",
    STATE_EXPIRING: "临期",
    STATE_OPENED_EXPIRED: "开瓶超期",
    STATE_OK: "正常",
}


def parse_date(value: Optional[str]) -> Optional[date]:
    """解析 yyyy-MM-dd 日期，失败返回 None。"""
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def resolve_as_of(as_of: Optional[str] = None) -> date:
    """确定基准日。未指定时使用 DEFAULT_AS_OF 而非系统当天，保证可复现。"""
    parsed = parse_date(as_of) if as_of else None
    return parsed or parse_date(DEFAULT_AS_OF)


def lot_state(lot: Any, as_of: Optional[str] = None) -> Dict[str, Any]:
    """判定单个批次的可用性与状态。

    返回 days_to_expiry（距过期天数，负数为已过期）、usable、state、state_label。
    """
    base = resolve_as_of(as_of)

    expiry = parse_date(getattr(lot, "lot_expiry", None))
    days_to_expiry = (expiry - base).days if expiry else None

    opened_expiry = parse_date(getattr(lot, "opened_expiry", None))
    opened_at = parse_date(getattr(lot, "opened_at", None))

    if opened_at and opened_expiry and base > opened_expiry:
        # 开瓶超期优先级高于原厂效期：即便未到原厂效期也不能再用
        return {
            "days_to_expiry": (opened_expiry - base).days,
            "usable": False,
            "state": STATE_OPENED_EXPIRED,
            "state_label": STATE_LABEL[STATE_OPENED_EXPIRED],
        }

    if expiry and base > expiry:
        return {
            "days_to_expiry": days_to_expiry,
            "usable": False,
            "state": STATE_EXPIRED,
            "state_label": STATE_LABEL[STATE_EXPIRED],
        }

    if days_to_expiry is not None and days_to_expiry <= EXPIRING_WINDOW_DAYS:
        return {
            "days_to_expiry": days_to_expiry,
            "usable": True,
            "state": STATE_EXPIRING,
            "state_label": STATE_LABEL[STATE_EXPIRING],
        }

    return {
        "days_to_expiry": days_to_expiry,
        "usable": True,
        "state": STATE_OK,
        "state_label": STATE_LABEL[STATE_OK],
    }


def is_expiring_soon(lot: Any, days: int = EXPIRING_WINDOW_DAYS, as_of: Optional[str] = None) -> bool:
    """是否在窗口内临期。已过期与开瓶超期不算临期，由巡检单独归类。"""
    state = lot_state(lot, as_of=as_of)
    if state["state"] != STATE_EXPIRING:
        return False
    return state["days_to_expiry"] is not None and state["days_to_expiry"] <= days
