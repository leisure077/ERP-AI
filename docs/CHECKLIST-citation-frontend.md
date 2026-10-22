# Commit C 前端手工核对清单（引用溯源）

> 用途：本环境**没有 `node_modules`**，跑不了 `next build` 也跑不了 `tsc`。
> 所以 Commit C 的验收只能靠两条：静态契约核对（我这边做）+ 浏览器手工核对（需要你）。
> 每条都写成「操作 → 预期 → 失败长什么样」，便于一眼判定，不靠感觉。

---

## 0. 前置

### 0.1 你需要跑的两条命令

```bash
cd frontend
npm install          # 首次
npx tsc --noEmit     # 类型检查，必须 0 error
npm run dev          # 起前端，后端需同时运行（uvicorn src.api_view.web_main:app）
```

**本机已知问题：`npm run dev`（Turbopack）会 500。** 报 `Failed to write app endpoint /page`，
根因是 PostCSS 子进程起不来（`node process exited ... exit code: 0xc0000142`），属环境问题、与业务代码无关。
绕开方式：

```bash
npx next dev --webpack     # 实测 200，可正常访问
```

`npx tsc --noEmit` 与 `next build` 都能替代 Turbopack 做编译层验证。

### 0.2 需要一个能产出引用的回答

正常路径要 DeepSeek Key。为了不依赖 API 额度，Commit C 会加一个**仅在开发环境生效**的夹具：

```bash
# .env.local
NEXT_PUBLIC_CITATION_FIXTURE=1
```

打开页面时 `?fixture=citation` 载入一组固定消息，覆盖下面所有分支：
正常引用、无效引用、computed、query、what_if、老消息（无 citations 字段）、代码块内含 `[cite:]`。

**上线前这个开关必须默认关闭**（未设置环境变量即不生效），且不引入任何网络请求。

### 0.3 已机器验证的部分

| 项 | 结果 |
|---|---|
| `npx tsc --noEmit` | **0 error** |
| `npx next build` | **编译成功**，静态页面生成 4/4 |
| 引用解析纯函数（`lib/citations.ts`） | **10 组断言通过**：多 id 标记、重复 id 复用序号、未知 id、反引号容错、未闭合标记不吞字、流式去标记、推演混排检测、历史脏数据丢弃、老消息归一化 |
| 详情解析（`citation_resolver.py`） | **18 项单测**：五种 id 形状、三种失败原因、行号越界、只读性 |
| 详情接口路由 | **ASGI 层实测**：`lot:` 找到、`order:#line:` 找到并带 line、不存在的单号 `found=false`、`query:` 不可解析、非法 id `bad_id` |
| 后端全量测试 | **212 项全绿** |
| 开发服务器 | Turbopack 失败（环境），`--webpack` 可正常访问 |

**未验证**：真实浏览器里的视觉与交互（本机 Agent Browser 未安装、Turbopack 起不来）。
第 3 节 B/C/D/E/F/G/H/I 组仍需要你在浏览器里过一遍；A 组已由上面的构建结果覆盖。

---

## 1. 改动面（七步，按此顺序执行）

| 步 | 文件 | 改什么 | 漏了会怎样 |
|---|---|---|---|
| 1 | `lib/types.ts` | 新增 `Citation` / `InvalidCitation`；`ChatMessage` 加 `citations?` / `invalidCitations?` / `citationVerified?`；`SSEDoneEvent` 加三个字段 | 类型报错，或字段被当作 `any` 静默丢弃 |
| 2 | `lib/citations.ts` | 解析/归一化/混排检测纯函数 | 逻辑散进组件，没法单独验证 |
| 3 | `components/chat/CitationMarker.tsx`、`CitationFootnotes.tsx` | 上标与脚注区 | 正文无处渲染引用 |
| 4 | `components/chat/MessageBubble.tsx` | markdown 组件里只替换文本节点 + 挂脚注区 | 正文显示裸 `[cite: item:R0123]`，或代码块被误替换 |
| 5 | `components/chat/StreamingText.tsx` | 流式期间去掉标记 | 打字过程中闪出 `[cite: ...]` |
| 6 | `hooks/useChat.ts` | `done` 分支把引用挂到最后一条助手消息 | 流式结束后脚注永不出现 |
| 7 | `app/page.tsx` | 历史映射保留 `citations`；夹具接线 | **历史会话脚注全丢**（映射只挑 5 个字段，其余丢弃） |

附：`lib/citation-fixture.ts`（开发夹具，默认关闭）

### 两个已知陷阱

**陷阱 A：`updateAssistantMessage` 会重建整个消息对象。**
`useChat.ts` 里每次 token 都 `{id, role, content, toolCalls, timestamp}` 重建一次。
如果引用在 `done` 之前写进消息，下一次 token 就把它冲掉。**必须只在 `done` 里写。**

**陷阱 B：`react-markdown` 的 children 里混着代码块。**
直接对整段 `content` 做正则替换，会把代码块里的 `[cite: xxx]` 也换掉——
而用户复制代码时就会拿到 `[1]`。必须只处理**文本节点**，`code` / `pre` 各注册一个组件原样返回 children。

---

## 2. 渲染契约（先在纸上对齐，再写代码）

| 正文里的标记 | 条件 | 渲染成 | title |
|---|---|---|---|
| `[cite: <id>]` | id 在 `citations` 中 | 上标 `[n]`，n = `index` | `label` + 「基准日 as_of」 |
| `[cite: <id>]` | id 不在 `citations`，`citation_verified ≠ false` | 上标 `[?]`，灰色 | 「该引用未在本次会话的工具结果中出现」 |
| `[cite: <id>]` | `citation_verified === false` | 上标 `[?]`，灰色 | 「本次回答的引用未能校验（会话上下文已重置）」 |

- **一条标记含多个 id**（`[cite: a, b]`）→ 渲染成 `[1,2]`，两个都可点。
- **同一 id 重复出现** → 复用同一序号（序号由后端给，前端不自己数）。
- **代码块 / 行内代码内** → 原样显示，不替换。
- **`citations` 为空或缺失** → 不出脚注区，正文标记按上面第二行处理。

脚注区：

| 情形 | 呈现 |
|---|---|
| `citations.length > 0` | 正文下方分隔线 + 「引用」列表，每行 `[n] label`，`as_of` 小字 |
| `invalidCitations.length > 0` | 同样列出，标灰 + 说明文字，不可点 |
| 两者都空 | **完全不渲染脚注区**（不留空白容器） |
| `what_if === true` | 该行虚线边框 + `as_of` 高亮，前缀「推演」 |

---

## 3. 手工核对项

逐条打勾。每条失败时的表现写在右侧，照着描述就能定位。

### A. 类型与构建

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| A1 | `npx tsc --noEmit` | 0 error | 报 `Citation` 未定义 / 属性不存在 |
| A2 | `npm run dev` 打开首页 | 无 hydration 警告 | 控制台出现 `Text content does not match` |
| A3 | 不设 `NEXT_PUBLIC_CITATION_FIXTURE` | `?fixture=citation` 无效，正常空会话 | 夹具在非开发环境也生效（**必须修**） |

### B. 正常引用（核心路径）

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| B1 | 夹具会话，看第一条带引用的回答 | 正文 `[cite: ...]` 变成上标 `[1]`，原标记不再出现 | 正文残留 `[cite: item:R0123]` |
| B2 | 鼠标悬停 `[1]` | tooltip 含 label 与「基准日 2026-10-01」 | 无 tooltip，或只有序号 |
| B3 | 看正文下方 | 出现「引用」区，`[1]` 行文案与 tooltip 一致 | 脚注区缺失，或编号对不上 |
| B4 | 同一条回答里同一 id 出现两次 | 两次都是同一个序号，脚注区只有一行 | 出现 `[1]` 与 `[2]` 指向同一记录 |
| B5 | 一条标记含两个 id：`[cite: a, b]` | 渲染成 `[1,2]`，两个都可点 | 只渲染第一个，或整体不替换 |

### C. 编号语义

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| C1 | 夹具里两条独立回答都有引用 | 各自从 `[1]` 开始 | 第二条接着第一条累加（`[3]` 起步） |
| C2 | 刷新页面重新加载同一会话 | 编号不变 | 编号重排，或脚注整体消失 |

### D. 代码块不被误替换（最高风险）

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| D1 | 夹具里含一段 ``` 代码块，内容为 `[cite: item:R0123]` | 代码块内**原样**显示 `[cite: item:R0123]` | 代码块里变成 `[1]`（**必须修**） |
| D2 | 行内代码 `` `[cite: item:R0123]` `` | 原样显示 | 被替换 |
| D3 | 表格单元格内的引用 | 正常渲染成上标 | 表格结构被破坏 |

### E. 无效引用

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| E1 | 夹具里回答含 `[cite: item:R9999]`（不在 citations） | 显示灰色 `[?]` | 显示裸标记，或整段空白 |
| E2 | 悬停 `[?]` | 「该引用未在本次会话的工具结果中出现」 | 提示语写成"编造"/"来自更早会话"（本轮没有这个数据源，写了就是假话） |
| E3 | 看脚注区 | 有一行灰色条目，与 `invalidCitations` 对应 | 脚注区只有有效引用，`[?]` 无解释 |
| E4 | `citation_verified=false` 的夹具消息 | `[?]` 且提示为「本次回答的引用未能校验」 | 与 E2 文案混用 |

### F. 点击详情（Commit D 已实现）

点击会打开右侧抽屉，并请求 `GET /api/citations/resolve?id=...`。**需要后端在跑**：

```bash
uvicorn src.api_view.web_main:app --port 8000
```

接口一律返回 200，用 `found` 区分；`reason` 决定文案。抽屉里同时渲染两段：
上半「引用时的描述（快照）」（永远显示），下半「当前状态」（可能查不到）。

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| F1 | 点 `fx-a1` 的 `[1]`（物料） | 抽屉上半显示快照；下半列出名称/编码/品牌/参考价等当前字段 | 抽屉空白，或只有快照没有当前状态 |
| F2 | 点 `fx-a1` 的 `[4]`（批次） | 当前状态含账面、**当前可用**、状态、剩余天数、仓库、库位 | 缺少 `usable`（前端自己算日期了） |
| F3 | 点 `fx-a8` 的 `[1]`（单号 PO20990001 不存在） | 抽屉显示「该记录已不存在（可能已被出库或删除）」，无报错 | 白屏、控制台 500、或抽屉一直"读取中" |
| F4 | 点 `fx-a7` 的 `[1]`（明细行，target.sku=S0711，实际第 2 行是 R2511） | 抽屉出现琥珀色提示「该明细行已变更：引用时为 S0711，当前为 R2511」 | 直接展示 R2511 且无任何提示 |
| F5 | 点 `fx-a2` 的 `[2]`（`query:stock_summary`） | 显示「聚合结果没有对应的单条记录，无法打开详情」，**不发请求**（Network 里没有 resolve 调用） | 发了请求，或显示"连不上" |
| F6 | 后端没启动时点任意引用 | 显示「无法连接服务，暂时取不到实时详情」 | 显示"记录已不存在"（把两种失败混为一谈） |
| F7 | 点 `[1]` 后按 Esc / 点遮罩 | 抽屉关闭 | 关不掉 |
| F8 | 脚注行本身 | 仍然只是定位与高亮，不自动开抽屉 | 点脚注也弹抽屉（会打断阅读） |

> 顺带一个正确性检查：F1 的抽屉里，`as_of` 与 citation 的基准日相同（都是 2026-10-01）时
> **不应**出现「引用基于 X，当前基准日 Y」的提示。这条只有在基准日真的变了才该出现。

### G. 老消息兼容（对应设计稿 ④ 第 4 层）

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| G1 | 夹具里那条无 `citations` 字段的老消息 | 正文正常，**不出脚注区**，无空白块 | 页面崩溃 / 空脚注框 / 控制台 `undefined.map` |
| G2 | 同一会话里老消息 + 新消息混排 | 老的没脚注，新的有 | 老消息被补上错误的脚注 |
| G3 | 无引用的普通回答 | 不出脚注区 | 出现空「引用」标题 |

### H. what_if（推演）

夹具里有两条：

- **H-1 单条推演**（`fx-a4`）：全部 `what_if: true`，只验标签与样式，**不应出现混用警告**
- **H-2 推演 + 实盘混排**（`fx-a5`）：一条 `what_if: false` 的 computed + 一条 `what_if: true` 的批次，
  必须出现混用警告

混用判定在前端完成（`hasMixedProvenance`）：后端没有这个字段，因为它是渲染层的判断——
"同一段结论里混没混"只有渲染时才看得见。检测到就在脚注区顶部警示。

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| H1 | 看 `fx-a4` | 脚注行虚线边框 + 「推演」标签 + `as_of` 为 2026-11-01，**无**警告 | 与普通引用长得一样 |
| H2 | 看 `fx-a5` | 顶部出现「本次回答混用了推演与实盘数据…请勿据此直接下单」 | 混排但无任何提示（读者会当实盘） |
| H3 | 看 `fx-a1`（全实盘） | 不出现警告 | 误报警告 |

### I. 视觉与长文本

| # | 操作 | 预期 | 失败长什么样 |
|---|---|---|---|
| I1 | 一条 label 超过 80 字 | 单行省略或换行，不撑破气泡（`max-w-[75%]`） | 气泡被撑宽、出现横向滚动条 |
| I2 | 脚注数量 20+ | 默认折叠为「引用 (23)」，点开再展开 | 一屏全是脚注，正文被挤没 |
| I3 | 手机宽度（375px） | 上标不换行、脚注不溢出 | 上标掉到下一行开头 |

### J. 回归（不能被这次改动弄坏）

| # | 操作 | 预期 |
|---|---|---|
| J1 | 发一条普通问题（无引用） | 流式、Markdown、工具调用折叠全部照常 |
| J2 | 触发一次审批中断 | 审批卡片照常；恢复后新回答的脚注正常 |
| J3 | 切到另一条历史会话再切回 | 两边脚注各自正确，不串号 |

---

## 4. 明确不做（避免范围蔓延）

- **不做引用编辑/删除**：脚注是回答的一部分，改它等于改历史。
- **不做脚注全文搜索**。
- **不改 `toolCalls` 的 `tool_result` 展示**：那里仍是截断后的原始 JSON，含 `citations` 字段但不渲染成脚注。
- **不修既有小 bug**：`page.tsx` 把 ISO 字符串 `timestamp` 当 number 用（`(m.timestamp as number)`），
  与引用无关，单独记一笔，不在本轮动。

---

## 5. 提交前的静态自检（我这边做）

这些不需要浏览器，能在写代码时逐条过：

1. `Citation` 类型的字段名与后端 `citation_policy.Citation.to_dict()` **逐字一致**
   （`id / kind / label / as_of / what_if / open / open_args / index`）。
2. 后端 `done` 的三个字段名一致：`citations` / `invalid_citations` / `citation_verified`。
3. 消息持久化字段名一致：`citations` / `invalidCitations`（注意这里历史是驼峰，SSE 是下划线——
   两个来源不同名，映射处必须写清，否则会出现"实时有、刷新没"）。
4. 所有新组件文件首行 `"use client"`（用到事件处理）。
5. 无新增依赖（只用 `react-markdown` 已有能力）。
6. 夹具代码仅在 `process.env.NODE_ENV !== "production"` 且环境变量存在时生效。

## 6. 提交信息模板

```
feat(citation): 引用溯源 Commit C —— 前端脚注渲染与四层降级

未做构建验证：本环境无 node_modules，无法执行 next build / tsc。
已做静态契约核对（见 docs/CHECKLIST-citation-frontend.md 第 5 节），
需本地 npm install 后跑一次 npx tsc --noEmit 与第 3 节核对项。

改动
- types.ts：Citation / InvalidCitation；ChatMessage、SSEDoneEvent 扩展
- useChat.ts：done 时挂引用（注意 updateAssistantMessage 会重建对象，必须写在 done 里）
- page.tsx：历史映射保留 citations（原先只挑 5 个字段，会静默丢弃）
- MessageBubble.tsx：文本节点替换标记（跳过 code/pre）+ 脚注区
- StreamingText.tsx：流式期间不显示裸标记
- 开发夹具 ?fixture=citation（默认关闭）

未做
- 引用编辑/删除、脚注搜索
- page.tsx 的 timestamp 类型问题（与引用无关）
```
