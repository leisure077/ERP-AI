"""构造 BGE 微调的 query-positive 配对数据（严格 holdout 切分）。

数据来源：evals/business/dataset.py 里的 cases() / extended_cases() / expiry_cases()
          —— 这些是项目里已有的真实 ERP 业务 prompt，覆盖物料查询、采购下单、
            批次库存、供应商资质、效期判断等 21 类场景。

数据切分原则（避免数据泄露）：
  ✅ case 粒度切分 —— 一个 case 连同它的所有 paraphrase 扩展整体属于 train 或 test
  ✅ holdout case 的 paraphrase 不进入训练集（原始 prompt 也不）
  ✅ corpus 知识库来自**全部 case**（这是检索目标池，不是训练数据）

工作流程：
  1. 从 dataset.py 跑一遍拿到全部 case + fixtures
  2. 用 fixtures 里的 consumables / suppliers / lots 拼成自然语言知识库文档
  3. 按 case 粒度随机切分 train / holdout（默认 30% 做 holdout）
  4. 对 train case 扩展 paraphrase，生成 train_pairs
  5. 对 holdout case 只保留原始 prompt（不扩展 paraphrase，避免评估集被污染）
  6. 输出：
       finetune/train_pairs.json    —— 训练用 pair（来自 train case）
       finetune/test_set.json       —— 评估用 pair（来自 holdout case，仅原始 prompt）
       finetune/erp_corpus.json     —— 知识库（全部 case 的实体，检索目标池）
       finetune/split_manifest.json —— 切分清单（case id → train/test 映射，可审计）

Windows 兼容：所有路径用 os.path.join，编码 utf-8，无 shell 依赖。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys

# ---------- 路径锚定 ----------
# 把项目根目录加进 sys.path，才能 import evals.business.dataset
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# ---------- 导入项目里已有的业务用例 ----------
try:
    from evals.business.dataset import cases, extended_cases, expiry_cases
except ImportError as e:
    print(f"❌ 无法导入 evals.business.dataset：{e}")
    print("   确认在项目根目录下运行此脚本：python finetune/make_training_data.py")
    sys.exit(1)


# ============================================================================
# 第一步：把 fixtures 里的实体转成自然语言「知识库文档」
# ============================================================================
def build_consumable_doc(item: dict) -> str:
    """把物料（consumable）拼成一段可检索的知识库文档。"""
    return (
        f"物料编码 {item['sku']}，名称「{item['name']}」，"
        f"分类 {item['category']}，品牌 {item['brand']}，"
        f"规格 {item['spec']}，单位 {item['unit']}，"
        f"目录号 {item['catalog_no']}，参考单价 {item['ref_price']} 元，"
        f"安全库存 {item['safety_stock']}，"
        f"供应商编码 {item['supplier_code'] if 'supplier_code' in item else '未指定'} "
        f"（{item['supplier_name']}），"
        f"CAS 号 {item['cas_no']}，纯度 {item['purity']}，等级 {item['grade']}，"
        f"存储条件 {item['storage']}，危化品等级 {item['hazard_class']}。"
    )


def build_supplier_doc(supplier: dict) -> str:
    """把供应商（supplier）拼成一段知识库文档。"""
    hazard_status = "具备" if supplier.get("hazard_license") else "不具备"
    brands = "、".join(supplier.get("authorized_brands", [])) or "无"
    return (
        f"供应商编码 {supplier['code']}，名称「{supplier['name']}」，"
        f"状态 {supplier['status']}，信用评级 {supplier['credit_rating']}，"
        f"危化品经营资质：{hazard_status}（资质号 {supplier.get('hazard_license') or '无'}），"
        f"授权品牌 {brands}。"
    )


def build_lot_doc(lot: dict) -> str:
    """把批次库存（lot）拼成一段知识库文档。"""
    return (
        f"批次号 {lot['batch_no']}，物料编码 {lot['sku']}（{lot['name']}），"
        f"所在仓库 {lot['warehouse']}，库位 {lot['location']}，"
        f"当前库存 {lot['on_hand']} 瓶，"
        f"效期 {lot['lot_expiry']}，"
        f"供应商 {lot['supplier_name']}，存储条件 {lot['storage']}。"
    )


def build_corpus(cases_list: list) -> tuple[list[dict], dict]:
    """从全部 case 的 fixtures 里抽取所有实体 → 知识库文档池 + 索引映射。

    返回：
        corpus:  [{"id": "c1", "text": "..."}]
        index:   {"sku/EVAL-R101": "c1", "supplier_code/EVAL-SUP-201": "s1", ...}
    """
    corpus = []
    index: dict[str, str] = {}  # key → doc_id，用来快速匹配

    seen_keys: set[str] = set()

    for case in cases_list:
        fixtures = case["fixtures"]

        for item in fixtures.get("consumables", []):
            sku = item["sku"]
            key = f"sku/{sku}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            doc_id = f"c{len(corpus)}"
            item["supplier_code"] = item.get("supplier_code", "")  # dataset fixtures 里没有 supplier_code，等下从 suppliers 补
            corpus.append({"id": doc_id, "text": build_consumable_doc(item)})
            index[key] = doc_id

        for sup in fixtures.get("suppliers", []):
            code = sup["code"]
            key = f"supplier_code/{code}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            doc_id = f"s{len(corpus)}"
            corpus.append({"id": doc_id, "text": build_supplier_doc(sup)})
            index[key] = doc_id

        for lot in fixtures.get("lots", []):
            batch = lot["batch_no"]
            key = f"batch/{batch}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            doc_id = f"l{len(corpus)}"
            corpus.append({"id": doc_id, "text": build_lot_doc(lot)})
            index[key] = doc_id

    # 回填 consumable 里的 supplier_code
    supplier_code_map = {}
    for case in cases_list:
        sup = case["fixtures"]["suppliers"][0]
        supplier_code_map[sup["id"]] = sup["code"]

    for case in cases_list:
        for item in case["fixtures"]["consumables"]:
            if "supplier_code" not in item or not item["supplier_code"]:
                item["supplier_code"] = supplier_code_map.get(item["supplier_id"], "")

    return corpus, index


# ============================================================================
# 第二步：从 prompt 里识别实体 → 匹配 positive 文档（三层 fallback）
# ============================================================================
import re
from datetime import date, datetime

# 基准日：与 evals/business/efficacy.py 中 DEFAULT_AS_OF 一致
# dataset.py 的 fixture 效期判断都以这天为基准
BASE_DATE = date(2026, 10, 1)


def _lookup_doc(index: dict, corpus: list, key: str) -> str | None:
    """从 index + corpus 里按 key 找文档文本（通用助手）。"""
    doc_id = index.get(key)
    if doc_id:
        for doc in corpus:
            if doc["id"] == doc_id:
                return doc["text"]
    return None


def _strict_name_match(prompt: str, candidates: list[str]) -> str | None:
    """中文名严格匹配：按长度降序 + 词边界防短名误命中。

    返回第一个命中的中文名；无命中返回 None。
    """
    # 按长度降序排列，先试长名字（防 "测试试剂" 误匹配 "测试试剂0"）
    for name in sorted(candidates, key=len, reverse=True):
        # 词边界：name 后不能跟数字（防 "测试试剂0" 匹配 "测试试剂01"）
        pattern = re.escape(name) + r"(?!\d)"
        if re.search(pattern, prompt):
            return name
    return None


def match_positive(prompt: str, kind: str, fixtures: dict, corpus: list, index: dict) -> tuple[str | None, list[str], str]:
    """匹配 positive 文档，带**匹配日志**和**匹配方式标记**。

    返回：
        (positive_text, positive_doc_ids, match_method)
        match_method ∈ {"编码", "中文名", "ID映射", "效期窗口", "no_batch_in_window", "no_entity_in_prompt", "not_found"}
    """
    positive_candidates = []
    positive_doc_ids = []
    all_match_methods_used = set()

    # ------------------------------------------------------------------
    # Layer 1: prompt 里直接 regex 找编码（最快、最准，优先用）
    # ------------------------------------------------------------------
    sku_from_prompt = re.findall(r"EVAL-R\d+", prompt)
    sup_from_prompt = re.findall(r"EVAL-SUP-\d+", prompt)
    batch_from_prompt = re.findall(r"B-(?:EVAL|FAR|OLD|NEW)-\d+", prompt)

    # Layer 2: 中文名 fallback —— prompt 用中文名代替编码
    # 物料名：consumable.name（如 "测试试剂0"）
    item_names = [item["name"] for item in fixtures.get("consumables", [])]
    matched_item_name = _strict_name_match(prompt, item_names) if item_names else None

    # 供应商名：supplier.name（如 "测试供应商0"）
    sup_names = [sup["name"] for sup in fixtures.get("suppliers", [])]
    matched_sup_name = _strict_name_match(prompt, sup_names) if sup_names else None

    # Layer 3: 数字 ID fallback —— hazard_capability 用 "供应商ID=201" 格式
    sup_id_from_prompt = re.findall(r"供应商ID[=:\s]*(\d+)|供应商\s*(\d+)\s*号", prompt)
    # flatten
    sup_ids_flat = []
    for t in sup_id_from_prompt:
        for g in t:
            if g:
                sup_ids_flat.append(int(g))

    # ------------------------------------------------------------------
    # 决定要查哪些实体（按 kind 优先级）
    # ------------------------------------------------------------------
    # kind_priority 决定"先查什么类型的实体"，但不再限制只能一种方式查
    # 改成：每种类型都尽力查（编码优先 → 中文名 → 数字 ID）
    kind_priority_map = {
        "lookup":           ["sku", "supplier"],
        "calculation":      ["sku"],
        "stock":            ["sku", "batch"],
        "zero_stock":       ["sku", "batch"],
        "sufficient":       ["sku", "batch"],
        "exact_stock":      ["sku", "batch"],
        "usable_vs_book":   ["sku", "batch"],
        "approve":          ["sku", "supplier"],
        "reject":           ["sku", "supplier"],
        "missing":          ["sku", "supplier"],
        "supplier":         ["supplier", "sku"],   # supplier 类可通过 SKU 反查关联供应商
        "hazard_capability":["supplier"],
        "expiring":         ["batch"],      # 效期类特殊处理（窗口匹配）
        "multi_total":      ["sku"],
        "not_found":        ["sku"],        # 查不存在的物料 → 保持跳过
    }
    entity_types = kind_priority_map.get(kind, ["sku", "supplier", "batch"])

    # ------------------------------------------------------------------
    # 执行匹配
    # ------------------------------------------------------------------
    for entity_type in entity_types:
        if entity_type == "sku":
            # --- Layer 1: 编码 ---
            for sku in sku_from_prompt:
                text = _lookup_doc(index, corpus, f"sku/{sku}")
                if text:
                    positive_candidates.append(text)
                    for doc in corpus:
                        if doc["text"] == text and doc["id"] not in positive_doc_ids:
                            positive_doc_ids.append(doc["id"])
                    all_match_methods_used.add("编码")

                    # 反查：如果 kind 是 supplier 类，SKU 对应的物料文档还要查关联 supplier
                    if kind in ("supplier",):
                        for item in fixtures.get("consumables", []):
                            if item["sku"] == sku:
                                sup_code = item.get("supplier_code")
                                if sup_code:
                                    sup_text = _lookup_doc(index, corpus, f"supplier_code/{sup_code}")
                                    if sup_text and sup_text not in positive_candidates:
                                        positive_candidates.append(sup_text)
                                        for doc in corpus:
                                            if doc["text"] == sup_text and doc["id"] not in positive_doc_ids:
                                                positive_doc_ids.append(doc["id"])

            # --- Layer 2: 中文名 → 查 fixtures 里对应的 sku ---
            if matched_item_name:
                for item in fixtures.get("consumables", []):
                    if item["name"] == matched_item_name:
                        text = _lookup_doc(index, corpus, f"sku/{item['sku']}")
                        if text and text not in positive_candidates:
                            positive_candidates.append(text)
                            for doc in corpus:
                                if doc["text"] == text and doc["id"] not in positive_doc_ids:
                                    positive_doc_ids.append(doc["id"])
                            all_match_methods_used.add("中文名")

                        # 同样反查 supplier
                        if kind in ("supplier",):
                            sup_code = item.get("supplier_code")
                            if sup_code:
                                sup_text = _lookup_doc(index, corpus, f"supplier_code/{sup_code}")
                                if sup_text and sup_text not in positive_candidates:
                                    positive_candidates.append(sup_text)
                                    for doc in corpus:
                                        if doc["text"] == sup_text and doc["id"] not in positive_doc_ids:
                                            positive_doc_ids.append(doc["id"])

        elif entity_type == "supplier":
            # --- Layer 1: 编码 ---
            for sup in sup_from_prompt:
                text = _lookup_doc(index, corpus, f"supplier_code/{sup}")
                if text:
                    positive_candidates.append(text)
                    for doc in corpus:
                        if doc["text"] == text and doc["id"] not in positive_doc_ids:
                            positive_doc_ids.append(doc["id"])
                    all_match_methods_used.add("编码")

            # --- Layer 2: 中文名 ---
            if matched_sup_name:
                for sup in fixtures.get("suppliers", []):
                    if sup["name"] == matched_sup_name:
                        text = _lookup_doc(index, corpus, f"supplier_code/{sup['code']}")
                        if text and text not in positive_candidates:
                            positive_candidates.append(text)
                            for doc in corpus:
                                if doc["text"] == text and doc["id"] not in positive_doc_ids:
                                    positive_doc_ids.append(doc["id"])
                            all_match_methods_used.add("中文名")

            # --- Layer 3: 数字 ID → supplier.id → code ---
            for sup_id in sup_ids_flat:
                for sup in fixtures.get("suppliers", []):
                    if sup["id"] == sup_id:
                        text = _lookup_doc(index, corpus, f"supplier_code/{sup['code']}")
                        if text and text not in positive_candidates:
                            positive_candidates.append(text)
                            for doc in corpus:
                                if doc["text"] == text and doc["id"] not in positive_doc_ids:
                                    positive_doc_ids.append(doc["id"])
                            all_match_methods_used.add("ID映射")

        elif entity_type == "batch":
            # expiring 类：效期窗口匹配（特殊逻辑）
            if kind == "expiring":
                # 从 prompt 抽窗口天数，抽不到默认 30
                m = re.search(r"(\d+)\s*天", prompt)
                window_days = int(m.group(1)) if m else 30
                window_end = date(BASE_DATE.year, BASE_DATE.month, BASE_DATE.day)
                from datetime import timedelta
                window_limit = window_end + timedelta(days=window_days)

                found_in_window = False
                for lot in fixtures.get("lots", []):
                    lot_date = datetime.strptime(lot["lot_expiry"], "%Y-%m-%d").date()
                    if window_end < lot_date <= window_limit:
                        # 在窗口内，加入 positive
                        text = _lookup_doc(index, corpus, f"batch/{lot['batch_no']}")
                        if text:
                            positive_candidates.append(text)
                            for doc in corpus:
                                if doc["text"] == text and doc["id"] not in positive_doc_ids:
                                    positive_doc_ids.append(doc["id"])
                            all_match_methods_used.add("效期窗口")
                            found_in_window = True

                if not found_in_window:
                    return None, [], "no_batch_in_window"

                continue  # expiring 已经处理完，跳过下面的 batch 常规匹配

            # --- Layer 1: batch 编码（常规 batch 匹配）---
            for batch in batch_from_prompt:
                text = _lookup_doc(index, corpus, f"batch/{batch}")
                if text:
                    positive_candidates.append(text)
                    for doc in corpus:
                        if doc["text"] == text and doc["id"] not in positive_doc_ids:
                            positive_doc_ids.append(doc["id"])
                    all_match_methods_used.add("编码")

            # Layer 2: batch 没中文名，跳过

    # ------------------------------------------------------------------
    # 汇总
    # ------------------------------------------------------------------
    if positive_candidates:
        # 去重保序
        seen_texts = set()
        unique = []
        for t in positive_candidates:
            if t not in seen_texts:
                seen_texts.add(t)
                unique.append(t)

        method_str = "+".join(sorted(all_match_methods_used))
        return "\n".join(unique), positive_doc_ids, method_str

    # 没匹配到任何实体
    if kind == "not_found":
        return None, [], "not_found"

    return None, [], "no_entity_in_prompt"


# ============================================================================
# 第三步：自动扩展 paraphrase（同义改写 query，扩充数据量）
# ============================================================================
PARAPHRASE_TEMPLATES = [
    # lookup 类 → 查物料 X 的参考单价
    ("查物料编码 {sku} 的参考单价",
     "物料 {sku} 多少钱",
     "{sku} 参考单价是多少",
     "{sku} 单价查询",
     "帮我查一下 {sku} 的价格"),
    # stock 类 → 查物料 X 的库存
    ("查 {sku} 库存有多少",
     "{sku} 现在还有多少瓶",
     "{sku} 批次库存",
     "查 {sku} 的批次库存",
     "{sku} 库房还有多少"),
    # calculation 类 → 采购金额
    ("计算采购 {sku} {qty} 瓶的金额",
     "{sku} 买 {qty} 瓶要多少钱",
     "{sku} × {qty} 金额",
     "算一下 {sku} {qty} 瓶多少钱"),
    # supplier 类 → 供应商资质
    ("供应商 {sup} 是否有危化品资质",
     "{sup} 能供应危化品吗",
     "查 {sup} 的危化品经营资质",
     "{sup} 资质查询"),
]


def expand_paraphrases(prompt: str, kind: str, fixtures: dict) -> list[str]:
    """根据 kind 和 fixtures，生成 2-4 条同义改写的 query。"""
    import re

    sku_match = re.search(r"EVAL-R\d+", prompt)
    sup_match = re.search(r"EVAL-SUP-\d+", prompt)

    sku = sku_match.group() if sku_match else ""
    sup = sup_match.group() if sup_match else ""
    # 从 fixtures 里拿 qty（如果有）
    qty = fixtures.get("qty", "")

    variants = [prompt]  # 原始 query 保留

    if kind == "lookup" and sku:
        for tpl in PARAPHRASE_TEMPLATES[0][1:]:
            variants.append(tpl.format(sku=sku))
    elif kind in ("stock", "zero_stock", "sufficient", "exact_stock") and sku:
        for tpl in PARAPHRASE_TEMPLATES[1][1:]:
            variants.append(tpl.format(sku=sku))
    elif kind == "calculation" and sku and qty:
        for tpl in PARAPHRASE_TEMPLATES[2][1:]:
            variants.append(tpl.format(sku=sku, qty=qty))
    elif kind in ("supplier", "hazard_capability") and sup:
        for tpl in PARAPHRASE_TEMPLATES[3][1:]:
            variants.append(tpl.format(sup=sup))

    return list(dict.fromkeys(variants))  # 去重保序


# ============================================================================
# 主函数
# ============================================================================
def parse_args():
    parser = argparse.ArgumentParser(description="构造 BGE 微调训练/评估数据（严格 holdout 切分）")
    parser.add_argument(
        "--holdout",
        type=float,
        default=0.30,
        help="holdout 比例（默认 0.30 = 约 30% 做独立测试集；也可传整数表示条数上限，如 --holdout 15）",
    )
    parser.add_argument(
        "--val_ratio",
        type=float,
        default=0.20,
        help="从 train_pairs 里切出来做 AutoML 超参搜索的验证集比例（默认 0.20；0 表示不切）",
    )
    parser.add_argument("--seed", type=int, default=42, help="随机种子（可复现切分）")
    return parser.parse_args()


def main():
    args = parse_args()
    out_dir = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(out_dir, exist_ok=True)

    # 1) 收集全部 case
    all_cases = []
    all_cases.extend(cases())         # 18 题基础
    all_cases.extend(extended_cases()) # 18 题扩展
    all_cases.extend(expiry_cases())   # 9 题效期
    total_cases = len(all_cases)
    print(f"📦 从 dataset.py 加载了 {total_cases} 个业务用例")

    # 2) 建知识库文档池（全部 case 的实体都进 corpus，检索目标池）
    corpus, index = build_corpus(all_cases)
    print(f"📚 知识库文档池：{len(corpus)} 条（物料/供应商/批次）")

    corpus_path = os.path.join(out_dir, "erp_corpus.json")
    with open(corpus_path, "w", encoding="utf-8") as f:
        json.dump(corpus, f, ensure_ascii=False, indent=2)
    print(f"   → 已保存 {corpus_path}")

    # ========================================================================
    # 3) case 粒度切分 train / holdout（核心：避免数据泄露）
    # ========================================================================
    random.seed(args.seed)
    random.shuffle(all_cases)

    # 支持 float 比例或 int 条数
    if args.holdout < 1:
        n_holdout = round(total_cases * args.holdout)
    else:
        n_holdout = int(args.holdout)
    n_holdout = min(n_holdout, total_cases)

    holdout_cases = all_cases[:n_holdout]
    train_cases = all_cases[n_holdout:]

    # 切分 manifest（审计用）
    split_manifest = {
        "seed": args.seed,
        "total_cases": total_cases,
        "train_case_ids": [c["id"] for c in train_cases],
        "holdout_case_ids": [c["id"] for c in holdout_cases],
        "holdout_ratio_actual": round(n_holdout / total_cases, 3),
        "cutoff_idx": n_holdout,
    }
    manifest_path = os.path.join(out_dir, "split_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(split_manifest, f, ensure_ascii=False, indent=2)
    print(f"\n✂️  case 粒度切分：train {len(train_cases)} / holdout {n_holdout} "
          f"({n_holdout / total_cases:.0%})")
    print(f"   → 切分清单 {manifest_path}")

    # ========================================================================
    # 4) 构造 train_pairs（train case + paraphrase 扩展）
    # ========================================================================
    train_pairs = []
    train_match_log = []   # (case_id, kind, doc_ids, match_method)
    train_skipped_reasons = {}  # reason → [case_id, ...]

    for case in train_cases:
        prompt = case["prompt"]
        kind = case["kind"]
        fixtures = case["fixtures"]

        positive, doc_ids, method = match_positive(prompt, kind, fixtures, corpus, index)
        if not positive:
            reason = method  # "no_entity_in_prompt" / "not_found" / ...
            train_skipped_reasons.setdefault(reason, []).append(case["id"])
            continue

        train_match_log.append((case["id"], kind, doc_ids, method))

        # paraphrase 扩展只对 train case 做
        queries = expand_paraphrases(prompt, kind, fixtures)
        for q in queries:
            train_pairs.append({
                "query": q.strip(),
                "positive": positive.strip(),
                "from_case_id": case["id"],
            })

    random.seed(args.seed + 1)
    random.shuffle(train_pairs)

    # ========================================================================
    # 4.5) 从 train_pairs 再切一层 val_pairs（pair 粒度，用于 AutoML 选超参）
    #      边界：val 来自 train_pairs（train case），test 来自 holdout case
    #      三层隔离：train case → train+val pair；holdout case → test pair
    # ========================================================================
    val_pairs = []
    train_final_pairs = train_pairs

    if args.val_ratio > 0 and len(train_pairs) >= 10:
        n_val = max(2, round(len(train_pairs) * args.val_ratio))
        n_val = min(n_val, len(train_pairs) - 2)  # 至少留 2 条 train
        val_pairs = train_pairs[:n_val]
        train_final_pairs = train_pairs[n_val:]

        # val 泄露自检：val 里的 case_id 不能出现在 holdout case 里
        holdout_case_ids = set(c["id"] for c in holdout_cases)
        val_case_ids = set(p["from_case_id"] for p in val_pairs)
        val_leak = holdout_case_ids & val_case_ids
        if val_leak:
            print(f"⚠️  val 泄露警告：val 里出现了 holdout case {val_leak}")
            print("   （正常不该发生——train_pairs 全部来自 train case）")

    train_path = os.path.join(out_dir, "train_pairs.json")
    with open(train_path, "w", encoding="utf-8") as f:
        json.dump(train_final_pairs, f, ensure_ascii=False, indent=2)

    n_train_used = len(train_match_log)
    n_train_skip = sum(len(v) for v in train_skipped_reasons.values())
    print(f"\n✅ 训练集：{len(train_final_pairs)} 条 pair（来自 {n_train_used} 个 case，跳过 {n_train_skip} 个）")
    print(f"   → {train_path}")

    # val 也输出（如果有）
    if val_pairs:
        val_path = os.path.join(out_dir, "val_pairs.json")
        with open(val_path, "w", encoding="utf-8") as f:
            json.dump(val_pairs, f, ensure_ascii=False, indent=2)
        print(f"🔍 验证集（AutoML 用）：{len(val_pairs)} 条 pair → {val_path}")
        print(f"   ⚠️  这个文件只用于超参搜索，绝对不能当测试集用！")

    # ========================================================================
    # 5) 构造 test_set（holdout case 的**原始 prompt only**）
    # ========================================================================
    test_pairs = []
    test_match_log = []
    test_skipped_reasons = {}

    for case in holdout_cases:
        prompt = case["prompt"]
        kind = case["kind"]
        fixtures = case["fixtures"]

        positive, doc_ids, method = match_positive(prompt, kind, fixtures, corpus, index)
        if not positive:
            reason = method
            test_skipped_reasons.setdefault(reason, []).append(case["id"])
            continue

        test_match_log.append((case["id"], kind, doc_ids, method))

        test_pairs.append({
            "query": prompt.strip(),
            "positive": positive.strip(),
            "from_case_id": case["id"],
        })

    test_path = os.path.join(out_dir, "test_set.json")
    with open(test_path, "w", encoding="utf-8") as f:
        json.dump(test_pairs, f, ensure_ascii=False, indent=2)

    n_test_used = len(test_match_log)
    n_test_skip = sum(len(v) for v in test_skipped_reasons.values())
    print(f"\n🧪 测试集：{len(test_pairs)} 条 pair（来自 holdout {n_test_used} 个 case，跳过 {n_test_skip} 个）")
    print(f"   → {test_path}")

    # ========================================================================
    # 5.5) 详细对比输出（改前 ↔ 改后 + 救回 case 清单 + 跳过原因）
    # ========================================================================
    print(f"\n{'='*70}")
    print("📊 详细对比（fallback 启用后 vs. 之前 regex-only 版本）")
    print(f"{'='*70}")

    # --- 救回的 case（用中文名/ID映射/效期窗口 匹配到 positive）---
    rescued = [m for m in train_match_log + test_match_log
               if m[3] != "编码" and m[3] != "编码+中文名"]  # 纯编码/混合编码的不算
    # 更准确：救回 = 匹配方式里包含中文名/ID映射/效期窗口，不是纯编码
    rescued = [m for m in train_match_log + test_match_log
               if any(x in m[3] for x in ("中文名", "ID映射", "效期窗口"))]

    print(f"\n🔁 Fallback 救回的 case 清单（{len(rescued)} 个）：")
    print(f"{'Case ID':35s} {'Kind':20s} {'Positive Doc IDs':30s} {'匹配方式'}")
    print("-" * 95)
    for case_id, kind, doc_ids, method in rescued:
        doc_ids_str = ", ".join(doc_ids[:3]) + ("..." if len(doc_ids) > 3 else "")
        print(f"{case_id:35s} {kind:20s} {doc_ids_str:30s} {method}")

    # --- 跳过原因分类 ---
    print(f"\n🚫 剩余跳过 case 按原因分类：")
    for label, reasons in [("Train", train_skipped_reasons), ("Holdout", test_skipped_reasons)]:
        if reasons:
            print(f"  [{label}]")
            for reason, ids in reasons.items():
                print(f"    {reason:25s}: {len(ids)} 个 → {ids}")

    # ========================================================================
    # 6) 泄露检查：确保 holdout case 的 id 完全不出现在 train_pairs 里
    # ========================================================================
    holdout_ids = set(c["id"] for c in holdout_cases)
    train_case_ids_in_pairs = set(p["from_case_id"] for p in train_pairs)
    leak_check = holdout_ids & train_case_ids_in_pairs

    if leak_check:
        print(f"\n⚠️  泄露检查发现 {len(leak_check)} 个 holdout case 混进训练集：{leak_check}")
        print("   请检查 make_training_data.py 的切分逻辑！")
    else:
        print(f"\n🔒 泄露检查通过：holdout {len(holdout_ids)} case / train {len(train_case_ids_in_pairs)} case → 零交集")

    # 样本预览
    print("\n🔍 训练集样本（前 2 条）：")
    for p in train_pairs[:2]:
        print(f"  [{p['from_case_id']}] Q: {p['query'][:70]}")
        print(f"  P: {p['positive'][:70]}...")
    print("\n🔍 测试集样本（前 2 条）：")
    for p in test_pairs[:2]:
        print(f"  [{p['from_case_id']}] Q: {p['query'][:70]}")


if __name__ == "__main__":
    main()
