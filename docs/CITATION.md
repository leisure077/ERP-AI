# 引用溯源设计（定稿）

> 状态：定稿，按 Commit A → B → C 实施。
> 本文是唯一依据；实现与本文件不一致时，以本文件为准并修订实现。

## 0. 一句话主张

给模型看到的每条业务数据一个**可回溯、可校验、跨进程稳定**的 id，让它在回答里显式引用；
渲染一律用消息里的快照，不查库，所以"记录已被删除"永远不会让页面报错。

---

## ① citation id 生成规则

**结论：用业务主键，格式 `<实体>:<自然业务键>`，不用整型 id，不用独立 `cit_xxx` 短 id。**

```
supplier:SUP001
item:R0103
lot:R0103/B202610010001
order:PO0046
order:PO0046#line:2
query:stock_summary
query:price_compare:甲醇@500mL
```

### 为什么不用 `lot_id` / `order_id`

`ERPNextAdapter` 原本用 `abs(hash(name)) % 10**8` 派生整型 id，而 Python 字符串哈希**逐进程加盐**。
实测同一张订单 `PO0046` 两次运行分别得到 `41089942` 与 `64142302`。

后果是静默的：id 格式合法、查不到记录、面板不报错。**重启后全部引用失效**，而这正是
"看起来能用"最危险的一类故障。`batch_no` / `order_no` / `sku` / `code` 是上游单据的真实主键，天然稳定。

> 该缺陷已单独修复（见文末附录）：id 改为 sha256 派生，跨进程稳定。
> 但整型 id **仍不可反查**——拿到整数还原不出单据名，按 id 取数只能全表扫描。
> 所以 citation 继续用自然键，不因为"修好了"就改成依赖整型 id。

### 为什么不加实体前缀独立短 id

裸数字无法消歧：`lot:5`、`item:5`、`order:5` 都是合法 id。前缀让 id 自解释，后端可按类型分发校验。
且 `[cite: lot:R0103/B202610010001]` 在渲染失败时人仍能读懂指向哪一批——短 id 做不到，
日志里全是无意义编号，还得额外维护映射表。

### 行级锚点：**不加 `#sku:` 兜底**（本次确认）

`order:PO0046#line:2` 即最终形态。

理由：

1. **id 的身份契约只表达"定位"，不承载内容。** 加 `sku` 会让 id 出现两个事实来源：
   订单一旦改明细，id 里的 `sku` 与实际第 2 行就会自相矛盾。
2. **行号漂移时，纯行号仍能定位到"当前第 2 行"**，这是可解释的；而 `#line:2#sku:R0103`
   会指向一个"第 2 行且是 R0103"的组合，漂移后该组合不存在，反而更难降级处理。
3. **人读信息归 label。** label 承载 `sku + 名称 + 数量 × 单价`，与 id 分工明确。

**漂移检测不靠 id，靠 label 快照比对**：点击进入实时详情时，把当前第 2 行的 `sku`
与 label 快照里的 `sku` 比较，不一致则显示「该明细行已变更」而不是静默展示另一条物料。
这样"id 保持简洁"不会削弱可追溯性。

### `as_of` 不写进 id

时点是**快照属性**，不是身份的一部分。写进 id 会让同一批次在不同时点产生多个 id，
脚注编号与去重全乱。`as_of` 作为 citation 的独立字段承载。

**前置依赖**：`order_search_lines` 需在返回行里补 `line_no`（1 起），否则行级 id 无从生成。
已随 Commit A 补入 Mock 与 ERPNext 两个实现。

---

## ② 哪些工具打 citation

25 个业务工具**全部**打标，但没有任何一个工具自己决定——统一由
`src/agent/citation_policy.py` 的策略表驱动，工具代码零改动。

打标位置：中间件 `wrap_tool_call` / `awrap_tool_call` 之后，解析工具返回的 JSON，
注入顶层 `citations` 数组。

| 工具 | 打标 | kind | citation id | label 要素 | 点击行为 |
|---|---|---|---|---|---|
| `supplier_search` | ✅ | record | `supplier:{code}` | 名称 · 信用 · 危化资质有无 | 打开供应商详情 |
| `supplier_page` | ✅ | record | 同上 | 同上 | 同上 |
| `supplier_get` | ✅ | record | 同上 | 同上 | 同上 |
| `supplier_create` | ✅ | record | 同上 | 同上 | 同上 |
| `supplier_set_status` | ✅ | record | 同上 | 含"已停止/合作中"新状态 | 同上 |
| `item_search` | ✅ | record | `item:{sku}` | 名称 规格 · 纯度 · 品牌 · ¥/单位 | 打开物料详情 |
| `item_page` | ✅ | record | 同上 | 同上 | 同上 |
| `item_get` | ✅ | record | 同上 | 同上 | 同上 |
| `item_by_supplier` | ✅ | record | 同上 | 同上 | 同上 |
| `item_create` | ✅ | record | 同上 | 同上 | 同上 |
| `item_price_compare` | ✅ | record + query | 每品牌 `item:{sku}`；聚合 `query:price_compare:{名称}@{规格}` | 品牌 货号 · ¥ | 品牌行→物料详情；聚合行不可点 |
| `stock_page` | ✅ | record | `lot:{sku}/{batch_no}` | 名称 批号 · 剩余/已过期天数 · 状态 · 账面量 | 打开批次详情 |
| `stock_lots` | ✅ | record | 同上 | 同上 | 同上 |
| `stock_expiring` | ✅ | record | 同上 | 同上（含剩余天数） | 同上 |
| `stock_warning` | ✅ | **computed** | `item:{sku}` | 可用 / 安全 · 缺口 | **打开该 SKU 的批次列表（不是某一行）**：`open="stock_lots"`，`open_args={"sku": ...}` 由策略表直接给出，前端不需要回 ④ 反推 |
| `stock_summary` | ✅ | query | `query:stock_summary` | 物料数 / 批次数 · 货值 · 预警/临期/过期数 | 不可点 |
| `stock_receive` | ✅ | record | 新批次 `lot:{sku}/{batch_no}` | 批号 · 入库量 · 效期 · 仓库 | 打开批次详情 |
| `stock_issue` | ✅ | record + query | 每个消耗批次 `lot:{sku}/{batch_no}`；聚合 `query:stock_issue` | 批次行：批号 · 扣减量 · 效期。**聚合行必须可读：`扣减 {N} 批、合计 {X} 单位`**（另附申请/实际/缺口） | 批次行→批次详情；聚合行不可点 |
| `order_create` | ✅ | record | `order:{order_no}` | 单号 · 供应商 · 总额 · 状态 | 打开采购单 |
| `order_update` | ✅ | record | 同上 | 同上 | 同上 |
| `order_page` | ✅ | record | 同上 | 同上 | 同上 |
| `order_get` | ✅ | record | 同上 | 同上（含明细行数） | 同上 |
| `order_search_lines` | ✅ | record | `order:{order_no}#line:{line_no}` | 单号 第N行 · sku 名称 · 数量 × 单价 | 打开采购单并定位到该行 |
| `order_statistics` | ✅ | query | `query:order_statistics` | 单量 · 总额 · 均价 · 按经费来源 | 不可点 |
| `order_set_status` | ✅ | record | `order:{order_no}` | 单号 · 新状态 | 打开采购单 |

### 不打 citation 的情形

| 情形 | 处理 |
|---|---|
| 任何 `{"error": ...}` | 不打（无记录可引） |
| 空结果（`total: 0`） | 不打，`as_of` 原样保留——"没有记录"本身是结论 |
| `request_order_info`（HITL 中断） | 不打，它不是数据 |
| `generate_chart` / `web_search` / `document_generator` | 不打，产物不是业务事实 |
| `read_memory` / `remember` | 不打。记忆是"系统记得什么"，与"数据是什么"是两类来源，混在一起脚注会失去意义 |

### 为什么聚合也要打（`query` 类型）

只给记录打标的话，模型算"总货值 ¥128,400"时无据可引，读者会以为数字是编的。
`query` 型 citation 让脚注写明"stock_summary，基准日 2026-10-01"。诚实的溯源要覆盖计算结果，
不只是原始记录。

### citation 对象结构

```json
{
  "id": "lot:R0103/B202610010001",
  "kind": "record",
  "label": "甲醇 500mL 批号 B202610010001 · 剩余 5 天 · 临期 · 账面 12",
  "as_of": "2026-10-01",
  "what_if": false,
  "target": {"sku": "R0103", "batch_no": "B202610010001"}
}
```

三个字段各司其职，互不解析字符串：

| 字段 | 回答的问题 | 消费者 |
|---|---|---|
| `id` | 这是谁 | 模型（[cite:] 里写它）、后端校验、脚注编号 |
| `target` | 怎么取回来 | 详情接口（`/api/citations/resolve`） |
| `label` | 人怎么读 | 脚注文案、tooltip |

`target` 是 Commit D 补的。没有它，详情接口只能解析 `lot:R0103/B2026…` 这种字符串——
批号里有斜杠、行级引用还有 `#line:`，解析逻辑会被迫跟着 id 格式走。
有了 `target`，id 的格式就可以独立演进。**老引用没有 `target`，解析作为兜底保留。**

`open` / `open_args` 只在 `kind=computed` 时出现，是"聚合值该去哪看来源"的说明；
`target` 是所有可定位引用的通用取数参数，两者意义不同，不合并。

### 截断必须可发现

打标有上限（单条工具结果最多 50 条 citation）。超过时**必须**在结果里注入：

```json
"citations_truncated": {"returned": 50, "available": 51}
```

字段存在即代表被截断，不截断时不出现（不给每条结果加噪音）。

不标出来的后果很具体：`stock_expiring` 有 51 个临期批次，引用只列 50 条，而"共 51 个"
是工具全量算的。读者看到"51 个"却只数出 50 条脚注，会怀疑数据错了。
提示词里也写明：总数、合计金额这类聚合值取工具字段，**不得用引用条数反推**。

---

## ③ 模型如何引用

**结论：结构化标记 `[cite: <id>]` + 后端解析编号、前端渲染脚注。**

自然语言方案（"根据批次 B2026… 的数据"）不可测：措辞千变万化，正则抽不稳；
且**抽错时错误不可见**——脚注挂到错误位置，比没有脚注更糟。结构化标记的抽取是确定性的，可写单元测试。

### 提示词

主 Agent 与两个子 Agent 共用同一段 `CITATION_GUIDE`（`src/agent/memory/prompts.py`），要点：

1. 只能引用工具结果 `citations` 里出现过的 id，不得编造；
2. 引用紧跟被支撑的结论，不堆在段尾；
3. 一条结论可引用多条：`[cite: item:R0123, item:R0103]`；
4. 聚合结论引用 `query` 型 id，并写明基准日；
5. 没有工具证据的内容不写 citation；
6. 出现 `citations_truncated` 时可说明"仅列出前 N 条"，但聚合数字取工具字段。

### 后端解析与编号

正则 `\[cite:\s*([^\]]*?)\s*\]`，组内再按 `,` / `，` 切分（支持一行多个 id），
逐个对照**本次会话实际发出过的 id 集合**：

- 命中 → 分配脚注序号，重复 id 复用同一个序号；
- 未命中 → 进入 `invalid_citations`（见 ④ 第 2 层），不静默丢弃；
- 注册表为空（进程重启后恢复会话）→ 全部标记为**未校验**，不判成编造。

**编号规则（定稿）**：**每条消息独立编号，从 1 开始；同一 id 在一次回答内复用序号。**
不做会话级连续编号——脚注属于这条回答，不跨消息；会话连续编号在消息被删改后必然断号，
读者会误以为丢了引用。

### 后端不改写正文

后端只产出"id → 序号"的映射与脚注数据，**不在服务端把 `[cite: id]` 替换成 `[1]`**。
正文是 Markdown，可能含代码块、链接、表格；用正则改写富文本一旦漏掉转义就会破坏内容，
而且出错后无法回滚（消息已入库）。替换交给渲染层，渲染失败时原始 id 仍可读。

**为什么用注册表而不是扫描消息历史**：子 Agent 的工具调用发生在子图里，其结果不出现在主 Agent
的消息历史中。若只扫主消息，子 Agent 引用的 id 会被误判为编造。因此打标中间件在**发出 citation 时**
就写入会话级注册表（`CitationRegistry`），校验以注册表为准。

---

## ④ 前端降级策略

**结论：渲染阶段只用消息里的快照，绝不查库。只有用户点击时才实时请求。**

### 第 1 层：快照渲染（永不失败）

`citations[]` 已带 `id / label / as_of / kind`，前端只渲染这份数据，不发请求。
批次出库后行被清空、订单被物理删除，脚注照常显示——它渲染的是**当时看到的样子**，
这正是"引用"应有的语义。

### 第 2 层：id 无效

**Commit B 的定案：本轮只区分"注册表里有 / 没有"，只给一种措辞。**

| 情形 | 判定 | 正文渲染 | 脚注区说明 |
|---|---|---|---|
| 未命中 | 不在本次会话的注册表中 | 灰色 `[?]` | **「该引用未在本次会话的工具结果中出现」** |
| 注册表为空 | 进程重启后恢复会话等情况 | 灰色 `[?]` | 「本次回答的引用未能校验」，`citation_verified: false` |

**为什么不写"来自更早的会话"这一支**：注册表是进程内、会话级的。要断言"这个 id 出现在更早的会话里"，
必须有持久化的引用索引（按用户存的 id 表，含保留期与清理策略）。没有这个数据源就写那个分支，
等于**永远走不到、或走到就说假话**——两者都比一句诚实的"未在本次会话出现"更糟。

升级条件（写死在实现注释里，避免遗忘）：当且仅当存在**可查询的持久化引用索引**时，
才把未命中的 id 再分「编造 / 跨会话」两类，措辞分别为
「该引用从未出现」与「该引用来自更早的会话，可能已过期」。
判定依据必须是索引命中，而不是猜测。

**明确不做**：不空白、不删字、不抛错、不显示裸 `[cite:xxx]`。空白让句子读不通，
裸标记让用户困惑，两者都比一个诚实的 `[?]` 差。

### 第 3 层：点击查看详情（Commit D 已实现）

点击才发起实时请求：`GET /api/citations/resolve?id=<citation id>`。

**接口一律返回 200**，用 `found` 区分结果。"查不到"对引用来说是正常结果，不是接口错误——
前端因此只有一条处理路径，不必分辨"网络失败"与"记录不存在"。

| kind | 行为 | 查不到时 |
|---|---|---|
| `record` | 抽屉展示当前记录（物料/批次/供应商/采购单） | `found=false`，`reason=not_found`，显示后端给的 message |
| `computed` | 同上（`target` 指向该物料） | 同上 |
| `query` | **不发请求**，直接显示「聚合结果没有对应的单条记录」 | —— |

`reason` 三类，前端按它选文案，不自己猜：

| reason | 含义 | 文案 |
|---|---|---|
| `not_found` | 记录确实没了 | 该记录已不存在（可能已被出库或删除） |
| `not_resolvable` | 聚合结果无单条记录 | 聚合结果没有对应的单条记录，无法打开详情 |
| `bad_id` | id 无法识别 | 引用标识无法识别 |

**行级漂移检测**：抽屉里比对 `citation.target.sku` 与返回的 `line.sku`，不一致则提示
「该明细行已变更：引用时为 X，当前为 Y」。
这正是 `target` 存在的第二个理由——没有它就只能去解析 label 文本，而 label 是给人读的。
行号越界（明细被删减）时返回 `found=false` 并说明「该明细行已不存在（当前共 N 行）」，
不返回相邻一行让人误以为还是原来那条。

**基准日漂移**：抽屉同时返回当前 `as_of`。与 citation 里的 `as_of` 不同时提示
「引用基于 X，当前基准日 Y，数值可能已变化」。

### 第 4 层：老消息

历史消息无 `citations` 字段 → 不渲染脚注区，正文原样显示。不做迁移、不做补算。

后端在**读取历史时**把缺失的 `citations` 归一化为 `[]`（`normalize_history_message`）：
前端只需判断长度，不必区分"字段缺失"与"空引用"；两者渲染结果相同（都不出脚注区）。
不做批量回填脚本——旧回答确实没有引用，补造一个才是不诚实。

---

## ⑤ 跨前后端提交切分

**三次提交。后端再拆"生成"与"透出"，因为两者失败表现完全不同。**

| Commit | 范围 | 验收 | 失败表现 |
|---|---|---|---|
| **A. 后端生成** | `citation_policy.py` + 打标中间件 + `CITATION_GUIDE` + 单测 | 离线单测：给定工具返回，断言 id / kind / label / open 正确 | 工具结果里没有 citations → 模型无据可引，系统照常工作 |
| **B. 后端透出** | SSE `done` 事件携带 `citations[]`、解析与编号、历史持久化 | 单测：构造带 `[cite:]` 的回答，断言解析、编号、无效分类；**历史加载仍能渲染**；**老消息不崩** | 正文正确但脚注缺失 |
| **C. 前端渲染** | `types.ts` 增 Citation 类型、脚注组件、四层降级、`MessageBubble` 接线 | 无法 `next build`：靠类型契约核对 + 手工清单 | 渲染异常，不影响后端 |
| **D. 详情接口** | `citation.target` + `GET /api/citations/resolve` + 前端抽屉与漂移检测 | 单测：解析、找到、找不到、query 不可解析、行号越界、只读；ASGI 层验证路由与参数 | 抽屉打不开或显示"连不上"，脚注与正文不受影响 |

A/B 分开的原因：合并后"脚注没出现"可能是没打标，也可能是没透出，排查要翻两处。
分开后 A 绿 B 红 → 传输层；A 红 → 打标层。

### Commit B 的消息 schema

`display_messages.messages[]` 里的一条助手消息：

```json
{
  "id": "uuid",
  "role": "assistant",
  "content": "甲醇最便宜的是百灵威，参考价 50.40 元 [cite: item:R0123]",
  "toolCalls": [ ... ],
  "citations": [
    {
      "index": 1,
      "id": "item:R0123",
      "kind": "record",
      "label": "甲醇 500mL · 色谱纯 · 百灵威 · ¥50.40/瓶",
      "as_of": "2026-10-01",
      "what_if": false
    }
  ],
  "invalidCitations": [
    {"id": "item:R9999", "reason": "unknown", "message": "该引用未在本次会话的工具结果中出现"}
  ],
  "timestamp": "2026-10-21T22:00:00"
}
```

`citations[].index` 由后端计算并**随消息存储**，前端不再自己数；
`citations` 恒为数组（老消息读取时归一化为 `[]`），`invalidCitations` 仅在非空时写入。

SSE `done` 事件同时携带 `citations` / `invalid_citations` / `citation_verified`，
使前端在流式结束后即可渲染，不必再请求历史。

### Commit B 的三条硬约束

1. **`citations[]` 必须随消息一起持久化。** 前端不得自己查、不得渲染时补算。
   否则"快照渲染永不失败"直接失效——因为渲染时已经没有数据源可补。
2. **验收必须包含**：从数据库加载一条历史消息，其脚注仍能完整渲染（不依赖当次请求的内存状态）。
3. **验收必须包含**：加载一条**没有 `citations` 字段的老消息**不报错、不渲染脚注。
   这是 citations 首次进入持久化，库里必然存在旧格式；不做这条，上线后老会话一打开就崩。

### 前端为什么单独一次

当前环境没有 `node_modules`，跑不了 `next build` 与 `tsc`。前端改动只能靠类型契约人工核对。
单独成一次提交，出问题可整段回退，不牵连已验证的后端。
C 的提交信息里会明确写"未做构建验证"，并附 5 步手工核对清单。

---

## ⑥ citation 与 as_of 基准的关系

**结论：citation 必须携带 `as_of`；可用性判定以"查询当时的基准日"为准，绝不以渲染时刻为准。**

一条 `lot:R0103/B202610010001` 断言的是——**截至 2026-10-01，该批次 `on_hand=12`、
`usable=true`、`days_to_expiry=5`**。它不保证今天仍然可用。

### 落地规则

1. **`as_of` 在 citation 里，不在 id 里。** 脚注 tooltip 显示"基准日 2026-10-01"。
2. **后端校验 `as_of` 一致性。** 同一次回答出现两个不同基准日的 citation 时，脚注区顶部提示
   「本次回答混用了不同基准日的数据」。不阻止，但必须可见。
3. **措辞写进提示词。** 引用批次可用性时必须说"截至 2026-10-01 可用 X"，不能只说"可用 X"。
   否则读者默认这是当前状态——这正是"数据看起来对、结论其实过期"的典型来源。

### what_if 三条规则（定稿，写入项目记忆）

巡检当前是独立 job，不作为模型工具，因此**不产生 citation**，本轮无交互。
但一旦把巡检暴露成工具（很可能，用户会问"给我出个巡检报告"），以下三条立即生效：

1. `what_if: true` 的 citation 前端渲染成**「推演」标签**（虚线边框 + `as_of` 高亮）；
2. 推演型 citation **不得与实盘 citation 混排在同一段结论里**；若模型混用，后端在脚注区给出显式警告；
3. 推演结果**不可**作为写操作依据（由规则引擎拦截，不靠提示词）。

当前实现中 `what_if` 自动判定：citation 的 `as_of` 与适配层当前基准日不同即为 `true`，
不需要调用方手工标注。

---

## ⑦ 已知限制

- **子 Agent 也需打标。** 分析类任务由 `procurement-analyst` 子图执行，其结果不进主 Agent 消息历史。
  Commit A 在 `subagents/loader.py` 里为每个子 Agent 挂同一个中间件并追加 `CITATION_GUIDE`，
  同时引入会话级注册表以避免校验误判。
- **ERPNext 整型 id 跨进程不稳定**已单独立项并修复，见下。

---

## 附：ERPNextAdapter 整型 id 不稳定（已修）

| 项 | 内容 |
|---|---|
| 位置 | `src/mcp_server/adapters/erpnext_adapter.py`，原本七处 `abs(hash(name)) % 10**8` |
| 影响方法 | `get_consumable(id)`、`get_order(id)`、`get_supplier(id)` 及所有以整型 id 为入参的路径 |
| 失效表现 | 进程重启后同一单据算出新 id；查询静默返回空或错记录，不抛异常 |
| 实际做法 | `stable_id(kind, *parts)`：sha256 前 8 字节，跨进程/跨机器一致；`kind` 参与派生避免跨实体撞号 |
| 为什么不用 crc32 | crc32 只有 32 位，1 万条记录的碰撞概率约 1%（生日问题），撞了会**取错记录**且不报错 |
| 为什么先修 stable_id 而不是直接换自然键 | 换入参要动工具契约、提示词、子 Agent YAML 与 12 条评测用例。`stable_id` 先消除"不稳定"这个**会产生错误结果**的部分；自然键迁移随后作为独立变更完成（见下） |
| 顺带修掉的关系错误 | `_to_order.supplier_id` / `_to_consumable.supplier_id` 原先写死 `0`，导致"按供应商筛订单"永远筛不出、`list_consumables_by_supplier` 直接返回前 N 条**别家供应商**的物料。现统一用 `stable_id("supplier", 名称)`，与 `Supplier.id` 同源 |

验证：`src/test/test_erpnext_ids.py`（8 项）。核心一条用两个不同的 `PYTHONHASHSEED`
各起一个子进程比对 id——同进程内测不出来，必须跨进程。实测对比：

```
seed=1  旧实现 abs(hash)%1e8 = 36857902      新实现 = 9668775236264703449
seed=2  旧实现 abs(hash)%1e8 = 50961487      新实现 = 9668775236264703449
```

### 后续：入参改自然键（已完成）

`stable_id` 只解决了"数字不变"，没有解决"这层数字本来就不该存在"。它不可反查，
`get_*` 只能扫描前 1000 条比对，且与 citation 口径（`code` / `sku` / `order_no`）分叉。
因此所有**入参**已统一改为自然键：

| 原入参 | 现入参 | 方法 |
|---|---|---|
| `supplier_id` | `supplier_code` | `get_supplier` / `set_supplier_status` / `item_by_supplier` / `item_page` / `item_create` / `order_create` / `order_page` |
| `order_id` | `order_no` | `get_order` / `update_order` / `order_set_status`（`order_get` 已彻底去掉 `order_id`） |
| `consumable_id` | `sku` | `get_consumable` 直接删除（全仓零调用方，已有 `get_consumable_by_sku`） |

三点必须一起做，只改入参会做出半成品：

1. **出参补 `supplier_code`。** `Consumable` / `PurchaseOrder` 原先只有 `supplier_id` + `supplier_name`，
   改入参后模型拿不到编码，会直接瞎猜。
2. **ERPNext 侧无需额外查询。** `custom_default_supplier` / `supplier` 存的就是 `Supplier.name`，
   也就是业务编码，服务端可直接 `filters` 过滤——顺带把 `list_consumables_by_supplier`
   与 `page_consumables` 的"拉全表再内存比对"去掉了。
3. **整型 id 仍留在出参里**（`item_id` / `order_id` / `supplier_id`）。这不是漏改：它们是展示字段，
   删掉会破坏既有评测断言（`expected.supplier_id`）。契约上只约定"不作入参"。

回归守卫：`test_adapters.py::test_no_integer_id_as_tool_input` 遍历全部工具 schema，
只要有任何工具重新把 `supplier_id` / `order_id` / `item_id` / `lot_id` / `consumable_id`
写成入参，测试直接失败。
