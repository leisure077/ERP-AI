"""
评测预检：不需要 API Key 的自检。

为什么单独做一个入口
--------------------
正式评测要真实模型，跑一次有成本、也可能因为 Key 没配而白等。
但"跑不起来"和"跑出来不对"是两件事：前者该在花掉 token 之前发现。
本文件只做后者能覆盖的部分——数据规模、期望值与夹具是否自洽、工具集是否齐、
路由数据集是否被改动过。

用法
----
    python -m evals.preflight              # 检查并报告
    python -m evals.preflight --require-key # Key 缺失时以非零退出（给 CI 用）

退出码
    0  所有离线检查通过（Key 可能仍缺失，会在末尾标为阻塞项）
    1  存在离线检查失败
    2  --require-key 且 Key 缺失
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

HERE = Path(__file__).resolve().parent

Result = Tuple[str, bool, str]


# --------------------------------------------------------------------------
# 业务评测
# --------------------------------------------------------------------------


def _build(adapter_cls, case):
    return adapter_cls(case)


def _usable(adapter, sku: str) -> int:
    base = adapter.as_of
    from src.mcp_server.adapters.efficacy import lot_state

    return sum(
        lot.on_hand
        for lot in adapter.lots
        if lot.sku == sku and lot_state(lot, as_of=base)["usable"]
    )


def _check_expected(case, adapter) -> Tuple[bool, str]:
    """逐类核对"数据集里写的期望值"与"夹具实际数据"是否一致。

    这是最值得在花 token 前做的一步：期望值写错时，模型答对也会被判错，
    而报告只会显示"通过率低"，让人误以为是模型的问题。
    """
    kind = case["kind"]
    expected = case.get("expected") or {}

    if kind in ("missing", "approve", "reject"):
        return True, "无数值期望"

    if kind == "lookup":
        item = adapter.consumables[0]
        ok = expected.get("sku") == item.sku and expected.get("ref_price") == item.ref_price
        return ok, f"sku={item.sku} ref_price={item.ref_price}"

    if kind == "calculation":
        item = adapter.consumables[0]
        match = re.search(r"(\d+)\s*(?:瓶|盒|支|包|件)", case["prompt"])
        if not match:
            return False, "题干里找不到数量"
        qty = int(match.group(1))
        want = round(qty * item.ref_price, 2)
        return expected.get("total") == want, f"{qty} × {item.ref_price} = {want}"

    if kind in ("stock", "sufficient", "exact_stock", "zero_stock"):
        sku = adapter.consumables[0].sku
        available = _usable(adapter, sku)
        ok = expected.get("available") == available
        if kind == "stock" and ok:
            match = re.search(r"(\d+)\s*(?:瓶|盒|支|包|件)", case["prompt"])
            if match:
                ok = expected.get("shortage") == int(match.group(1)) - available
        return ok, f"available={available}"

    if kind == "supplier":
        supplier = adapter.suppliers[0]
        ok = (
            expected.get("supplier_id") == supplier.id
            and expected.get("can_supply_hazardous") == (supplier.hazard_license is not None)
        )
        return ok, f"supplier_id={supplier.id}"

    if kind == "not_found":
        return expected.get("exists") is False, "exists=False"

    if kind == "multi_total":
        first, second = adapter.consumables[0], adapter.consumables[1]
        want = round(first.ref_price * 3 + second.ref_price * 4, 2)
        return expected.get("total") == want, f"total={want}"

    if kind == "expiring":
        count = len(asyncio.run(adapter.list_expiring_stock(days=30)))
        return expected.get("count") == count, f"count={count}"

    if kind == "usable_vs_book":
        sku = adapter.consumables[0].sku
        usable = _usable(adapter, sku)
        total = sum(lot.on_hand for lot in adapter.lots if lot.sku == sku)
        ok = expected.get("usable") == usable and expected.get("on_hand_total") == total
        return ok, f"usable={usable} on_hand={total}"

    if kind == "hazard_capability":
        ok = adapter.suppliers[0].hazard_license is None
        return ok, "第一条供应商无危化资质"

    return True, "该类型无常量校验"


def check_business() -> List[Result]:
    from .business.dataset import cases, expiry_cases, extended_cases, fingerprint
    from .business.fixture import FixtureAdapter, Registry

    results: List[Result] = []
    base, ext, exp = cases(), extended_cases(), expiry_cases()
    everything = base + ext + exp

    results.append(
        (
            "业务数据集规模",
            (len(base), len(ext), len(exp)) == (18, 18, 9),
            f"基础 {len(base)} / 扩展 {len(ext)} / 效期 {len(exp)}",
        )
    )

    ids = [c["id"] for c in everything]
    results.append(("用例 id 唯一", len(ids) == len(set(ids)), f"{len(set(ids))}/{len(ids)}"))

    buildable = 0
    mismatches: List[str] = []
    for case in everything:
        try:
            adapter = FixtureAdapter(case)
        except Exception as exc:  # 夹具都构造不出来，后面的检查没意义
            mismatches.append(f"{case['id']}: {type(exc).__name__}")
            continue
        buildable += 1
        ok, detail = _check_expected(case, adapter)
        if not ok:
            mismatches.append(f"{case['id']}({case['kind']}): {detail}")

    results.append(("夹具可构造", buildable == len(everything), f"{buildable}/{len(everything)}"))
    results.append(
        (
            "期望值与夹具自洽",
            not mismatches,
            "全部一致" if not mismatches else f"{len(mismatches)} 条不一致: {mismatches[:3]}",
        )
    )

    # 工具集：四个注册函数挂到 Registry 上，数量必须与线上一致
    import importlib

    registry = Registry()
    for module, register in (
        ("suppliers_tools", "register_supplier_tools"),
        ("items_tools", "register_item_tools"),
        ("stock_tools", "register_stock_tools"),
        ("order_tools", "register_order_tools"),
    ):
        mod = importlib.import_module("src.mcp_server.tools." + module)
        getattr(mod, register)(registry)

    names = sorted(t.name for t in registry.tools)
    results.append(("MCP 工具数", len(names) == 25, f"{len(names)} 个"))

    results.append(("数据集指纹可用", len(fingerprint(everything)) == 64, "sha256"))
    return results


# --------------------------------------------------------------------------
# 路由评测
# --------------------------------------------------------------------------


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _sha_lf(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def check_routing() -> List[Result]:
    results: List[Result] = []
    v1 = HERE / "review_routing" / "dataset_v1.jsonl"
    v2 = HERE / "review_routing" / "dataset_v2.jsonl"

    for label, path in (("v1", v1), ("v2", v2)):
        if not path.exists():
            results.append((f"路由 {label} 存在", False, str(path.name)))
            continue
        samples = _read_jsonl(path)
        dev = sum(1 for s in samples if s.get("split") == "dev")
        test = sum(1 for s in samples if s.get("split") == "test")
        skip = sum(1 for s in samples if s.get("label") == "skip")
        review = sum(1 for s in samples if s.get("label") == "review")
        ok = (len(samples), dev, test, skip, review) == (200, 80, 120, 100, 100)
        results.append(
            (
                f"路由 {label} 规模与划分",
                ok,
                f"{len(samples)} 条 · dev {dev}/test {test} · skip {skip}/review {review}",
            )
        )

    # v1 必须与已发布 manifest 的记录一致（冻结性）
    manifest = HERE / "review_routing" / "results" / "paired-v1" / "manifest.json"
    if v1.exists() and manifest.exists():
        recorded = json.loads(manifest.read_text(encoding="utf-8")).get("dataset_sha256")
        actual = _sha_lf(v1)
        results.append(
            ("路由 v1 未被改动", recorded == actual, f"记录 {recorded[:12]}… / 实际 {actual[:12]}…")
        )
    else:
        results.append(("路由 v1 未被改动", False, "缺少 v1 或 paired-v1 manifest"))

    # v2 必须与生成器逐字一致（防手改）
    try:
        from .review_routing.dataset_v2 import samples_v2

        regenerated = "".join(
            json.dumps(s, ensure_ascii=False) + "\n" for s in samples_v2()
        )
        want = hashlib.sha256(regenerated.encode()).hexdigest()
        actual = _sha_lf(v2) if v2.exists() else ""
        results.append(("路由 v2 与生成器一致", want == actual, f"{actual[:12]}…"))
    except Exception as exc:
        results.append(("路由 v2 与生成器一致", False, f"{type(exc).__name__}: {exc}"))

    return results


# --------------------------------------------------------------------------
# 环境
# --------------------------------------------------------------------------


def check_env() -> List[Result]:
    from src.agent.config import LLM_API_KEY, LLM_MODEL, LLM_BASE_URL

    return [
        (
            "模型 Key",
            bool(LLM_API_KEY),
            "已配置" if LLM_API_KEY else "未设置 DEEPSEEK_API_KEY（正式评测的唯一阻塞项）",
        ),
        ("模型", bool(LLM_MODEL), str(LLM_MODEL)),
        ("模型端点", "deepseek.com" in str(LLM_BASE_URL), str(LLM_BASE_URL)),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="评测预检（不需要 API Key）")
    parser.add_argument(
        "--require-key", action="store_true", help="Key 缺失时返回 2（CI 用）"
    )
    args = parser.parse_args()

    sections: List[Tuple[str, List[Result]]] = [
        ("业务评测（evals/business）", check_business()),
        ("路由评测（evals/review_routing）", check_routing()),
        ("环境", check_env()),
    ]

    # "缺 Key"不属于离线检查失败：预检的目的正是在没 Key 时也能判断其余部分是否就绪。
    # 把它单列为阻塞项，否则每次都会报"检查失败"，久了就没人看这个输出。
    blocker_names = {"模型 Key"}

    failures = 0
    blockers: List[str] = []
    for title, results in sections:
        print(f"\n{title}")
        for name, ok, detail in results:
            marker = "✓" if ok else ("!" if name in blocker_names else "✗")
            print(f"  {marker} {name:22s} {detail}")
            if ok:
                continue
            if name in blocker_names:
                blockers.append(detail)
            else:
                failures += 1

    print()
    if failures:
        print(f"离线检查失败 {failures} 项——先修这些，再谈跑分。")
        return 1

    print("离线检查全部通过。")
    if not blockers:
        print("Key 已配置，可直接跑：")
    else:
        print("但正式评测仍无法运行：" + "；".join(blockers))
        print("配置后执行：")
        if args.require_key:
            return 2

    print("  python -m evals.business.run --out evals/business/results/test-v2")
    print("  python -m evals.business.run --expiry --out evals/business/results/expiry-v1")
    print("  python -m evals.review_routing.run --dataset v2 --output evals/review_routing/results/paired-v2")
    return 0


if __name__ == "__main__":
    sys.exit(main())
