"""BGE Embedding 微调 — AutoML 超参搜索（Optuna）。

只搜对 Embedding 微调影响最大的三个超参：lr / batch_size / warmup_ratio。
每个 trial 跑 1 epoch（不跑完整 3 epoch，因为只是选方向），用 val_pairs 评估 Recall@1。
选完最优超参后，用它跑完整 3 epoch 训练（bge_finetune.py 自动读 tune_result.json）。

数据边界：
  train_pairs.json —— 训练（30 条）
  val_pairs.json   —— AutoML 选超参（7 条） ← 只用这个！
  test_set.json    —— 独立 holdout 测试集（13 条）← 全程不碰！

用法：
  python finetune/tune.py --trials 8   # 搜 8 组超参组合
  python finetune/tune.py --trials 8 --trials 12   # 更多试验
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np

# ---------- 路径锚定 ----------
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)

# ---------- 模型路径 ----------
LOCAL_BGE_PATH = os.path.join(
    HERE, "local_model", "models", "BAAI--bge-base-zh-v1.5", "snapshots", "master"
)
BASE_MODEL = LOCAL_BGE_PATH if os.path.isdir(LOCAL_BGE_PATH) else "BAAI/bge-base-zh-v1.5"


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def recall_at_1(model, val_pairs: list[dict], corpus_path: str) -> float:
    """在 val_pairs 上评估 Recall@1。"""
    corpus = load_json(corpus_path)
    corpus_texts = [d["text"] for d in corpus]

    # 编码 corpus（只编一次）
    corpus_emb = model.encode(corpus_texts, convert_to_numpy=True, normalize_embeddings=True)

    hits = 0
    for pair in val_pairs:
        query_emb = model.encode(pair["query"], convert_to_numpy=True, normalize_embeddings=True)
        sims = (corpus_emb @ query_emb.T).flatten()
        top1_idx = int(sims.argmax())
        # 判断 top-1 文档是否和 positive 有交集（用文本匹配）
        top1_text = corpus[top1_idx]["text"]
        positive_text = pair["positive"]
        # 简单交集：top1 文本里是否包含 positive 的前 30 字（或反过来）
        overlap = positive_text[:30] in top1_text or top1_text[:30] in positive_text
        if overlap:
            hits += 1

    return hits / len(val_pairs) if val_pairs else 0.0


def run_trial(params: dict, train_pairs: list[dict], val_pairs: list[dict], corpus_path: str) -> float:
    """跑一个 trial：加载 base model → 1 epoch 训练 → val Recall@1。"""
    from sentence_transformers import SentenceTransformer, InputExample, losses
    from torch.utils.data import DataLoader

    model = SentenceTransformer(BASE_MODEL)

    train_examples = [InputExample(texts=[p["query"], p["positive"]]) for p in train_pairs]
    dataloader = DataLoader(
        train_examples, shuffle=True,
        batch_size=params["batch_size"], num_workers=0,
    )
    train_loss = losses.MultipleNegativesRankingLoss(model)

    model.fit(
        train_objectives=[(dataloader, train_loss)],
        epochs=1,                          # ← 每个 trial 只跑 1 epoch 粗筛方向
        warmup_steps=int(params["warmup_ratio"] * max(len(dataloader), 1)),
        optimizer_params={"lr": params["lr"]},
        show_progress_bar=False,
    )

    return recall_at_1(model, val_pairs, corpus_path)


def main():
    parser = argparse.ArgumentParser(description="Optuna AutoML 超参搜索（val 选超参）")
    parser.add_argument("--trials", type=int, default=8, help="搜索试验数（默认 8）")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    # ---------- 检查依赖 ----------
    try:
        import optuna
    except ImportError:
        print("❌ 缺少 optuna：pip install optuna")
        sys.exit(1)

    # ---------- 加载数据 ----------
    train_path = os.path.join(HERE, "train_pairs.json")
    val_path = os.path.join(HERE, "val_pairs.json")
    corpus_path = os.path.join(HERE, "erp_corpus.json")

    for p in [train_path, val_path, corpus_path]:
        if not os.path.exists(p):
            print(f"❌ 缺少 {p}，先跑 python finetune/make_training_data.py --val_ratio 0.20")
            sys.exit(1)

    train_pairs = load_json(train_path)
    val_pairs = load_json(val_path)
    corpus = load_json(corpus_path)

    print(f"📋 数据确认：train {len(train_pairs)} 条 / val {len(val_pairs)} 条 / corpus {len(corpus)} 条")
    print(f"🎯 AutoML 搜索 {args.trials} 组超参（val Recall@1 优化目标）")
    print(f"⚠️  全程不碰 test_set.json（{os.path.join(HERE, 'test_set.json')}）")

    # ---------- 定义搜索空间 ----------
    # 搜三个对 Embedding 微调影响最大的超参
    def objective(trial):
        params = {
            "lr": trial.suggest_categorical("lr", [1e-5, 2e-5, 5e-5, 1e-4]),
            "batch_size": trial.suggest_categorical("batch_size", [8, 16, 32]),
            "warmup_ratio": trial.suggest_float("warmup_ratio", 0.05, 0.3),
        }
        val_score = run_trial(params, train_pairs, val_pairs, corpus_path)
        trial.set_user_attr("val_recall_at_1", val_score)
        return val_score

    # ---------- 跑搜索 ----------
    t0 = time.time()
    study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=args.seed))
    study.optimize(objective, n_trials=args.trials, show_progress_bar=False)
    elapsed = time.time() - t0

    # ---------- 结果汇总 ----------
    print(f"\n{'='*70}")
    print(f"✅ AutoML 搜索完成！{args.trials} 组试验，耗时 {elapsed:.1f}s")
    print(f"{'='*70}")
    print(f"\n🏆 最优超参（val Recall@1 = {study.best_value:.3f}）：")
    for k, v in study.best_params.items():
        print(f"   {k:15s} = {v}")

    print(f"\n📊 全部试验：")
    print(f"  {'trial':>5s}  {'lr':>8s}  {'batch':>6s}  {'warmup':>7s}  {'val@1':>7s}")
    print("  " + "-" * 42)
    for t in study.trials:
        pr = t.params
        score = t.user_attrs.get("val_recall_at_1", t.value)
        marker = " ← BEST" if t.number == study.best_trial.number else ""
        print(f"  {t.number:>5d}  {pr['lr']:>8.0e}  {pr['batch_size']:>6d}  {pr['warmup_ratio']:>7.3f}  {score:>7.3f}{marker}")

    # ---------- 保存结果 ----------
    result = {
        "best_params": study.best_params,
        "best_val_recall_at_1": study.best_value,
        "n_trials": args.trials,
        "search_time_s": round(elapsed, 1),
        "note": "这些超参是用 val_pairs.json 选出来的，不能用来报告 test_set 上的最终效果。"
                "最终效果用 bge_finetune.py 跑完整 3 epoch 后再用 evaluate.py 评。",
    }
    result_path = os.path.join(HERE, "tune_result.json")
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n💾 结果已保存 {result_path}")
    print(f"   下一步：python finetune/bge_finetune.py （会自动读 tune_result.json 用最优超参训练完整 3 epoch）")


if __name__ == "__main__":
    main()
