"""
业务规则引擎。

设计取舍
--------
配置文件只声明"哪些规则生效、作用于哪些工具、违反时怎么办"，判定逻辑写在
本模块的 async 函数里。没有实现通用表达式 DSL：自写求值器要处理类型比较、
缺失字段、日期解析与注入风险，成本远高于收益，而"策略在配置、判定在代码"
更容易审计和单元测试。

失败处理
--------
规则执行抛异常时采用 **fail-open + 显式告警**：不拦截工具调用，但返回一条
warn 级 Violation，让模型和调用方看到"这条规则没跑成"。

理由：规则检查与工具本身共用同一个 Adapter。若 Adapter 不可用，真正的写操作
同样会失败，所以此时拦截并不能额外保护数据；反而会在 Adapter 抖动时把全部
写操作卡死。选择让故障显性可见，而不是静默放行——告警会出现在工具结果里。

注意这不等于"合规可以不查"：如果将来接入的是外部合规服务（独立的失败域），
应当改为 fail-closed，并在本注释处留下变更理由。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

import yaml

from ..mcp_server.adapters import get_adapter
from ..mcp_server.adapters.dto import HazardClass, OrderStatus
from ..mcp_server.adapters.efficacy import lot_state, resolve_as_of
from .log_utils import agent_logger

CONFIG_PATH = Path(__file__).with_name("business_rules.yaml")

SEVERITY_BLOCK = "block"
SEVERITY_WARN = "warn"

# 在途状态：这些状态下的采购单尚未完成，重复下单会造成积压
OPEN_STATUSES = (OrderStatus.PENDING, OrderStatus.APPROVED, OrderStatus.SHIPPED)


@dataclass
class RuleSpec:
    """一条规则的声明部分。"""

    id: str
    description: str = ""
    applies_to: Sequence[str] = ()
    on_violation: str = SEVERITY_WARN
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)

    def matches(self, tool_name: str) -> bool:
        return self.enabled and tool_name in self.applies_to


@dataclass
class Violation:
    """一次规则违反。"""

    rule_id: str
    severity: str
    message: str
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# 规则实现：每个函数拿到 (args, adapter, params)，返回 Violation 或 None
# ---------------------------------------------------------------------------

RuleCheck = Callable[[Dict[str, Any], Any, Dict[str, Any]], Awaitable[Optional[Violation]]]


async def _check_hazard_supplier_license(args, adapter, params) -> Optional[Violation]:
    """危化品采购需供应商具备经营资质。"""
    supplier_code = args.get("supplier_code")
    lines = args.get("lines") or []
    if not supplier_code or not lines:
        return None

    supplier = await adapter.get_supplier(str(supplier_code))
    if supplier is None:
        # 未知供应商交给工具自己报错，规则不越权
        return None
    if supplier.hazard_license:
        return None

    hazardous: List[str] = []
    for line in lines:
        sku = (line or {}).get("sku") if isinstance(line, dict) else None
        if not sku:
            continue
        item = await adapter.get_consumable_by_sku(sku)
        if item is not None and item.hazard_class:
            label = HazardClass.LABEL.get(item.hazard_class, item.hazard_class)
            hazardous.append(f"{item.sku} {item.name}（{label}）")

    if not hazardous:
        return None

    return Violation(
        rule_id="hazard_supplier_license",
        severity=SEVERITY_BLOCK,
        message=(
            f"供应商「{supplier.name}」没有危化品经营许可证，不能采购危化品："
            f"{'、'.join(hazardous)}。请改用有资质的供应商。"
        ),
        detail={
            "supplier_code": supplier.code,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "hazard_license": None,
            "hazardous_items": hazardous,
        },
    )


async def _check_stock_issue_within_usable(args, adapter, params) -> Optional[Violation]:
    """出库不得超过可用量（过期与开瓶超期批次不计入）。"""
    sku = args.get("sku")
    quantity = args.get("quantity")
    if not sku or not isinstance(quantity, (int, float)) or quantity <= 0:
        return None

    base = resolve_as_of(getattr(adapter, "as_of", None)).isoformat()
    lots = await adapter.get_stock(sku)
    if not lots:
        # 没有批次记录时交给工具报错
        return None

    usable = sum(lot.on_hand for lot in lots if lot_state(lot, as_of=base)["usable"])
    if quantity <= usable:
        return None

    item = await adapter.get_consumable_by_sku(sku)
    unit = item.unit if item else ""
    name = item.name if item else sku
    return Violation(
        rule_id="stock_issue_within_usable",
        severity=SEVERITY_BLOCK,
        message=(
            f"{sku} {name} 当前可用量仅 {usable} {unit}，无法出库 {quantity} {unit}。"
            f"账面量可能更高，但已过期或开瓶超期的批次不能用于实验。"
        ),
        detail={"sku": sku, "requested": quantity, "usable": usable, "as_of": base},
    )


async def _check_duplicate_purchase_window(args, adapter, params) -> Optional[Violation]:
    """同一物料在窗口期内已有在途采购单时提示。"""
    lines = args.get("lines") or []
    skus = {line.get("sku") for line in lines if isinstance(line, dict) and line.get("sku")}
    if not skus:
        return None

    window_days = int(params.get("window_days", 90))
    base = resolve_as_of(getattr(adapter, "as_of", None))
    cutoff = (base - timedelta(days=window_days)).isoformat()

    hits: Dict[str, List[str]] = {}
    for status in OPEN_STATUSES:
        page = await adapter.page_orders(status=status, size=200)
        for order in page.records:
            if order.created_at < cutoff:
                continue
            for line in order.lines:
                if line.sku in skus:
                    hits.setdefault(line.sku, []).append(order.order_no)

    if not hits:
        return None

    parts = [f"{sku}（{', '.join(orders)}）" for sku, orders in hits.items()]
    return Violation(
        rule_id="duplicate_purchase_window",
        severity=SEVERITY_WARN,
        message=(
            f"以下物料在近 {window_days} 天内已有在途采购单：{'、'.join(parts)}。"
            f"如果这是补货或分批到货可以继续；否则请确认是否需要重复下单。"
        ),
        detail={"window_days": window_days, "in_flight": hits},
    )


RULE_CHECKS: Dict[str, RuleCheck] = {
    "hazard_supplier_license": _check_hazard_supplier_license,
    "stock_issue_within_usable": _check_stock_issue_within_usable,
    "duplicate_purchase_window": _check_duplicate_purchase_window,
}


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class BusinessRuleEngine:
    """按配置执行适用于某个工具调用的规则。"""

    def __init__(self, specs: Sequence[RuleSpec], enabled: bool = True):
        self.specs = list(specs)
        self.enabled = enabled

    @classmethod
    def from_config(cls, config_path: Optional[Path] = None) -> "BusinessRuleEngine":
        """从 YAML 加载。文件缺失或格式错误时返回空引擎（降级不阻断启动）。"""
        path = Path(config_path) if config_path else CONFIG_PATH
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            agent_logger.warning(f"业务规则配置缺失，规则引擎降级为空: {path}")
            return cls([], enabled=False)
        except yaml.YAMLError as exc:
            agent_logger.warning(f"业务规则配置解析失败，规则引擎降级为空: {exc}")
            return cls([], enabled=False)

        specs: List[RuleSpec] = []
        for row in raw.get("rules") or []:
            rule_id = (row or {}).get("id")
            if not rule_id:
                continue
            if rule_id not in RULE_CHECKS:
                # 声明了但没有实现：显式告警，避免"配了以为生效"
                agent_logger.warning(f"业务规则 {rule_id} 没有对应实现，已忽略")
                continue
            severity = row.get("on_violation", SEVERITY_WARN)
            if severity not in (SEVERITY_BLOCK, SEVERITY_WARN):
                agent_logger.warning(f"业务规则 {rule_id} 的 on_violation 非法，按 warn 处理")
                severity = SEVERITY_WARN
            specs.append(
                RuleSpec(
                    id=rule_id,
                    description=row.get("description", ""),
                    applies_to=tuple(row.get("applies_to") or ()),
                    on_violation=severity,
                    enabled=bool(row.get("enabled", True)),
                    params=dict(row.get("params") or {}),
                )
            )
        return cls(specs, enabled=bool(raw.get("enabled", True)))

    def active_rule_ids(self, tool_name: str) -> List[str]:
        if not self.enabled:
            return []
        return [spec.id for spec in self.specs if spec.matches(tool_name)]

    async def evaluate(self, tool_name: str, args: Dict[str, Any]) -> List[Violation]:
        """执行适用于该工具的规则，返回全部违反项（可能为空）。"""
        if not self.enabled:
            return []

        adapter = get_adapter()
        violations: List[Violation] = []
        for spec in self.specs:
            if not spec.matches(tool_name):
                continue
            check = RULE_CHECKS[spec.id]
            try:
                violation = await check(args or {}, adapter, spec.params)
            except Exception as exc:  # noqa: BLE001 - 规则失败不应中断对话
                agent_logger.warning(
                    f"业务规则 {spec.id} 执行失败（fail-open）: {type(exc).__name__}"
                )
                violations.append(
                    Violation(
                        rule_id=spec.id,
                        severity=SEVERITY_WARN,
                        message=(
                            f"规则「{spec.description or spec.id}」本次未能执行"
                            f"（{type(exc).__name__}），结果未经该规则校验。"
                        ),
                        detail={"error": type(exc).__name__},
                    )
                )
                continue

            if violation is None:
                continue
            # 声明里的 on_violation 是最终裁决，判定函数只负责"是否违反"
            violation.severity = spec.on_violation
            violations.append(violation)

        return violations

    @staticmethod
    def blocking(violations: Sequence[Violation]) -> List[Violation]:
        return [v for v in violations if v.severity == SEVERITY_BLOCK]

    @staticmethod
    def warnings(violations: Sequence[Violation]) -> List[Violation]:
        return [v for v in violations if v.severity == SEVERITY_WARN]
