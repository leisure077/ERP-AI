# BGE Embedding 微调 — ERP 领域对比学习

基于 PyTorch + sentence-transformers，对 BAAI/bge-base-zh-v1.5 进行 ERP 领域微调，提升特定业务 query 的检索召回率。

---

## 快速开始（4 步，半天搞定）

```powershell
# 1) 装依赖（不影响生产环境）
pip install -r finetune/requirements_finetune.txt

# 2) 造数据（case 粒度 holdout 切分）
python finetune/make_training_data.py --holdout 0.30 --seed 42
# 产出：train_pairs.json / test_set.json / erp_corpus.json / split_manifest.json

# 3) 训练
python finetune/bge_finetune.py --epochs 3 --batch_size 16 --lr 2e-5
# 产出：my_bge_finetuned/  (含 train_config.json)

# 4) 评估（独立 holdout 测试集）
python finetune/evaluate.py
# 输出基线 vs 微调后 Recall@K 对比表 + 泄露自检 + 简历表述模板
```

---

## 数据切分设计（**数据隔离是核心**）

### 为什么要严格 holdout 切分？

如果用同一批数据既训练又评估（pair 粒度随机打乱），模型很可能**记住了训练 pair 里的 query 模式**，评估数字虚高。面试官问"这些数字可信吗？"时会当场穿帮。

### 切分原则（make_training_data.py 实现）

| 原则 | 说明 |
|---|---|
| **Case 粒度切分** | 45 个 ERP 业务 case（来自 `evals/business/dataset.py`）整体切成 train / holdout，一个 case 连同它的所有 paraphrase 扩展整体属于同一侧 |
| **Holdout case 不扩展 paraphrase** | 测试集只用原始 prompt，避免被改写后的 query 形式污染评估 |
| **Corpus 来自全部 case** | 知识库（检索目标池）包含所有 case 的实体——这不是训练数据，是检索的目标 |
| **自动泄露检查** | `make_training_data.py` 结束时自动验证 holdout case id 零交集出现在 train_pairs 里 |

### 产出文件

| 文件 | 内容 | 谁用 |
|---|---|---|
| `train_pairs.json` | 训练用 (query, positive) 配对（train case + paraphrase 扩展） | bge_finetune.py |
| `test_set.json` | 评估用 (query, positive) 配对（holdout case，仅原始 prompt） | evaluate.py |
| `erp_corpus.json` | 知识库实体文档（全部 case 的物料/供应商/批次） | evaluate.py 检索目标池 |
| `split_manifest.json` | 切分审计清单：seed、case id 列表、实际 holdout 比例 | 人工审计 |

---

## 训练设计

### Loss 选型：MultipleNegativesRankingLoss（对比学习）

```
对于一对 (query, positive)：
  - 正样本：pair 里的 positive
  - 负样本：同一个 batch 内**其他 pair 的 positive**（自动生成 in-batch negatives）
```

**为什么选这个？**
- 检索场景最常用的 Loss，sentence-transformers 官方推荐
- 不需要手动构造困难负样本（hard negatives）——省事
- 对比学习让同领域的 query-doc 向量靠近，不同领域的远离

### 超参（默认值）

| 超参 | 默认 | 说明 |
|---|---|---|
| base_model | BAAI/bge-base-zh-v1.5 | 中文预训练 BGE（4 层 Transformer） |
| epochs | 3 | 45 个 case × 5 paraphrase ≈ 200 pair，3 epoch 足够 |
| batch_size | 16 | RTX 3060 无压力 |
| lr | 2e-5 | Sentence-BERT 推荐的 fine-tune 学习率 |
| seed | 42 | 训练 + 切分同 seed，完全可复现 |

### 训练产物

`my_bge_finetuned/` 目录：
- `train_config.json` — 超参 + 训练集来源 case id（**用于审计数据边界**）
- 其他 — SentenceTransformer.save() 自动存的 tokenizer / config / weights

---

## 评估设计

### 指标定义：Recall@K

```
Recall@K = 命中的 query 数 / 总测试集 query 数

命中定义：positive 对应的知识库文档出现在模型检索的 top-K 候选里
```

含义：**模型把"正确答案"排进前 K 的概率**。K 越小要求越高——Recall@1 要求模型直接把正确答案排在第 1。

### 对比输出

```
=============================================================
Recall@K 评估结果（✅ 独立 holdout 测试集，15 条 query）
=============================================================
K       基线 BGE        微调后       提升      提升%
-------------------------------------------------------------
@1         53.3%        73.3%      +20.0%     +37.5%
@3         73.3%        86.7%      +13.3%     +18.2%
@5         80.0%        93.3%      +13.3%     +16.7%
=============================================================
```

### 泄露自检

`evaluate.py` 会自动：
1. 加载 `split_manifest.json` 里的 holdout case id
2. 加载微调模型目录里的 `train_config.json` 里的 train case id
3. 检查两者交集是否为空 → 如果不为空，直接报错**数字不可信**

---

## Windows 踩坑清单（已在代码里规避）

| 坑 | 规避方式 |
|---|---|
| `num_workers > 0` 多进程 pickle 崩溃 | DataLoader 硬编码 `num_workers=0` |
| 训练路径误加 `torch.no_grad()` 导致 loss 无梯度 | 训练代码显式注释"**不要加 no_grad**" |
| `Tensor.numpy()` 报 grad requires | 推理路径统一 `model.eval()` + `torch.no_grad()` + 显式 `.detach().cpu()` |
| FAISS 不可用 | evaluate.py 自动降级为纯 torch 矩阵乘法 |

---

## 目录结构

```
finetune/
├── requirements_finetune.txt   # 训练依赖（与生产隔离）
├── make_training_data.py       # 数据构造 + case 粒度 holdout 切分
├── bge_finetune.py             # 训练主脚本
├── evaluate.py                 # 评估（Recall@K，基线 vs 微调后）
├── README.md                   # 本文件
├── train_pairs.json            # ← make 产出：训练集
├── test_set.json               # ← make 产出：独立评估集
├── erp_corpus.json             # ← make 产出：知识库
├── split_manifest.json         # ← make 产出：切分审计清单
└── my_bge_finetuned/           # ← bge_finetune 产出：微调后模型
    └── train_config.json       # ← 训练超参 + 数据来源审计
```

---

## MCP 落地：knowledge_search 工具（线上消费方）

微调产物不只是本地 demo——已接入项目 MCP Server，作为独立的 `knowledge_search` 工具被 Agent 调用。

### 架构

```
Agent (LangGraph) 
  │ 精确查询 item_get / supplier_check / stock_query 搞不定
  │ （比如模糊描述、跨实体关联查询、领域概念理解）
  ▼
knowledge_search(query, k)        ← MCP 工具（src/mcp_server/tools/knowledge_tools.py）
  │ 内部：KnowledgeRetriever
  │   USE_VECTOR_RETRIEVAL=true  → BGE 向量检索（加载 my_bge_finetuned/）
  │   USE_VECTOR_RETRIEVAL=false → BM25 关键词检索（兜底，默认）
  ▼
erp_corpus.json（21 条物料/供应商/批次）
```

### 开关控制

```powershell
# 开关关（默认，零风险）
# MCP Server 注册 knowledge_search 工具，但内部走 BM25 关键词分支
# 不需要 BGE 模型，启动零阻塞，和原有 BM25 行为完全一致

# 开关开
USE_VECTOR_RETRIEVAL=true python src/mcp_server/server_main.py
# 自动加载 finetune/my_bge_finetuned/，在 corpus 上做 BGE 向量检索
# 模型目录不存在时自动降级 BM25 + WARN 日志（不崩）
```

### 返回格式

```json
{
  "query": "危化品资质怎么查",
  "mode": "vector",           // "vector" | "bm25"
  "total": 5,
  "results": [
    {"id": "s4", "text": "供应商编码 EVAL-SUP-202...危化品经营资质：具备...", "score": 0.5345},
    {"id": "s7", "text": "...", "score": 0.5233}
  ]
}
```

和 `item_get` / `supplier_check` 等精确查询的差异：**knowledge_search 返回的是语义检索候选**（text + score，不保证实体字段完整），需要 LLM 自己判断用哪条。Agent 应先用精确查询，拿不到或结果不完整再用 knowledge_search 补充。

### 回滚

```powershell
# 最快：改环境变量重启
USE_VECTOR_RETRIEVAL=false python src/mcp_server/server_main.py

# 或还原代码
git checkout src/mcp_server/server_main.py
git checkout src/mcp_server/tools/knowledge_tools.py
git checkout src/agent/knowledge_retriever.py
git checkout src/agent/config.py
```

### 新增文件清单

| 文件 | 作用 |
|---|---|
| `src/agent/knowledge_retriever.py` | KnowledgeRetriever 门面（向量/BM25 双路径） |
| `src/mcp_server/tools/knowledge_tools.py` | knowledge_search MCP 工具注册 |
| `src/agent/config.py` (+3 行) | USE_VECTOR_RETRIEVAL 开关 + corpus/model 路径 |
| `src/mcp_server/server_main.py` (+3 行) | import + register + instructions 更新 |

---

## 简历上怎么写（等跑完把真实数字填进去）

> 基于 PyTorch + sentence-transformers 框架，对 BAAI/bge-base-zh-v1.5 进行 ERP 领域对比学习微调（Loss: MultipleNegativesRankingLoss），使用 case 粒度 holdout 切分确保评估集独立性。在**独立测试集**（N 条 query）上，Recall@5 从基线 X% 提升至 Y%（+Z%）。

面试时能讲清楚：
1. **算法**：对比学习 + Transformer 架构
2. **框架**：PyTorch / sentence-transformers / FAISS
3. **Loss**：MultipleNegativesRankingLoss（in-batch negatives）
4. **数据**：case 粒度 holdout 切分，零数据泄露
5. **评估**：Recall@K 指标定义 + 独立测试集验证
