# PROJECT_REVIEW — 面试 / 答辩用项目复盘

> 用途：**面试官与答辩评委**。目标不是把功能列一遍，而是让人在 10 分钟内判断三件事：
> ① 你知道自己在解决什么问题；② 你的关键决定有理由、有取舍、有证据；③ 你说的话经得起追问。
>
> 与之配套的三份文档（面试时可按需翻）：
> - `README.md` —— 功能与业务口径（对外介绍用）
> - `docs/AUTH_DESIGN.md` —— 安全加固 P0–P6 的完整设计与反向对照表（1945 行，**最能体现深度**）
> - `docs/CITATION.md` / `docs/DEV_SETUP.md` —— 引用溯源设计 / 本地启动与已知坑
>
> 代码规模：**58 个提交 / 2026-10-21 → 10-26**，后端**用例数 664**（前提：Docker 在跑**且**有一个
> 运行中的 `erp-sandbox*` 容器；不满足时是 `636 + 1 skip`，差的 4 条被类级 `skipTest` 折叠，
> 既不是失败也不是丢用例，口径见 `docs/AUTH_DESIGN.md` 10.12.4），
> 记忆层 34 项，前端三条纯 TS 检查 17/21/45 项。

---

## 0. 先记住三条纪律

1. **不夸大"AI 能力"，只强调"约束与验证"。** 这个项目的价值不在模型多聪明，而在**模型说错时系统能不能拦住、模型说对时能不能自证**。
2. **每个数字都带口径。** 说"45 条全过"，必须补"共 15 个模板（基础 6 + 扩展 6 + 效期 3）各 3 个参数变体，判的是结构化字段与越权写入，不是回答质量"。
3. **主动交代没做的。** 答辩时评委最爱问"这套东西上生产差什么"，先答出来，比被追问后补要强得多（见第 8 节）。

---

## 1. 两版自我介绍

### 30 秒版

> 一个实验室试剂耗材采购的 AI Agent。它跟"电商下单机器人"的区别是：库存不是一个数字，而是一批批带效期的实物；同一个试剂有多个品牌货号；危化品还有供应商资质门槛。我做的事情是**把这些约束从提示词里挪到代码和数据结构里**，并且搭了一套能证明"模型没有越权写入"的评测。技术上基于 DeepAgent / LangGraph / MCP，上游按 ERPNext 契约设计，用一层防腐层隔离。

### 3 分钟版（加四个技术钩子）

> 前半段同上，然后依次抛：
> 1. **架构**：MCP 25 个业务工具 + 17 个中间件 + 2 个子 Agent，上层只认领域 DTO，`ERP_ADAPTER=mock|erpnext` 一行切换上游。
> 2. **约束下沉**：三条硬约束（危化资质、出库不超可用量、重复采购提醒）由 YAML 声明 + Python 判定，在工具调用前拦，**不靠提示词**。
> 3. **可验证**：664 项离线用例；多轮**落盘反向对照**（P3 33 次逐项归属、P4 9 轮、P5 7 轮、P6 13 轮，都是改真源码 → 跑测试 → 按 sha256 还原）；45 条业务验收里**审批前写入 0 次**。
> 4. **安全**：把"Agent 能调工具"当成攻击面重做了一遍边界——路径穿越、SSRF、下载归属、容器 seccomp 静默降级，全部有实测数字。

---

## 2. 领域：为什么这事不简单

| 难点 | 具体形态 | 如果按"通用采购"做会错在哪 |
|---|---|---|
| 多品牌多货号 | "甲醇"在三个品牌各有货号与纯度；比价必须先对齐规格 | 按名字搜 → 比价跨规格，结论无效 |
| 库存是批次 | 同 SKU 4 个批次，2 批过期、1 批开瓶超期；**账面 37 瓶，可用 12 瓶** | 用 `on_hand` 直接判断充足 → 该补货时没补 |
| 效期 | 临期阈值 30 天，过期批次仍占账面 | 巡检与查询各算一套 → 两边数字互相矛盾 |
| 合规 | 危化品必须有经营许可证 | 提示词里写一句"注意资质"，模型偶尔听 |
| 存储 | -80℃ 酶、危化品库位不同 | 下单不校验库位 → 收货时无处可放 |
| 经费 | 每笔采购追溯到课题号 | 事后补账，无法审计 |

**一句话**：难点不在"下单"，在"判断该不该下、下多少、向谁下、能不能证明"。

---

## 3. 架构

### 3.1 分层图

```mermaid
flowchart TB
  subgraph FE["前端 · Next.js 16 / React 19 · 127.0.0.1:3000"]
    UI["SSE 流式对话 · HITL 审批卡 · 引用脚注 · 历史侧栏"]
  end

  subgraph BE["后端 · FastAPI · 127.0.0.1:8000"]
    API["/api/chat(SSE) · /api/resume · /api/history · /api/citations · /api/download"]
    ID["身份：服务端签发 HttpOnly cookie（零登录）"]
    STORE["MongoDB · checkpoint + 三层记忆 Store"]
  end

  subgraph CORE["Agent Core · DeepAgent / LangGraph"]
    MW["17 个中间件<br/>规则拦截 · 引用打标 · 记忆刷新 · 沙箱健康 · 评审回路"]
    SUB["2 个子 Agent<br/>procurement-analyst / procurement-order"]
    TOOLS["本地工具 12：图表 · 文档 · 搜索 · 技能 · 下载 · 记忆 · HITL"]
  end

  subgraph MCP["MCP Server · FastMCP · 127.0.0.1:9000 · 25 个业务工具"]
    T1["supplier 5 · item 6 · stock 7 · order 7"]
  end

  subgraph ADP["防腐层 Adapter（领域 DTO）"]
    A1["MockAdapter（默认，SEED=20261020）"]
    A2["ERPNextAdapter（按 v15 契约，未联调）"]
  end

  subgraph SB["执行沙箱 · Docker"]
    S1["七层隔离 + seccomp 白名单 + 五态生命周期"]
  end

  UI --> API
  API --> ID
  API --> STORE
  API --> CORE
  CORE --> SUB
  CORE --> TOOLS
  TOOLS --> MCP
  CORE --> MCP
  MCP --> ADP
  CORE --> SB
```

> 图用 Mermaid，GitHub / VS Code 都能渲染；如果现场只有纯文本，第 3.3 节有等价的 ASCII 版。

### 3.2 一次提问的完整链路

```mermaid
sequenceDiagram
  participant U as 用户
  participant F as 前端
  participant B as FastAPI
  participant A as Agent
  participant R as 规则引擎
  participant M as MCP 工具
  participant D as Adapter

  U->>F: "帮我补 20 瓶无水乙醇"
  F->>B: POST /api/chat（带 session cookie）
  B->>A: astream（LangGraph）
  A->>A: Planning：生成 todo
  A->>R: 意图要写库？先过规则
  R-->>A: block（资质/可用量）或 warn（重复采购）
  A->>M: order_create(...)
  M->>D: 领域 DTO → 上游字段
  D-->>M: 结果
  M-->>A: JSON + citations[]
  A-->>B: HITL 中断（等审批）
  B-->>F: SSE：approval_required
  U->>F: 点"通过"
  F->>B: POST /api/resume
  B->>A: Command(resume=...)
  A->>A: Review：混合路由决定是否评审
  A-->>B: 回答 + [cite:] 标记
  B-->>F: SSE done：citations / invalid_citations / citation_verified
```

### 3.3 ASCII 版（纯文本场合）

```
Next.js ──HTTP/SSE──▶ FastAPI(cookie 身份) ──▶ Agent(17 中间件 / 2 子Agent)
                                                   │        │
                                    本地工具(12) ───┘        └─── MCP 25 工具
                                                                │
                                                         Adapter（防腐层）
                                                        ╱                    ╲
                                                 Mock(默认)              ERPNext(未联调)
```

### 3.4 关键数字（一张表背下来）

| 项 | 数字 | 口径 |
|---|---|---|
| MCP 业务工具 | **25** | supplier 5 / item 6 / stock 7 / order 7 |
| 本地工具 | **12** | 图表 1、文档 2、搜索 1、网页抓取/安装技能 3、下载 2、记忆 2、HITL 1 |
| 中间件 | **17** | 15 自研 + 2 框架调用上限 |
| 子 Agent | **2** | analyst（只读分析）/ order（下单流程） |
| Mock 数据 | 30 供应商 / **150 物料**（50 × 3 品牌）/ ≥150 批次 / 45 订单 | `SEED=20261020`，基准日 `2026-10-01` |
| 后端用例 | **664**（Docker 在跑**且**有运行中的 `erp-sandbox*`）/ **660 + 1 skip**（否则） | `python -m unittest discover -s src/test -t .` |
| 记忆层用例 | 34 | pytest 风格，需按模块跑 |
| 前端纯函数检查 | 17 / 21 / 45 | 引用归一化 / SSE 错误分支 / 历史刷新 |
| 提交 | **56**，5 天 | 2026-10-21 → 10-25 |

---

## 4. 七个核心设计（每个都能被追问三层）

### 4.1 防腐层：让上游字段名不出现在提示词里

**问题**：ERPNext 的字段是 `item_code / actual_qty / valuation_rate / docstatus`，另一类系统是 `partId / currentQuantity / status(0~4)`。直接透传有三个后果：提示词被上游黑话污染；换系统提示词全废；`docstatus(0/1/2)` 与 `status(0~4)` 语义冲突，模型必然交叉误解。

**方案**：MCP 工具与真实 API 之间卡一层 Adapter，只做三件事——字段翻译、查询语义统一（`limit_page_length + filters` → `current/size/keyword`）、状态语义封装（`docstatus` → `draft/submitted/cancelled`）。

**取舍**：
- 不为"通用性"做万能映射表，只映射本项目用到的字段：映射表越长，越容易在没测过的字段上给出错语义。
- **契约优先于联调**：`ERPNextAdapter` 从未连过真机，但接口与字段映射按 v15 文档写，并有 `test_adapters` 37 项钉住"工具返回的键名与表 A 一致"。所以"换上游"是可演示的，而"字段对不对"要等联调——这条在答辩时必须自己先说（见第 8 节）。

**证据**：`src/mcp_server/adapters/`；`test_adapters.py` 断言 `item_get` 返回键集合、`test_no_integer_id_as_tool_input` 遍历全部工具 schema 禁止整型主键入参。

### 4.2 约束下沉：规则引擎而不是提示词

**问题**："库存不足不要下单"写在提示词里，模型听不听取决于当次推理，而且**无法被测试**。

**方案**：`business_rules.yaml` 声明 + `business_rules.py` 判定，在工具调用前拦截。三条规则：

| 规则 | 工具 | 处置 | 理由 |
|---|---|---|---|
| `hazard_supplier_license` | order_create/update | **block** | 合规，无商量余地 |
| `stock_issue_within_usable` | stock_issue | **block** | 出库不得超**可用量**（过期/开瓶超期不计入） |
| `duplicate_purchase_window` | order_create | **warn** | 补货与分批到货合理，硬拦会误伤 |

**两个反直觉决定**（面试高频追问点）：

1. **为什么不用表达式 DSL？** 自写求值器要处理类型比较、缺失字段、日期解析、注入风险，成本远高于收益。现在新增一条规则 = 一段 YAML + 一个 async 函数，判定逻辑可被单测直接覆盖。
2. **为什么规则出错时 fail-open？** 规则与工具共用同一个 Adapter；Adapter 挂了写操作本来就会失败，此时拦截**并不能额外保护数据**，只会把全部写操作卡死。所以放行，但把"该规则未执行"作为提示注入工具结果——**故障可见，而不是静默通过**。若将来接独立的合规服务（另一个失败域），应改为 fail-closed。

**证据**：`test_business_rules.py` 21 项，含 fail-open 行为、block 优先于 warn、同步/异步两条钩子。

### 4.3 HITL 与规则的先后顺序

规则先行，把明确违规自动拦掉，剩下的才轮到人审。**如果顺序反了**，用户点了"通过"却被告知"这个供应商没资质"，体验与信任都会崩。

审批档位（`config.py` 的 `INTERRUPT_ON_TOOLS`）：`stock_receive` / `stock_issue` / `order_create` / `order_update` / `order_set_status` 必审；主数据（`supplier_create` / `supplier_set_status` / `item_create`）默认放行，可用 `INTERRUPT_OPTIONAL_WRITE_TOOLS=true` 统一开启。**库存出入库不分配给任何子 Agent**，只由主 Agent 直接调用。

### 4.4 口径单一来源：不允许出现"第二套判定"

**问题**：巡检如果自己按到期日重算一遍，就会出现"巡检说 12 个临期、工具说 15 个"——用户不知道该信哪个。

| 口径 | 定义 | 唯一来源 |
|---|---|---|
| 可用量 | 排除已过期与开瓶超期批次后的量 | `adapters/efficacy.py::lot_state` |
| 临期 | `days_to_expiry <= 30` | 同上，`stock_expiring` 与巡检共用 |
| 比价 | 只比 `ref_price`，不含批次效期折算 | `item_price_compare` |
| 基准日 | 响应带 `as_of`，模型必须写"截至 X" | `Page.to_dict` / 各查询工具 |
| 在途超期 | `expected_date < as_of` 且 `status ∈ {pending, approved}` | `jobs/patrol.py` |
| 重复采购查重 | `status ∈ {pending, approved, shipped}` | `business_rules.py` |

最后两行**刻意不同**：`shipped` 算"在途"但不属于"超期未发"。这种"看起来该统一其实不能统一"的地方，是这套系统最容易被改坏的地方，所以每条都有测试。

**证据**：`test_patrol.py` 有一条强断言——同一 `as_of` 下巡检的临期计数**必须等于** `stock_expiring` 工具返回条数，并断言结果非空（避免 `0 == 0` 的假通过）；另有"巡检只读"用例，跑完库存与订单一字不变。

### 4.5 引用溯源：让每个数字可点回源记录

链路：工具结果 → 中间件打标 `citations[]` → 模型写 `[cite: id]` → 后端按注册表校验并**每条消息从 1 编号** → SSE `done` 带 `citations / invalid_citations / citation_verified` → 前端渲染快照；点击才实时请求详情。

**三个反直觉决定**：

1. **id 用业务自然键**（`lot:R0103/B202610010001`），不用整型 id。原因见 5.1：整型 id 由 `hash()` 派生，重启即变，且**不抛异常**。
2. **渲染只用快照，不查库**。批次出库后行被清空、订单被删，脚注照常显示——它渲染的是当时看到的样子。只有点击抽屉才取当前状态，`GET /api/citations/resolve` 一律返回 **200 + found/reason**（"记录不存在"是正常结果，不是接口错误）。
3. **后端不改写正文里的 `[cite:]`**。Markdown 含代码块与链接，服务端正则替换一旦漏转义会破坏已入库内容且无法回滚；后端只给 `id → 序号` 映射，替换交给渲染层。

**边界也要说清楚**：空结果/错误返回/图表/搜索/记忆类工具不打标；引用上限 50 条/工具结果，超出时给 `citations_truncated(returned/available)`；无效引用只有一种措辞，**"来自更早的会话"这个分支刻意不写**——没有持久化引用索引就断言不了，走不到的分支等于说假话。

### 4.6 零信任加固：把"Agent 能调工具"当成攻击面

这一块是 P0→P6 七刀，**每一刀都有实测数字**（详见 `docs/AUTH_DESIGN.md`）：

| 阶段 | 堵的洞 | 关键实现 |
|---|---|---|
| P0 | 下载路径穿越（`..%5c` 可读到 `.env`）、CORS 回声任意 Origin | 双保险：`Path(name).name == name` **且** `resolve().is_relative_to(root)` |
| P1 | 身份由客户端 `user_id` 决定 → 越权读别人的历史 | 服务端签发 HttpOnly cookie；MongoDB 只存 token 的 SHA-256 摘要 |
| P2 | 沙箱工具靠"扫容器"找自己的沙箱 → 跨租户 | `get_sandbox()` 绑定 `ContextVar` 身份；宿主回退根限定 |
| P2.5 | 零登录 + "第一个访问者自动采纳无主会话" → 会话被抢 | 永久取消自动采纳，改显式"认领本机历史"按钮；`$setOnInsert` + 唯一索引保证并发只有一个赢家 |
| P3 | `web_fetch` / `install_skill` SSRF、zip 炸弹、zip-slip | `_safe_get` **逐跳**校验（不是只校验第一个 URL）+ 三层体积预算 + 类型白名单 + 成员名形态 |
| P4 | `/openapi.json` 里 11 条路由 0 条安全要求，文档与实现分叉 | 显式清单为真相 + 依赖图/AST 交叉校验；**声明真实会返回的 404，不写 401/403**（零登录下 403 等于承认"这个会话存在但不是你的"） |
| P5 | 下载根在源码树内、URL 带身份 id | 根移出源码树 → `data/downloads/{user_id}/`，**目录即身份** |
| P6 | 容器侧还有第二份"裸下载"实现；seccomp 一直在**静默降级** | 删第二份实现 + seccomp 传内容而非路径 + 补 `ioctl`/`arch_prctl` + **拔掉 `ALLOW_BASIC_FALLBACK`**（防线没有退路，起不来就崩） |
| 收口 | `read_file` 截断静默（`cat` exit 0）；`execute(timeout=)` 收参不传 | 截断可见 + `edit_file` 拒绝写回；容器内 `timeout -k 5` 包装 + 退出码/时钟双判据 |

**答辩时最值钱的一句**：P6 里所谓的安全加固**曾经一直是假的**——seccomp 档案缺两个 syscall，Python 起不来，Docker 报错后系统"悄悄回退到 basic 模式"，日志只有一行 Warning。修法不是加日志，而是**让降级路径不存在**。

### 4.7 评测可信度：先证明测试不是自欺欺人

三个做法，缺一不可：

1. **反向对照（reverse control）**：不只证明"防线生效"，还要**亲手拆掉防线**看测试是否真红。执行方式分两类——进程内（把 spec 喂进校验器）与**落盘**（改真文件 → 跑子进程 → 按 sha256 逐字节还原）。累计：P3 33 次（逐项归属到规则）、P4 9 轮、P5 7 轮、P6 13 轮、`execute(timeout=)` 4 轮，每一轮的红项数都能指认到具体防线。
2. **基建失败与模型失败隔离**：`APIStatusError` 一律不算模型答错。看 HTTP 码：**402 立即停批**（余额，重试纯属浪费；本项目真被卡过一次）、429 指数退避、5xx/连接重试。`summary.json` 的 `valid=false` 批次不得引用。
3. **跑分前 preflight**：`python -m evals.preflight` 不需要 Key，检查数据规模、期望值自洽、夹具与工具集齐不齐、路由数据集有没有被改。期望值写错时模型答对也会判错——那种"通过率低"最容易被误判成模型问题。

**业务验收结果（2026-10-23，deepseek-flash）**：基础 18/18、扩展 18/18、效期 9/9；1.74M 输入 / 41K 输出 tokens，173 次调用；**审批前写入 0 次**。

> 口径必须一起说：判的是"结构化字段是否精确 + 有没有越权写入"，样本是 6+6+3 个模板各 3 个参数变体，**不是 45 种独立业务类型**；三批分开跑是因为框架有 100 万 token 软上限。

---

## 5. 踩坑记录：十一个"静默失效"

这个项目最值钱的经验不是"用了什么框架"，而是**一类反复出现的故障模式：不报错、不告警、summary 一切正常，但功能没生效**。下面十条按主题排，每条都给了判据——面试官问"你怎么发现的"，就答"我用什么判据把它逼出来的"。

### 5.1 由字符串派生标识，先问"换进程还一样吗"

- **现象**：`ERPNextAdapter` 用 `abs(hash(name)) % 10**8` 生成 id。同一张订单两次运行得到 `41089942` 与 `64142302`。
- **后果**：重启后查询静默返回空/错记录，**不抛异常**。
- **修法**：`stable_id(kind, *parts)` = sha256 前 8 字节，`kind` 参与派生避免跨实体撞号。**不用 crc32**：32 位在 1 万条时碰撞概率约 1%，撞了会**取错记录**且不报错。
- **第二层教训**：`stable_id` 只让数字"不变"，没让这层数字"该存在"。它是不可反查的（拿到整数还原不出订单号），所以最终把所有**入参**改成自然键（`supplier_code` / `order_no` / `sku`），整型 id **只留在出参**，并由一条遍历全部工具 schema 的守卫用例禁止它回到入参。
- **判据**：`test_erpnext_ids.py` 里有一条用**两个 `PYTHONHASHSEED` 起子进程**比对的用例——同进程内测不出来。

### 5.2 子 Agent 不继承中间件

- **现象**：citation 在主流程正常，`procurement-analyst` 产出的引用整块缺失。
- **根因**：`deepagents` 的子 Agent **只使用 spec 里显式声明的 middleware**。
- **修法**：`subagents/loader.py` 为每个子 Agent 挂同一份中间件，并让打标写入**会话级注册表**（子 Agent 的结果回流主 Agent 时，校验口径仍一致）。
- **通用判据（三问）**：新增任何"统一处理工具结果"的能力（引用、审计、日志脱敏、指标），上线前问：主 Agent 覆盖了吗？两个子 Agent 覆盖了吗？结果回流时校验口径还对吗？

### 5.3 对工具结果做后处理，必须用 `raw_decode`

- **现象**：规则中间件在 warn 时把工具结果改成"JSON + 文本尾巴"（`【业务规则提示】…` 追加在 JSON 之后）。任何 `json.loads(整段 content)` 在 warn 场景必失败——**而 warn 恰恰是最需要引用的时刻**。
- **修法**：`json.JSONDecoder().raw_decode` 只解析开头对象，原样保留 `trailing` 再拼回去。这样无论中间件谁在外层都成立，不依赖装配顺序。

### 5.4 中间件吞异常 → 评审阶段从未执行

- **现象**：`SafeRubricMiddleware` 捕获评审器的所有异常。DeepSeek 的模型档案声明 `structured_output: True`，但 `/chat/completions` 只接受 `json_object`，传 `json_schema` 直接 400。于是**评审一次都没跑过**，日志里只有 traceback 噪音，summary 一切正常。
- **修法**：`main_agent._grader_model()` 把 profile 的 `structured_output` 降为 False，让 LangChain 退回 ToolStrategy。
- **通用判据**：凡是"某个阶段可能静默跳过"的能力，验收必须用**探针**证明它真跑了（临时包装目标方法打印 / 读中间件自身状态字段），**不能只看外层 summary**。另注意：`review_decision` 为空可能只是"没有执行信号"，要看 `rubric_present` / `_rubric_status` 才准。

### 5.5 `patch.dict(os.environ)` 复原失败会毁掉整个进程环境

- **现象**：本机宿主注入了一个 >32767 字符的环境变量（Windows 单变量上限）。`patch.dict` 复原走 `clear()` + `update(原件)`，`update` 抛 `ValueError`，**而那一刻 env 已经被清空**——PATH 没了。
- **后果**：不是那一条用例红，而是下游 4 条真 shell 用例连锁炸（`shutil.which("sh")` 返回 None → `[None,"-c",cmd]` 进 subprocess），另有一整个真容器测试类被类级 skip **静默消失**。
- **修法**：`src/test/__init__.py` 导入期剔除超长变量（**只改本进程副本**，并在 stderr 留一行证据），配 10 项测试；其中一条直接复现根因那两步，保证以后删掉这段会红。

### 5.6 `symlink_to` 会静默不生效

- **现象**：受限文件系统/沙箱里 `Path.symlink_to()` **不抛异常、也不建文件**。两条"根内链接指向根外必须拒"的用例，拿着一个不存在的靶子断言守卫该拒绝——红了以后看起来像守卫漏了。
- **修法**：创建后复核 `is_symlink()`，没建成走 `mklink /J` 目录联接（`resolve()` 同样会穿 junction，判据不变），再不行才 skip。
- **判据**：断言"环境没给靶子"和"防线失效"必须能区分，否则测试会长期骗人。

### 5.7 `read_file` 截断静默 → 读-改-写会销毁文件尾部

- **现象**：`cat` 超限文件时 **exit_code 仍是 0**，`execute()` 把输出砍在 10 万字符并置 `truncated`，但 `read_file` 从来不检查这个标志。`edit_file` 是读-改-写，**残缺内容被写回 = 静默销毁文件其余部分**。旧判据 `old_text not in content` 拦不住——要替换的片段正好落在保留段里时才真丢数据，命中反而意味着通过。
- **修法**：`execute` 的砍点与提示文案同源（改成常量，文案引用它）；`read_file` 追加"这只是前 N 个字符 + 该走 `read_file_bytes` / `sed -n` + 别当全文写回"；`edit_file` 读到截断直接 `IOError` 拒绝，并给出替代路径。
- **反向对照**：拆掉提示 → 7 项红；拆掉守卫 → 恰好 1 红；把上限改成 50_000 而文案仍写 100,000 → 恰好 1 红（只有"文案与实现同源"那条能抓谎话）。

### 5.8 `execute(timeout=)` 收参不传：宿主"不等了"不等于"进程死了"

- **现象**：`Container.exec_run` 的签名里根本没有 timeout（`inspect` 实测）。所以 `timeout=5` 与 `timeout=18000` 行为完全相同；宿主侧就算加超时，也只是放弃读取，**容器里的进程照样跑**，下次调用还撞同一个容器。
- **修法**：容器内 coreutils `timeout` 当**入口进程**：`timeout -k 5 <s> bash -c "cd … && cmd"`。`timeout` 必须在 `argv[0]`（它是父进程，信号才发得到进程组）；传 argv 列表（命令文本里的元字符不会被再解析一次）。
- **判据**：退出码与墙上时钟**两个都满足**才算超时。只看码会把"命令自己 `timeout 1 sleep 3`"（也是 124）天天误报；只看时钟会把"跑满预算但成功返回 0"判成超时。真机验证：`sleep 5` + `timeout=1` → `exit 124` / **1.12s**；`trap '' TERM; sleep 60` + 预算 2s → `exit 137` / **7.09s**（2s 到点 + 5s 宽限补 SIGKILL）。
- **连"进程真死了吗"都要验对工具**：镜像里**没有 `pgrep` / `ps` / `du`**，而探针写的是 `pgrep … || true`——命令不存在时也返回空，于是"残留为空"永远成立，这条证据是假的。改扫 `/proc/<pid>/comm` + `cmdline` 之后才真拿到 `count=0`。
- **后续（这一刀真正的教训）**：改完之后，"不传 timeout"从"不限时"变成了"120 秒"，而**杀伤半径在另一个文件**——`sandbox_setup.py` 里预装 `matplotlib pandas numpy` 的那条 `pip install` 原本就没传值。实测：**冷装 81.4s、同 target 重跑 74.4s**（`--no-cache-dir` 下第二次也不便宜），120s 只剩 39s 余量；更糟的是它失败时**没人记**（`if resp.exit_code == 0:` 后面没有 `else`），沙箱照常"就绪"，错误推迟到第一次画图才以 `No module named matplotlib` 出现。
  处理：显式 `timeout=180`（2.2 倍实测）+ 补 `else` WARNING，并写成用例（`test_sandbox_bootstrap` 5 项）。
  教训：**改一个默认值的语义时，先 grep 一遍"依赖这个默认值的地方"**。

### 5.9 假绿：测试只断言"抛异常"，拆掉防线也不红

- **现象**：45/45 全绿的评测框架，某些用例只断言"抛出了异常"。拆掉 A 防线，B 防线还在抛，测试依然绿——**测的是"有异常"，不是"这道防线"**。
- **修法**：反向对照 + 显式清单为真相（用 AST 解析源码，拒绝模糊文本匹配）+ 把 Mock 换成真容器/真库/真浏览器跑端到端。
- **判据**：每一条安全断言都必须能回答"拆掉它对应的那行代码，哪一条用例会红"。

### 5.10 统计口径：`Ran` 可能小于用例数

- **现象**：文档写 590 项，跑出来 `Ran 586`。差的 4 条不是漏跑——`setUpClass` 里一次 `skipTest` 会把整个类的 4 条折成 `Ran` 里的 1 条。
- **教训**：**先确认数字的统计口径，再讨论"少没少"**。这类差异极易被误判成回归，进而去改没坏的东西。

### 5.11 隔离性被"一条 WARNING"吃掉：上传不通 → 宿主机执行

- **现象**：每次建 Agent 都打一行 `Project upload to sandbox failed (non-fatal)` + `falling back to LocalShell`。对话一切正常，所以没人当它是故障。
- **根因**：加固容器的可写面全是 tmpfs（`ReadonlyRootfs=true`），而 Docker 的 `put_archive` 经 daemon 的 graphdriver 落盘、**不穿 tmpfs**，必然 400 `container rootfs is marked read-only`。上传失败 → 框架退到 `LocalShellBackend` → **模型生成的代码改在宿主机上跑**。
- **连带三处假象**：① `get_archive` 同样读不到 tmpfs（`/workspace/AGENTS.md` 报 404，而 `ls` 明明有）；② `create_deep_agent(memory=[宿主机路径])` 在 LocalShell 下恰好能读，换成真沙箱立刻炸；③ SSE 的中断检测读 `interrupts`，而 LangGraph 放的是 `__interrupt__` → **审批卡从来没弹出来过**，`done.interrupted` 恒 false，但写入确实被拦住了，于是表现为"点了没反应"。
- **修法**：上传改 `execute` + 分块 base64（容器内解 base64、双向校验长度）；`LocalShell` 那条回退**删掉**，拿不到沙箱就抛；AGENTS.md 改宿主侧读取拼进提示词；中断两个键都认并摊平审批参数。
- **教训**：**"降级路径"就是后门**。只要它存在，主路径坏了也不会有人知道——真正的修复不是加日志，是让降级不可能发生。

> 以上十一条有一个共同点：**它们的失败都是安静的**。所以这个项目后期形成的习惯是——凡是"可能静默不发生"的能力，都要配探针、配反向对照、配可区分的判据。

---

## 6. 数字盘点（可被追问的硬指标）

| 类别 | 数字 | 备注 |
|---|---|---|
| 业务验收 | 45/45；p95 23.6 / 16.7 / 14.2s | 三批分开跑（token 上限） |
| 越权写入 | **审批前写入 0 次** | 比通过率更重要的一项 |
| 路由评测 | dev 93.75% / test 89.17%（80 / 120 条） | 200 条里只有 166 条真调模型，其余规则直判 |
| 离线回归 | 664 项 0 红 0 skip（需 Docker 在跑；未起 660 + 1 skip） | 另加记忆层 34、前端 17/21/45 |
| 反向对照 | P3 33 次（逐项归属）/ P4 9 轮 / P5 7 轮 / P6 13 轮 / timeout 4 轮 | 后四者均为落盘改源码 + sha256 还原 |
| 安全契约 | 13 条 OpenAPI 操作：11 条带 `security`、7 条声明真实 404、2 条公开 | 清单与代码不一致就红 |
| 数据集 | 30 供应商 / 150 物料 / ≥150 批次 / 45 订单 | `SEED=20261020`，基准日 2026-10-01 |
| 巡检 | 临期 51 / 失效 88 / 缺口 18 / 在途超期 12 | 与工具同源，有等式断言 |

---

## 7. 启动与演示

### 7.1 环境

| 项 | 要求 |
|---|---|
| Python | 3.12（依赖装在系统解释器；managed 3.13 没有项目依赖） |
| Node | 18+（实测 22.x） |
| MongoDB | 必需：LangGraph checkpoint + 三层记忆 Store |
| Docker | 可选：只有图表/文档导出/Skill 安装需要 |
| DeepSeek Key | 对话与评测需要；纯只读页面开发可以不要 |

```bash
pip install -r requirements.txt
(cd frontend && npm install)
cp .env.example .env          # 至少填 DEEPSEEK_API_KEY（不要加引号、不要留行尾空格）
```

### 7.2 启动顺序（**MCP 必须先于后端**，否则 Agent 初始化拿不到工具）

```bash
python -m src.mcp_server.server_main      # 127.0.0.1:9000
python -m src.api_view.web_main           # 127.0.0.1:8000
cd frontend && npm run dev                # 127.0.0.1:3000（脚本已带 -H）
```

### 7.3 四个必踩的坑（现场演示前先排掉）

| 症状 | 真相 | 做法 |
|---|---|---|
| 命令 2 分钟就断、端口连不上 | 某些托管环境后台任务有 120s 上限 | 前台跑或显式传大 timeout |
| 日志有 `Uvicorn running`，但 `netstat` 没有、`curl` 返回 000 | 进程跑在沙箱里，端口对外不可见 | 关沙箱 / 用独立进程启动 |
| 后端在跑，浏览器说"无法连接服务" | IPv4/IPv6 差异：uvicorn 只绑 `127.0.0.1`，Chrome 解析 `localhost` 可能先走 `::1` | 一律用 `127.0.0.1`，或前端走同源 `/api` + rewrite |
| 每 60s 刷 warm pool 失败 | Docker Desktop 没起，预热池目标=1 | `SANDBOX_WARM_POOL_SIZE=0` |

Windows 额外两条：`PYTHONIOENCODING=utf-8`（控制台 cp936，打印 emoji/中文会在收尾阶段抛 `UnicodeEncodeError`）；所有 `open()`/`write_text()` 显式 `encoding="utf-8"`（否则会写出 cp936 的 `results.jsonl`，换机器直接解码失败）。

### 7.4 5 分钟演示脚本

1. **只读问答**：`"甲醇现在账面多少、能用多少，为什么不一样？"` → 展示**可用量 ≠ 账面量**，并点开引用脚注。
2. **规则拦截**：`"向 XX 供应商采购一瓶盐酸"`（无危化资质）→ 被 block，提示规则名与理由。
3. **HITL**：`"补 20 瓶无水乙醇"` → 弹审批卡；点"通过"前**不落库**（讲审批前写入 0）。
4. **引用详情**：点脚注 → 抽屉实时取数，说明"快照渲染 + 点击才查库"的分离。
5. **巡检**：`python -m src.jobs.patrol --text` → 一张表把四类异常算完，强调"与查询工具同源"。
6. **测试**：`python -m unittest discover -s src/test -t . -q` → 664 项 25 秒跑完，0 红（Docker 未起时会少 4 条，那是类级 skip 折叠，口头说明即可）。

---

## 8. 面试问答（12 问，按被问概率排序）

**Q1「你在这个项目里遇到最难的问题是什么？」**
> 不是调通框架，而是**一类"不报错的失效"**。举一个最有画面感的：我们的容器安全加固（seccomp 白名单）其实一直在**静默降级**——档案少写两个底层系统调用，Python 初始化失败，Docker 报错后系统悄悄回退到无防护的 basic 模式，日志只有一行 Warning。也就是说，"我们有隔离"这句话在很长时间里是假的。
> 修法不是补日志，而是**让降级路径不存在**（删掉 `ALLOW_BASIC_FALLBACK`，起不来就崩），并用反向对照证明"拆掉它测试会红"。这件事之后我形成了一个习惯：凡是可能静默不发生的能力，都要配探针和可区分的判据。

**Q2「为什么不用框架默认的 Agent，要自己搭 17 个中间件？」**
> 因为**约束必须可测**。把"库存不足不要下单"写进提示词，模型听不听取决于当次推理，也没法写用例。落成中间件之后，它是一条有输入、有判定、有测试的代码路径。中间件顺序本身也是设计（规则在审批前、引用打标在规则之后，因为 warn 场景最需要引用）。

**Q3「规则为什么 fail-open？不怕放过违规吗？」**
> 因为失败域相同。规则和工具走同一个 Adapter；Adapter 挂了，写操作本来就会失败，此时拦截不能额外保护数据，只会把全部写操作卡死。所以我放行，但把"这条规则没执行"作为提示注入结果——**故障可见**。如果将来接独立合规服务（不同失败域），必须改 fail-closed。

**Q4「100% 通过率是不是刷的？」**
> 先给口径：45 条是 15 个模板（基础 6 + 扩展 6 + 效期 3）各 3 个参数变体，判的是结构化字段是否精确、有没有越权写入，不是回答好不好看。第二，我更看重另一个数：**审批前写入 0 次**——没有任何用例在被批准前动过库存或单据。第三，这套评测自己也被测过：反向对照会故意拆掉防线，看测试是否真红。

**Q5「怎么保证模型不编造引用？」**
> 三层：打标在中间件里做（不是让模型自己编 id）；校验以**会话级注册表**为准（子 Agent 的引用也进同一个注册表，否则会把"子 Agent 引用过的"误判成编造）；无法校验的措辞只有一种，不写"可能来自更早会话"这种走不到的分支。前端渲染用快照、点击才取当前状态，所以记录被删也不会让历史消息报错。

**Q6「越权怎么防？为什么用 404 不用 403？」**
> 下载走"目录即身份"：`data/downloads/{user_id}/`，URL 里不含身份 id，别人的文件名在你的根里根本不存在。所以返回 404 是**事实**；403 等于承认"这个文件存在但不是你的"，反而泄漏信息。契约层面也这么声明（7 条路由声明真实 404），清单与代码不一致测试就红。

**Q7「SSE 流式下身份怎么带？」**
> 这里有个框架级坑：FastAPI 的 `StreamingResponse` 会丢掉依赖注入里的 `Set-Cookie`。所以身份签发不能只靠依赖，要在 SSE 路由内部手动贴 cookie；MongoDB 只存 token 的 SHA-256。另外零登录有个代价必须说清楚：**清 cookie 就等于换了一个人**，旧会话属于一个进不去的身份，没有自愈路径（只能手工改库）。

**Q8「接真实 ERPNext 还差什么？」**
> 适配层已按 v15 契约写完、字段映射齐全，但**从未联调**。差三件事：自定义字段（CAS 号、危化分类、存储条件、课题编号）要在 ERPNext 侧建同名 `custom_*`；错误语义要对齐（ERPNext 的错误体与分页语义）；以及并发/重试策略。这也是我把它写成 Adapter 而不是散落在工具里的原因——换上游是改一个文件，不是改整个提示词。

**Q9「沙箱真的隔离吗？」**
> 七层：只读根文件系统、`tmpfs /tmp`、内存上限、CPU 配额、网络隔离、`cap-drop ALL`、seccomp 白名单，另有五态生命周期（预热池 → 认领 → 缓存 → 新建 → 销毁），服务重启不丢用户绑定。但我不会说"绝对隔离"：seccomp 只覆盖 syscall 白名单，`setsid` 逃逸的孙进程不在 `timeout` 的进程组里；网络模式仍是 bridge（改 `none` 会打断容器内 pip）。这些都在文档里列为已知边界。

**Q10「这套东西上生产差什么？」**（务必主动说）
> 四件：① MCP 网关没有鉴权，现在是本机交付；② 所有状态单实例假设（warm pool、checkpoint 都绑本地 Mongo），多副本要重做；③ 没做过故障注入与并发压测（MCP SSE / Mongo / Docker 全链路）；④ 记忆层每类检索上限 500 条，规模上来要补分页与索引。

**Q11「如果重做，你会怎么改？」**
> 顺序反过来：**先定契约与评测，再堆功能**。这次是功能先行、安全后补（P0–P6 七刀都是补的），代价是每一刀都要重新对齐口径、重跑数字。另外我会更早引入"反向对照"这个习惯——它比多写 200 条普通用例更能提高可信度。

**Q12「这个项目里你最满意的一处设计？」**
> **口径单一来源**。巡检如果自己按到期日重算一遍，就会出现"巡检说 12 个临期、工具说 15 个"——数字一旦分叉，整套数据的可信度就没了。现在临期、缺口都复用适配层同一个方法，并且有一条强断言：同一基准日下巡检计数**必须等于**工具返回条数，且断言结果非空（防 `0 == 0` 假通过）。

### 不要说的话

- ❌ "对接了 ERPNext" → ✅ "按 ERPNext v15 契约实现了适配层，用固定数据集验证，尚未联调"
- ❌ "45 条业务用例 100% 通过，说明 Agent 很准" → ✅ 见 Q4 的口径
- ❌ "有 seccomp / 沙箱所以很安全" → ✅ 说清七层 + 已知边界（`setsid`、bridge 网络、MCP 无鉴权）
- ❌ "用了 LangGraph / DeepAgent" 当成亮点 → 框架只是工具，讲**你改了什么、为什么**

---

## 9. 诚实边界（自己先列，别等评委挖）

**功能/数据**
- `ERPNextAdapter` 未联调；自定义字段需先在 ERPNext 侧创建。
- Mock 数据集有品牌错配（品牌按确定性公式选，未按品类限定），修法是给条目加 vendor pool。
- `evals/business/report.py` 系列脚本针对改造前结果编写，跑新数据前需重写。

**评测**
- 业务跑分对应"自然键迁移之前"的工具契约，数据集指纹已变（`31a347b7…` → `e2b98b5d…`），**当前数字不能描述当前代码**；重跑被 DeepSeek 余额（402）卡住。
- 路由评测是**单模型**（无 JEV Key），配对差异为 `incomplete`，不能引用成跨模型结论；标签由 assistant 按策略编写，未经独立人工复核。

**工程**
- 记忆层检索上限 500 条/类，无跨记录事务；混合审查的模型调用未纳入主 Agent 的 `ModelCallLimit`。
- 沙箱与真实 ERP 的全链路没做故障注入与并发压测。
- 前端没有组件测试框架，纯函数靠三条 `check:*` 脚本，交互靠手工核对清单。

**如果继续做，我会按这个顺序**
1. 重跑业务评测并同步三处 md 数字（等余额）；
2. 给 MCP 网关加鉴权（`X-Service-Key`）——它是目前唯一"本机交付"的硬前提；
3. 写侧改走 `put_archive`（tar 流）：`write_file` 现在受 `MAX_ARG_STRLEN` 131072 限制，能写的最大原文 98,259 字节，超过会 `argument list too long`（响亮失败，但与读侧已经不对称）；
4. 故障注入：MCP 断连、Mongo 慢查询、Docker 被 kill 三条链路。

---

## 10. 现场讲代码时看哪几处

| 想讲 | 打开 |
|---|---|
| 约束下沉 | `src/agent/business_rules.yaml` + `business_rules.py` + `middlewares/business_rules.py` |
| 口径单一来源 | `src/mcp_server/adapters/efficacy.py`（`lot_state`）+ `src/jobs/patrol.py` |
| 引用溯源 | `citation_policy.py` + `middlewares/citations.py` + `citation_render.py` |
| 身份与越权 | `src/api_view/auth.py` + `src/agent/download_paths.py` + `test_identity_http.py` |
| 契约守卫 | `src/api_view/openapi_contract.py` + `test_openapi_contract.py` |
| 沙箱加固 | `src/agent/backends/sandbox_setup.py` + `backends/custom_opensandbox.py` + `test_sandbox_hardening.py` |
| 反向对照怎么做的 | `docs/AUTH_DESIGN.md` 8.4 / 9.7.2 / 10.11.5 三张表 |

---

_本文所有数字均可在仓库内复核：`python -m unittest discover -s src/test -t .`（664 项；Docker 未起时 660 + 1 skip）、
`python -m evals.preflight`、`python -m src.jobs.patrol --text`。_
