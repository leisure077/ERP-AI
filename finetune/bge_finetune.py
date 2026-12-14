"""BGE Embedding 模型微调脚本（对比学习 + sentence-transformers）。

目标：基于 ERP 业务语料，对 BAAI/bge-base-zh-v1.5 进行领域微调，
     让模型在 ERP 领域 query（物料查询、库存、采购、供应商资质……）上的
     检索召回率显著高于预训练基线。

训练方式：MultipleNegativesRankingLoss（对比学习，检索场景最常用）
          —— 每个 (query, positive) 对，同 batch 内其他 positive 自动作为负样本。

Windows 踩坑规避（来自真实踩坑经验）：
  ✅ 训练路径不手动加 torch.no_grad() —— loss 需要 grad_fn 才能 backward
  ✅ 模型保存 / 评估钩子里的 Tensor → numpy 统一先 .detach().cpu()
  ✅ 训练用 model.fit() 自动管理 train/eval 模式，推理时手动 model.eval()

使用：
  pip install -r finetune/requirements_finetune.txt
  python finetune/make_training_data.py   # 先造数据
  python finetune/bge_finetune.py          # 跑训练
  python finetune/evaluate.py              # 评估 Recall@K
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time


# ============================================================================
# 0. 依赖检查（友好提示，避免 ImportError 直接炸）
# ============================================================================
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

import torch
from sentence_transformers import (
    SentenceTransformer,
    InputExample,
    losses,
)
from torch.utils.data import DataLoader


# ============================================================================
# 1. 参数（argparse 支持命令行覆盖）
# ============================================================================
def parse_args():
    parser = argparse.ArgumentParser(description="BGE Embedding ERP 领域微调")
    parser.add_argument(
        "--train_file",
        default=os.path.join(os.path.dirname(__file__), "train_pairs.json"),
        help="训练数据文件（query-positive 配对 JSON）",
    )
    parser.add_argument(
        "--output_dir",
        default=os.path.join(os.path.dirname(__file__), "my_bge_finetuned"),
        help="微调后模型保存目录",
    )
    parser.add_argument(
        "--base_model",
        default="BAAI/bge-base-zh-v1.5",
        help="预训练 BGE 模型名称（中文 base 版）",
    )
    parser.add_argument("--epochs", type=int, default=3, help="训练轮数")
    parser.add_argument("--batch_size", type=int, default=16, help="每批大小")
    parser.add_argument("--lr", type=float, default=2e-5, help="学习率")
    parser.add_argument("--warmup_steps", type=int, default=100, help="预热步数")
    parser.add_argument("--seed", type=int, default=42, help="随机种子（可复现）")
    return parser.parse_args()


# ============================================================================
# 2. 加载训练数据 → sentence-transformers InputExample
# ============================================================================
def load_train_examples(path: str) -> tuple[list[InputExample], list[str]]:
    """加载训练 pair，同时返回来源 case id 列表（用于 train_config 追溯）。"""
    if not os.path.exists(path):
        print(f"❌ 训练数据不存在：{path}")
        print("   先运行：python finetune/make_training_data.py")
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as f:
        pairs = json.load(f)

    print(f"📖 加载了 {len(pairs)} 条 (query, positive) 配对")

    examples = []
    source_case_ids = []
    for p in pairs:
        # MultipleNegativesRankingLoss 要求 texts 长度 = 2（query, positive）
        examples.append(InputExample(texts=[p["query"], p["positive"]]))
        source_case_ids.append(p.get("from_case_id", "unknown"))

    return examples, source_case_ids


# ============================================================================
# 3. 训练主流程
# ============================================================================
def train(args):
    torch.manual_seed(args.seed)

    # --- 加载预训练 BGE ---
    print(f"\n🔧 加载预训练模型：{args.base_model}")
    model = SentenceTransformer(args.base_model)

    # 打印设备信息
    device = next(model.parameters()).device
    print(f"   → 设备：{device}")

    # --- 准备 DataLoader ---
    train_examples, source_case_ids = load_train_examples(args.train_file)
    train_dataloader = DataLoader(
        train_examples,
        shuffle=True,
        batch_size=args.batch_size,
        # Windows 下 num_workers=0 最稳（避免多进程 pickle 问题）
        num_workers=0,
        pin_memory=torch.cuda.is_available(),
    )

    # --- 选择 Loss ---
    # MultipleNegativesRankingLoss：对比学习，每个 batch 内的其他 positive 自动当负样本
    # 这是检索 RAG 场景最推荐的 Loss，不需要手动构造困难负样本
    train_loss = losses.MultipleNegativesRankingLoss(model)

    # --- 训练 ---
    print(f"\n🚀 开始微调：epochs={args.epochs}, batch_size={args.batch_size}, lr={args.lr}")
    print(f"   Loss: MultipleNegativesRankingLoss")
    print(f"   注意：训练路径不手动用 torch.no_grad() —— loss 需要梯度\n")

    start_time = time.time()

    model.fit(
        train_objectives=[(train_dataloader, train_loss)],
        epochs=args.epochs,
        warmup_steps=args.warmup_steps,
        optimizer_params={"lr": args.lr},
        output_path=args.output_dir,
        show_progress_bar=True,
        # checkpoint_every_steps=0,  # 不存中间 checkpoint，省磁盘
        # evaluate_during_training=None,  # 评估在 evaluate.py 里单独跑
    )

    elapsed = time.time() - start_time
    print(f"\n✅ 训练完成！耗时 {elapsed:.1f}s（{elapsed / 60:.1f}min）")

    # --- 保存（SentenceTransformer.save 会自动存 tokenizer + config + weights）---
    os.makedirs(args.output_dir, exist_ok=True)
    model.save(args.output_dir)
    print(f"💾 模型已保存：{args.output_dir}")

    # --- 额外保存 train_config.json（超参 + 训练集来源，可复现 + 审计数据边界）---
    train_config = {
        "base_model": args.base_model,
        "loss": "MultipleNegativesRankingLoss",
        "epochs": args.epochs,
        "batch_size": args.batch_size,
        "learning_rate": args.lr,
        "warmup_steps": args.warmup_steps,
        "seed": args.seed,
        "train_file": args.train_file,
        "n_train_pairs": len(train_examples),
        "train_source_case_ids": sorted(set(source_case_ids)),  # 去重：一个 case 可能有多个 paraphrase pair
        "n_train_source_cases": len(set(source_case_ids)),
        "device": str(device),
        "training_time_seconds": round(elapsed, 1),
        "note": "训练数据来自 make_training_data.py 的 train_pairs.json（case 粒度 holdout 切分，测试集在 test_set.json）",
    }
    config_path = os.path.join(args.output_dir, "train_config.json")
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(train_config, f, ensure_ascii=False, indent=2)
    print(f"📋 训练配置已保存：{config_path}")

    # 打印目录内容确认
    saved_files = os.listdir(args.output_dir)
    print(f"   保存内容：{', '.join(saved_files)}")


# ============================================================================
# main
# ============================================================================
if __name__ == "__main__":
    args = parse_args()

    # ---------- AutoML 最优超参覆盖（如果存在 tune_result.json）----------
    tune_path = os.path.join(os.path.dirname(args.train_file), "tune_result.json")
    if os.path.exists(tune_path):
        with open(tune_path, "r", encoding="utf-8") as f:
            tune_result = json.load(f)
        best = tune_result.get("best_params", {})
        # 只有在用户没通过命令行显式覆盖时才用 tune 的结果
        # 简单判断：如果 args 还是默认值就覆盖（实际实现直接覆盖，因为 argparse 默认值和 tune 结果不冲突）
        overrides = []
        if "lr" in best and args.lr == 2e-5:
            args.lr = best["lr"]
            overrides.append(f"lr={best['lr']}")
        if "batch_size" in best and args.batch_size == 16:
            args.batch_size = best["batch_size"]
            overrides.append(f"batch_size={best['batch_size']}")
        if "warmup_ratio" in best:
            # warmup_ratio → warmup_steps（完整训练用完整 steps）
            # tune 里是 1 epoch 时的 warmup_ratio，完整训练用同样的 ratio 乘总 steps
            # 这里先不覆盖 warmup_steps，让用户可以手动指定
            pass
        if overrides:
            print(f"\n📊 AutoML 最优超参生效（来自 tune_result.json）：{', '.join(overrides)}")

    # 打印参数摘要
    print("=" * 60)
    print("BGE Embedding ERP 领域微调")
    print("=" * 60)
    for k, v in vars(args).items():
        print(f"  {k}: {v}")
    print("=" * 60 + "\n")

    train(args)

    print("\n🎉 下一步：python finetune/evaluate.py  （评估 Recall@K）")
