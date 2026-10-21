# 实验室耗材采购 Agent — Harness Engineering 架构

> 基于 DeepAgent + LangGraph + MCP 协议的实验室试剂耗材采购智能助手，遵循 **Harness Engineering**（Planning → Executing → Review → Result）四阶段工作流，上游按 **ERPNext** 的 REST 契约设计，当前以固定数据集运行。

---

## 这个项目解决什么

实验室耗材采购和普通商品采购不是一回事。它的难点不在"下单"这个动作，而在判断：

- **同一种试剂，多个品牌、多个货号、不同纯度** —— "甲醇"在百灵威、Bio-Rad、Alfa Aesar 各有自己的货号和价格，比价必须先对齐规格口径
- **库存不是一个数字，而是一批批带效期的实物** —— 同一个 SKU 可能有 4 个批次，其中两批已过期、一批开瓶超期。**账面有 37 瓶，能用可能只有 12 瓶**
- **危化品有资质门槛** —— 供应商没有危化品经营许可证，就不能向它采购盐酸或丙酮
- **存储条件决定库位** —— -80℃ 的酶不能放进常温库，危化品必须进危化品库
- **经费要落到课题** —— 每笔采购都要能追溯到课题编号与经费来源

通用 ERP Agent 通常把业务约束写成提示词里的一句话（"库存不足不要下单"），模型听不听全看当次推理。这个项目把约束和口径**下沉到代码与数据结构**里。

## 核心设计：防腐层

上游 ERP 的字段名带着强烈的实现痕迹，且不同系统互相冲突：

```
ERPNext     : item_code / actual_qty / valuation_rate / docstatus
通用 ERP    : partId / currentQuantity / orderNumber / status(0~4)
```

如果 MCP 工具直接透传这些原始 JSON，会有三个后果：系统提示词被上游黑话污染；换系统时提示词全部作废；`docstatus`（0 草稿 / 1 已提交 / 2 取消）与 `status(0~4)` 语义冲突，模型必然交叉误解订单状态。

因此在 MCP 工具和真实 API 之间卡了一层 Adapter：

```
┌──────────────────────────────────────────────┐
│ Agent + 子Agent + prompts.py                  │  只认领域语义
│ 只看内部 DTO，不知道 ERPNext 存在              │
└───────────────────┬──────────────────────────┘
                    │
┌───────────────────▼──────────────────────────┐
│ MCP 工具层（25 个）                            │  签名固定
│ supplier_* / item_* / stock_* / order_*       │
└───────────────────┬──────────────────────────┘
                    │
┌───────────────────▼──────────────────────────┐
│ ErpAdapter 接口（领域 DTO）                    │
│ sku / on_hand / usable / lot_expiry / ...     │
└─────────┬──────────────────────┬─────────────┘
          │                      │
┌─────────▼─────────┐  ┌─────────▼─────────────┐
│ MockAdapter       │  │ ERPNextAdapter        │
│ 固定种子数据集     │  │ /api/resource/*       │
│ 默认启用           │  │ 已按契约实现，未联调    │
└───────────────────┘  └───────────────────────┘
```

Adapter 只做三件事：**字段翻译**（`item_code` → `sku`）、**查询语义统一**（`limit_page_length` + filters 数组 → `current/size/keyword`）、**状态语义封装**（`docstatus` → `draft/submitted/cancelled`）。

切换上游只需改 `.env` 一行 `ERP_ADAPTER=mock|erpnext`，上层零改动。

## 系统架构

```
┌─────────────────────────────────────────────────────────────┐
│                    Frontend (Next.js :3000)                  │
│            SSE 流式对话 + HITL 审批/补充交互 + 历史管理        │
└──────────────────────────┬──────────────────────────────────┘
                           │ HTTP / SSE
┌──────────────────────────▼──────────────────────────────────┐
│              Backend API (FastAPI :8000)                     │
│   chat.py(SSE) + history.py + agent_loader.py                │
│   MongoDBStore + MongoDBSaver（会话/记忆持久化）               │
└──────────────────────────┬──────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────┐
│              Agent Core (DeepAgent)                          │
│  LLM DeepSeek · 16 个中间件 · 2 个子Agent · 35 个工具           │
└──────────────────────────┬──────────────────────────────────┘
                           │ MCP (SSE)
┌──────────────────────────▼──────────────────────────────────┐
│              MCP Server (FastMCP :9000)                      │
│   supplier(5) + item(6) + stock(7) + order(7) = 25 tools     │
└──────────────────────────┬──────────────────────────────────┘
                           │ Adapter（防腐层）
┌──────────────────────────▼──────────────────────────────────┐
│         MockAdapter（默认）  |  ERPNextAdapter（可选）         │
└─────────────────────────────────────────────────────────────┘
```

## Harness 四阶段

| 阶段 | 做什么 |
|---|---|
| **Planning** | 生成 todo 清单，前端实时展示 |
| **Executing** | 调用 MCP 工具 / 沙箱执行代码 / 委派子 Agent |
| **Review** | 按需审查：规则 + 模型混合路由，模糊请求才进模型 |
| **Result** | 结构化输出 |

审查不是每轮都跑。`harness_config.yaml` 里的 `review.strategy` 支持 `hybrid`（默认）和 `rules`；明确问候、单纯概念解释直接跳过，业务请求由规则触发，模糊请求才交给路由模型判断。执行结束后还会根据本轮工具记录升级审查——工具报错、多来源调用、写操作、子任务委派都会触发。

## 工具层（25 个）

| 分组 | 数量 | 工具 |
|---|---:|---|
| 供应商 | 5 | `supplier_search` `page` `get` `create` `set_status` |
| 试剂耗材 | 6 | `item_search` `page` `get` `by_supplier` `create` `price_compare` |
| 批次库存 | 7 | `stock_warning` `page` `summary` `lots` `receive` `issue` `expiring` |
| 采购单 | 7 | `order_create` `update` `page` `get` `search_lines` `statistics` `set_status` |

几条刻意的取舍：

- **主键用业务标识**：`item_get(sku)` 而不是 `item_get(id)`。模型从对话里拿不到数据库自增 ID，但拿得到 `R0103`
- **分页返回瘦身**：列表每条约 7 个字段，CAS 号、纯度这些放详情工具，省上下文
- **结构化参数**：`order_create` 的 `lines` 是 Pydantic 模型，字段说明直接进 schema，不让模型拼转义 JSON
- **状态是语义字符串**：`pending` 而非 `0`

### 写操作审批策略

| 工具 | 策略 | 理由 |
|---|---|---|
| `stock_receive` | **必审** | 改动库存台账，虚假入库会掩盖短缺 |
| `stock_issue` | **必审** | 扣减不可逆（实物已消耗） |
| `order_create` | **必审** | 产生金额承诺 |
| `order_update` | **必审** | 修改已存在单据的金额与明细 |
| `order_set_status` | **必审** | 状态跃迁影响单据生命周期 |
| `supplier_create` | 默认放行 | 纯主数据，可停用撤销 |
| `supplier_set_status` | 默认放行 | 可逆 |
| `item_create` | 默认放行 | 纯主数据 |

后三个可用 `INTERRUPT_OPTIONAL_WRITE_TOOLS=true` 统一开启。库存出入库**不分配给任何子 Agent**，只由主 Agent 直接调用。

## 业务规则引擎

通用做法是把业务约束写成提示词里的一句话（"库存不足不要下单"）。这条路不可靠：模型听不听取决于当次推理，而且无法被测试。

本项目把**没有判断空间的硬约束**下沉到代码层，在工具调用前拦截：

```
模型 → [业务规则中间件] → [HITL 审批] → [MCP 工具] → Adapter
        block: 直接拦截              warn: 放行但追加提示
```

配置在 `src/agent/business_rules.yaml`，判定逻辑在 `src/agent/business_rules.py`：

| 规则 | 作用工具 | 处置 | 为什么 |
|---|---|---|---|
| `hazard_supplier_license` | `order_create` / `order_update` | **拦截** | 无危化品资质的供应商不得供应危化品。合规问题，没有商量余地 |
| `stock_issue_within_usable` | `stock_issue` | **拦截** | 出库不得超出**可用量**（过期与开瓶超期批次不计入） |
| `duplicate_purchase_window` | `order_create` | 提示 | 同物料 90 天内已有在途单时提醒。补货与分批到货是合理场景，硬拦会误伤 |

**为什么用 YAML 声明 + Python 判定，而不是表达式 DSL**：自写求值器要处理类型比较、缺失字段、日期解析与注入风险，成本远高于收益。现在新增一条规则 = 加一段 YAML + 一个 async 函数，判定逻辑可被单元测试直接覆盖。

**规则出错时 fail-open 并显式告警**。规则检查与工具本身共用同一个 Adapter，Adapter 挂了写操作同样会失败，此时拦截并不能额外保护数据，反而会在抖动时把全部写操作卡死。所以选择放行，但把"该规则未执行"作为提示注入工具结果——故障可见，而不是静默通过。若将来接入独立的合规服务（另一个失败域），应改为 fail-closed。

**与 HITL 的分工**：规则处理"没有判断空间"的硬约束，HITL 处理"需要人来决定"的金额与不可逆操作。规则先行，把明确违规自动拦掉，剩下的才轮到人审——避免用户批了却发现执行不了。

测试：`python -m unittest src.test.test_business_rules`（21 项，覆盖三条规则的边界、fail-open 行为、block 优先于 warn、同步/异步两条钩子）。

## 三层记忆

| 层 | 内容 | 介质 | 策略 |
|---|---|---|---|
| **HOT** | 当前会话消息、工具结果、todo | LangGraph 状态 + MongoDB checkpoint | 框架管理 |
| **WARM** | 有效偏好、近 7 天情节摘要 | MongoDBStore，动态注入提示词 | 每次模型调用刷新，摘要上限 4000 字符 |
| **COLD** | 历史情节、程序记忆 | MongoDBStore，`read_memory` 按需检索 | BM25 + 时间衰减 + 频次 + 置信度排序 |

记忆按用户命名空间隔离；偏好改口时旧值标记失效而非删除，保留历史。

## 沙箱

Docker 七层防护：只读文件系统、`tmpfs /tmp`、内存上限、CPU 配额、网络隔离、`cap-drop ALL`、seccomp 白名单。沙箱有五态生命周期（预热池 → 认领 → 缓存 → 新建 → 销毁），服务重启不丢用户绑定。

## 快速启动

```bash
# 依赖
pip install -r requirements.txt
cd frontend && npm install && cd ..

# 配置（复制模板后填入 Key）
cp .env.example .env

# 启动顺序：MongoDB → MCP Server → Backend → Frontend
python -m src.mcp_server.server_main      # :9000
python -m src.api_view.web_main           # :8000
cd frontend && npm run dev                # :3000
```

MCP Server 必须先于 Backend 启动 —— Agent 初始化时要连它加载工具。

默认 `ERP_ADAPTER=mock`，需要 MongoDB 与 DeepSeek Key；Docker 沙箱在只有对话/查询的场景下可以不起。

## 评测现状

评测分三块，**样本已改写为实验室耗材领域，但尚未在新领域跑分**（需要 API Key）：

| 块 | 内容 | 状态 |
|---|---|---|
| 业务验收 | `evals/business`：45 条（基础 18 + 扩展 18 + 效期 9） | 样本与夹具就绪，未跑 |
| 审查路由 | `evals/review_routing` v2：200 条（50 场景族 × 4 句） | 样本就绪，未跑 |
| 组件回归 | 沙箱生命周期、记忆分层、混合审查 | 离线测试，全绿 |

离线测试共 **131 项**：

```bash
python -m unittest src.test.test_adapters              # 33  防腐层与工具契约
python -m unittest src.test.test_business_rules        # 21  业务规则引擎
python -m unittest src.test.test_business_eval         # 16  业务评测样本与判定器
python -m unittest src.test.test_review_routing_dataset # 12  路由数据集与冻结性
python -m unittest src.test.test_hybrid_review         # 15  混合审查路由
python -m src.test.test_memory_layer                   # 34  三层记忆
```

Windows 控制台下需先设 `PYTHONIOENCODING=utf-8`，否则 `env_utils.load_env()` 打印告警时会抛 `UnicodeEncodeError`。

> **历史结果说明**：`evals/*/results/` 下保留的跑分属于改造前的通用采购领域（v1），
> 不能用于描述当前代码。评测设计、判定口径与限制见各自的 README。

## 已知限制

- **ERPNextAdapter 未联调**。字段映射按 v15 契约编写，但自定义字段（CAS 号、危化分类、存储条件、课题编号）需先在 ERPNext 侧创建同名 `custom_*` 字段
- **Mock 数据集有品牌错配**：品牌按确定性公式选取，未按品类限定，会出现"Bio-Rad 牌甲醇"这类不合理组合。修法是给条目加 vendor pool 字段
- **`evals/business/report.py` 系列脚本**针对改造前结果编写，硬编码了旧场景名，跑新数据前需重写
- 记忆层每类检索最多 500 条，规模扩大需补分页与索引；未实现跨记录事务
- 混合审查的模型路由有额外调用成本，未纳入主 Agent 的 ModelCallLimit
- 沙箱与真实 ERP 的全链路（MCP SSE / MongoDB / Docker）未做故障注入与并发压测

## 目录结构

```
src/
├── agent/                      # Agent 核心
│   ├── main_agent.py           # create_main_agent() 组装入口
│   ├── harness_config.yaml     # 四阶段 + 审查 rubric（声明式）
│   ├── config.py               # 全局配置 + 写操作审批策略
│   ├── middlewares/            # 16 个中间件（含业务规则拦截）
│   ├── business_rules.py       # ★ 规则判定引擎
│   ├── business_rules.yaml     # ★ 规则声明
│   ├── memory/                 # 三层记忆 + 系统提示词
│   ├── subagents/configs/      # 子Agent（YAML 声明式）
│   └── tools/                  # 图表/文档/搜索/HITL/记忆工具
├── mcp_server/
│   ├── adapters/               # ★ 防腐层：DTO / Adapter / Mock / ERPNext
│   └── tools/                  # 25 个 MCP 工具（4 组）
├── api_view/                   # FastAPI + MongoDB 持久化
└── skills/procurement/         # 可渐进披露的技能文档
evals/
├── business/                   # 业务验收（45 条）
└── review_routing/             # 路由评测（v1 + v2）
frontend/                       # Next.js 16 + React 19
```

## 项目演进

本项目的骨架（Harness 工作流、沙箱、三层记忆、混合审查、HITL、MCP 解耦）来自一个通用采购 Agent。
本次改造把业务域从通用零部件采购迁移到实验室耗材，主要工作集中在三处：

1. **抽出防腐层**，让上游 ERPNext 的字段不再泄漏到提示词与 Agent
2. **把领域复杂度建模进数据结构**：批次、效期、可用量与账面量分离、危化品资质
3. **重写评测样本与夹具**，让离线自检覆盖真实的工具层与适配层

保留原有结果文件而不覆盖，是为了让"改了什么"可追溯。
