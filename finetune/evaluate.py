"""Recall@K 评估脚本：基线 BGE vs 微调后模型（**独立 holdout 测试集**）。

⚠️  评估集是 make_training_data.py 切出来的 holdout case（test_set.json），
    训练阶段完全没有见过这些 case —— 避免数据泄露，数字干净可信。

评估指标：
  Recall@K = 命中的 query 数 / 总 query 数
  命中定义：positive 文档在 top-K 相似文档里（K = 1, 3, 5）

核心设计：
  ✅ 测试集与训练集 case 粒度完全分离
  ✅ 测试集只用原始 prompt（不做 paraphrase 扩展）
  ✅ 打印时标注「独立测试集」，简历上数字可信

Windows 踩坑：eval() + no_grad() 严格隔离推理路径；Tensor → numpy 必须 .detach().cpu()
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time


def check_deps():
    missing = []
    try:
        import torch  # noqa: F401
    except ImportError:
        missing.append("torch")
    try:
        import sentence_transformers  # noqa: F401
    except ImportError:
        missing.append("sentence-transformers")

    if missing:
        print(f"❌ 缺少依赖：{', '.join(missing)}")
        print("   安装命令：pip install -r finetune/requirements_finetune.txt")
        sys.exit(1)


check_deps()

import numpy as np
import torch
from sentence_transformers import SentenceTransformer


# ============================================================================
# 向量检索：有 faiss 就用 faiss（快），没有就用纯 torch 矩阵乘法（降级）
# ============================================================================
def build_index(embeddings: np.ndarray):
    """根据 faiss 可用性构建检索索引。"""
    try:
        import faiss
        dim = embeddings.shape[1]
        index = faiss.IndexFlatIP(dim)  # Inner Product（已经归一化 = cosine）
        index.add(embeddings.astype(np.float32))
        return ("faiss", index)
    except ImportError:
        return ("torch", embeddings)


def top_k_search(index_info: tuple, query_embedding: np.ndarray, k: int) -> np.ndarray:
    """返回 top-k 文档的 index id 数组。"""
    kind, index = index_info
    q = query_embedding.reshape(1, -1).astype(np.float32)

    if kind == "faiss":
        _, ids = index.search(q, k)
        return ids[0]
    else:
        # 纯 torch 降级
        corpus_emb = torch.from_numpy(index).float()
        query_emb = torch.from_numpy(q).float()
        scores = torch.mm(query_emb, corpus_emb.T).squeeze(0)  # [num_docs]
        _, top_idx = torch.topk(scores, k=min(k, scores.shape[0]))
        return top_idx.cpu().numpy()


# ============================================================================
# 加载数据
# ============================================================================
def load_corpus(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_pairs(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ============================================================================
# 评估单个模型
# ============================================================================
def evaluate_model(
    model: SentenceTransformer,
    corpus: list[dict],
    pairs: list[dict],
    device: torch.device,
) -> dict:
    """跑完整个评估集，返回 Recall@1/3/5。"""
    model.eval()
    print(f"   设备：{device}")

    # --- 编码 corpus ---
    print(f"   编码 corpus（{len(corpus)} 条）...")
    corpus_texts = [doc["text"] for doc in corpus]

    with torch.no_grad():
        corpus_emb = model.encode(
            corpus_texts,
            normalize_embeddings=True,  # cosine = dot product
            convert_to_numpy=True,
            show_progress_bar=True,
        )

    # --- 建索引 ---
    index_info = build_index(corpus_emb)
    print(f"   检索引擎：{index_info[0]}")

    # --- 对每个 query 编码 + 检索 ---
    ks = [1, 3, 5]
    hits = {k: 0 for k in ks}
    total = len(pairs)

    # 先把所有 corpus 文档的 text → index 位置 建个反向映射（用于找 positive）
    corpus_text_to_idx = {}
    for i, doc in enumerate(corpus):
        # 用 doc id 匹配更稳
        corpus_text_to_idx[doc["id"]] = i

    # 为每个 pair 找 positive 在 corpus 里的位置
    # 注意：make_training_data.py 里 positive 可能是多段拼接（\n 分隔）
    # 我们检查 positive 里是否包含某个 corpus doc 的完整 text，命中就算正样本
    pos_doc_ids = set(doc["id"] for doc in corpus)

    print(f"   评估 {total} 条 query...")
    for i, pair in enumerate(pairs):
        query = pair["query"]
        positive = pair["positive"]

        # 找 positive 在 corpus 里对应的 doc id（可能多个，因为拼接了多段）
        # 用子串匹配：positive 里包含了某条 corpus doc 的 text
        ground_truth_ids = set()
        for doc in corpus:
            if doc["text"] in positive:
                ground_truth_ids.add(doc["id"])

        if not ground_truth_ids:
            continue  # 没匹配到 ground truth，跳过

        # 编码 query
        with torch.no_grad():
            q_emb = model.encode(
                [query],
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )[0]

        # 检索 top-5（覆盖所有 K）
        retrieved_ids = top_k_search(index_info, q_emb, k=5)
        retrieved_doc_ids = [corpus[i]["id"] for i in retrieved_ids]

        # 对每个 K 检查 ground_truth 是否在 top-K 里
        for k in ks:
            top_k_ids = set(retrieved_doc_ids[:k])
            if top_k_ids & ground_truth_ids:  # 交集非空 = 命中
                hits[k] += 1

    recall = {k: hits[k] / total if total > 0 else 0.0 for k in ks}
    return recall


# ============================================================================
# 对比打印
# ============================================================================
def print_comparison(baseline: dict, finetuned: dict, total: int,
                     test_case_ids: set, manifest: dict | None):
    """打印基线 vs 微调后 Recall@K 对比表（标注独立测试集）。"""
    print("\n" + "=" * 65)
    print(f"Recall@K 评估结果（✅ 独立 holdout 测试集，{total} 条 query）")
    print("=" * 65)
    print(f"{'K':<6} {'基线 BGE':>12} {'微调后':>12} {'提升':>12} {'提升%':>10}")
    print("-" * 65)
    for k in [1, 3, 5]:
        base = baseline[k]
        fine = finetuned[k]
        diff = fine - base
        pct = (diff / base * 100) if base > 0 else 0
        print(f"@{k:<5} {base:>11.1%} {fine:>11.1%} {diff:>+11.1%} {pct:>+9.1f}%")
    print("=" * 65)

    # 测试集来源附记
    if manifest:
        print(f"\n📋 测试集来源：make_training_data.py --seed {manifest['seed']} "
              f"--holdout {manifest['holdout_ratio_actual']}")
        print(f"   Holdout case id：{sorted(manifest['holdout_case_ids'])}")

    print("\n💡 简历表述模板（填进真实数字）：")
    print(f"   基于 sentence-transformers + PyTorch 对 BAAI/bge-base-zh-v1.5 模型进行")
    print(f"   对比学习微调（Loss: MultipleNegativesRankingLoss），使用 {len(test_case_ids)} 个 holdout "
          f"case 作为独立测试集，")
    print(f"   特定领域 ERP 检索 Recall@5 从 {baseline[5]:.0%} 提升至 {finetuned[5]:.0%}")
    print(f"   （提升 {(finetuned[5]-baseline[5])/baseline[5]*100:.1f}%）。")


# ============================================================================
# main
# ============================================================================
def main():
    parser = argparse.ArgumentParser(description="BGE Recall@K 评估（独立 holdout 测试集）")
    parser.add_argument(
        "--corpus",
        default=os.path.join(os.path.dirname(__file__), "erp_corpus.json"),
        help="ERP 知识库语料",
    )
    parser.add_argument(
        "--test_set",
        default=os.path.join(os.path.dirname(__file__), "test_set.json"),
        help="独立 holdout 测试集（make_training_data.py 产出）",
    )
    parser.add_argument(
        "--split_manifest",
        default=os.path.join(os.path.dirname(__file__), "split_manifest.json"),
        help="切分清单（审计训练/测试集 case 边界）",
    )
    parser.add_argument(
        "--finetuned_dir",
        default=os.path.join(os.path.dirname(__file__), "my_bge_finetuned"),
        help="微调后模型目录（内含 train_config.json 可交叉验证数据边界）",
    )
    parser.add_argument(
        "--base_model",
        default="BAAI/bge-base-zh-v1.5",
        help="基线 BGE 模型名",
    )
    args = parser.parse_args()

    # --- 检查输入 ---
    for p in [args.corpus, args.test_set]:
        if not os.path.exists(p):
            print(f"❌ 数据文件不存在：{p}")
            print("   先运行：python finetune/make_training_data.py")
            sys.exit(1)

    if not os.path.exists(args.finetuned_dir):
        print(f"❌ 微调后模型不存在：{args.finetuned_dir}")
        print("   先运行：python finetune/bge_finetune.py")
        sys.exit(1)

    # ========================================================================
    # 1. 打印测试集来源说明 + 泄露自检
    # ========================================================================
    corpus = load_corpus(args.corpus)
    test_pairs = load_pairs(args.test_set)

    # 加载 split_manifest（如果有）
    manifest = None
    if os.path.exists(args.split_manifest):
        with open(args.split_manifest, "r", encoding="utf-8") as f:
            manifest = json.load(f)

    # 加载 train_config.json（如果有，交叉验证数据边界）
    train_config_path = os.path.join(args.finetuned_dir, "train_config.json")
    train_config = None
    if os.path.exists(train_config_path):
        with open(train_config_path, "r", encoding="utf-8") as f:
            train_config = json.load(f)

    # 打印测试集来源
    print("=" * 60)
    print("测试集来源说明")
    print("=" * 60)
    test_case_ids = set(p["from_case_id"] for p in test_pairs)
    print(f"  测试文件：{args.test_set}")
    print(f"  测试集规模：{len(test_pairs)} 条 query（来自 {len(test_case_ids)} 个 holdout case）")
    if manifest:
        print(f"  Holdout 切分：seed={manifest['seed']}，实际比例 {manifest['holdout_ratio_actual']:.1%} "
              f"（{len(manifest['holdout_case_ids'])} holdout / {len(manifest['train_case_ids'])} train）")
    print(f"  ⚠️  测试集 case id：{sorted(test_case_ids)}")

    # 泄露自检
    if train_config:
        train_case_ids = set(train_config.get("train_source_case_ids", []))
        leak = test_case_ids & train_case_ids
        print(f"\n  泄露自检（交叉验证 train_config.json）：")
        if leak:
            print(f"    ❌ 发现 {len(leak)} 个 holdout case 出现在训练集里：{leak}")
            print("       数字不可信，请重新跑 make_training_data.py + bge_finetune.py！")
        else:
            print(f"    ✅ 通过：{len(test_case_ids)} test case / {len(train_case_ids)} train case → 零交集")
            print("       评估结果干净可信")
    print("=" * 60 + "\n")

    # ========================================================================
    # 2. 设备
    # ========================================================================
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"💻 设备：{device}")

    # ========================================================================
    # 3. 评估基线
    # ========================================================================
    print(f"\n🔧 加载基线模型：{args.base_model}")
    t0 = time.time()
    baseline_model = SentenceTransformer(args.base_model, device=device)
    baseline_recall = evaluate_model(baseline_model, corpus, test_pairs, device)
    print(f"   基线评估耗时：{time.time() - t0:.1f}s")
    del baseline_model  # 释放显存
    torch.cuda.empty_cache() if device.type == "cuda" else None

    # ========================================================================
    # 4. 评估微调后
    # ========================================================================
    print(f"\n✨ 加载微调后模型：{args.finetuned_dir}")
    t0 = time.time()
    finetuned_model = SentenceTransformer(args.finetuned_dir, device=device)
    finetuned_recall = evaluate_model(finetuned_model, corpus, test_pairs, device)
    print(f"   微调评估耗时：{time.time() - t0:.1f}s")

    # ========================================================================
    # 5. 打印对比（标注「独立测试集」）
    # ========================================================================
    print_comparison(baseline_recall, finetuned_recall, len(test_pairs), test_case_ids, manifest)


if __name__ == "__main__":
    main()
