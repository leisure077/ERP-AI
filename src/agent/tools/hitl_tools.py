"""
HITL 人工介入工具。

request_order_info —— 采购单必填字段缺失时，暂停执行并请用户补充。

字段口径与 MCP 工具层保持一致（见字段对照表）：
  采购单必填：supplier_code、lines（至少一行）
  明细必填：  sku、quantity
  unit_price 不在必填之列——缺省时由系统取该物料的参考价 ref_price。

注意：订单号（order_no）不在此列表中。它由系统自动生成，
不应该要求模型或用户提供。
"""
import json
import re

from langchain_core.tools import tool
from langgraph.types import interrupt

from ..log_utils import agent_logger

# 采购单必填字段
ORDER_REQUIRED_FIELDS = ["supplier_code", "lines"]

# 明细行必填字段
ORDER_LINE_REQUIRED_FIELDS = ["sku", "quantity"]

# 自由文本补充解析用的正则
# sku 形如 R0103、S0207，字母加数字，可能带连字符
_PATTERN_SKU = re.compile(r"(?:sku|物料编码|物料\s*编码|货号)[=:：\s]*([A-Za-z][A-Za-z0-9\-]*)", re.IGNORECASE)
_PATTERN_QTY = re.compile(r"(?:quantity|数量)[=:：\s]*(\d+)", re.IGNORECASE)
_PATTERN_PRICE = re.compile(r"(?:unit_price|unitPrice|单价)[=:：\s]*([\d.]+)", re.IGNORECASE)
# 供应商编码形如 SUP001。旧写法匹配纯数字（供应商 ID），已随自然键迁移废弃。
_PATTERN_SUPPLIER = re.compile(
    r"(?:supplier_code|供应商\s*编码|供应商编码)[=:：\s]*([A-Za-z]{2,6}\d{2,6})",
    re.IGNORECASE,
)


def validate_order_data(data: dict) -> list:
    """校验采购单数据，返回缺失字段列表。"""
    missing = []

    if not data.get("supplier_code"):
        missing.append("supplier_code")

    lines = data.get("lines")
    if not lines:
        missing.append("lines (至少需要一条明细行)")
        return missing

    if not isinstance(lines, list):
        missing.append("lines (格式应为数组)")
        return missing

    for i, line in enumerate(lines):
        if not isinstance(line, dict):
            missing.append(f"lines[{i}] (格式应为对象)")
            continue
        for field_name in ORDER_LINE_REQUIRED_FIELDS:
            if line.get(field_name) in (None, "", 0):
                missing.append(f"lines[{i}].{field_name}")

    return missing


def parse_supplement_text(text: str, current_data: dict) -> dict:
    """把用户补充的自由文本解析成结构化字段，与已有数据合并。

    支持两种输入：
    1. JSON：直接解析并合并
    2. 自由文本：用正则提取，例如
       "物料编码=R0103 数量 2 单价 87.8" → {"lines": [{"sku": "R0103", "quantity": 2, "unit_price": 87.8}]}
    """
    result = dict(current_data)

    # 优先尝试 JSON
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            result.update(parsed)
            return result
    except (json.JSONDecodeError, TypeError):
        pass

    # 自由文本：供应商
    supplier_match = _PATTERN_SUPPLIER.search(text)
    if supplier_match:
        result["supplier_code"] = supplier_match.group(1).upper()

    # 自由文本：明细行（当前仅填充第一行）
    sku_match = _PATTERN_SKU.search(text)
    qty_match = _PATTERN_QTY.search(text)
    price_match = _PATTERN_PRICE.search(text)

    if sku_match or qty_match or price_match:
        lines = result.get("lines")
        if not isinstance(lines, list) or not lines:
            lines = [{}]
            result["lines"] = lines
        line = lines[0]
        if not isinstance(line, dict):
            line = {}
            lines[0] = line

        if sku_match:
            line["sku"] = sku_match.group(1).upper()
        if qty_match:
            line["quantity"] = int(qty_match.group(1))
        if price_match:
            line["unit_price"] = float(price_match.group(1))

    return result


@tool
def request_order_info(extracted_data: str, missing_fields: str) -> str:
    """当采购单必填字段缺失时，向用户请求补充信息。此工具会暂停执行等待用户输入。

    Args:
        extracted_data: 当前已提取的采购单数据 JSON 字符串
        missing_fields: 缺失字段列表 JSON 字符串，例如 ["supplier_code", "lines[0].sku"]

    Returns:
        完整的采购单数据 JSON（必填字段已填齐）；超过补充轮次上限时返回 error
    """
    try:
        data = json.loads(extracted_data) if isinstance(extracted_data, str) else extracted_data
    except json.JSONDecodeError:
        data = {}

    try:
        missing = json.loads(missing_fields) if isinstance(missing_fields, str) else missing_fields
    except json.JSONDecodeError:
        missing = []

    # 兜底：以本地校验结果为准，避免调用方传入的列表与实际不符
    missing = validate_order_data(data)
    agent_logger.info(f"Requesting order info supplement. Missing: {missing}")

    max_rounds = 5
    for round_num in range(max_rounds):
        if not missing:
            return json.dumps(data, ensure_ascii=False, indent=2)

        supplement = interrupt(
            {
                "type": "order_info_request",
                "missing_fields": missing,
                "current_data": data,
                "message": f"请补充以下采购单信息: {', '.join(missing)}",
            }
        )

        supplement_text = ""
        if isinstance(supplement, dict):
            supplement_text = supplement.get("supplement", "")
        elif isinstance(supplement, str):
            supplement_text = supplement

        data = parse_supplement_text(supplement_text, data)
        missing = validate_order_data(data)
        agent_logger.info(f"Round {round_num + 1}: still missing {missing}")

    if missing:
        return json.dumps(
            {
                "error": f"经过 {max_rounds} 轮补充仍有字段缺失: {missing}",
                "current_data": data,
            },
            ensure_ascii=False,
        )

    return json.dumps(data, ensure_ascii=False, indent=2)
