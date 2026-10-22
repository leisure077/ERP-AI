"""
引用溯源策略表。

设计约束
--------
1. 打标不在工具内部进行。工具继续返回纯 DTO，策略集中在本文件，
   新增或调整只改一处，25 个工具不各写一套判定。
2. citation id 只表达"身份"，不承载时点与内容：时点在 ``as_of`` 字段，
   人读信息在 ``label`` 字段。理由见 docs/CITATION.md ①。
3. id 一律使用上游稳定业务键（code / sku / batch_no / order_no），
   不使用整型 id —— ERPNextAdapter 的整型 id 由 hash() 派生，跨进程不稳定。
4. ``computed`` 类型必须给出 ``open`` / ``open_args``，明确"点了之后打开什么"。
   若让前端自己去猜，就等于把业务知识放到渲染层。

谁在消费本表
------------
``src/agent/middlewares/citations.py``：工具返回后解析 JSON、注入 ``citations`` 数组。
表以外的工具（图表、搜索、记忆、HITL）一律不打标。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

KIND_RECORD = "record"      # 指向一条真实记录，可点击查看
KIND_COMPUTED = "computed"  # 聚合/计算值，无单行实体，但知道去哪个工具看来源
KIND_QUERY = "query"        # 纯聚合结果，不可点击

# 字段上限：单条工具结果最多注入多少条 citation。
# 分页一页 10 条、检索上限 20 条，50 足够覆盖；超出的截断并记数，
# 避免一次 stock_page(size=200) 把上下文塞满。
MAX_CITATIONS_PER_RESULT = 50


@dataclass
class CitationContext:
    """打标时的环境信息。"""

    as_of: str                     # 本次查询的基准日
    what_if: bool = False          # 与适配层当前基准日不同时为推演


@dataclass
class Citation:
    """一条引用。字段名即前端消费的 JSON 键名。"""

    id: str
    kind: str
    label: str
    as_of: str
    what_if: bool = False
    open: Optional[str] = None
    open_args: Dict[str, Any] = field(default_factory=dict)
    # 取数参数：id 表达"是谁"，target 表达"怎么取回来"，label 表达"人怎么读"。
    # 分开之后详情接口不必解析 id 字符串（批号里带斜杠、行号带 #），
    # "点击时当前行是否还是当初那一行"也有可比字段。
    target: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "as_of": self.as_of,
            "what_if": self.what_if,
        }
        # open 仅在 computed 时出现，缺失即代表"不可点击来源"
        if self.open:
            payload["open"] = self.open
            payload["open_args"] = dict(self.open_args)
        if self.target:
            payload["target"] = dict(self.target)
        return payload


# --------------------------------------------------------------------------
# 格式化助手
# --------------------------------------------------------------------------


def _money(value: Any) -> str:
    try:
        return f"¥{float(value):.2f}"
    except (TypeError, ValueError):
        return "¥?"


def _join(bits: List[Any]) -> str:
    return " · ".join(str(b) for b in bits if b not in (None, "", []))


def _expiry_phrase(days: Any) -> Optional[str]:
    if not isinstance(days, int):
        return None
    if days < 0:
        return f"已过期 {abs(days)} 天"
    return f"剩余 {days} 天"


# --------------------------------------------------------------------------
# 各实体的 citation 构造
# --------------------------------------------------------------------------


def _supplier(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    bits = [
        row.get("name"),
        row.get("code"),
        f"信用 {row['credit_rating']}" if row.get("credit_rating") else None,
        "危化资质有" if row.get("hazard_license") else "无危化资质",
    ]
    if row.get("status_label"):
        bits.append(row["status_label"])
    return Citation(
        id=f"supplier:{row.get('code')}",
        kind=KIND_RECORD,
        label=_join(bits),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        target={"code": row.get("code")},
    )


def _item(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    name_spec = _join([row.get("name"), row.get("spec")])
    unit = row.get("unit") or "件"
    bits = [
        name_spec,
        row.get("purity"),
        row.get("brand"),
        f"{_money(row.get('ref_price'))}/{unit}" if row.get("ref_price") is not None else None,
        row.get("hazard_label"),
    ]
    return Citation(
        id=f"item:{row.get('sku')}",
        kind=KIND_RECORD,
        label=_join(bits),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        target={"sku": row.get("sku")},
    )


def _price_row(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    """比价结果里的单品牌行。字段比完整物料对象少，不能复用 _item。"""
    return Citation(
        id=f"item:{row.get('sku')}",
        kind=KIND_RECORD,
        label=_join(
            [
                row.get("brand"),
                row.get("catalog_no"),
                _money(row.get("ref_price")) if row.get("ref_price") is not None else None,
                "最便宜" if row.get("is_cheapest") else None,
            ]
        ),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        target={"sku": row.get("sku")},
    )


def _lot(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    bits = [
        _join([row.get("name"), f"批号 {row.get('batch_no')}"]),
        _expiry_phrase(row.get("days_to_expiry")),
        row.get("state_label") or row.get("state"),
        f"账面 {row['on_hand']}" if row.get("on_hand") is not None else None,
    ]
    return Citation(
        id=f"lot:{row.get('sku')}/{row.get('batch_no')}",
        kind=KIND_RECORD,
        label=_join(bits),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        target={"sku": row.get("sku"), "batch_no": row.get("batch_no")},
    )


def _order(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    lines = row.get("lines") or []
    bits = [
        row.get("order_no"),
        row.get("supplier_name"),
        _money(row.get("total_amount")) if row.get("total_amount") is not None else None,
        row.get("status_label") or row.get("status"),
        f"{len(lines)} 行明细" if lines else None,
        row.get("project_code"),
    ]
    return Citation(
        id=f"order:{row.get('order_no')}",
        kind=KIND_RECORD,
        label=_join(bits),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        target={"order_no": row.get("order_no")},
    )


def _order_line(row: Dict[str, Any], ctx: CitationContext) -> Citation:
    line_no = row.get("line_no")
    # line_no 缺失说明上游实现没按契约返回；退化为订单级引用，
    # 而不是造一个 "#line:None" 这种看似合法却查不到的 id。
    if not isinstance(line_no, int) or line_no < 1:
        return _order(row, ctx)

    unit_price = row.get("unit_price")
    price_part = f"× {_money(unit_price)}" if unit_price is not None else None
    return Citation(
        id=f"order:{row.get('order_no')}#line:{line_no}",
        kind=KIND_RECORD,
        label=_join(
            [
                f"{row.get('order_no')} 第{line_no}行",
                _join([row.get("sku"), row.get("name")]),
                f"{row.get('quantity')} {price_part}" if price_part else row.get("quantity"),
                _money(row.get("amount")) if row.get("amount") is not None else None,
            ]
        ),
        as_of=ctx.as_of,
        what_if=ctx.what_if,
        # 行级引用额外带 sku：详情接口回来时可比对"当前第 N 行还是不是这条物料"，
        # 这就是漂移检测的数据基础，不需要回头解析 label 文本。
        target={
            "order_no": row.get("order_no"),
            "line_no": line_no,
            "sku": row.get("sku"),
        },
    )


# --------------------------------------------------------------------------
# 各工具的提取器：payload -> List[Citation]
# --------------------------------------------------------------------------


def _each(builder: Callable[[Dict[str, Any], CitationContext], Citation]):
    def build(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
        records = payload.get("records") or []
        return [builder(r, ctx) for r in records if isinstance(r, dict)]

    return build


def _single(builder: Callable[[Dict[str, Any], CitationContext], Citation]):
    def build(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
        return [builder(payload, ctx)]

    return build


def _stock_warning(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
    """按 SKU 聚合的缺口清单。

    kind=computed 而非 record：可用量是跨批次汇总出来的，点不到"某一行"。
    因此必须显式给出打开目标——该 SKU 的批次列表。
    """
    out: List[Citation] = []
    for row in payload.get("records") or []:
        if not isinstance(row, dict):
            continue
        out.append(
            Citation(
                id=f"item:{row.get('sku')}",
                kind=KIND_COMPUTED,
                label=_join(
                    [
                        _join([row.get("name"), row.get("spec")]),
                        f"可用 {row.get('usable_on_hand')}",
                        f"安全 {row.get('safety_stock')}",
                        f"缺口 {row.get('gap')}",
                    ]
                ),
                as_of=ctx.as_of,
                what_if=ctx.what_if,
                open="stock_lots",
                open_args={"sku": row.get("sku")},
                target={"sku": row.get("sku")},
            )
        )
    return out


def _stock_summary(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
    return [
        Citation(
            id="query:stock_summary",
            kind=KIND_QUERY,
            label=_join(
                [
                    f"{payload.get('total_sku')} 个物料",
                    f"{payload.get('total_lots')} 个批次",
                    f"货值 {_money(payload.get('total_value'))}",
                    f"预警 {payload.get('warning_count')}",
                    f"临期 {payload.get('expiring_count')}",
                    f"过期 {payload.get('expired_count')}",
                ]
            ),
            as_of=ctx.as_of,
            what_if=ctx.what_if,
        )
    ]


def _stock_issue(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
    sku = payload.get("sku") or ""
    name = payload.get("name") or ""
    consumed = [c for c in (payload.get("consumed") or []) if isinstance(c, dict)]

    out: List[Citation] = []
    for row in consumed:
        out.append(
            Citation(
                id=f"lot:{sku}/{row.get('batch_no')}",
                kind=KIND_RECORD,
                label=_join(
                    [
                        _join([name, f"批号 {row.get('batch_no')}"]),
                        f"扣减 {row.get('quantity')}",
                        f"效期 {row.get('lot_expiry')}" if row.get("lot_expiry") else None,
                    ]
                ),
                as_of=ctx.as_of,
                what_if=ctx.what_if,
            )
        )

    total = sum(int(c.get("quantity") or 0) for c in consumed)
    tail = []
    if payload.get("short"):
        tail.append(f"缺口 {payload.get('short')}")
    out.append(
        Citation(
            id="query:stock_issue",
            kind=KIND_QUERY,
            label=_join(
                [
                    f"出库 {sku} {name}".strip(),
                    f"扣减 {len(consumed)} 批、合计 {total} 单位",
                    f"申请 {payload.get('requested')}",
                    f"实际 {payload.get('issued')}",
                    *tail,
                ]
            ),
            as_of=ctx.as_of,
            what_if=ctx.what_if,
        )
    )
    return out


def _price_compare(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
    out = [_price_row(r, ctx) for r in (payload.get("records") or []) if isinstance(r, dict)]
    name = payload.get("matched_name") or payload.get("query") or ""
    spec = payload.get("spec") or ""
    spread = payload.get("price_spread_pct")
    label = _join(
        [
            f"比价 {name} {spec}".strip(),
            f"{payload.get('count')} 个品牌",
            f"价差 {spread}%" if spread is not None else None,
        ]
    )
    out.append(
        Citation(
            id=f"query:price_compare:{name}@{spec}",
            kind=KIND_QUERY,
            label=label,
            as_of=ctx.as_of,
            what_if=ctx.what_if,
        )
    )
    return out


def _order_statistics(payload: Dict[str, Any], ctx: CitationContext) -> List[Citation]:
    by_source = payload.get("by_funding_source") or {}
    return [
        Citation(
            id="query:order_statistics",
            kind=KIND_QUERY,
            label=_join(
                [
                    f"{payload.get('order_count')} 单",
                    f"总额 {_money(payload.get('total_amount'))}",
                    f"均价 {_money(payload.get('avg_amount'))}",
                    f"{len(by_source)} 个经费来源" if by_source else None,
                ]
            ),
            as_of=ctx.as_of,
            what_if=ctx.what_if,
        )
    ]


# --------------------------------------------------------------------------
# 策略表：工具名 -> 提取器
# --------------------------------------------------------------------------

POLICY: Dict[str, Callable[[Dict[str, Any], CitationContext], List[Citation]]] = {
    # 供应商
    "supplier_search": _each(_supplier),
    "supplier_page": _each(_supplier),
    "supplier_get": _single(_supplier),
    "supplier_create": _single(_supplier),
    "supplier_set_status": _single(_supplier),
    # 物料
    "item_search": _each(_item),
    "item_page": _each(_item),
    "item_get": _single(_item),
    "item_by_supplier": _each(_item),
    "item_create": _single(_item),
    "item_price_compare": _price_compare,
    # 批次库存
    "stock_page": _each(_lot),
    "stock_lots": _each(_lot),
    "stock_expiring": _each(_lot),
    "stock_warning": _stock_warning,
    "stock_summary": _stock_summary,
    "stock_receive": _single(_lot),
    "stock_issue": _stock_issue,
    # 采购单
    "order_create": _single(_order),
    "order_update": _single(_order),
    "order_page": _each(_order),
    "order_get": _single(_order),
    "order_search_lines": _each(_order_line),
    "order_statistics": _order_statistics,
    "order_set_status": _single(_order),
}


def supported_tools() -> List[str]:
    """返回打标工具清单。测试用它核对策略表与真实注册的工具集是否一致。"""
    return sorted(POLICY)


def build_citations_detail(
    tool_name: str, payload: Dict[str, Any], ctx: CitationContext
) -> Tuple[List[Citation], int]:
    """生成 citation 列表，并返回截断前的总数。

    第二个返回值是必需的：截断若不声不响，模型只会引用前 50 条，
    而聚合数字（total、缺口合计）是全量算的，两者对不上时读者无从判断
    是数据错还是引用少。调用方据此注入 ``citations_truncated``。
    """
    if not isinstance(payload, dict) or payload.get("error"):
        return [], 0
    builder = POLICY.get(tool_name)
    if builder is None:
        return [], 0

    citations = [c for c in builder(payload, ctx) if c.id and not c.id.endswith(":None")]
    return citations[:MAX_CITATIONS_PER_RESULT], len(citations)


def build_citations(
    tool_name: str, payload: Dict[str, Any], ctx: CitationContext
) -> List[Citation]:
    """按策略表生成 citation 列表。

    返回空列表表示"该工具/该返回不值得引用"：未知工具、错误返回、空结果。
    调用方应保持 payload 原样，不要注入空数组——空数组会被模型误读为
    "这里本来就没有可引用的数据"。
    """
    return build_citations_detail(tool_name, payload, ctx)[0]
