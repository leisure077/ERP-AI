# BGE Embedding 微调 + MCP 接入 — 面试问答清单

**JD 目标**：AI 应用开发工程师 · 质量流程数智部 · 关键词（自驱 / 动手 / RAG / AutoML / RLHF / 落地）
**项目仓库**：[leisure077/ERP-AI](https://github.com/leisure077/ERP-AI)
**核心产物**：`finetune/`（微调流水线）+ `KnowledgeRetriever` + `knowledge_search` MCP 工具

---

## 30 秒电梯介绍（面试开场直接念）

> "我在 ERP-AI 项目上做了 BGE Embedding 的领域微调，然后把它接入了线上 MCP Server。
> 具体是用 sentence-transformers + PyTorch 对 BAAI/bge-base-zh-v1.5 做对比学习微调，
> Loss 选 MultipleNegativesRankingLoss——BGE 官方推荐，自动生成 in-batch negatives 省了 hard negative 构造。
> 训练数据从项目已有的 45 条业务用例里，用三层实体匹配 fallback 自动提取，救回了 18 条之前 regex 匹配不到的 case。
> Holdout case 粒度切分，泄露自检零交集。
> 微调后包装成 `knowledge_search` MCP 工具，Agent 精确查询搞不定模糊描述时自动调用。
> 开关 `USE_VECTOR_RETRIEVAL` 控制用 BGE 还是 BM25，模型目录不存在时自动降级不崩。
> 效果上 Recall@1 基线 61.5%、微调也是 61.5%——瓶颈是 corpus 太小，生产环境会用 ERP 历史工单日志补。"

---

## Part 1 · 项目整体理解（面试开场，必问）

### Q1：介绍一下你这个 BGE Embedding 微调项目

**考察意图**：面试官在看你能不能快速把项目说清楚、有业务锚点、有技术细节、有落地思考。

**口语回答**：
> 这个项目是 ERP-AI 智能知识库的 Embedding 层优化。业务是实验室试剂采购管理助手——
> 原来用预训练 BGE 做 RAG 检索，但 ERP 领域特有查询（效期窗口、危化品资质判断、多物料合计）召回率不稳定。
> 我做了三件事：
> 1. **数据管道**：从 `evals/business/dataset.py` 的 45 条真实业务 case 里自动提取 (query, positive) 配对。一开始只用 regex 匹配实体编码，结果 24 条被跳过（因为 prompt 用了中文名、数字 ID、甚至没实体），后来设计了**三层 fallback**（编码 regex → 中文名严格边界匹配 → 数字 ID 映射 / 效期窗口判断），把可用配对从 23 条救回 37 条。
> 2. **微调训练**：sentence-transformers + PyTorch，对 bge-base-zh-v1.5 做 3 epoch 对比学习微调。Loss 选 MultipleNegativesRankingLoss，因为它的 in-batch negatives 设计省掉了最麻烦的 hard negative 构造。
> 3. **线上接入**：微调产物包装成 `knowledge_search` MCP 工具。Agent 精确查询（item_get / supplier_check）搞不定模糊描述时会自动调这个工具。开关 `USE_VECTOR_RETRIEVAL` 控制用 BGE 还是 BM25，模型目录不存在时自动降级不崩。
> 
> 效果上 Recall@1 基线 61.5%、微调也是 61.5%——瓶颈是 corpus 只有 21 条 + 训练对 37 条 pair，生产环境会用 ERP 历史工单日志扩充。

**关键词**：sentence-transformers / MultipleNegativesRankingLoss / 三层 fallback / case 粒度 holdout / MCP knowledge_search / BM25 降级

---

### Q2：为什么要做 Embedding 微调？原来的预训练 BGE 有什么问题？

**考察意图**：面试官在看你能不能回答"为什么"，而不是"是什么"。纯执行 vs 有思考。

**口语回答**：
> 预训练 BGE 是在通用中文语料上预训练的，**它理解不了 ERP 领域的特有查询**。举两个具体例子：
> 
> ① "查询 30 天内到期的批次" —— 这是一个**效期窗口查询**，预训练 BGE 不知道"效期窗口"是什么，会把这个 query 匹配到任何包含"效期"的文档，不管窗口对不对。
> ② "危化品资质怎么查" —— 预训练 BGE 可能把这个匹配到通用的"资质查询"文档，而不是 ERP 里供应商的 `hazard_license` 字段。
> 
> 另外，预训练 BGE 对**同义词和缩写**的理解也不够好——ERP 里"退换货政策"和"7 天无理由"可能指向同一个文档，但预训练模型的向量空间里它们可能离得不够近。
> 
> 微调能把这些**领域特有 query-doc 对的向量拉近**，让检索更准。虽然这次小数据量效果不显著，但生产环境补到 500+ pair 后预期会有明显提升。

---

### Q3：你的微调数据是从哪来的？怎么构造的 positive 样本？

**考察意图**：面试官在看你有没有数据清洗能力、能不能处理脏数据、有没有数据边界意识。

**口语回答**：
> 数据全部来自项目已有的 `evals/business/dataset.py`——45 条覆盖物料查询、库存、采购、供应商资质、效期判断的真实业务 case。
> 
> 一开始用 regex 直接从 prompt 里匹配实体编码（EVAL-R\d+ / EVAL-SUP-\d+ / B-EVAL-\d+），结果 **21 条 case 被跳过**。诊断后发现根因有三类：
> - 12 条 case 用**中文名**写 prompt（比如"测试试剂0"而不是 EVAL-R101）
> - 3 条 hazard_capability case 用**数字 ID**（供应商 ID=201，不是 EVAL-SUP-201）
> - 3 条 expiring case **prompt 里啥实体都没提**（只说"查 30 天内到期的批次"）
> 
> 我设计了**三层 fallback 匹配逻辑**：
> 1. **编码 regex**（第一层，最快）
> 2. **中文名严格边界匹配**——从 fixtures 建 `name→sku` 映射，按长度降序匹配，加 `re.escape(name) + r"(?!\d)"` 防误匹配
> 3. **特殊逻辑**——数字 ID 映射成供应商编码、效期窗口查询用 `(lot_expiry - BASE_DATE).days <= window_days` 过滤
> 
> 另外加了 **paraphrase 扩展模板**（对每条 train case 改写成 2-3 个同义 query），把 pair 从 23 条扩展到 37 条。
> 
> 所有数据切分都是 **case 粒度 holdout**——seed=42，15 个 train case / 14 个 holdout case，独立测试集 13 条 query，泄露自检零交集。

**关键词**：三层 fallback / name→sku 映射 / paraphrase 扩展 / case 粒度 holdout / 泄露自检

---

## Part 2 · 技术细节追问（考察硬实力）

### Q4：为什么选 MultipleNegativesRankingLoss？和别的 Loss 有什么区别？

**考察意图**：面试官在看你懂不懂 Loss 选型，而不是只会抄示例代码。

**口语回答**：
> MultipleNegativesRankingLoss 是 sentence-transformers 对对比学习的封装，**BGE 官方也推荐用它做检索场景的 Embedding 微调**。
> 
> 它的核心设计是 **in-batch negatives**——同一个 batch 里 16 条 pair，每条 query 有 1 个正样本 + 15 个自动生成的负样本（其他 pair 的 positive）。这和传统 triplet loss 最大的区别是：
> 
> | Loss | 负样本来源 | 需要手动构造 hard negative |
> |---|---|---|
> | MultipleNegativesRankingLoss | 同 batch 自动生成 | **不需要** ← 省掉最麻烦的一步 |
> | Triplet Loss | 手动 hard negative mining | 需要 |
> | Contrastive Loss | 手动指定 | 需要 |
> 
> 对比学习微调里最难的就是 hard negative 构造——你得从同一物料类型里挑其他物料当负样本，不然模型学不到区分能力。in-batch negatives 自动生成虽然不完美（可能混入"伪负样本"），但对 37 条 pair 这个量级来说已经够用了。
> 
> 另外，MultipleNegativesRankingLoss 有个温度参数 `temp=0.05`（默认），控制"正负样本相似度的拉拽力度"——温度越低越严格，模型更难训练但区分力更强。

---

### Q5：你的数据切分为什么要 case 粒度 holdout？pair 粒度随机打乱不行吗？

**考察意图**：面试官在看你有没有数据泄露意识——这是机器学习项目里最容易被问穿的点。

**口语回答**：
> **绝对不能用 pair 粒度打乱**，会导致严重的数据泄露。
> 
> 举个例子：假设一条 train case "查 EVAL-R101 的库存" 有 3 个 paraphrase query：
> - "查询 EVAL-R101 剩余库存" → positive 物料 EVAL-R101
> - "EVAL-R101 还有多少？" → positive 物料 EVAL-R101
> - "帮我查一下 EVAL-R101 的库存" → positive 物料 EVAL-R101
> 
> 如果 pair 粒度打乱，其中 2 条进训练、1 条进测试——**训练集里已经见过完全相同的 positive 文档 EVAL-R101，只是 query 措辞稍有不同**。模型会"记住"这个映射，测试时看到相似 query 直接命中，Recall@1 虚高。
> 
> Case 粒度切分：一个 case 连同它的所有 paraphrase 整体属于 train 或 holdout。holdout case **永远不会出现在训练集中**——模型从来没见过这个 case 的 query 模式和 positive 文档的配对，评估数字才可信。
> 
> 我在 `split_manifest.json` 里记录了 seed=42 和所有 case id，`evaluate.py` 会自动交叉验证 `train_config.json` 里的 train case id 和 holdout case id 是否零交集。这个泄露自检如果失败，评估直接报错——**数字不可信，必须重做**。

---

### Q6：你做微调遇到过什么坑？怎么解决的？

**考察意图**：面试官在看你是不是真的动手做了——只会跑示例的人答不出这个问题。

**口语回答**：
> 主要三个坑，每个都花了 1-2 小时排查：
> 
> **坑 1：regex-only 匹配导致 21/45 case 被跳过**
> 一开始 `match_positive()` 只从 prompt 里 regex 找 `EVAL-R\d+` 这样的编码，结果发现 prompt 里很多用的是中文名（"测试试剂0"）、数字 ID（"供应商 ID=201"）、甚至完全没实体（"查 30 天内到期的批次"）。解决是加了三层 fallback——编码 regex → fixtures 里的 name→sku 映射 → 效期窗口判断。
> 
> **坑 2：config.py 里 `_env_bool` 定义顺序问题**
> 我把 RAG 配置块写在 `_env_bool()` 函数定义之前，Python 执行到那行时 `_env_bool` 还没定义直接 NameError。修复是把 RAG 配置移到 `_env_bool` 定义之后。
> 
> **坑 3：scoring.py 导入路径写错**
> 一开始写 `from .scoring import tokenize`（相对导入，假设 knowledge_retriever.py 和 scoring.py 同目录），结果 scoring.py 实际在 `src/agent/memory/scoring.py`。改成绝对导入 `from src.agent.memory.scoring import tokenize` 才通。
> 
> 还有几个**预判到的坑**在代码里直接规避了：DataLoader `num_workers=0`（Windows 多进程 pickle 崩溃）、训练路径不加 `torch.no_grad()`（loss 没梯度崩）、模型目录不存在自动降级 BM25（面试官 clone 下来没跑训练不会崩）。

**关键词**：三层 fallback / NameError 顺序 / 相对导入 / num_workers=0 / torch.no_grad

---

### Q7：你的微调效果是零提升，你做了什么诊断？根因是什么？

**考察意图**：面试官在看你会不会**面对失败**——不是编数字掩盖，而是有条理地定位根因。

**口语回答**：
> 我做了三步诊断：
> 
> **第一步：逐条 query 对比 @1 命中情况**（最重要）
> 把 13 条 holdout query 的基线 vs 微调后 top-1 列出来，发现：
> - test-lookup-3（物料查询）：基线 top-1 错成 EVAL-R101，微调后精准命中 EVAL-R103 → ✅ **变好**
> - extended-supplier-1（供应商资质）：基线 top-1 正确，微调后变成另一个供应商 SUP-202 → ❌ **变差**
> 
> 一好一坏，净零提升。这说明微调**确实改变了向量空间**，但方向不净——不是完全没生效。
> 
> **第二步：数据量倒算**
> 37 条 pair / batch_size=16 = 每 epoch 2-3 step，3 epoch 总共才 **9 次梯度更新**。对比学习要稳定收敛，一般需要至少 1000+ 次梯度更新——这点数据量远远不够。
> 
> **第三步：根因归因**
> 把瓶颈分成可解/不可解：
> - **不可解**：corpus 只有 21 条——检索空间太小，基线 BGE 本来就顶到天花板了（Recall@3/5 全 100%），微调没有提升空间
> - **可解**：训练数据量——生产环境从 ERP 历史工单日志挖 500-1000 条 (query, 正确文档) 对，或者用 LLM paraphrase 扩展到 2000+ 条
> 
> 面试时如果被问"效果为零你这项目有什么价值"，我会说——**价值在于验证了"数据量是 Embedding 微调第一瓶颈"这个结论**，以及跑通了从数据管道 → 训练 → 评估 → 线上接入的完整链路。

---

## Part 3 · 线上落地追问（考察工程能力）

### Q8：微调模型怎么接入线上的？为什么选 MCP 工具而不是改 scoring.py？

**考察意图**：面试官在看你有没有架构思维——不是只写模型代码，而是考虑怎么让别人能用。

**口语回答**：
> 项目里有两条检索链路，但它们检索的东西不一样：
> - **MemoryKeeper.search()** 里用的 `scoring.py rank()` → 检索**用户跨会话记忆**（MongoDB 里的偏好/历史事件/程序性知识），BM25 就够用了
> - 我想做的是 **ERP 领域知识库检索**（finetune/erp_corpus.json 里的物料/供应商/批次文档）——这和 MemoryKeeper 完全是两条链
> 
> 所以我选了**新建 KnowledgeRetriever 类 + 包装成 MCP 工具**：
> 1. KnowledgeRetriever 独立于 MemoryKeeper → 不污染现有用户记忆检索
> 2. knowledge_search 注册到 MCP Server → Agent 能像调用 item_get/supplier_check 一样调用语义检索
> 3. 开关 `USE_VECTOR_RETRIEVAL` → 不影响已有行为（默认 BM25，关掉开关 knowledge_search 内部回退到关键词检索）
> 
> 如果硬改 scoring.py，会有两个问题：一是 scoring.py 现在只处理 MemoryItem，硬加 corpus 进去会让它职责混乱；二是 BM25 和向量检索的接口签名不同，改了会影响所有调用方。

**关键词**：MemoryKeeper vs KnowledgeRetriever / MCP 工具注册 / 开关切换

---

### Q9：knowledge_search 和 item_get 这些精确查询有什么差异？Agent 怎么知道什么时候用哪个？

**考察意图**：面试官在看你有没有考虑 Agent 行为逻辑——不是只写工具，而是想清楚 Agent 怎么选。

**口语回答**：
> 两者返回格式和用途完全不同：
> 
> | 工具 | 返回格式 | 用途 |
> |---|---|---|
> | `item_get("EVAL-R101")` | 结构化实体对象：`{sku, name, price, status}` | 精确查询——知道编码就直接拿 |
> | `knowledge_search("危化品资质怎么查")` | 语义候选：`[{id, text, score}]` | 模糊查询——不确定编码或概念理解 |
> 
> Agent 怎么知道什么时候用？靠**MCP server 的 instructions 提示**：
> 
> > "五类能力：supplier_*（供应商与危化品经营资质）、item_*（试剂/耗材主数据、批次与比价）、stock_*（批次库存、效期、出入库）、order_*（采购单与经费归属）、knowledge_search（**ERP 领域知识库语义检索，模糊描述或精确查询搞不定时调用**）"
> 
> LLM 是基于这个 instructions 做 tool planning 的——它看到 item_get 只能精确查编码，用户说"有没有类似危化品供应商"搞不定时，自然会选 knowledge_search。
> 
> 另外 knowledge_search 的 docstring 里也写清楚了"当精确查询搞不定时用，典型场景：模糊描述、跨实体关联查询、领域概念理解"。两层提示确保 Agent 不会乱选。

---

### Q10：为什么要有 BM25 降级？什么场景下会触发？

**考察意图**：面试官在看你有没有生产环境意识——不是写个模型就完了，要考虑故障恢复。

**口语回答**：
> 三个触发场景：
> 
> ① **模型目录不存在**——面试官 clone 仓库下来没跑过训练，没有 `finetune/my_bge_finetuned/`，但开了 `USE_VECTOR_RETRIEVAL=true`。KnowledgeRetriever 初始化时检测到模型目录不存在，打 WARN 日志 + 自动切 BM25，**不会崩**。
> 
> ② **BGE 加载失败**——可能是模型权重损坏、sentence-transformers 版本不兼容、显存不足（显存比模型小）。try-except 包着加载逻辑，任何异常都会降级。
> 
> ③ **开关默认就是关的**——生产环境先跑起来再说，确认一切稳定后再开向量检索。开关是 `USE_VECTOR_RETRIEVAL=false`（默认值），这个状态下 knowledge_search 工具**照常注册**，但内部走 BM25 分支，不加载 BGE 模型。
> 
> 降级逻辑保证了三个设计目标：**零阻塞启动（不加载 400MB BGE 权重）、零代码改动就能回滚（改环境变量重启）、不会因为模型问题导致 MCP server 崩**。

---

## Part 4 · 设计决策追问（考察架构思维 + JD 定向）

### Q11：如果让你重新设计，你会改什么？（AutoML / RLHF 定向 JD 加分）

**考察意图**：面试官在看你有没有复盘能力，以及会不会结合 JD 关键词（AutoML）。

**口语回答**：
> 三个方向：
> 
> **1. AutoML 超参搜索（补 JD 关键词）**
> 现在的超参（lr=2e-5, batch_size=16, epochs=3）是 BGE 官方默认，没做搜索。如果重新做，会用 Optuna 对学习率 / batch_size / warmup_steps 做 5-10 组试验，每组跑 1 epoch 用 Recall@1 当优化目标，选最优一组再跑完整训练。这就是 AutoML 场景。
> 
> **2. Hard negative mining（解决 in-batch negatives 不完美）**
> MultipleNegativesRankingLoss 用的 in-batch negatives 可能混入伪负样本——比如同 batch 里另一条 pair 的 positive 其实也和当前 query 相关。可以从同一物料类型里主动挑其他物料做 hard negative，增强模型区分能力。
> 
> **3. 扩大 corpus + 生产环境数据（根本解）**
> 当前 corpus 只有 21 条，检索空间太小，基线已经顶到天花板。生产环境换成 ERP 历史知识库（几百到几千条文档），训练数据换成 ERP 历史工单日志（500-1000 条 query-doc 对），Recall 肯定能涨。
> 
> 另外 RLHF 的话，这个场景也能用到——用 SFT 训练一个检索排序器，让 LLM 给召回结果排序，比纯向量相似度更智能。不过这个是下一步的事。

---

### Q12：你这个项目能怎么应用到质量管理场景？（JD "质量流程数智" 定向）

**考察意图**：面试官在看你能不能把技术和业务场景结合。

**口语回答**：
> JD 说的"质量流程数智"是制造/供应链领域的质量管理——比如来料检验、出厂质检、设备维护、效期管理这些。
> 
> 我的微调项目可以直接迁移到这些场景：
> 
> ① **来料检验知识库检索**——质检员拿着手机扫描物料条码，系统自动检索"该物料的质检标准、规格参数、合格判定阈值"。预训练 BGE 可能理解不了"质检标准"和"规格参数"的领域边界，微调后能精准定位。
> 
> ② **质量异常追溯**——比如"某批次试剂出现效期提前降解，相关批次有哪些？风险范围多大？"——这是跨实体关联查询，正好是 knowledge_search 的典型用例。
> 
> ③ **设备维护报告生成**——JD 提到"设备维护报告生成"，可以用 RAG 架构：Embedding 层（微调后）检索历史维护记录和故障知识库 → LLM 生成结构化报告。
> 
> 核心能力是一样的：**把预训练模型拉到特定领域的语义空间里**，让它能理解领域特有查询。ERP-AI 的微调流程（三层 fallback、case 粒度切分、MCP 接入）可以直接复用到这些质量场景。

---

### Q13：让你现在重新做一遍，你会怎么做？（压测问题）

**考察意图**：面试官在看你有没有真正想清楚——不是机械重跑，而是有改进思考。

**口语回答**：
> 第一，**数据端**——不再只用 45 条 case，而是直接从 ERP 历史工单日志挖 500-1000 条真实 (query, 正确文档) 对。paraphrase 扩展用 LLM（让 DeepSeek 把每条 query 改写成 2-3 个同义版本），比手动模板覆盖更全。
> 
> 第二，**检索空间端**——corpus 从 21 条扩到几百条。21 条的 corpus 里预训练 BGE 已经能 Recall@3 全命中，微调没有提升空间。更大的 corpus 才有挑战。
> 
> 第三，**评估端**——除了 Recall@K，加 **nDCG@K**（考虑排序位置，比 Recall 更细粒度）和 **MAP**（所有 query 的平均精度）。测试集至少 50 条才能有统计意义。
> 
> 第四，**部署端**——现在 KnowledgeRetriever 是懒加载（第一次调用才初始化），可以改成**预加载 + 进程缓存**——MCP server 启动时就加载好 BGE 模型，knowledge_search 第一次调用直接返回，不阻塞。

---

## 附录：快速查码表

| 想讲什么 | 翻哪个文件 | 关键行号 |
|---|---|---|
| 数据管道三层 fallback | `finetune/make_training_data.py` | 全文（L150-370） |
| Loss 选型 + 训练 | `finetune/bge_finetune.py` | L50-65 |
| Holdout 切分 + 泄露自检 | `finetune/evaluate.py` | L140-160 |
| KnowledgeRetriever 向量/BM25 双路径 | `src/agent/knowledge_retriever.py` | L50-130 |
| knowledge_search MCP 工具 | `src/mcp_server/tools/knowledge_tools.py` | 全文 |
| 开关配置 | `src/agent/config.py` | L152-161 |
| server_main 工具注册 | `src/mcp_server/server_main.py` | L34-40 |
| README 完整设计文档 | `finetune/README.md` | 全文（含 MCP 落地章节） |
