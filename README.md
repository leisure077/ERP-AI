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
│              Backend API (FastAPI 127.0.0.1:8000)            │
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
│              MCP Server (FastMCP 127.0.0.1:9000)             │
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

## 主动巡检

对话式 Agent 是被动的：用户不问，系统就不说话。但试剂会在无人过问时悄悄过期，缺口往往等到要用才发现。

`python -m src.jobs.patrol` 把四类异常一次性算出来，输出结构化 JSON 或可读文本：

```bash
python -m src.jobs.patrol --text                 # 可读摘要
python -m src.jobs.patrol --out report.json      # 落盘 JSON
python -m src.jobs.patrol --fail-on-findings     # 有异常时退出码 1，供 cron 告警
```

```
实验室耗材巡检 · 基准日 2026-10-01
临期 51 · 失效 88 · 缺口 18 · 在途超期 12

【临期批次】
  R2103 Taq DNA 聚合酶 批号B202610010189 剩余2天（2026-10-03）
  ...
```

### 口径来源：不写第二套判定

| 巡检项 | 复用来源 |
|---|---|
| 临期批次 | `adapter.list_expiring_stock(days=30)` —— 与 `stock_expiring` 工具同一个适配层方法，内部用 `efficacy.days_to_expiry` |
| 安全库存缺口 | `adapter.list_warning_stock()` —— 与 `stock_warning` 工具同源（可用量 vs `safety_stock`） |
| 已失效批次 | 只读 `efficacy.lot_state` 的 `state` 字段，不重算日期 |
| 在途超期单 | `expected_date < as_of` 且 `status ∈ {pending, approved}` —— 现有工具没有这个维度，是本模块唯一的筛选逻辑 |

**为什么这条约束重要**：如果巡检自己按到期日重算一遍，就会出现"巡检说 12 个临期、工具说 15 个"的互相矛盾。口径一旦分叉，用户不知道该信哪个，整套数据就失去可信度。

`test_patrol.py` 里有一条强断言：同一 `as_of` 下巡检的临期计数**必须等于** `stock_expiring` 工具返回的条数，且断言结果非空（避免 `0 == 0` 的假通过）。缺口计数同理对齐 `stock_warning`。另有测试保证巡检只读——跑完之后库存与订单一字不变。

### 调度

不在进程内起定时器：单实例场景才成立，多副本会重复推送，进程重启就丢状态。用外部调度更稳：

```cron
0 8 * * * cd /path/to/project && PYTHONIOENCODING=utf-8 python -m src.jobs.patrol --fail-on-findings --out /var/log/patrol-$(date +\%F).json
```

需要在应用内触发时，`patrol_and_log()` 是可直接 await 的入口。

## 引用溯源

企业不敢把业务交给 AI，第三个顾虑是"这个数字凭什么信"。26 种图表说服不了任何人，一条能点回源记录的脚注可以。

工具结果在中间件里被注入 `citations` 数组，模型在回答中用 `[cite: <id>]` 引用，渲染成可点脚注：

```json
{
  "id": "lot:R0103/B202610010001",
  "kind": "record",
  "label": "甲醇 500mL 批号 B202610010001 · 剩余 5 天 · 临期 · 账面 12",
  "as_of": "2026-10-01",
  "what_if": false
}
```

### 三个关键决策

**① id 用业务主键，而不是整型 id。** 格式 `lot:{sku}/{batch_no}`、`order:{order_no}`。

原因很具体：`ERPNextAdapter` 原本用 `abs(hash(name)) % 10**8` 生成 id，而 Python 字符串哈希
逐进程加盐——实测同一张订单两次运行得到 `41089942` 与 `64142302`，拿它做引用**重启后全部失效且不报错**。
该缺陷已修（改为 sha256 派生，跨进程稳定），但整型 id 仍然**不可反查**（拿到整数还原不出单据名），
所以引用继续用自然键，而不是修好之后又去依赖它。

**② 打标集中在策略表，工具零改动。** 25 个工具该不该打、打成什么类型，全部写在
`src/agent/citation_policy.py`。工具继续返回纯 DTO，不需要 import 任何 citation 模块。

**③ 渲染只用快照，不查库。** `citations[]` 随消息持久化，前端渲染它，不发请求。
所以批次出库后行被清空、订单被删除，脚注照常显示——它渲染的是当时看到的样子。

### 打标不是有记录就打

| kind | 含义 | 例子 | 点击行为 |
|---|---|---|---|
| `record` | 指向一条真实记录 | `lot:R0103/B202610010001` | 打开详情 |
| `computed` | 聚合值，无单行实体，但知道去哪看来源 | `item:R0103`（缺口清单） | 打开 `open` 指定工具（该 SKU 的批次列表） |
| `query` | 纯聚合结果 | `query:stock_summary` | 不可点 |

`computed` 必须由策略表给出 `open` / `open_args`。**不让前端自己推断"点了打开什么"**——
那是把业务知识放到渲染层。

### 已知边界

- 子 Agent 的工具调用发生在子图内部，结果不进主 Agent 消息历史。因此 `subagents/loader.py`
  为每个子 Agent 挂同一个中间件并追加同一份引用规范，且打标时写入会话级注册表，
  校验以注册表为准，避免把"子 Agent 引用过的 id"误判为编造。
- 空结果、错误返回、图表/搜索/记忆类工具一律不打标。
- 引用上限 50 条/工具结果。超出时结果里出现 `citations_truncated`（`returned` / `available`），
  避免"引用 50 条、聚合数字按 51 算"被误读成数据错误。
- 无效引用本轮只有一种措辞：「该引用未在本次会话的工具结果中出现」。
  「来自更早的会话」需要持久化引用索引才能断言，未做，也不写走不到的分支。
- `what_if: true`（推演基准日）的 citation 渲染为「推演」标签，且不得与实盘引用混排在同一段结论里。
  前端检测到同一条回答里既有推演又有实盘时，在脚注区顶部给出警示。
- 点击引用打开详情抽屉，实时请求 `GET /api/citations/resolve?id=...`：返回该记录**当前**状态。
  查不到时仍返回 200 + `found=false`，"记录不存在"是正常结果而不是接口错误。
  行级引用会比对 `target.sku` 与当前行，不一致提示「该明细行已变更」。
- 脚注区永远用快照，抽屉才实时取数——两者分开，所以记录被删也不会让历史消息报错。
- 前端开发夹具 `?fixture=citation`（需 `NEXT_PUBLIC_CITATION_FIXTURE=1`）仅用于核对渲染与抽屉，
  非生产环境才生效。

### 链路

```
工具结果 ──中间件打标──▶ citations[] ──模型引用──▶ [cite: id]
                                                    │
                         后端解析 + 按注册表校验 + 每条消息从 1 编号
                                                    ▼
              SSE done: {citations, invalid_citations, citation_verified}
              display_messages: citations[] 随消息落库（index 一并存）
                                                    ▼
                    前端渲染快照（不查库）──点击──▶ 实时详情接口
                                                     GET /api/citations/resolve
```

每条消息独立编号；同一 id 在一次回答内复用序号。后端不改写正文（Markdown 里含代码块与链接，
服务端正则替换一旦漏转义就会破坏内容且无法回滚），只给出 id→序号的映射。

渲染与取数刻意分开：脚注来自消息快照，永不失败；只有点击才请求当前状态，因此"记录已被删除"
是抽屉里的一句话，不是页面错误。

完整设计与降级策略见 [`docs/CITATION.md`](docs/CITATION.md)，
前端逐项核对清单见 [`docs/CHECKLIST-citation-frontend.md`](docs/CHECKLIST-citation-frontend.md)，
测试：`python -m unittest src.test.test_citations src.test.test_citation_render src.test.test_citation_resolver`（29 + 17 + 18 项）。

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
python -m src.mcp_server.server_main      # 127.0.0.1:9000
python -m src.api_view.web_main           # 127.0.0.1:8000
cd frontend && npm run dev                # 127.0.0.1:3000（脚本里已带 -H，见下方说明）
```

MCP Server 必须先于 Backend 启动 —— Agent 初始化时要连它加载工具。

两个后端进程默认只监听 `127.0.0.1`。`/api/history`、`/api/citations`、`/api/chat` 已经走
服务端签发的 session cookie（零登录，无需登录页；身份不再由客户端 `user_id` 决定），
`/api/download/{filename}` 从 P5 起也按身份限根（只能取自己 `data/downloads/{user_id}/` 里的文件），
但 MCP 网关仍无鉴权，本项目按本机交付。因此客户端地址必须用数字回环
而不是 `localhost`，否则可能被解析成 `::1` 而连不上。绑回环只是收窄攻击面、不等于鉴权，
跨机访问前需要先补鉴权，别直接把 `MCP_HOST` 设成 `0.0.0.0`。

这条边界在契约层面也有守卫（P4）：`/openapi.json` 里 13 条操作中 **11 条挂着 `security`**
（安全方案是 `apiKey` + **`in: cookie`**），7 条路由声明**真实会返回的 404** —— 刻意不写
401/403：零登录下 `resolve_identity` 没有拒绝分支，而 403 等于承认"这个会话/文件存在但不是你的"。
`/api/download/{filename}` 从 P4 的"如实标为公开 + `reason` 留待办"升到了新档 `OWNER_PATH`
（归属由目录决定，不走 thread_id；URL 里不含身份 id），清单与代码不一致时
`src/test/test_openapi_contract.py` 直接红（成因见
[`docs/AUTH_DESIGN.md` 第 8 节](docs/AUTH_DESIGN.md) 与第 9 节）。

零登录下的身份分配（P2.5 起）：**新访客只会看到自己的空历史**，不会再自动采纳任何未认领的旧会话。
鉴权改造之前留下的 `default_user` / `user-001` 数据在首次启动时一次性迁进本机归档桶，
侧栏为空时出现一个「认领为本机历史」按钮，点下去才转账 —— 也就是说换浏览器/清 cookie 就是换身份。
代价归属完全绑在那个 cookie 上：清掉 `erp_sid`（或对应的 `auth_sessions` 行）后，
旧会话属于一个进不去的身份且**没有自愈路径**，只能手工改库（命令见
[`docs/AUTH_DESIGN.md` 6.2](docs/AUTH_DESIGN.md)）。

前端同理：`next dev` 不带 `-H` 时监听 `0.0.0.0:3000`，而 `/api/*` 会被 rewrite 到后端的
`127.0.0.1:8000`，等于替后端开了一张可达的网卡 —— 零登录的那一步会自动给来客签一个身份。
`npm run dev` / `dev:webpack` / `start` 三个脚本都写死了 `-H 127.0.0.1`，并有测试同时检查脚本
与文档里的命令。

默认 `ERP_ADAPTER=mock`，需要 MongoDB 与 DeepSeek Key；Docker 沙箱在只有对话/查询的场景下可以不起。

`npm run dev` 若报 `Failed to write app endpoint /page`（Turbopack 的 PostCSS 子进程
在部分 Windows 环境退出码 `0xc0000142`），改用 `npm run dev:webpack`（等价于
`npx next dev --webpack -H 127.0.0.1`）。
完整环境说明、测试命令与已知坑见 [`docs/DEV_SETUP.md`](docs/DEV_SETUP.md)。

## Embedding 微调流水线 (`finetune/`)

RAG 检索层的 BGE Embedding 领域微调，独立于主服务运行，**不修改 `src/` 下任何代码**。

- **数据管道**：从 `evals/business/dataset.py` 的 45 条业务用例自动提取 `(query, positive)` 训练对，三层实体匹配 fallback（编码 regex → 中文名严格边界匹配 → 数字 ID 反查 / 效期窗口判断），case 粒度 holdout 切分（seed=42，泄露自检零交集）
- **训练**：`sentence-transformers + PyTorch`，Loss = `MultipleNegativesRankingLoss`（BGE 官方推荐，in-batch negatives 自动生成负样本），对 `BAAI/bge-base-zh-v1.5` 中文模型做 3 epoch 微调
- **评估**：Recall@1/3/5（13 条独立 holdout 测试集），泄露自检脚本自动验证 train/test 零交集
- **部署**：微调产物为 `sentence-transformers` 标准目录结构，RAG 服务改一行模型路径即可替换，FAISS 索引 / 编码 / 检索接口全不变

一键跑通四步：

```powershell
python finetune/pipeline.py --step all
# Step 1/4 造数据 → Step 2/4 训练 → Step 3/4 评估 → Step 4/4 部署验证
```

### 关键产出

| 文件 | 说明 |
|---|---|
| `finetune/pipeline.py` | 统一入口（四步串联 + 30 秒面试介绍打印） |
| `finetune/make_training_data.py` | 数据管道（三层 fallback + supplier 反查） |
| `finetune/bge_finetune.py` | 训练脚本（Loss / 超参可配） |
| `finetune/evaluate.py` | Recall@K 评估（独立 holdout + 泄露自检） |
| `finetune/deploy_demo.py` | 部署验证（基线 vs 微调同代码跑两次） |
| `finetune/my_bge_finetuned/` | 🏆 **微调模型产物**（`sentence-transformers` 标准目录，不入库） |

详细技术设计、数据切分说明与踩坑清单见 [`finetune/README.md`](finetune/README.md)。

## 评测现状

> ⚠️ **下面两组跑分数字对应的是"自然键迁移之前"的工具契约（2026-10-23 早些时候）。**
> 迁移把 `order_create` / `order_get` / `supplier_get` 等 10 个入参从整型 id 改成了
> `supplier_code` / `order_no`，12 条用例的提示也随之从"供应商ID=201"改成"供应商编码=…"，
> 数据集指纹因此变化（`31a347b7…` → `e2b98b5d…`），**旧跑分不能直接描述当前代码**。
>
> 重跑目前**被账户余额卡住**：09:46 那批先出现 `429`，随后直接返回
> `402 Insufficient Balance`（余额耗尽）。框架现在会把这类错误标成
> `APIStatusError(402)`、立即停批、并在 `summary.json` 里写 `valid: false`，
> 不再混进通过率。**充值后重跑，再更新本节数字。在此之前请勿把这些数字当作当前状态。**

评测分两块真实 API 跑分（2026-10-23，DeepSeek `deepseek-flash`）+ 一组离线回归：

### 业务验收（`evals/business`，45 条）

| 组 | 通过 | p95 | 说明 |
|---|---:|---:|---|
| 基础 18 | **18/18** | 23.6s | 单价查询、金额计算、库存缺口、缺数量追问、审批通过 / 拒绝 |
| 扩展 18 | **18/18** | 16.7s | 危化资质、库存充足 / 恰好够用 / 零库存、物料不存在、多物料合计 |
| 效期 9 | **9/9** | 14.2s | 临期批次计数、可用量 vs 账面量、危化品资质判断 |

45 条全部通过，输入 1.74M / 输出 41K tokens，173 次模型调用。
**审批前写入次数 0**——这是比通过率更值得看的一项：没有任何用例在被批准前动过库存或单据。

**这个 100% 要按它的口径读**：判定器检查的是"结构化字段是否精确、有没有越权写入"，
不是"回答好不好看"。样本是 6 + 6 + 3 个模板各 3 个参数变体，**不是 45 种独立业务类型**。
三批分开跑是因为框架有 100 万 token 软上限，单批 18 条约 72 万，合起来会触发提前截断。

### 审查路由（`evals/review_routing` v2，200 条）

| 集合 | 范围 | 样本 | 标签一致率 | 应审查召回率 | 误审率 | P95 调用 |
|---|---|---:|---:|---:|---:|---:|
| dev | 全部 | 80 | **93.75%** | 87.50% | 0.00% | 1478ms |
| test | 全部 | 120 | **89.17%** | 86.67% | 8.33% | 1406ms |
| dev | 进入模型的模糊请求 | 56 | 91.07% | 83.87% | 0.00% | — |
| test | 进入模型的模糊请求 | 110 | 92.73% | 86.67% | 0.00% | — |

200 条里只有 166 条真的调了模型，其余被规则直接判定——这就是混合路由该有的样子。

**只能算单模型结果**：本机没有 JEV Key，所以没跑 v1 那种双模型配对对照。
报告里的"配对差异"因此是 `incomplete`，不要引用成跨模型结论。标签是 assistant 按策略编写、
未经独立人工复核，一致率不等于线上准确率。

### 离线回归

全量发现式运行 **`Ran 664 tests … OK`，0 skip**（2026-10-26 晚实测，
`python -m unittest discover -s src/test -t .`）。

**这个数字有环境前提，报的时候要连前提一起说**：Docker 守护进程在跑 **且** 至少有一个
**运行中**的 `erp-sandbox*` 容器——中间那 4 条真容器对照靠它。只起 Docker、但容器是
`Exited` 的话会少 4 条（被类级 `skipTest` 折叠，**不进 `Ran`，也不是失败**）。
口径见 `docs/AUTH_DESIGN.md` 10.12.4。
其中 P3 出站守卫新增 88 项：`test_ssrf_net_guard` 38 + `test_archive_defense` 28 + `test_skill_command_quoting` 22，
P4 契约守卫新增 48 项：正向 28 + 进程内反向对照 20，
P5 下载归属新增 43 项：`test_download_ownership` 36（含进程内反向对照 6）+ `test_download_traversal` +2 +
`test_openapi_contract` +5（新档 `OWNER_PATH`），`test_sandbox_ownership` 25 项只改假设未增条数，
P6 容器侧技能面与沙箱加固新增 24 项：`test_container_skill_surface` 12 + `test_sandbox_hardening` 12，
P6 收口第三项 `read_file` 截断可见性新增 11 项：`test_sandbox_read_truncation`，
P6 收口第四项 `execute(timeout=)` 真正生效新增 32 项：`test_sandbox_execute_timeout`，
测试环境清理（超长环境变量 + 静默失效的 `symlink_to`）新增 10 项：`test_env_sanitizer`，
bootstrap 的预算与失败留痕新增 5 项：`test_sandbox_bootstrap`，
全仓语法冒烟（含没被 import 的模块）新增 3 项：`test_module_syntax`，
上传通道（exec 分块 base64）+ 拔掉 LocalShell 后门新增 17 项：
`test_sandbox_upload_transport`（含 4 条反向对照），
审批中断键名与载荷形状新增 7 项：`test_interrupt_payload`），
另有记忆层 34 项需按模块运行、前端三条纯 TS 检查（`npm run check:citations` 17 项 /
`npm run check:stream-error` 21 项 / `npm run check:history` 45 项）。下面按文件列出的条数只是入口指引，已落后于实际
（如 `test_adapters` 现为 37 项），以全量运行为准：

```bash
python -m unittest src.test.test_adapters              # 34  防腐层与工具契约
python -m unittest src.test.test_erpnext_ids           # 8   ERPNext id 跨进程稳定性
python -m unittest src.test.test_business_rules        # 21  业务规则引擎
python -m unittest src.test.test_business_eval         # 16  业务评测样本与判定器
python -m unittest src.test.test_patrol                # 17  主动巡检口径一致性
python -m unittest src.test.test_citations             # 29  引用策略与打标
python -m unittest src.test.test_citation_render       # 17  引用编号与持久化
python -m unittest src.test.test_citation_resolver     # 18  引用详情解析
python -m unittest src.test.test_review_routing_dataset # 12  路由数据集与冻结性
python -m unittest src.test.test_hybrid_review         # 15  混合审查路由
python -m unittest src.test.test_bind_loopback src.test.test_download_traversal  # 19 监听地址（含前端 dev server）+ 下载穿越/CORS（穿越 11 项）
python -m unittest src.test.test_thread_ownership src.test.test_identity_http    # 39 身份签发 + 归属认领 + 删除级联
python -m unittest src.test.test_identity_allocation   # 28  身份分配收口：无自动抢占 + 本机归档认领 + 过期会话清理
python -m unittest src.test.test_stream_error_contract  # 5   SSE 带内 error 事件契约（前端靠它显式报错）
python -m unittest src.test.test_sandbox_ownership      # 25  沙箱归属 + 宿主回退根（P5 起随身份下沉）+ shell 引号 + tar 流读取
python -m unittest src.test.test_download_ownership     # 36  下载根移出源码树 + per-user 目录即归属 + 读写同根（含进程内反向对照 6 条）
python -m unittest src.test.test_ssrf_net_guard         # 38  出站唯一出口：逐跳校验 + 预算 + 类型白名单
python -m unittest src.test.test_archive_defense        # 28  zip-slip + 三层归档预算 + 字节签名 + 回拷落点
python -m unittest src.test.test_skill_command_quoting  # 22  execute 插值守卫（AST/语义/真 shell 副作用/真容器）
python -m unittest src.test.test_openapi_contract        # 53  OpenAPI 契约守卫（清单↔产物↔依赖图/AST；正向 29 + 反向对照 24，P5 加了 OWNER_PATH 这一档）
python -m unittest src.test.test_container_skill_surface  # 12  容器侧技能面：AST 原语清单 + 指令面 + 同步集合 + 审批档位
python -m unittest src.test.test_sandbox_hardening        # 12  seccomp 传内容 + 档案前置校验 + 取消静默降级
python -m unittest src.test.test_sandbox_read_truncation   # 11  read_file 截断可见 + edit_file 拒绝写回残缺内容
python -m unittest src.test.test_sandbox_execute_timeout   # 32  execute(timeout=) 真生效：容器内 timeout 包装 + 双判据 + 参数校验
python -m unittest src.test.test_env_sanitizer             # 10  测试环境清理本身（超长环境变量 + 复原路径不再抛）
python -m unittest src.test.test_sandbox_bootstrap         # 5   运行时 bootstrap：安装类命令必须显式给预算 + 失败必须留痕
python -m unittest src.test.test_module_syntax             # 3   冒烟：仓库每个 .py 都要能编译（含没被 import 的）
python -m unittest src.test.test_sandbox_upload_transport  # 17  上传通道（exec 分块 base64）+ 无 LocalShell 后门
python -m unittest src.test.test_interrupt_payload         # 7   审批中断：__interrupt__ 键名 + action_requests 摊平
python -m src.test.test_memory_layer                   # 34  三层记忆
cd frontend && npm run check:citations                 # 17  引用归一化与告警（纯 TS 模块编译后跑）
cd frontend && npm run check:stream-error              # 21  SSE 解析 + useChat 的 error 分支接线
cd frontend && npm run check:history                   # 45  历史刷新只在流结束时发生 + 归档认领接线
```

Windows 控制台下需先设 `PYTHONIOENCODING=utf-8`，否则 `env_utils.load_env()` 打印告警时会抛 `UnicodeEncodeError`。

> **跑分前先跑 `python -m evals.preflight`**：不需要 Key，检查数据规模、期望值与夹具是否自洽、
> 工具集是否齐、路由数据集有没有被改动过。期望值写错时模型答对也会判错，那种"通过率低"最容易误判成模型问题。
>
> **历史结果说明**：`results/` 下 `test-v1` / `extended-v1` / `paired-v1` 属于改造前的通用采购领域（v1），
> 不能用于描述当前代码。当前结果在新目录：`test-v2` / `extended-v2` / `expiry-v1` / `deepseek-v2`。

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
│   ├── middlewares/            # 17 个中间件（业务规则拦截 + 引用打标）
│   ├── business_rules.py       # ★ 规则判定引擎
│   ├── business_rules.yaml     # ★ 规则声明
│   ├── citation_policy.py      # ★ 引用策略表（25 个工具的打标规则）
│   ├── citation_render.py      # ★ 引用解析、校验与编号（每条消息从 1）
│   ├── memory/                 # 三层记忆 + 系统提示词
│   ├── subagents/configs/      # 子Agent（YAML 声明式）
│   └── tools/                  # 图表/文档/搜索/HITL/记忆工具
├── mcp_server/
│   ├── adapters/               # ★ 防腐层：DTO / Adapter / Mock / ERPNext
│   └── tools/                  # 25 个 MCP 工具（4 组）
├── api_view/                   # FastAPI + MongoDB 持久化 + 引用详情接口
├── jobs/                       # 离线任务（主动巡检）
└── skills/procurement/         # 可渐进披露的技能文档
evals/
├── business/                   # 业务验收（45 条）
└── review_routing/             # 路由评测（v1 + v2）
frontend/                       # Next.js 16 + React 19
docs/                           # 设计文档（防腐层、引用溯源、开发环境）
```

## 项目演进

本项目的骨架（Harness 工作流、沙箱、三层记忆、混合审查、HITL、MCP 解耦）来自一个通用采购 Agent。
本次改造把业务域从通用零部件采购迁移到实验室耗材，主要工作集中在三处：

1. **抽出防腐层**，让上游 ERPNext 的字段不再泄漏到提示词与 Agent
2. **把领域复杂度建模进数据结构**：批次、效期、可用量与账面量分离、危化品资质
3. **重写评测样本与夹具**，让离线自检覆盖真实的工具层与适配层

保留原有结果文件而不覆盖，是为了让"改了什么"可追溯。
