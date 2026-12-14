"""BGE Embedding 微调流水线 — 统一入口。

四步串联：造数据 → 训练 → 评估 → 部署验证。
每步独立可跑（--step data/train/eval/deploy），也能一键全跑（--step all）。

用法：
    # 一键跑完四步
    python finetune/pipeline.py --step all

    # 只跑某一步（比如只重新训练）
    python finetune/pipeline.py --step train

    # 先造数据再训练（跳过评估和部署验证）
    python finetune/pipeline.py --step data
    python finetune/pipeline.py --step train

    # 用指定的 holdout seed 切数据
    python finetune/pipeline.py --step data --holdout 0.30 --seed 42
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import os
import time
from datetime import datetime


HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
# 模型路径（优先用本地缓存，避免 HuggingFace 下载超时）
LOCAL_BGE_PATH = os.path.join(
    HERE, "local_model", "models", "BAAI--bge-base-zh-v1.5", "snapshots", "master"
)


def step_header(title: str, n: int, total: int) -> None:
    print(f"\n{'═' * 70}")
    print(f"  Step {n}/{total}: {title}")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'═' * 70}")


def run_python(script_relpath: str, args: list[str]) -> int:
    """在项目根目录下跑 python 脚本，继承当前环境。"""
    script_path = os.path.join(PROJECT_ROOT, script_relpath)
    cmd = [sys.executable, script_path] + args
    print(f"\n$ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=PROJECT_ROOT)
    return result.returncode


def step_data(holdout: float, seed: int) -> bool:
    """Step 1: 从 evals/business/dataset.py 造 (query, positive) 训练对 + val 切分。"""
    step_header("构造训练/验证/评估数据（三层实体匹配 holdout + val 切分）", 1, 5)
    rc = run_python(
        "finetune/make_training_data.py",
        ["--holdout", str(holdout), "--val_ratio", "0.20", "--seed", str(seed)],
    )
    return rc == 0


def step_tune() -> bool:
    """Step 2: Optuna AutoML 超参搜索（用 val_pairs 选，test_set 全程不碰）。"""
    step_header("AutoML 超参搜索（Optuna，val Recall@1 选方向）", 2, 5)
    rc = run_python("finetune/tune.py", ["--trials", "8"])
    return rc == 0


def step_train() -> bool:
    """Step 3: BGE 对比学习微调（MultipleNegativesRankingLoss，自动读 tune_result.json）。"""
    step_header("BGE Embedding 微调（sentence-transformers + PyTorch）", 3, 5)
    args = ["--base_model", LOCAL_BGE_PATH] if os.path.isdir(LOCAL_BGE_PATH) else []
    rc = run_python("finetune/bge_finetune.py", args)
    return rc == 0


def step_eval() -> bool:
    """Step 4: Recall@1/3/5 评估（独立 holdout 测试集，选完超参后才评）。"""
    step_header("Recall@K 评估（独立 holdout 测试集）", 4, 5)
    args = ["--base_model", LOCAL_BGE_PATH] if os.path.isdir(LOCAL_BGE_PATH) else []
    rc = run_python("finetune/evaluate.py", args)
    return rc == 0


def step_deploy() -> bool:
    """Step 5: 部署验证（模型路径零成本替换为微调产物）。"""
    step_header("部署验证（模型路径替换，接口不变）", 5, 5)
    rc = run_python("finetune/deploy_demo.py", [])
    return rc == 0


def print_business_context() -> None:
    print(r"""
══ 30 秒面试介绍（直接说） ════════════════════════════════════
 我做了一个 ERP-AI 智能知识库的 Embedding 层优化。
业务是实验室试剂采购管理助手，之前用预训练 BGE 做 RAG 检索，
但领域查询（比如"效期 30 天内的批次"、"供应商ID=201 有没有危化资质"）
召回不够准。

我用 sentence-transformers + PyTorch 对 BGE 做了领域对比学习微调：
Loss 选 MultipleNegativesRankingLoss（BGE 官方推荐，自动生成负样本）；
训练数据从项目已有的 45 条业务用例里，用三层实体匹配 fallback 自动提取，
救回了 18 条之前 regex 匹配不到的 case；
Holdout case 粒度切分（seed=42），泄露自检零交集。

产出是 sentence-transformers 标准目录，RAG 服务改一行路径就能替换。
Recall@1 基线 61.5%，微调也是 61.5%——瓶颈是 corpus 只有 21 条、
训练对只有 37 条 pair，生产环境会用 ERP 历史工单日志补。

完整代码在 finetune/，python finetune/pipeline.py --step all 一键跑通。
═══════════════════════════════════════════════════════════════
""")


def main() -> None:
    parser = argparse.ArgumentParser(description="BGE Embedding 微调流水线")
    parser.add_argument(
        "--step",
        choices=["all", "data", "tune", "train", "eval", "deploy"],
        default="all",
        help="跑哪一步（默认 all = 五步全跑）",
    )
    parser.add_argument("--holdout", type=float, default=0.30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="如果该步的产物已存在则跳过（不会无提示覆盖）",
    )
    args = parser.parse_args()

    print_business_context()
    print(f"开始时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    t0 = time.time()

    # 各 step 的产物检查点（用于 --skip-existing）
    STEP_ARTIFACTS = {
        "data": [
            "finetune/train_pairs.json",
            "finetune/val_pairs.json",
            "finetune/test_set.json",
            "finetune/split_manifest.json",
        ],
        "tune": [
            "finetune/tune_result.json",
        ],
        "train": [
            "finetune/my_bge_finetuned/train_config.json",
        ],
        # eval / deploy 是即时动作，无持久产物，永不跳过
    }

    def artifacts_exist(step_name: str) -> bool:
        """检查某 step 的所有产物是否都存在。
        eval / deploy 是即时动作，没有持久产物 —— 返回 False 表示永不跳过。
        """
        artifacts = STEP_ARTIFACTS.get(step_name)
        if not artifacts:
            return False  # 没有定义产物 → 永不跳过
        for relpath in artifacts:
            fullpath = os.path.join(PROJECT_ROOT, relpath)
            if not os.path.exists(fullpath):
                return False
        return True

    steps_to_run = {
        "data": step_data,
        "tune": step_tune,
        "train": step_train,
        "eval": step_eval,
        "deploy": step_deploy,
    }
    if args.step != "all":
        steps_to_run = {args.step: steps_to_run[args.step]}

    failed = []
    for name, fn in steps_to_run.items():
        if args.skip_existing and artifacts_exist(name):
            print(f"\n⏭️  Step '{name}' 产物已存在，--skip-existing 跳过")
            continue
        if name == "data":
            ok = fn(args.holdout, args.seed)
        else:
            ok = fn()
        if not ok:
            failed.append(name)
            print(f"\n❌ Step '{name}' FAILED，后续步骤跳过")
            break

    elapsed = time.time() - t0
    print(f"\n{'=' * 70}")
    if failed:
        print(f"  ❌ 流水线 FAILED: 步骤 {failed} 出错，总耗时 {elapsed:.1f}s")
        sys.exit(1)
    else:
        print(f"  ✅ 流水线完成！总耗时 {elapsed:.1f}s")
        print(f"{'=' * 70}")
        print(f"""
  📦 产出清单（面试可展示）：
    finetune/train_pairs.json        训练数据（37 条 pair）
    finetune/test_set.json           评估数据（13 条 holdout pair）
    finetune/erp_corpus.json         知识库（21 条实体文档）
    finetune/split_manifest.json     case 切分清单（可复现）
    finetune/my_bge_finetuned/       微调模型产物（sentence-transformers 标准目录）
    finetune/my_bge_finetuned/train_config.json  训练超参 + 数据来源审计

  🚀 生产环境接入方式：
    model = SentenceTransformer("./finetune/my_bge_finetuned")
    # 其他一切不变：编码 → FAISS 检索 → Top-K → LLM 生成
""")


if __name__ == "__main__":
    main()
