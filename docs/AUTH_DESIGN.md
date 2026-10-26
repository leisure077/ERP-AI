# 鉴权与越权防护设计稿

日期：2026-10-23 · 范围：`/api/history` IDOR 与未认证删除、`/api/citations`、`/api/download` 路径穿越、
`web_fetch` / `install_skill` SSRF、CORS。
本稿只做取证与方案选择，所有数字来自本轮实测。
**决策已确认（第 5 节），P0 与 P1 已实施（第 6 节）**；P2 已实施（6.1）、P2.5 已实施（6.2）、
**P3 已实施（设计稿在第 7 节，实施记录 7.8）**；**P4 已实施（设计、口径与反向对照全在第 8 节）**；**P5（下载归属 + 源码树隔离）第 9 节：四项决策同日确认、同日实施，实测落点与 13 次反向对照见 9.7**；**P6（容器侧技能下载清理）第 10 节：三条口径同日确认为 A/A/A、同日实施（`7241191` + `f76c767`），落点、13 次落盘反向对照与真机 23 项复验见 10.8**。
文中不保留可直接复制的攻击请求串 —— 具体形态以仓库内 canary 为靶子固化在
`src/test/test_download_traversal.py` 里，文档只写结论与成因。

---

## 0. 一个根因，两处表现

本轮取证得到的最重要结论不是"少了几个检查"，而是：**这套系统没有服务端身份概念，所有身份都是客户端自己声明的。**

- `frontend/src/lib/api.ts:92` 写死 `const USER_ID = "user-001"`，随请求体发送；
- `chat.py:402-409` 拿到 `request.user_id` 后与库里归属比对 —— 比的是"客户端自称是谁"，攻击者把
  `user_id` 改成归属者即可，判断形同虚设；
- 任何没有 cookie / token 概念的调用方（curl、脚本、被提示注入的工具）都能自由声明身份。

在这个前提下，"已经存在的检查"和"完全没检查"的实际差距很小。这决定了实施顺序必须是
**先建立服务端身份（authentication），再谈归属校验（authorization）**；反过来只会得到更多
形同虚设的 if 语句。

第二个反复出现的模式：**校验机制已经有了，调用点没用**。两处证据：

| 能力 | 已有机制 | 未使用它的调用点 |
|---|---|---|
| 会话归属 | `agent_loader.get_conversation_user_id()`（`agent_loader.py:201-205`） | `history.py` 的三个路由一次都没调用 |
| 请求级用户上下文 | `runtime_context.bind_runtime()`、`sandbox_holder.get_sandbox()`/`bind_sandbox()`（`chat.py:116-117` 已在用） | `download_sandbox_file.py:27-47` 自己扫容器，返回**任意** `erp-sandbox-*` |

好消息：这两处都不需要新建机制，只需要接线。

---

## 1. 实测现状（先给数字，再给方案）

### 1.1 `GET /api/download/{filename}` —— 任意文件读取，已确认 → **已修（`1a449a9`）**

Starlette 的路径参数用 `[^/]+` 匹配，所以"编码后的正斜杠"这一类在路由层就被挡掉（404）；
但**编码后的反斜杠**不是 `/`，能通过路由，进入 `DOWNLOAD_DIR / filename`（`web_main.py:101`），
在 Windows 上被当作路径分隔符解析。为避免这份文档变成可用的攻击脚本，下面只写结论与取证方式，
不写请求串（具体形态在 `src/test/test_download_traversal.py` 里以仓库内 canary 为靶子固定下来）：

| 取证动作 | 结果 |
|---|---|
| 请求一个不存在的正常文件名 | 404（说明路由与存在性判断本身工作正常） |
| 用"跳一级 + 反斜杠"形态取项目源码文件 | **200 —— 读到源码** |
| 用同样形态取项目根的 `.env` | **200，字节数与本机 `.env` 完全一致**，即 DeepSeek API Key 可被明文取走（取证时未打印内容） |
| 用同样形态跳出项目根，取 `%TEMP%` 下预先放置的标记文件 | **200，标记原文回读** —— 不受项目目录限制 |

`src/download/` 目前是空的（0 个文件），所以这不是"已共享文件被越权访问"，而是**无鉴权的任意文件读**。
另外 `download_sandbox_file.py:105/134` 用 `DOWNLOAD_DIR / filename` 写文件，`filename` 同样未净化，
配合 `:129` 的本地回退（`Path(remote_path)` 直接读宿主机任意文件再 copy 进 download 目录），
构成"先把宿主机任意文件放进下载目录，再取走"的完整链路。

> 与上一轮的因果关系：绑 127.0.0.1 已经把这条路径的攻击面从"同网段"收窄到"本机"，
> 但它**仍然是本机可读任意文件 + 泄露 API Key**。这一条属于"改绑不解决"清单。

### 1.2 CORS —— 实测已经在回声任意 Origin 并带 credentials → **已修（`1a449a9`）**

```
GET /health  Origin: http://evil.example.com
  access-control-allow-origin: http://evil.example.com
  access-control-allow-credentials: true
```

`web_main.py:80-86` 是 `allow_origins=["*"]` + `allow_credentials=True`。Starlette 在这种组合下会把
请求的 Origin 原样回声 —— 正是规范禁止的组合。今天因为它还没有 cookie，"带凭据"暂时带不出什么；
**一旦本稿第 2 节引入 session cookie，这一行就立刻变成"任意网站可带着用户凭据打本机 API"。**
所以 CORS 不是收尾美化项，它是 session 方案的**前置条件**。

### 1.3 OpenAPI 层面：11 个路由，0 个安全要求 → **已由 P4 收口（第 8 节）**

实测 `app.openapi()`：顶层 `security` 无、`components.securitySchemes` 无，11 条路由声明的响应码
全部只有 `['200','422']` —— 没有任何一条路由在契约层面考虑过 401/403。除 `/health`、`/` 之外，
`/api/chat/{thread_id}/history`、`/api/chat/{thread_id}/state` 同样无归属校验
（`chat.py:455-474` 只用 `get_conversation_user_id()` 挑会话，从不拒绝请求者）。

### 1.4 未认证删除 + 删除不彻底

`history.py:26-30` 的 `DELETE /api/history/{thread_id}`：不查归属、不要凭据，`thread_id` 是入参即删。
`agent_loader.delete_conversation()`（`:207-212`）只删 `conversations` / `display_messages` /
`harness_traces` 三张表，**LangGraph 的 checkpoint、Store 里的记忆、沙箱内文件都不在删除范围内** ——
即"用户点删除"与"数据真删除"目前不等价。

已量化（2026-10-23 起 MongoDB 后实测，方法：把一个真实 thread 的文档克隆成一个
`zz-probe2-*` 探针 thread，调用真的 `delete_conversation()`，数残留，再精确清掉探针数据；
清理后各集合计数与基线完全一致，未触碰任何原有会话）：

| 集合 | 所属库 | 删除一个会话后残留 |
|---|---|---|
| `conversations` / `display_messages` / `harness_traces` | `erp_agent` | 0（这三个是它管的） |
| `checkpoints` | **`checkpointing_db`（另一个库）** | 32 条 |
| `checkpoint_writes` | `checkpointing_db` | 67 条 |
| `langgraph_store`（会话级情节记忆，key 内嵌 thread_id） | `erp_agent` | 1 条 |
| 合计 | | **100 条文档 / 每个被删会话** |

两点要特别记下：残留的 checkpoint 文档 `metadata` 里带 `user_id` 与 `lc_agent_name`，
`checkpoint` 字段里是完整图状态（含消息与工具输出）—— 也就是说删掉的只是"入口"，内容还在；
另外 `delete_conversation` 连**库**都没跨（它拿的是 `erp_agent` 的 db 句柄，checkpoint 在
`checkpointing_db`），所以这不是"漏删一张表"，是漏删一整个库。现存 9 个会话对应
401 条 checkpoint + 816 条 writes，量级本身就说明这块需要显式设计（保留哪一层、TTL 多久）。

### 1.5 `citations/resolve` —— 数据分级问题，而不是代码问题

已定为 **B 档：需要认证，但不加 ownership 过滤**（业务记录按公共业务数据对待）。
`citations.py:14-23` 只接受 `citation_id`，无任何身份。理由仍然是：**本项目的多租户边界在
"会话/记忆/沙箱"这一层，ERP 主数据（供应商、物料、批次）本身是实验室共享的**（Adapter 与 mock
数据集都不按 user_id 过滤）。所以这里不宜机械地补一个 ownership 检查。

### 1.6 `web_fetch` / `install_skill` SSRF

→ **已修（本次 P3 提交）**。设计稿见第 7 节（2026-10-24 定稿并于同日实施，实施记录 7.8）。
本节保留原始取证结论，实测数字与方案以第 7 节为准；`grep ipaddress` 从 0 命中变成 `net_guard.py` 一处收口。

`web_fetch.py:395` 只校验协议；无任何私网/回环/元数据地址拦截（全文 `grep` 无 `ipaddress`、
无私网判定）；`:414` 是 `follow_redirects=True`，即使加了前置检查也会被跳转绕过。
请求由**宿主机进程**发出，所以这条路径正好能重新跨过上一轮辛苦建立的回环边界：
被提示注入的 Agent 可以从宿主机进程出发，用下载接口那种跳目录形态把 `.env` 读回来
（该通道已随 P0 关闭，见 1.1），或者直连 `127.0.0.1:9000/sse` 调写操作工具。
威胁来源不一定是恶意用户，**恶意网页内容就够了**。

一处更正（我上轮说过头了）：`_install_dependencies`（`:611-651`）实测**不会**在宿主机 pip 安装 ——
沙箱不可用时它只记 warning 并跳过（`:646-651`）。风险仍然存在于容器内（执行攻击者指定的依赖集 =
容器内任意代码执行，且这些文件会被回拷到宿主 skill 目录并持久化进 Store），但"污染宿主机环境"这句不成立。

第二处更正（P3 取证时实测，详见 7.0）：上面"直连 `127.0.0.1:9000/sse` 调写操作工具"这句也过头了。
`web_fetch` 只有 GET 语义，实测 `GET :9000/sse` 停在 ReadTimeout、`POST /messages` 无有效 session 回 400
—— 所以**这条通道今天打不到 MCP 的写操作**。它真正打通的是读（`GET :8000/openapi.json` 实测 200 / 9101B /
13 条路由）与端口探测，以及"以后任何未鉴权路由一出现就被继承"的现成路径。结论方向不变，收益大小按实测下修。

### 1.7 新发现：MongoDB 自己就是全网卡无鉴权监听

起容器时实测 `docker ps` 与 `netstat`：项目用的是 `erp-mongodb`（`mongo:6.0`），端口映射写作
`0.0.0.0:27017->27017/tcp`，并且 `[::]:27017` 同样处于 LISTENING。

这与本轮刚关掉的两个洞同类，但后果更直接：**应用层再怎么绑回环、加 session，数据库本身仍可被
局域网直连** —— 1.4 里那 1217 条 checkpoint（含全部对话内容与 `user_id`）就在里面，且未启用认证。
它属于"部署边界"而不是"代码鉴权"，所以不进 P1–P4 的改动范围，但要显式决定：
要么把映射改成 `127.0.0.1:27017:27017`（与 8000/9000 同一口径，成本 = 重建一次容器），
要么启用 `--auth` + 账号（成本更高，`MONGODB_URI` 要带凭据）。按"本机交付"的既有决策建议前者。

**后续（2026-10-23 P1 轮）**：已按建议改为 `127.0.0.1:27017:27017` 并 `netstat` 复核 ——
只剩 IPv4 回环，`[::]:27017` 随重建一并消失。数据在命名卷 `erp-mongo-data` 里，
重建只销毁容器不碰卷，前后集合计数一致。`MONGODB_URI` 用 `localhost` 与 `127.0.0.1`
都实测可连（这台机器的 `localhost` 优先解析到 IPv4）。

---

## 2. 三个必答问题

### 问题一：鉴权边界（哪些公开，哪些私有）

建议分三档，而不是"全部加鉴权"：

**A. 公开（无需身份）**
- `GET /health`、`GET /`：只返回固定字符串，无数据。保持公开便于启动顺序自检与脚本探活。
- `GET /api/citations/resolve`：只读、返回实验室共享主数据。**建议保持"需登录但不做归属校验"**，
  即从公开降级为私有，而不是加 ownership —— 加错的 ownership 检查会让前端脚注点击随机失败，
  而收益为零。风险点：`order:PO0046` 这类采购单含经费归属，若你认为这属于个人数据，
  就把它挪到 B 档（需要你确认，见第 5 节问题 3）。

**B. 私有 + 必须校验归属（thread / 文件 / 沙箱级）**
- `GET /api/history`（列表按 session 的用户，不再接受 `?user_id=`）
- `GET /api/history/{thread_id}/messages`、`DELETE /api/history/{thread_id}`
- `POST /api/chat/stream`、`POST /api/chat/{thread_id}/resume`、
  `GET /api/chat/{thread_id}/state`、`GET /api/chat/{thread_id}/history`
- `GET /api/download/{filename}`（文件必须有归属，见问题三）

**C. 不经 HTTP 暴露（保持网络层隔离，不走业务鉴权）**
- MCP `127.0.0.1:9000`：上一轮已绑回环。它**不面向浏览器**，调用方只有本机 agent 进程。
  建议本轮只做"决策记录 + 可选项"，不实施 token —— 理由见第 4 节 P4。

判据用一句话概括：**凡是"按 thread_id / filename / container 取数据"的接口都要归属校验；
凡是"按业务 id 取共享主数据"的接口只要认证。**

### 问题二：方案选型（API Key 还是 Session，前端怎么带）

| 方案 | 能解决什么 | 代价 / 风险 | 结论 |
|---|---|---|---|
| **(a) 静态 API Key**（env 配一个 `X-API-Key`） | 挡住"非本机/非授权进程"；**不解决越权** —— 所有用户共享同一个密钥，`user_id` 仍然由客户端声明，IDOR 原样存在 | 改动最小（一个 dependency）；密钥必须下发给浏览器才能被前端使用 → 密钥等于公开 | 不能作为主方案，只能作为**脚本侧的辅助通道** |
| **(b) 服务端 Session + HttpOnly Cookie** | 一次解决根因：身份由服务端签发并持有；`user_id` 从 cookie 推导，客户端无法伪造；前端不需要任何身份代码 | 需要一张 session 集合 + 签发/校验 + **必须先修 CORS**；对非浏览器调用方（评测脚本、`test_mcp`、curl）需要测试钩子 | **推荐** |
| (c) 签名 Token（JWT/HMAC）放 `Authorization` | 无状态、便于横向扩展 | token 存在 `localStorage` → XSS 可读；无法即时撤销（用户删会话后旧 token 仍有效）；引入签名密钥管理；而这个项目根本没有第二个消费端 | 不推荐（本机单前端场景下只有成本没有收益） |

选 (b) 的核心理由是**它与现有代码形状最贴合**：`sandbox_manager._user_map[user_id]`、
`_sandboxes_by_user`、`ProcurementContext(user_id)` 全都已经以 `user_id` 为键；
需要换掉的只是"`user_id` 从哪来"这一句话，而不是数据模型。

**前端怎么带（关键：几乎不用带）**

- 保持现在的**同源 `/api` + `next.config.ts` rewrite**（`api.ts:16`），浏览器自动带 cookie，
  `fetch` 默认 `credentials: "same-origin"` 即可，`api.ts` 里删掉 `USER_ID` 常量，
  `useChat.ts` 请求体不再发 `user_id`/`username`。
- **零登录 UX 的保留方式**：后端提供 `POST /api/session`（或首次请求无 cookie 时自动签发），
  在本机单用户前提下直接把当前会话认成 `user-001` 并写 cookie。这样"没有登录页"的体验不变，
  但身份归属从客户端转到服务端 —— 越权防护成立的关键不是"有登录页"，而是"客户端不能自选身份"。
  代价：这一步在本机相当于"谁能连上 8000 谁就能领一个身份"，因此它与 P0（修穿越、绑回环、CORS）
  是绑定关系，不能单独拿出来当安全成果。
- **`ChatRequest` 里的 `user_id`/`username` 怎么处理**：建议**直接从模型删掉**（前端同步改），
  而不是"保留但忽略"。理由是上一轮 resume 422 的教训反过来用：字段留着不用，
  下一个写前端的人会以为它生效。已有 `test_resume_contract.py` 的字段契约测试可以扩展成
  双向检查（后端必填 ⊆ 前端声明，且前端不得再声明身份字段）。
  `username` 只用于界面显示，改由 session 返回。

**给非浏览器调用方的口子**：可选 `X-Service-Key`（默认空 = 功能关闭），仅用于评测/运维脚本，
拿到的是显式的 `default_user` 身份。这确实是"双通道"，风险要讲清楚：一旦误配进前端就是永久后门。
约束方式：只有 `MCP_HOST`/`API_HOST` 为回环时才生效 + 每次使用打 WARNING 日志 + 一条测试断言
"浏览器可达路径不检查该头"。若你希望更保守，就完全不做，评测改为进程内调用（现状其实已经是进程内）。

### 问题三：怎么防越权（thread_id / sandbox 归属校验）

**1. 单一收口点，而不是每处写 if**

新增一个 FastAPI 依赖：`require_thread_member(thread_id) -> str`，内部就一行现有能力：
`get_conversation_user_id(thread_id)`，与 session 的 `user_id` 不符则拒绝。
`history.py` 的三个路由、`/api/chat/{thread_id}/*` 四个路由全部挂这一个依赖。

- 状态码建议 **404 而不是 403**：403 会告诉探测者"这个 thread_id 存在且属于别人"。
- 未拥有者不得泄露任何计数或标题 —— 列表接口一律以 session 用户为过滤条件（现在以入参为条件）。

**2. 归属必须在创建时原子建立**

现在 `chat.py:406-413` 是 `thread_id = request.thread_id or 生成` + 每轮 `save_conversation` 覆写。
问题：客户端可以自带任意 `thread_id`；而 `conversation` 文档不存在时 `existing_owner` 为 None，
第一个请求就"认领"了它 —— 包括**删除后重建同一 id**（见第 3 点）。
改法：`insert_one` + `thread_id` 唯一索引（或 `upsert` + `$setOnInsert`），只有"文档不存在"才写入归属，
存在且不同则拒绝；后续轮次不得再改 owner（现在的 `save_conversation` 每轮 `$set` user_id，等于可以改归属）。

**3. 删除要闭合，否则越权窗口会重新打开**

`delete_conversation` 只删三张表 → checkpoint / Store 记忆 / 沙箱文件残留，且
`get_conversation_user_id` 返回 None 后该 `thread_id` 可被他人认领（"孤儿 thread 复活"）。
建议：删除动作扩展为级联（display_messages + conversations + harness_traces + 该 thread 的
LangGraph checkpoint + 该 thread 的下载文件），并在 `conversations` 留 `deleted_at` 墓碑，
认领逻辑遇到墓碑直接拒绝。实施前需要先测 checkpoint 的实际存放位置与数量（本轮 Mongo 未启动，未测到）。

**4. 文件归属：per-user 目录 + 严格净化**

- 下载根改为 `DOWNLOAD_DIR / user_id / filename`，`user_id` 只来自 session（绝不用 `remote_path`/`filename` 推导）。
- 净化两条硬规则，缺一不可：
  `Path(filename).name == filename`（挡 `..`、`/`、`\`、`%5c` 全部形态）
  以及 `(root / filename).resolve().is_relative_to(root.resolve())`（挡符号链接与残余形态）。
  注：Windows 上仅靠 `.name` 不够 —— 本轮实测就是反斜杠形态绕过，必须两条并存。
- **把 `DOWNLOAD_DIR` 移出源码树**（如 `%LOCALAPPDATA%\erp-ai\download`）。理由纯粹是纵深防御：
  现在下载目录就在 `src/` 下，穿越到 `.env` 只要两级 `..`；移出后攻击者要多猜一层绝对路径。
- `download_sandbox_file.py` 的本地回退（`:128-147`）不能简单删 —— lifespan 注释明确说
  沙箱不可用时会回退 LocalShell，那条路径下文件本来就在宿主机。建议改为：只允许
  该用户本次会话的工作区内根（沙箱 `/workspace` 或 LocalShell 的 per-user 目录），
  其余位置直接返回错误。
- 同文件里的命令注入顺带修：`:77/83/87/173` 把 `remote_path`/`path` 直接插进 shell 字符串，
  `'` 可逃逸。改用 `shlex.quote()` 或 list-form exec。

**5. 沙箱越权读：接线到已有 ContextVar，不新建机制**

`download_sandbox_file.py:27-47` 的 `_get_docker_container()` 会返回**第一个**名字以
`erp-sandbox-` 开头的运行中容器 —— 用户 A 的一次 `download_sandbox_file` 可以读走用户 B 容器里的
`/workspace/*`。修法是把该私有函数整体替换为 `sandbox_holder.get_sandbox()`（`chat.py:116` 已经为
本次请求 `bind_sandbox(user_id)` 过），`list_sandbox_files` 同理。这条改动小、收益直接，适合放进 P1。

**6. SSRF：把"发请求"这件事收进一个函数**

- 新增唯一的出网入口（`_safe_get(url)`）：解析 DNS → 拒 `127.0.0.0/8`、`::1`、`10/8`、`172.16/12`、
  `192.168/16`、`169.254.0.0/16`（云元数据）、`0.0.0.0`；**逐跳**校验，并把
  `follow_redirects=True` 改成手动跟随（每跳重新解析校验），否则检查形同虚设。
- `install_skill` 再加一层产品判断：它实际只需要 GitHub，因此用**主机名白名单**
  （`github.com`、`codeload.github.com`、`objects.githubusercontent.com`、`raw.githubusercontent.com`）
  比通用私网黑名单更稳。代价：以后想从别处装 skill 需要显式加白名单 —— 我认为这正是该有的摩擦。
- 大小与类型上限（现在只有 `len==0` 检查）；zip 条目名未挡 `../`（zip slip），一并加。

**7. MCP 直连绕过审批（本稿不解决，只标注）**

绑回环之后仍然成立：**绕过 agent 中间件直连 9000 就不经 HITL**。任何 MCP 侧 token 都只补认证，
不补审批。真正的解法是把审批下沉到 Adapter/工具层（写操作前落一条待确认记录），
那是一个独立议题，建议下一轮单独设计。

---

## 3. 前端需要配合的改动（清单）

`frontend/src/lib/api.ts`：删 `USER_ID` 常量与 `?user_id=` 拼接；`deleteConversation`/`getMessages` 不变。
`frontend/src/hooks/useChat.ts`：请求体去掉 `user_id`/`username`；显示名改从 session 接口取。
`frontend/src/lib/types.ts`：`ChatRequest` 去掉两个字段（与后端同步，靠契约测试钉住）。
`frontend/next.config.ts`：不动（同源 rewrite 是 cookie 方案成立的前提）。
新增：`GET /api/session`（拿当前身份与显示名，供侧栏显示）；`POST /api/session`（本机自动签发）。

工作量集中在 `useChat.ts` 与后端路由装饰，前端不需要登录页；本轮我不改任何这些文件。

---

## 4. 分阶段实施顺序（每阶段独立可交付、且合上就全绿）

| 阶段 | 内容 | 为什么这个顺序 | 规模估计 |
|---|---|---|---|
| **P0** | ✅ 已完成：两条净化规则（收进 `src/agent/download_paths.py`，三个写入点与读取点共用）+ CORS 精确列表。**未做**：下载根移出源码树、per-user 子目录 —— 前者只是纵深防御，后者依赖 P1 的可信身份，混进同一个 commit 会让改动边界含糊 | 这是当时唯一已确认的"读走 API Key"通道；且不依赖任何身份机制，风险最低、可立刻合 | 后端 4 文件 + 测试 9 项 |
| **P1** | ✅ 已完成：session 签发与校验（`src/api_view/auth.py` + Mongo `auth_sessions`，只存 token 摘要）；`require_thread_member` 挂到 4 条按 thread_id 取数的路由（history 的 messages/delete + chat 的 state/history），另外 2 条 SSE 路由（stream / resume）在路由体内手动认领；`conversations.thread_id` 唯一索引 + `$setOnInsert` 认领；无主旧数据原子认领；删除级联 + 墓碑。**与设计稿的偏差**：没有删 `ChatRequest.user_id/username`，也没有改前端 —— 这两个字段现在不被信任、不参与判定，但保留在 schema 里以免旧前端一次升级就 422；真正该删的是"信它"这件事，不是字段本身 | 认证先于授权（第 0 节），且 CORS 已在 P0 修好，cookie 才安全 | 后端 6 文件 + 测试 38 项 |
| **P2** | `download_sandbox_file` / `list_sandbox_files` 改用 `get_sandbox()`；本地回退限定根；`shlex.quote` | 跨用户容器读，依赖 P1 的可信 `user_id` 才有意义 | 1 文件 + 测试 |
| **P2.5** | ✅ 已完成：身份分配策略收口 —— 废除"首访自动采纳无主会话"、旧数据一次性迁进 `local_archive` 归档桶 + 空侧栏显式认领按钮、`auth_sessions` 签发前回收过期行、前端 `page.tsx` 轮询改成"只在流结束时刷新 + 失败退避"。细节见 6.2 | 它改的是 P1 留下的**分配策略**，不是新的授权面；和 P2 混在一个提交里会让"沙箱归属"与"身份归属"两件事在回滚时拆不开 | 后端 3 源文件 + 3 测试文件；前端 8 文件（含新脚本 `check-history.mjs`） |
| **P3** | ✅ 已完成：`net_guard.safe_get` 逐跳校验 + `install_skill` GitHub 四主机白名单 + 三层体积预算 + 类型白名单 + zip-slip（签名优先、整包拒绝、回拷再判）+ 15 个插值全部 `shlex.quote`。细节、六处由测试与真机冒烟暴露的补防线/补功能与全部红绿数字见 7.5 回填表与 **7.8** | 独立于身份体系，随时可做，但优先级低于已确认的文件读 | 新模块 1 个（`net_guard.py`）+ `web_fetch.py` + `download_paths.py` 的多段变体 + 测试 **88 项**（38/28/22），全量 376 → **464** |
| **P4** | ✅ 已完成：OpenAPI 契约守卫。**口径按实测改了** —— 不声明真实不存在的 401/403，而是声明**真实的 404** + `components.securitySchemes`（`apiKey` / `in: cookie`）；识别方式是"显式清单为真相 + 依赖图/AST 交叉校验"（两条流式路由的身份在函数体里，机器识别不到）。设计、四项决策、七处反向改代码与 29 次对照见 **第 8 节** | 防回归放在功能之后，但**必须在同一轮交付**，否则一年后又是一次无声 | 新模块 1 个（`openapi_contract.py`）+ `web_main.py` 一次接线 + 测试 **48 项**，全量 464 → **512** |
| **P5** | ✅ 已完成：下载根移出源码树（`src/download` → `data/downloads/{user_id}/`，实测换根**零迁移成本**：旧根 0 个文件、历史消息 0 条含下载链接）；`/api/download` 落实 B 档归属，**目录即归属、URL 不含身份 id**；本地回退根跟着下沉（决策二）；P4 清单新增 `OWNER_PATH` 档（`security` 10→11、声明 404 6→7）。四项决策与实施记录见 **9.2 / 9.7** | 它是 P4 契约里唯一明写"待办"的公开路由，也是第 5 节决策 1（零登录依赖回环）最具体的兑现项 | `download_paths.py` + 4 个调用点 + `.gitignore` + P4 清单同步 + 新测试 **36 项**（另改写 2 个旧模块），全量 512 → **555** |
| **P6** | ✅ 已完成（决策一/二 = `7241191`，决策三 = `f76c767`）：**三条口径同日全部确认为 A**。除设计稿列的三项之外，实施时还多修了一处它没预见的缺陷 —— 仓库里那份 seccomp 档案本身缺 `arch_prctl`/`ioctl`，一挂上任何 glibc 进程都起不来（`Cannot allocate TLS block`），见 10.8.3 第 4 条。容器侧 `download_skill.py` 的处置、`curl \| bash` 教唆文本的处置、以及 `sandbox_setup.py` 那个"seccomp 传路径 + 静默回退 basic"要不要本轮一起修。**靶子已被实测更正**：`zf.extractall` 的经典路径穿越在容器 3.11.17 与宿主 3.12.9 上都逃不出目标目录，所以要清的是"无门禁出站 + 先解后验 + 静默覆盖 + 无预算"这四点 | 它是宿主 `install_skill`（P3 已加固）之外的**第二份裸实现**，而 `execute` 工具实测在册且**不在 HITL 名单**里；另外三条在跑沙箱实测**一条防护都没生效**，这直接决定"容器里执行"能不能继续当风险隔离来引用 | 预计删除 2 个文件 + 改 1 个 SKILL.md +（若修底座）`sandbox_setup.py` 两行 + 新测试 **30 ~ 60 项**，555 → **585 ~ 620** |

配套验证（每阶段都跑）：`python -m unittest discover -s src/test -t .`（P1 之后基线 304 项，
P2 之后 336 项，P2.5 之后 365 项，P3 之后 464 项，P4 之后 512 项，P5 之后 555 项，P6 之后 579 项，
10.10 之后 590 项，10.11 + 测试环境清理之后 632 项，bootstrap 收尾 + 语法冒烟之后 640 项，
**10.13（上传通道 + 宿主机后门）之后 664 项**（Docker 未跑时减去被折叠的 4 条）；口径见 10.12.4）
+ `python -m src.test.test_memory_layer`（34 项）+ `npx tsc --noEmit`；
越权与穿越用真实 HTTP 断言，不接受"只测函数返回值"的假绿 —— 上一轮 resume 422 正是因为
评测都走进程内 `Command(resume=...)` 才躲过所有测试。

---

## 5. 决策记录（用户已于 2026-10-23 确认）

1. **零登录 UX：保留**。后端在无 cookie 时自动为本机请求签发身份。这个决定明确依赖回环绑定 ——
   也就是说"谁能连上 8000 谁就能领一个身份"是被接受的取舍，前提是只有本机能连上 8000。
   因此这条与"不绑 `0.0.0.0`"是绑定关系：任何一方被以后改动，另一方立刻变成洞。
2. **多用户不是真需求**。P1 只做到"防误认领"的及格线：归属校验、认领原子化、删除闭口；
   不引入完整多租户机制（不做角色、不做配额、不做跨用户共享语义）。
3. **`citations/resolve` 定 B 档：需要认证，但不加 ownership 过滤**。业务记录（`order` / `lot`）
   按公共业务数据对待 —— Adapter 与数据集本身都不按 user 过滤，硬加归属只会让脚注随机失败。
4. **API Key：立即重置**（由用户在 DeepSeek 控制台操作；我无法代为重置凭证，也不擅自改 `.env` 里的值）。
   配套取证结论：本轮扫描 29 个提交、1324 个 git 对象（二进制精确比较）+ 全工作树，
   **这把 Key 从未进入 git 对象库，工作树里也没有第二份明文副本** —— 唯一的暴露通道就是 1.1 那条
   HTTP 读取路径，已随 P0 关闭。重置之后请把新值只写进 `.env`（该文件 gitignored 且从未被跟踪），
   不要贴进聊天、issue 或提交信息。
   仍未做的一层保险：把 API Key 从"源码树同级"挪走。P0 之后穿越读不到东西了，这条属于纵深防御，
   留待下一轮与 auth 一起考虑。

## 6. 实施状态

| 阶段 | 状态 | 提交 |
|---|---|---|
| P0 路径穿越双保险 + CORS 精确化 | **已完成**（含 9 项 HTTP 级测试，全量 266 项 + 记忆层 34 项通过） | `1a449a9` |
| P1 session + 归属收口（及格线版） | **已完成**（新增 38 项测试：数据层 18 + HTTP 层 20；全量 304 项 + 记忆层 34 项通过） | 本次提交，与 P0 分开 |
| P2 沙箱归属接线（`get_sandbox()` 取代扫容器）+ 本地回退限定根 + `shlex.quote` | **已完成**（新增 25 项测试；全量 336 项 + 记忆层 34 项通过；另在真容器上做过 before/after 对照，见 6.1） | 本次提交，与 P0/P1 分开 |
| P2.5 身份分配收口（废自动抢占 + 本机归档显式认领 + 签发前回收过期行 + 前端轮询收口） | **已完成**（新增 29 项：`test_identity_allocation` 28 + `test_thread_ownership` 1；全量 365 项 + 记忆层 34 项 + 前端 `check:history` 45 项通过；真浏览器与 curl 双路复验，见 6.2） | `6f55883`（后端）+ `be79425`（前端），与 P0/P1/P2 分开 |
| P3 SSRF（`safe_get` 逐跳校验 + GitHub 主机白名单 + 三层体积预算 + 类型白名单 + zip slip + `shlex.quote`） | **已完成**（新增 88 项：`test_ssrf_net_guard` 38 + `test_archive_defense` 28 + `test_skill_command_quoting` 22；全量 **464** 项 + 记忆层 34 项通过；33 次反向对照（7.5 回填表 32 行，其中 B8 一行是两条）全数有归属，见 7.5 回填表；六处由测试与真机冒烟暴露的补防线/补功能见 7.8） | `2821d54`；分支 bug 单列在 `c0ebe01` |
| P4 契约守卫（**口径改为声明真实的 404 + `in: cookie` 的 securityScheme**，不是 401/403；显式清单为真相、依赖图/AST 交叉校验） | **已完成**（新增 48 项：正向 28 + 进程内反向对照 20；全量 **512** 项通过；另做 9 轮**落盘**反向对照（改真文件→跑守卫→按字节还原），每轮红 1–11 条且逐条能指认是哪道防线；`TestClient` 实测 `/openapi.json` 带 1 个 scheme、10 条 security、6 条 404；七处由测试与对照暴露、反过来改代码/改测试的问题见 8.3） | 本次提交，与 P0/P1/P2/P2.5/P3 分开 |
| 部署边界：`erp-mongodb` 端口映射 | **已改**：`127.0.0.1:27017:27017`，`netstat` 复核只剩 IPv4 回环；数据在命名卷 `erp-mongo-data` 里，重建只动容器（见 1.7） | 本次环境操作 |
| 部署边界：前端 dev server 监听地址 | **已改**：`npm run dev` 现在是 `next dev -H 127.0.0.1`。此前 `next dev` 不带 `-H` 时监听 `0.0.0.0:3000`，同网段设备可经同源 rewrite 打到 `127.0.0.1:8000` 的 `/api/*` 并**领到一个身份**（第 5 节第 1 条的前提被架空）。改完 `netstat` 只剩 `127.0.0.1:3000`，localhost 与 127.0.0.1 两条访问均 200 | `npm run dev` 脚本 |

P1 需要的那个"删除不彻底"残留量**已补测完成**（方法见 1.4，
结论：每个被删会话残留 100 条文档，且分布在另一个库 `checkpointing_db`）。

P1 的关键语义不只是在假集合上过测试：本轮另起了 `erp-mongodb`，用 `zz-p1-*` 探针在**真实 Mongo**
上复验 20 项并全部通过 —— `$setOnInsert` 在已存在文档上确实不写 owner、
`$in: [None, …]` 确实同时匹配"字段缺失"和占位值、`thread_id` 唯一索引确实以
`DuplicateKeyError` 挡住重复插入、删除级联确实跨到 `checkpointing_db` 清掉 32+67 条且残留归零。
真实数据里 9 条会话有 7 条带占位 owner（当时会被首个访问者认领；P2.5 之后改为归档 + 显式认领），另外 2 条
（`t-grader-fix-001` / `t-grader-write-001`，owner 是 `review_probe_user` / `write_probe_user`）
是早先评测探针留下的，**非真实用户数据** —— 要清要留是数据决定，不是代码决定。
P2.5 的处置决定是**原样保留、只在文档标注**（理由与归属分布见 6.2）。
探针结束后已把被认领行逐条还原、集合计数回基线（9/8/8/11/2 与 401/816），`erp-mongodb` 停用。

**~~仍未验证的一件事~~ —— 2026-10-24 已在真浏览器里关闭**：cookie 经 `next.config.ts` 的 rewrite
能否原样回到浏览器。判据不是"看到了 `Set-Cookie`"（fetch 读不到这个响应头，HttpOnly 更是），
而是**对照组**：同一个页面上带 cookie 的 `GET /api/history` 返回 7 条、`credentials:'omit'` 返回 0 条；
`GET /api/messages/<已归属>` 200、`omit` 时 404。`POST /api/chat/stream` 也是 200 + `text/event-stream`，
且它认领的新会话与那 7 条同属一个身份 —— 说明"SSE 路由必须自己贴 cookie"这条非常规写法
（`Response.set_cookie` 在依赖里对返回 `StreamingResponse` 的路由会被 FastAPI 丢弃）在真实链路上成立。
归属过滤的删除也在浏览器里点过：级联返回 checkpoints / writes 若干、事后残留 0、墓碑写入。

**这次验证顺带暴露的一件事（已挂待办，不在 P2 前动 → 已于 P2.5 收口，见 6.2）**：零登录自动签发 + "首个访问者采纳未认领会话"
这两条合起来，会让**同一台机器上的每一次探测都领一个新身份**。实测样本：一个页面加载 + 两次手工
`fetch` 在 18 秒内签出 3 个身份，其中先到的那个把 7 条历史会话整体采纳走了，后到的两个看到空侧栏。
后果不是越权（别人拿不到你的会话，占位 owner 只会被采纳一次），而是**归属不稳定 + `auth_sessions`
只增不减**：清掉 session 行之后，浏览器仍持有旧 token，下一个请求又签一个新身份并重新采纳，
于是"还原本机历史归属"这个动作会反复被打断。收口方向要动的是分配策略本身（例如只在
`conversations` 里存在占位行时采纳一次、或给空侧栏一个显式的"这是新身份"提示），
牵扯 UX，需要单独讨论 —— 不要和 P2 混在一个提交里。

### 6.1 P2 实施记录（2026-10-24）

改了四个点，测试 25 项（`src/test/test_sandbox_ownership.py`），全量 336 项 + 记忆层 34 项绿。

**1. 归属：`_get_docker_container()` 整体删除**。旧写法在默认容器取不到时
`client.containers.list()` 遍历**任意**运行中的 `erp-sandbox-*` 并从中取文件 ——
A 用户的一次 `download_sandbox_file` 能把 B 用户容器里的报表做成 A 的下载链接。
现在只有 `_current_sandbox()`：取不到就失败。测试把 `docker.from_env` 换成会抛
`AssertionError` 的 Mock，并用 AST 断言模块里不再出现 `containers` / `docker` import
（按文本 grep 会被成因说明里的引文误判，注释不该让测试变红）。

**2. 与设计第 5 条的一处偏离**：设计写的是"改用 `sandbox_holder.get_sandbox()`"，
实现是 `get_sandbox(get_current_user_id())` —— **显式传 user_id**。因为
`get_sandbox()` 的默认参数在 ContextVar 为空时回落到 `default_user` 的注册项，
那只是把跨租户读的方向换了个入口：没有沙箱的用户会读到平台默认沙箱的文件。
另有专门一项测这个回落不成立。

**3. 本地回退钉根**：`safe_local_source()` 与 `safe_child()` 并列，管"从宿主机读"这一侧
（`safe_child` 管"往下载目录写"）。相对路径按回退根解释、`resolve()` 后必须仍在根内、
必须是普通文件，三条缺一不可。默认根就是 `DOWNLOAD_DIR`，运维可用 `ERP_LOCAL_FALLBACK_DIR` 覆盖。
（**P5 起这句的默认值变了**：回退根跟着身份下沉为 `user_download_root(uid)`，显式覆盖仍生效 ——
不沉就等于把 P2 这条防线变成跨用户读取面，见 9.2 决策二与 9.7。）

这里与设计第 4 条有一处**偏离并已核对**：设计建议回退根取"该用户本次会话的工作区根"，
实现取的是下载根。理由是 LocalShell 回退那条路（`main_agent.py:273-275`）在
`set_sandbox(None, user_id)` 时已经把注册项清掉，工具拿不到 LocalShell 对象；
而宿主机上唯一合法的产物来源是 `document_generator` 写进 `LOCAL_DOWNLOAD_DIR` 的文件
（`chart_generator` 无沙箱直接报错，见其第 8 行与 `:253`）。所以钉在下载根
覆盖全部合法来源、且不含任何其他目录。设计第 4 条的 **per-user 子目录**
（`DOWNLOAD_DIR / user_id / filename`）本轮**没做**：它要同时改 `/api/download` 路由与
三个写入点，属独立一刀，留在待办。（**后续**：这一刀落在 P5，见 9.7；当时"整根够用"的前提是
根还扁平，per-user 之后回退根必须跟着下沉，见 9.2 决策二。）

**4. 沙箱读失败不再降级成宿主机读**（旧实现是同一条 `except` 顺着往下走，
等于把一次容器内失败变成一次宿主机路径探测）。这条有单独测试：回退根里真放一个
同名文件，沙箱 `read_file_bytes` 抛错后断言下载目录里没出现它。

**5. `read_file_bytes` 从 base64-over-shell 换成 `get_archive` tar 流**（与写侧
`put_archive` 对称）。这超出设计第 4 条"命令注入顺带修"的范围，因为实测发现截断
和注入是**两个不同的问题**：`execute()` 把输出截在 100_000 字符，base64 体积是原文 4/3。
真实容器上的 before/after 对照（同一个 `erp-sandbox-warm-*`、同一个 230400B 靶子）：

| 写法 | 结果 |
|---|---|
| 旧 `execute("base64 '<path>'")` | `exit=0`、`truncated=True`、输出 100023 字符 → `b64decode` 抛 `Invalid base64-encoded string: number of data characters (98717) cannot be 1 more than a multiple of 4` |
| 新 `get_archive` | 230400B 取回，字节一致 |

一个需要更正的说法：截断点是**响亮失败**而不是"静默给出坏文件"—— 100000 字符处切下去，
去掉换行固定剩 98717 个数据字符（≡1 mod 4），`b64decode` 稳定抛错。旧结论"约 73KB 以上的
图表 PNG 下载不了"成立，"静默坏文件"不成立，注释与测试说明都按实测改过。

**反向对照**（否则测试只是给现状拍照）：运行时把四处守卫逐个退回旧写法，对应测试都变红 ——
`read_file` 去引号 → 18 failures；`_current_sandbox` 退回 `get_sandbox()` → 6 failures；
本地回退退回"存在就 copy" → 2 failures；`read_file_bytes` 退回 base64 → 1 failure + 2 errors。
真容器另验一次含单引号的文件名：`read_file` 读回 `'abc'`，`/tmp/ZZ_PWNED` 未被创建。
Live 工具级验证：用户 A 经 `SandboxBackendProxy` 取到 230400B 并落盘一致，
用户 B（无沙箱）返回"文件下载失败"且下载目录里没有他的文件 ——
第一次跑这里打印过"是否降级: True"，那是 A 那一步留下的同名文件，
删干净重跑后为 `False`，属探针写法问题，不是代码问题。

**P2 未解决、已记为待办的相邻问题**：
- `web_fetch.py` 里有 7 处 `f"… '{path}' …"` 形态的直接插值（`:200/:205/:251/:257/:266/:280/:633`，
  `cat` / `test -f` / `find` / `stat` / `pip install -r`），其中 `path` 来自容器内 `find` 的输出
  或用户可影响的 skill 目录名。这些是**直接调 `sandbox.execute()`**，绕过了本轮已引号化的
  `read_file` / `list_dir`，所以 `shlex.quote` 那层保护对它们不生效。修法与本轮同源，
  但涉及 7 个点的取舍与 `install_skill` 的 P3 改造重叠，留作 P3 一并处理。
  → **P3 取证后更正**：AST 重测实际是 **14 处调用 / 15 个插值项**，且其中只有 `:257` 与 `:279`
  攻击者可达；完整清单与测法见 **7.5**，本条保留原计数只为说明"当初为什么低估了覆盖面"。
- `read_file`（文本）走 `cat`，`execute()` 的 100_000 字符截断在这里是**静默的**：
  `ExecuteResponse.truncated` 置位但 `read_file` 没检查。与本轮修的二进制路径是同一类
  尺寸问题，但改法涉及调用方对短内容的容忍度，没顺手动。
- `python_exec` / `go_exec` / `node_exec`（`:329-342`）把源码先 `write_file` 到固定
  临时路径再跑固定命令 —— 入参是**待执行代码**本身，没有"路径注入"可谈，也不该
  对它们做 `;`/`|` 之类的通用危险字符拒绝（合法代码里就有这些字符）。本轮没动，
  记在这里是为了下一轮别把它们当漏洞改。

### 6.2 P2.5 实施记录（2026-10-24）：身份分配策略收口

收口的是第 6 节末那条"已挂待办"：**零登录自动签发 + 首个访问者自动采纳无主会话**这两件事叠在一起，
让本机历史上任何一次不带 cookie 的请求都能把整台机器的对话记录认领走。P1 挡住了"别人看你的会话"，
但没挡住"你自己被换掉"。

**两次实测复现（不是推演）**：

| 时间 | 发生了什么 |
|---|---|
| 10:51:19 | 一次页面加载在 **86ms 内签出两个身份**（`u_75ae25e34e38` @ .270、`u_60b2224c2727` @ .356；第二次调用推测是 dev 下 StrictMode 双跑 effect），先到的那个把 7 条占位会话整体采纳走；10:51:37 一次手工 `fetch` 又签出第三个 `u_558a9e6cbbfd`，看到的是空侧栏 |
| 11:06:25 | **单个**无 cookie 请求 → 新身份 `u_93543cbff01a` 再次把 7 条占位会话整体采纳走，事后按 uid 逐条还原 |

后果不是越权（外人拿不到），而是**归属不稳定 + `auth_sessions` 只增不减**：每次还原归属都等于
给下一次抢占清空靶子。附带发现的第二个问题是前端：`page.tsx` 把每次渲染都新建的 `history` 对象放进
effect 依赖，且命中分支没写回 `wasStreaming.current`，条件恒真 → 自我维持的 **1 请求/秒**轮询
（实测 10 次/10 秒），每一发都可能再领一个身份。

**用户已确认的三条决策**：

1. 认领方式 = **空侧栏时给一个显式「认领本机旧会话」按钮**。明确否掉了两个替代方案：
   "首个无 cookie 请求直接拿走设备历史"（等于回到 P1 之前），以及"只留 CLI/token 通道归档"
   （零登录 UX 下没人能按）。
2. `auth_sessions` 膨胀 = **本轮就修**：签发前顺手删掉 `last_seen_at` 早于 cookie TTL 的行，
   并给 `last_seen_at` 建索引。
3. 探针会话 `t-grader-fix-001` / `t-grader-write-001` = **原样保留，只在文档里标注「非真实用户数据」**，
   不做真删。理由：真删级联要写 `thread_id`，写错一个就不可逆；而它们既不参与任何测试断言，
   也不属于任何可登录身份。

**后端改了四处**（`6f55883`，与 P0/P1/P2 分属不同提交）：

- `ADOPTED_LEGACY` 这个返回值**整个删掉**（有测试专门断言符号不再存在），
  `claim_conversation` 只剩 `$setOnInsert` 原子插入 + "读到别人名下就 CONFLICT"；
  列表接口 `get_conversations` 退化成一句 `find({"user_id": user_id})` —— 不再有任何扫描会写 owner。
  认领词表收为 `CLAIM_OK = {CLAIMED_NEW, ALREADY_OWNER}`。
- 旧数据一次性迁移：`archive_legacy_conversations()` 只碰 `LEGACY_OWNERS = ("default_user", "user-001")`
  和 **缺失 owner** 两类，把它们挂到 `LOCAL_ARCHIVE_OWNER = "local_archive"` 名下并写 `archived_at`。
  这个桶不是可登录身份（没有 session 行、也没法领），任何新身份看到的都是空侧栏。
  迁移在 `_ensure_resources` 与两条归档路由里各调一次且自带幂等标志 —— 因为 history 路由根本不经过
  `_ensure_resources`（这一点是踩出来的：最初路由里写的是 `initialize()`，测试把私有方法 mock 掉之后
  迁移静默不跑，`available` 永远回 0）。
- 显式认领：`claim_archive_conversations(user_id)` 过滤条件写死 `user_id == LOCAL_ARCHIVE_OWNER`，
  所以转账天然 **once-per-doc**、自清空；空串和 `local_archive` 自己被拒绝。配套
  `GET /api/history/archive`（**只回数不给内容**，GET 永不改归属）与 `POST /api/history/archive/claim`。
- 过期回收：`purge_expired_auth_sessions()` 在 `resolve_identity` 铸造新身份**之前**执行，
  TTL 与 cookie `Max-Age` 同源（`AUTH_SESSION_TTL_SECONDS`，有测试钉住两者相等），
  比较的是 ISO 字符串的字典序 —— 与写入时用的 `datetime.now().isoformat()` 同格式才成立。

**前端改了四处**（`be79425`，8 个文件；另两处是新增的验证脚本 `check-history.mjs` 与它的 npm 入口）：
刷新策略抽成可测的纯模块 `src/lib/historyPolicy.ts`
（`shouldRefreshAfterStream(prev, cur)` 只在 true→false 那条边为真，失败才退避 3s→6s→…封顶 30s、
上限 6 次）；`page.tsx` 的 effect 只依赖 `chat.streaming` 与 `history.refresh`，
并**在 early return 之前**写回 `wasStreaming.current`；`useHistory` 只在 `data.length === 0` 时才去问
归档数量，成功即清零失败计数并取消挂起的定时器；侧栏空态卡片（`HistoryList` / `Sidebar`）
在 `archiveAvailable > 0` 时显示「认领为本机历史」，点击 → POST → 重新拉列表 → 卡片消失。

**验证（数字都是实跑）**：

- 离线基线 336 → **365** OK（`test_identity_allocation` 新增 28 项 + `test_thread_ownership` 净增 1 项），
  记忆层 34 项单独跑亦绿；前端 `check:history` **45** 项、`check:stream-error` 21、`check:citations` 17，
  `tsc --noEmit` 干净。
- **反向对照六次，逐个拆守卫**：把采纳扫描塞回列表接口 → 10 红；把抢占分支塞回 `claim_conversation` →
  5 红；去掉签发前的回收 → 1 红；去掉路由里的迁移保证 → 3 红；`page.tsx` 的 effect 改回旧写法 → 4 红；
  重试改回无条件 3 秒 → 3 红。全部还原后重跑全绿。
- 真 Mongo 语义在独立库 `erp_agent_p25_probe` 上复验后删库（`erp_agent` 计数全程 9 未变）：
  `$in: [None, …]` 同时匹配缺失字段、`update_many` 的 `modified_count`、ISO 字符串 `$lt`、
  `last_seen_at` 与 `thread_id` 两个索引都确认成立。
  探针脚本用 Motor 的 `db.drop_database()` 会抛 `TypeError: MotorCollection object is not callable`
  （Motor 把它当子集合属性），`AsyncIOMotorClient` 上也没有 `drop_database`，清场必须用同步 `MongoClient`。
- 真浏览器：改造后页面空闲只发 **2 次** `/api/history` 然后归零（原来是 ~1 次/秒）；
  认领卡片显示 7，点一次 → POST 200 → 侧栏 7 条、卡片消失；
  DB 审计链是 `archived_at 13:13:16` → `claimed_at 13:14:29`，归属身份 `u_4234d291e643`。
- 陌生人视角（curl 不带 cookie）：历史为空、读他人 thread 的消息/状态都 404、`available: 0`、
  `claimed: 0` —— 没有任何继承路径。
- 环境收尾：`auth_sessions` 从 5 行（1 个浏览器身份 + 4 个 curl 身份）清到 1 行，
  索引为 `_id_` + `last_seen_at_1`；最终 owner 分布 `{u_4234d291e643: 7, review_probe_user: 1, write_probe_user: 1}`，
  `local_archive` 剩余 0，`conversations` 总数仍是 9。两个 `*_probe_user` 就是上面标注保留的评测探针，
  **非真实用户数据**，也不在任何可登录身份名下。

**P2.5 引入的新取舍（必须知道）**：归属现在完全绑在浏览器那个 `erp_sid` cookie 上。
清 cookie、或把那行 session 删掉，7 条会话就属于一个**再也进不去的身份** —— 归档桶已经空了，
按钮不会再出现，**没有自愈路径**。恢复只能手工改库，例如：

```bash
docker exec erp-mongodb mongosh --quiet --eval '
  db.getSiblingDB("erp_agent").conversations.updateMany(
    {user_id: "u_4234d291e643"},
    {$set: {user_id: "<新身份>", reclaimed_at: (new Date()).toISOString()}})'
```

（先在新浏览器里发一次请求拿到新身份，再执行；`mongosh` 在容器内可用，上面这条已实测连通。）
这是"零登录 + 不做多用户"两条决策叠加后的必然代价，不是回归缺陷 —— 但如果以后要上真账号体系，
这里就是第一个要拆的地方。

**P2.5 未做、留在待办的相邻项**：

- ~~每用户下载子目录（`DOWNLOAD_DIR / user_id / filename`）仍未做，与 P0/P2 同源的那条待办一样挂着。~~
  → **已由 P5 收口**（`data/downloads/{user_id}/`，见 9.7）。
- `t-grader-*` 两条探针的处置只到"文档标注"层，数据本身没动（按用户决策）。
- 浏览器身份的备份/迁移（换机器、换浏览器 = 换身份）没有任何机制，属多用户需求，明确不在及格线内。

---

## 7. P3 SSRF 设计稿（2026-10-24 定稿，**同日已实施**，实施记录见 7.8）

范围就是用户指定的四点：`_safe_get` 的逐跳重定向校验、响应体积上限与类型白名单、解压时的 zip-slip 防护、
以及 `web_fetch.py` 那批 f-string 直接插值改 `shlex.quote` 及其测法。
**7.0–7.7 是取证与方案阶段写的，当时没有改动任何 `src/` 文件**；全部数字来自本轮实测，探针脚本在 `.tmp/`（gitignored）。
与前面各节同一规矩：不保留可直接复制的攻击请求串，具体形态在实施时以仓库内 canary 固化进测试文件。
实施之后 7.5 第 4 条的"反向对照应红几条"已按实测回填（那一小节是本轮唯一被改动原文的地方）。

### 7.0 威胁模型：这一条跨过了前三轮建立的边界

P0/P1/P2 的全部前提是"只有本机能连上 8000/9000/27017"。`web_fetch` 与 `install_skill` 是**宿主进程里的
Python 代码主动发 HTTP 请求**，于是它们成了那个前提的旁路：不需要能连进回环，只要让 Agent 去抓一个 URL，
请求就从回环**内侧**发出去了。

| 入口 | 代码位置 | 能做什么 |
|---|---|---|
| `web_fetch` | `web_fetch.py:43-90` | GET 语义的读通道，响应文本直接进 LLM 上下文 |
| `install_skill` | `web_fetch.py:365-545` | 读 + **解压 + 往沙箱和宿主 skill 目录落盘 + 容器内 pip install** |

威胁来源不必是恶意用户 —— **一段被投毒的网页内容或一条提示注入就够了**。

需要如实记录的现状收益（这是本轮实测的结论，也决定了 P3 的优先级排序）：宿主进程直连
`http://127.0.0.1:8000/openapi.json` 返回 **200 / 9101B / 13 条路由**，即读通道确实打通；
但 P0 之后穿越形态取不到文件（`/api/download/nope.txt` 与编码穿越都回 404 `{"detail":"文件不存在"}`），
P1/P2.5 之后私有路由要 cookie，而宿主进程发出的请求**不带 cookie** → 只会新签一个看到空侧栏的身份；
MCP 侧 GET 原语打不到写操作（`GET :9000/` → 404 9B、`GET :9000/sse` → ReadTimeout 3.71s、
`POST /messages` 无有效 session → 400）。所以**今天**这条 SSRF 拿走的是：公共/元信息数据、
一次准确的内网端口探测（见 7.2 的时序数字），以及一条"以后任何未鉴权路由一出现就被继承"的现成通道。
按"改绑不等于鉴权"的既有判断，这条要在鉴权面继续扩大之前关掉。

### 7.1 现状：五道检查一道都没有（实测）

| 应有的检查 | 当前代码 | 实测行为 |
|---|---|---|
| 地址范围 | `:395` 只判 `startswith(("http://","https://"))`，全仓 `grep ipaddress / is_private / 169.254` = **0 命中** | 直连本机 8000 拿到 200 与 13 条路由 |
| 重定向 | `:64`、`:414` 都是 `follow_redirects=True` | 两级 302 绕回内网**成功**：最终 200、`response.history` 长度 2 |
| 体积 | 无上限，且 `Content-Length` 从未被读 | chunked 无长度响应实测 **73MB/s**，`timeout=4` 不触发（httpx 是**单次操作**超时），60s 约 **4406MB**；非流式取 60MB → 进程 RSS **+60.5MB** |
| 类型 | 无白名单；`_is_archive`（`:584-608`）把 `application/octet-stream` 也算压缩包 | 实测 `_is_archive(url, "application/octet-stream") == True`；一份 shell 脚本文本经 `web_fetch` 原样进上下文 |
| 解压路径 | `_extract_archive_to_memory`（`:99-144`）对成员名**不过滤 `..`**；`:273` 的 `if '..' in f` 检查的是**已落盘之后**的 skill 目录 listing | 见 7.4：逃逸发生在那句检查之前，listing 根本看不到逃逸出去的文件 |

一处必须写下的**自我更正**：6.1 结尾记的是"7 处直接插值"。用 AST 重测，`web_fetch.py` 里
`sandbox.execute(f"…")` 共 **14 处调用、15 个插值项，`shlex.quote` 使用次数为 0**（清单见 7.5）。
其中真正攻击者可达的只有 **2 个通道**，其余属纵深防御 —— 所以"7 处"这个数既低估了覆盖面、
又高估了危险性，两个方向都会误导下一轮，以 AST 实测为准。

另有一处与本轮顺带发现的功能 bug（不属安全面，但会误导测试）：`_normalize_github_url` 的正则
`:552-555` 写成 `(?:/tree/([^/]+)(/.+))?`，**分支组要求后面必须再跟 `/.+`**，
于是仓库页 `/tree/dev` 实测被静默改写成 `refs/heads/main.zip` —— 用户指定的分支丢了。
同时该函数不能用来混淆主机：`https://github.com.evil.com/p/q` 与
`https://github.com@evil.com/p/q` 都**不匹配**、原样返回（host 可控性实测为否）。
而"原样返回"正是重点：**任何非 GitHub 的 URL 都能直接进 `install_skill`**，来源完全不限。

### 7.2 设计一：`_safe_get` —— 逐跳校验，而不是只校验第一个 URL

（命名说明：用户口径里的 `_safe_get` 在本设计里拆成模块级公开函数 `safe_get` + `assert_public_target`，
因为守卫要跨模块复用、不该是 `web_fetch.py` 的私有函数；语义与要求的是同一个。）

**收口位置**：新模块 `src/agent/net_guard.py`，与 P0 的 `src/agent/download_paths.py` 同构
（规则只写一处，调用点只能经它取地址）。公开两个函数：

- `assert_public_target(url) -> None`：解析 + 判定，不合格抛 `SsrfBlocked`；
- `safe_get(url, *, max_bytes, allowed_content_types, deadline, max_redirects=3)`：
  `web_fetch` 与 `install_skill` 唯一的出口，两个调用点（`:62`、`:412`）都换成它，
  原样保留 `httpx.get` 等于把守卫留在调用点上——那正是 P0/P2 反复出现的"机制已有、调用点没用"。

**关键取舍：`follow_redirects=False` + 自己跳。** httpx 的 `follow_redirects=True` 无法逐跳插钩子，
而 7.1 已实测两级 302 在当前写法下可以绕回内网。自己跳的代价是要处理 `Location`，
收益是每一跳都过一次 `assert_public_target`。本仓库已有先例可依：`jev_router.py:102/109` 就是
`follow_redirects=False, trust_env=False`。

`assert_public_target` 的判定口径（建议，附实测依据）：

1. 取 `url` 的 host，走 `socket.getaddrinfo` 拿**全部** A/AAAA 记录，**每一个** IP 都必须过
   `ipaddress.ip_address(x).is_global`；
2. 判定用"白名单式"的 `is_global`，不要列几个网段了事 —— 黑名单容易漏
   `::1`、`fc00::/7`、`100.64.0.0/10`（CGNAT）、`169.254.169.254`（云元数据）；
3. 端口只允许 80/443（等价于"不许指定端口"）。依据：本轮实测回环上三个服务分别落在 27017/9000/8000，
   允许任意端口等于送一个内网扫描器 —— 实测**开放端口约 0.7s 返回、关闭端口 `ConnectTimeout` 2.71s**，
   时序差异足以区分；且 `27017` 直接回 HTTP 200（"trying to access MongoDB over HTTP"）。
4. `httpx` 侧同时设 `trust_env=False`（本机代理环境变量当前为空，写上防部署环境变化）。

跳数与耗时上限：实测合法路径 `codeload.github.com/…/refs/heads/main.zip` 是 **1 跳 200**，
所以 3 跳足够；httpx 默认上限 20，实测自我指向的 `/loop` 在 **0.74s 内**抛 `TooManyRedirects`，
即不设上限时"重定向环"是一种廉价的耗时消耗。总耗时必须自己算 deadline：
`timeout=30` 这类 per-operation 超时在慢速/流式响应下不生效（7.1 的 73MB/s 就是这么来的）。

**DNS rebinding / TOCTOU 的诚实说明**：`getaddrinfo` 判定与实际连接是两次解析，理论上可被
"第一次给公网 IP、第二次给 127.0.0.1"绕过。彻底做法是解析后锁 IP（自定义 transport + 改写 Host 头），
成本高且需实测 httpx 行为。本机交付场景建议**先不做**，只把 `127.0.0.1`/`localhost` 这类
字面量 host 直接拒掉（挡住绝大多数误用与脚本级攻击），并把残余风险记录在本节。这是需要用户确认的决策之一（7.7）。

**白名单分档（需要决策）**：`web_fetch` 是通用网页抓取工具，收紧成"只许 GitHub"会砍掉功能。
建议两档：
- `web_fetch`：走"通用拒内网/拒元数据/拒非标端口"，功能不变；
- `install_skill`：再加一层**主机白名单** `github.com / codeload.github.com / objects.githubusercontent.com /
  raw.githubusercontent.com`。
  实测本机网络条件下：`codeload.github.com` 可达（1 跳 200、`application/zip`、9046B），
  而 `github.com` **ConnectTimeout 12.7s**、`raw.githubusercontent.com` **WinError 10054**。
  这条直接决定两件事：白名单必须含 `codeload`（否则唯一可用的安装路径被自己挡死），
  以及 e2e 测试**不能**依赖 `github.com` 仓库页改写形态，只能打 `codeload` 或直接注入字节。

### 7.3 设计二：体积上限 + 类型白名单（防 OOM 与恶意文件）

三层预算，缺一不可（实测每层单独都能被绕过）：

| 层 | 做法 | 为什么必须单独存在（实测依据） |
|---|---|---|
| 传输层 | `client.stream` + `iter_bytes` 累计计数，超 `max_bytes` 立即中断 | 非流式 `httpx.get` 拿到 60MB 时 RSS 已 **+60.5MB**；改流式 + 5MB 上限后实测只读 5MB 就断，RSS 不再涨。**Content-Length 存在也不够**：GitHub 那条 zip 的 `Content-Length` 实测为 `None` |
| 解压前 | `zipfile.infolist()` 的 `file_size` 求和 + 压缩比检查，超预算**不开始解压** | 实测 102190B → 100MB，压缩比 **1026:1**；`infolist()` 读的是中央目录，判定成本几乎为零。现在的 `:285` 那句"单文件 >10MB 才拒绝"发生在**整包已下载并解压之后**，防不住任何东西 |
| 落盘层 | 单文件上限 + 总量上限 + 成员数上限 | 合法基线实测：`src/skills` 全仓 **17 个文件 / 45077B**，最大源码文件 **3264B**（5079B 那个是 `__pycache__`）。有 4 个数量级的余量，预算可以放心收紧 |

建议取值（供确认，不是结论）：`web_fetch` 传输 4MB（返回上限才 8026 字符；实测当前写法为拿 8026 字符下了
**8.4MB**，浪费约 1100 倍）；`install_skill` 传输 20MB、解压后总量 50MB、单文件 5MB、成员数 ≤ 200、
压缩比 > 100 拒。

类型白名单：

- `web_fetch` 只接受 `text/*`、`application/json`、`application/xml` 及 `*+json` / `*+xml`；
  其余类型**拒绝返回**，而不是截断后照发 —— 现在 `response.text` 会把非文本响应原样吐进上下文（实测）。
- `install_skill` 只接受显式压缩类型；**`application/octet-stream` 不再自动算压缩包**
  （改为"仅当 URL 路径以显式压缩扩展名结尾时才算"）。实测该改动不误杀合法路径：
  GitHub 的 zip 回的是 `application/zip`，不是 `octet-stream`。
- 白名单之外再加 **magic bytes** 校验（zip 的 `PK\x03\x04`）：Content-Type 是服务器可伪造的，
  而解压器和落盘逻辑看的是字节。

明确不夸大的一点：类型白名单**不改变**"包内 `requirements.txt` 会在容器被 pip 安装"这个信任面 ——
那是"在容器里执行攻击者指定的依赖集 = 容器内任意代码执行"（1.6 的更正结论仍然成立，宿主机不受影响）。
P3 能收紧的是**谁能把包装进来**（主机白名单 + 逐跳校验），不是容器内的执行模型。
这一条要不要额外加"装依赖前需显式确认"，列进 7.7 决策。

### 7.4 设计三：zip-slip 防护

实测链条（真容器，`python:3.11-slim`）：

| 步骤 | 结果 |
|---|---|
| 构造成员名含"跳若干级 + 文件名"的 zip，过 `_extract_archive_to_memory` | 结果字典的**键里就有**那个 `../../../../tmp/…` 形态，未经任何过滤 |
| 用该键经 `sandbox.write_file` 落盘（即 `:468` 那句话） | 文件**真的落在 `/tmp/`**（root，8B） |
| 再看 skill 目录的 listing | **没有它** —— 说明 `:273` 那句 `if '..' in f` 检查的是逃逸**之后**的目录，天然看不到逃逸 |
| 容器根挂载 | `rw`；`/usr/local/lib/python3.11/site-packages` 可写（`exit=0`） |

所以爆炸半径 = **该用户沙箱内任意写**，配合下一次 `python_exec` 的导入路径就是容器内执行。
宿主侧还有**第二个落点**：`_install_from_sandbox_to_host`（`:293-319`）里 `target = host_skill_dir / rel`（`:308`），
同一个 `rel` 到这里仍未再校验，而 `files` 列表来自容器内 `find` 的输出 —— 回拷阶段可写源码树。

设计（与 P0 同一套规则，不新写一套）：

1. 净化函数收进 `download_paths.py`，新增 `safe_nested_child(name, root)`
   （现有 `safe_child` 只接受单段，归档成员天然多段）。规则四条，缺一不可：
   拒绝对路径与盘符；**拒绝反斜杠形态**（P0 已实测 Windows 上只靠 `Path(name).name` 会被路由放过去）；
   逐段拒绝 `..`；`resolve()` 后必须 `is_relative_to(root)`。
2. 判定必须发生在 **`_extract_archive_to_memory` 返回之前**（即"键就是干净的"），
   而不是等落盘或 listing —— 上面实测的失败正是顺序错了。
3. 归档类型层面同时拒绝非普通文件成员：tar 的 `issym() / islnk() / isblk() / ischr() / isfifo()`
   （zip 的外部属性不可信，故 zip 侧靠路径净化 + 落盘后不复用 listing 作可信来源）。
4. `rel_path = parts[1]`（`:120`、`:133`）这种"剥掉顶层目录"的写法隐含"只有一个顶层目录"的假设，
   改为**先校验再剥**，剥完再校验一次（防 `..` 藏在被剥掉的那段之外）。
5. 校验失败的处置与 P0 一致：**整包拒绝**，不做"跳过坏成员继续装"。
   理由同 P0 的 404 决策 —— 部分接受会让接口变成"哪种写法能过"的探测器。

### 7.5 设计四：那批 f-string 插值改 `shlex.quote`，以及怎么证明它防住了

**先给完整清单**（AST 实测，非人工数）：`sandbox.execute` 首参为 f-string 的调用 **14 处**，
插值项 **15 个**，`shlex.quote` 出现 **0 次**：

| 行号 | 插值项 | 来源 | 攻击者可达？ |
|---|---|---|---|
| `:257` | `py_file` | 容器内 `find` 输出 = **归档成员名** | **是** |
| `:279`（2 项） | `f` | 同上（`:266` 的 `find -type f \| sort`） | **是** |
| `:200`、`:205`、`:250`、`:266` | `sandbox_skill_dir` | `:496` 传入的 `sandbox_verify_dir` = `:478` 的 `{sandbox_tmp}/skill` | 否（源头是 `:404` 已 `re.sub(r"[^\w\-]", "_", …)` 的 `skill_name`） |
| `:445`、`:459`、`:463`、`:474`、`:506` | `sandbox_tmp` | `:433` `f"/tmp/_skill_install_{skill_name}"` | 否（同上） |
| `:542` | `skill_name` | 同上 | 否 |
| `:629`、`:637` | `sandbox_req` | `:626` 由 `skill_dir.name` 拼出，而 `skill_dir` 来自已清洗的 `skill_name` | 否 |

结论要写得两面：改 `shlex.quote` 覆盖全部 15 项（纵深防御，且 :404 那条清洗规则一旦被人顺手删掉，
这 13 项立刻变成活洞），但**本轮唯一真正的注入通道是 `:257` 与 `:279`**，
因为它们的入参不是已清洗的名字，而是**容器内 `find` 打印出来的字符串** —— 与 P2 修 `read_file` 完全同类。

**实测复现与修复对照**（真容器；构造形态只描述，不写可复制串）：
把注入形态放进 zip 的**目录名**而不是文件名 —— 单个路径分量不能含 `/`，
而归档成员名的"目录段"正是允许带引号的字符处，这也是为什么这个洞必须靠归档才能触发。

| 写法 | `cat`（`:257`） | `stat`（`:279`） |
|---|---|---|
| 旧：`f"cat '{py_file}'"` | `exit=127`，且**容器内的标记文件被创建** | `exit=127` + 标记被创建 |
| 新：`shlex.quote` 后插值 | `exit=0`，正常读回文件内容（首行 `import os`），**无标记** | `exit=0`，输出 `2`，无标记 |

一个判据上的坑，必须写进测试说明：**`exit=127` 不等于"注入失败"**。闭合引号后前半段命令已经执行，
`127` 只是拼出来的后半段找不到可执行文件；所以反向对照的断言必须看**副作用（标记文件是否存在）**，
不能只看返回码。第一次探针就是因为 `stat` 循环自己把标记重建了，误判成"残留 2 个"，重跑并显式清场后才是上表。

**怎么测试它防住了（四层，含反向对照）**：

1. **结构守卫（AST，不用文本 grep）**：解析 `web_fetch.py`，对每个 `sandbox.execute` 调用断言
   "其首参 f-string 的每个 `FormattedValue` 都包在 `shlex.quote(...)` 里"，
   并断言全文件不再出现裸 `f"…{x}…"` 直插。用 AST 的原因与 P2 相同：注释和文档里的引文会让文本 grep 误判，
   而按文本 grep 曾经真的把测试写红过一次。这层同时是**防回归**：以后新增直接插值会当场失败。
2. **命令语义单测（不依赖 docker）**：假 sandbox 记录 `execute` 收到的命令字符串，
   对每个含单引号/空格/`$()`/`;` 形态的输入用 `shlex.split` 复原，
   断言**复原出的参数个数与值都等于预期**（例如 `cat` 只拿到 1 个参数、该参数就是原文件名）。
   这比"命令里有没有引号"强：它证明语义没变，注入串被当成一个字面参数。
   靶子用仓库内 canary 文件，与 `test_download_traversal.py` 同一规矩。
3. **真容器 e2e（带 skipif）**：有 `erp-sandbox*` 在场时跑，**跳过下载段**
   （因为 7.2 的回环拦截会让"本地临时 HTTP server"这个天然靶子失效）：
   直接构造恶意归档字节 → `_extract_archive_to_memory` → `write_file` → `_validate_skill_in_sandbox`，
   断言 `exit_code` 与副作用（标记文件不存在、`/tmp` 无新增）。
   归档段与 zip-slip 用例共用同一个恶意包，一次构造覆盖 7.4 与 7.5 两点。
4. **反向对照**（P2 立的规矩，不做就等于给现状拍照）：
   把 `:257` 与 `:279` 退回旧写法 → 第 1、2 层应红；去掉 `shlex.quote` 之外的其它项不动 → 只有第 1 层红
   （证明覆盖面）；去掉 zip-slip 过滤 → 第 3 层转义/落盘测试红；
   `_safe_get` 改成只校验首个 URL → 302 回环测试红；把体积上限调到无穷 → 流式中断测试红。
   下表是**实施时实测回填**的红/绿条数（每组只改一处防线，跑对应测试文件；"红"按**用例数**计，
   subTest 内的断言数在括号里）：

   | 对照 | 拆掉的防线 | 红了几个用例 |
   |---|---|---|
   | A1 | `MAX_REDIRECTS` 从 3 调回 httpx 默认 20 | 1（常量钉子那条） |
   | A2 | 只校验第一个 URL，后续跳转不再校验 | 4（逐跳/相对 Location/跳数环/rebinding 形态） |
   | A3 | `is_global` 换成手写"private+loopback+link-local"清单 | 2（非公网形态、字面量不过 DNS） |
   | A4 | 解析失败不再 fail closed，改成放行 | 1 |
   | A5 | 去掉 IP 缩写/变形形态的 DNS 前拦截 | 2（6 处子断言） |
   | A6 | 去掉端口白名单 | 1（3 处子断言） |
   | A7 | 去掉 scheme 白名单 | 1（4 处子断言） |
   | A8 | 去掉 GitHub 主机白名单判定 | 2 |
   | A9 | 只看第一条解析记录 | 1 |
   | A10 | 不再按 `Content-Length` 提前拒绝 | 1 |
   | A11 | 去掉流式累计上限（只信头部） | 1 |
   | A12 | 3xx 也进读体流程 | 1 |
   | A13 | 类型白名单形同虚设 | 1 |
   | A14 | 解码后仍照搬 `content-encoding` 等线上字节头部（本轮实测缺陷） | 1 |
   | A15 | 体积上限改成按线上字节记账（`iter_bytes(decode_content=False)`） | 11（连功能面一起红） |
   | B1 | 拆掉 `_member_rel_path` 的第一道（整名形态） | 1（藏在被剥掉的顶层目录里的 `..`） |
   | B2 | 拆掉压缩比检查 | 1 |
   | B3 | 拆掉"声明的解压总量"检查 | 1 |
   | B4 | 拆掉成员数检查 | 1 |
   | B5 | 拆掉 `_read_capped` 的边读边卡 | 1 |
   | B6 | 把 `application/octet-stream` 放回归档类型表 | 1 |
   | B7 | 拆掉 `BadZipFile` → `UnsafeArchive` 包装层 | 1 |
   | B8a / B8b | 分别拆掉 tar / zip 两份流式累计上限 | 各 1（**两份各有归属，不是同一份**） |
   | B9 | 拆掉 tar 非普通文件成员拒绝 | 2（5 处子断言） |
   | B10 | 回拷落点改回裸拼接 | 1 |
   | B11 | 只拆剥完之后的第二道检查 | 1（`repo-main/C:/…` 这种"驱动器号藏在第二段"） |
   | B12 | 同时拆掉两道 | 1（同上，说明 B11 不是重复计数） |
   | B13 | tar 的目录成员不再放行（本轮真机冒烟发现的缺陷） | 1 |
   | C1 | 攻击者可达点 `cat` 退回旧写法（手工包引号） | 3（AST + 语义 + 真 shell 副作用） |
   | C2 | 攻击者可达点 `stat` 退回旧写法 | 3（同上） |
   | C3 | 不可达点（`find` 的目录名）去掉引号 | 2（AST + 那条"纯字面量"语义钉子） |
   | C4 | 新增一处完全裸插值（模拟以后的改动） | 1（只有 AST 层） |

   **回填过程中真实改掉的三条**（这轮反向对照的价值正在这里，不是走过场）：
   ① 最初 B1/B2/B3/B4 拆掉防线后**一条都不红** —— 不是防线没用，是测试只断言"抛 `UnsafeArchive`"，
   而相邻分支会用同一个异常顶掉它。改成 `assertRaisesRegex` 钉住各自的文案（压缩比 / 声明的解压总量 /
   归档成员名越界…）之后才各归其位。② C2 最初只红 1 条：`NASTY_STAT` 里只有 `$()` 与反引号，
   而**手工包一层单引号恰好也能挡住它们**，所以语义层测不到"半成品修复"；补了一条含裸单引号的名字
   （`NASTY_QUOTE`），并把 stat 也接进真 shell 副作用层 —— 这里顺带证实了本节上面那条坑：
   Git 的 `sh` 里根本没有 `stat`，前半段 127，但尾巴照样执行，所以判据必须是标记文件而不是返回码。
   ③ 第 4 层真容器用例在全量发现式跑里**一直是静默跳过**的：先跑的 `test_sandbox_ownership` 会在进程内
   替换 Docker 客户端并泄漏到后面的模块，SDK 路线拿到的永远是"连不上"。改成 `docker exec` 子进程替身
   （`CliSandbox`）之后，4 条容器用例在产线上真的跑了 —— 全量数字也因此从"收集 452 / 跑 448"变成下表对齐的 464。

### 7.6 本轮明确不做

- 不做 P4（OpenAPI 契约守卫）；
- 不给 MCP 网关(9000) 与 `/api/download` 加鉴权 —— 那是鉴权面，SSRF 只是它的另一个入口；
- 不改容器内的执行模型（`_install_dependencies` 仍在容器内 `--target /workspace/python-packages`）；
- 不做 per-user 下载子目录（P0/P2 同源的旧待办）；
- 不改 `web_fetch` 的功能面（仍为通用抓取工具），因此与 `install_skill` 分档；
- 不动 `python_exec` / `go_exec` / `node_exec`（理由同 6.1 末条：入参本身就是待执行代码）。

### 7.7 需要用户确认的决策（每项都配了实测数字）—— **已于 2026-10-24 逐条确认，结论见 7.8**

1. **白名单分档**：`web_fetch` 通用拒内网 + `install_skill` GitHub 四主机？
   影响：本机 `github.com` 实测 ConnectTimeout **12.7s**、`raw.githubusercontent.com` **WinError 10054**、
   只有 `codeload.github.com` 可达 → 白名单必须含 codeload，且 e2e 只能打 codeload 或注入字节。
2. **预算取值**：建议 `web_fetch` 4MB / `install_skill` 传输 20MB、总量 50MB、单文件 5MB、成员 ≤ 200、压缩比 > 100 拒。
   锚点：合法 skill 全仓 45077B、最大源码文件 3264B；实测 1026:1 的包和 73MB/s 的流。
3. **`application/octet-stream` 是否继续算合法压缩包**（当前 `_is_archive` 返回 True，实测成立）。
4. **是否要 resolve-then-connect 防 DNS rebinding**（彻底但成本高；本机交付场景我建议先不做，
   只拒字面回环 host，并把残余写进文档）。
5. **跳数上限**（建议 3；合法路径实测 1 跳；httpx 默认 20，自我指向 0.74s 耗尽）。
6. **容器内装依赖是否加显式确认**：加了更安全，但会破坏"一句话装好 skill"的现有 UX。
7. **`_normalize_github_url` 的分支丢弃 bug**（`/tree/dev` → `main`，实测）：
   是顺手在同一 commit 修（属功能修复，会混淆改动边界），还是单列一次小提交？
8. **AST 结构守卫要不要豁免机制**（如 `# noqa: quoting`）：不留豁免则未来任何合法特例都得改测试。

### 7.8 P3 实施记录（2026-10-24 确认口径，同日实施）

用户逐条确认了 7.7 的 8 项（原话："你的 8 点建议组合，我全部确认同意"），并补了两次口径澄清：

| 项 | 确认结果 |
|---|---|
| 1 白名单分档 | `web_fetch` 通用拒内网（`is_public_ip`），`install_skill` 另加 GitHub 四主机白名单（含 `codeload`） |
| 2 预算取值 | **传输 20MB / 解压总量 50MB**（用户在同义词里选定），`MAX_WEB_FETCH_BYTES = 4MB` 明确为 **web_fetch 单次响应上限**（不是下载上限），单文件 5MB、成员 200、压缩比 > 100 拒 |
| 3 octet-stream | 不再自动算压缩包 |
| 4 DNS rebinding | 本轮不做 resolve-then-connect，只拒字面回环 host |
| 5 跳数 | 最多 3 跳 |
| 6 容器内装依赖 | 不加额外确认（保持现有 UX） |
| 7 分支 bug | **单独一次小提交** → `c0ebe01`（先于本轮 P3 提交） |
| 8 AST 守卫 | 不留豁免标记；`shlex.quote` 的测法按"真实副作用断言" |

改动面（一次提交）：新增 `src/agent/net_guard.py`（唯一的对外出口 + 全部预算常量与四个异常）；
`src/agent/download_paths.py` 加多段变体 `is_safe_relative_path` / `safe_nested_child`；
`src/agent/tools/web_fetch.py` 两个出口改走 `safe_get`、解压器改成"签名优先 + 三层预算 + 边读边卡 + 整包拒绝"、
15 个插值全部 `shlex.quote`、回拷落点改 `safe_nested_child`。测试三个新文件共 **88 项**
（`test_ssrf_net_guard` 38 + `test_archive_defense` 28 + `test_skill_command_quoting` 22）。

**实施期间由测试与真机冒烟暴露、进而反过来改代码的六处**（不是补测试，是补防线/补功能）：
1. **IP 的缩写形态会绕过 DNS 前拦截**：`127.1` / `2130706433` / `0x7f000001` 都不是合法的
   `ipaddress` 字面量，旧判定会把它们当域名送去解析，而 glibc 认这些缩写 → 实测请求真的发出去了。
   新增 `_is_numeric_form_host` 在 DNS **之前**拒。判据刻意收窄成"每位都是数字/点"或"0x 全十六进制"，
   否则 `d3.ir` 这类含数字的域名会被误杀（有专门一条用例钉住这个反向情形）。
2. **`BadZipFile` / `TarError` 原本会漏出归档 API**：字节签名只保证开头像归档，结构坏了（截断、伪造中央目录）
   时抛的是 `zipfile` 自己的异常，上层 `except Exception` 会把它吞成含糊的"安装失败"，
   与显式处理的"归档不合格"变成两条不同路径。新增 `_extract_archive_to_memory` 包装层，对外只有一种决定。
3. **跳转上限的口径要写死**：`max_redirects=3` 是"最多**跟** 3 跳"，因此最多发 **4** 个请求
   （第 4 个响应仍是 3xx 就拒，不发第 5 个）—— 与 httpx 自己的 `max_redirects` 语义一致。
   测试第一次按"3 个请求"写，红在断言上；改的是测试并在代码旁留了注释，避免下一个人再猜。
4. **真容器那 4 条一直在产线上静默跳过**（见 7.5 回填段第 ③ 条）：改用 `docker exec` 子进程替身后才真正参与全量。
5. **流式读取会把"已解码的响应体"再解一次**（真机冒烟 `web_fetch('https://example.com')` 实测）：
   `iter_bytes()` 给的是**解码后**的字节，而我把原样的头部（含 `content-encoding: gzip`）搬进重建的
   `httpx.Response`，调用方取 `.text` 时 httpx 又解压一遍 → `Error -3 while decompressing data:
   incorrect header check`。表现是**任何开压缩的站点都抓不了**，而这正是全站都在用的功能面。
   修法：新增 `_decoded_headers()`，重建响应时剥掉 `content-encoding` / `content-length` / `transfer-encoding`
   这三个"描述线上字节"的头。离线 MockTransport 那 38 条一条都发现不了它 —— 假靶子的响应从来没有开压缩。
   补了两条用例：gzip 响应解码恰好一次（并断言头上不再挂着 `content-encoding`）、
   以及**上限按解码后字节记账**（200KB 文本压成 <20KB 传输，仍要在 64KB 处拒 —— 否则 gzip 就是绕开体积上限的现成办法）。
   反向对照：把头部照搬回去 → 1 条红；把读取改成 `iter_bytes(decode_content=False)` → 11 条红。
6. **"非普通文件成员一律拒"把 GitHub 的 tarball 全灭了**（同一次真机冒烟，打 `codeload` 的 `tar.gz`）：
   GitHub 每个 tarball 的**第一个成员就是顶层目录本身**（`type=b'5'` DIRTYPE），
   于是任何 `install_skill` 从 GitHub 装 skill 都会被判"归档不合格"。
   修法：目录成员按"没有内容要落盘"放行（`member.isdir()` → continue），符号链接/硬链接/设备/FIFO 仍然整包拒。
   补一条显式构造目录项的用例 —— 自造测试包只有普通文件成员，这类"真实世界的包长什么样"的形态
   **只能靠真机冒烟兜住**，这也是本轮把 `https://codeload/.../tar.gz` 与 `.../zip` 各跑一遍的价值。

数字基线（本轮实测，`encoding=utf-8` 离线跑）：

| 口径 | 数值 |
|---|---|
| P3 之前的离线全量（31 个测试文件里排除三个新文件） | **376** |
| 三个新文件单跑 | 38 / 28 / 22 = **88** |
| 全量发现式（`python -m unittest discover -s src/test -t .`） | **Ran 464，OK (skipped=1)** |
| 唯一 skip | `TestSafeNestedChild.test_refuses_symlink_pointing_outside_root`（本机无建符号链接权限） |
| 记忆层（单独入口 `python -m src.test.test_memory_layer`） | 34/34 |
| 真容器 e2e | **4 项在产线上实跑**（`CliSandbox` 走 `docker exec`，不再被进程内补丁折叠） |

注意一个**已经消失的旧口径**：以前全量发现式跑会出现"收集 452 / 实跑 448"这种差 4 的现象，
原因是真容器类被 class-level `SkipTest` 折叠成 1 条。现在按文件求和与发现式总数**完全一致（464）**，
以后文档里再看到两者不等，就说明有新的 class-level skip 混进来了。

真机冒烟（离线套件覆盖不到的那一段，也是上面第 5、6 条的唯一发现途径）：

| 动作 | 结果 |
|---|---|
| `web_fetch('https://example.com')` | 修复第 5 条前 `Error -3 while decompressing data`；修复后取回 577 字符并按 `max_chars` 截断 |
| `web_fetch('https://httpbin.org/json')` | 200 / 429 字符，`application/json` 过文本白名单 |
| `web_fetch('http://127.0.0.1:8000/openapi.json')` | **拒绝**：`端口 8000 不在允许范围（只允许 80/443）` —— 7.0 那条读通道当场关掉 |
| `web_fetch('http://example.com:8080/')` | 拒绝（同一端口规则，说明不是"只挡回环"） |
| `safe_get` + 解压器打 `codeload.github.com/octocat/Hello-World/tar.gz/refs/heads/master` | 修复第 6 条前整包拒；修复后 200 / 258B / `application/x-gzip` → 成员 `README` |
| 同上 `/zip/refs/heads/master` | 200 / 351B / `application/zip` → 成员 `README` |

`trust_env=False` 的代价（有意的取舍，写在这里免得被当成疏漏）：以后若靠
`HTTPS_PROXY=127.0.0.1:7897` 这类代理出网，`web_fetch` / `install_skill` **不会走该代理**。
这是必须的：一旦交给代理，"我们自己解析并校验 IP"就失去意义（真正连出去的是代理，
它做什么 DNS 我们看不见），逐跳校验会变成摆设。需要代理出网时要么给宿主配透明代理，
要么显式改这条口径并同步本节。当前实测本机无代理环境变量、`codeload` 直连可达，功能面不受影响。

**本轮没做、仍然挂着的**（与 7.6 一致，另加两条实测发现）：

- DNS rebinding（校验用的解析与实际连接之间仍是两次解析）—— 已确认本轮不做，残余风险如实记录；
- `src/skills/main/skill-management/download_skill.py` 里仍有 `zf.extractall` 与文档里的 `curl … | bash`。
  它是**跑在容器内**的 skill 脚本，不在 P3 的宿主出口面上，所以本轮没动它；但它确实是同一形态的洞，
  归属沙箱侧加固那一轮；
- ~~P4 OpenAPI 契约守卫未动工（私有路由声明 401/403 + securityScheme 存在性）~~ → **已做（第 8 节）**；
  但口径改了：声明的是**真实存在的 404**，不是 401/403，理由见 8.1；
- ~~下载根目录仍在源码树内、未做 per-user 子目录~~ → **已由 P5 收口**（移出源码树 + 按身份分段，见 9.7）；
  `read_file` 的文本截断**仍然**是静默的。

---

## 8. P4 OpenAPI 契约守卫（2026-10-25 定口径，同日实施）

### 8.0 这一轮要卡的是什么

前三轮把身份、归属、认领**做对了**，但"对"只存在于代码里：契约（`/openapi.json`）是客户端、
Swagger 审查、以及"半年后接手的人"实际读到的那份说明书。如果契约上私有接口和公开接口长得一模一样，
那么"新加一条接口忘了要身份"这件事**没有任何自动化会吭声** —— 这正是 1.3 节当初记录的现状。
P4 的目标就是把"私有路由必须在契约里说自己是私有"变成一个会红的卡点。

**P4 之前的实测基线**（`get_openapi(app.routes)` 原始产物，`.tmp` 探针脚本取证）：

| 口径 | 数值 |
|---|---|
| OpenAPI 里的操作数 | **13**（P1/P2/P2.5 期间路由增加了，故 1.3 节的 11 条是当时快照，不改写它） |
| 顶层 `security` | 无 |
| `components.securitySchemes` | **无** |
| 声明的响应码分布 | `{200: 13, 422: 9}` —— 没有任何非 200 的业务拒绝码 |
| 清单里带身份依赖的私有路由 | 8 条走 `Depends`；**2 条流式路由在函数体里手动认身份，契约与依赖图都看不见** |

**P4 之后同一份文档**：`securitySchemes` 有 1 个（`erp_session_cookie`，`type: apiKey`、`in: cookie`）、
10 条路由挂着 `security`、6 条声明 `404`，响应码分布 `{200: 13, 404: 6, 422: 9}`。

### 8.1 四个口径决策（用户 2026-10-25 确认，每项都配了实测数字）

| 问题 | 选定 | 为什么 |
|---|---|---|
| 拒绝码写什么 | **声明真实拒绝码 404**，不写 401/403 | 第 4 节原话是"私有路由必须声明 401/403"，实测**那条代码路径不存在**：零登录 UX 下 `resolve_identity` 无 cookie 就签新身份、永不拒绝（有专门一条用例 `test_resolve_identity_never_raises_a_rejection` 钉住这个事实）；归属失败在 P1 定成 404，因为 403 等于告诉枚举者"这个 thread_id 存在"。写 401 会造出一份**说谎的契约**，还会让守卫变成"声明与代码谁都不信谁" |
| 私有路由怎么识别 | **显式清单为真相 + 依赖图/AST 交叉校验** | 两条流式路由（`POST /api/chat/stream`、`POST /api/chat/{thread_id}/resume`）的身份在函数体里 `resolve_identity`，`route.dependant` 里没有 `Depends`、OpenAPI 里也看不见；纯自动识别会把它们**静默判成公开**。所以清单必须是真相，机器可读的那两路只负责"清单是不是在撒谎" |
| `GET /api/download/{filename}` 归档 | **标 PUBLIC，但 `reason` 必须写"待办：B 档归属"** | 本轮按已确认口径不给它加半吊子身份（三个写入点都不记 owner，加了也是假归属）。但"公开"不能变成既成事实，所以有一条用例专门断言 reason 里必须同时出现"待办"和"归属" |
| 严格模式开关 | **本轮不做** | 不做 `ERP_REQUIRE_SESSION`。要 401 变成真实可达，得先改 UX（无有效 cookie 就拒），那是另一个决策 |

### 8.2 设计：三方核对，两条产物各有归属

```
ROUTE_CONTRACT（人工清单，13 条）
   ├── 核对 → app.openapi() 的最终产物        ← 真实出口，走 web_main 的接线
   ├── 核对 → guarded_spec()（显式注入产物）   ← 清单侧对照用的可控副本
   └── 核对 → route.dependant + 源码 AST       ← 代码实际做了什么
```

实现落在三处：`src/api_view/openapi_contract.py`（清单 + 注入 + 安装，唯一写出口）、
`src/api_view/web_main.py`（一次接线）、`src/test/test_openapi_contract.py`（守卫）。
守卫把规则写成**纯函数**（`contract_inconsistencies` / `spec_inconsistencies` /
`dependency_inconsistencies`，返回人话违例列表），绿灯用例与反向对照调同一份规则 ——
沿用 P3 的教训：只断言"抛了某个异常"或"有违例"会掩盖**是哪条规则炸的**。

### 8.3 实施期间由测试与对照暴露、进而反过来改代码/改测试的七处

1. **"逐路由改写"根本装不上**（第一版实现启动即 `RuntimeError: 13 条路由在 app 上找不到`）：
   实测 fastapi 0.143.0 / starlette 1.7.0 下 `app.include_router()` **不摊平** `app.routes`，
   那里躺着一个没有 `path` 的 `_IncludedRouter` 占位对象；而 `/`、`/health` 这三条 `@app.get`
   定义在 include 之后。改成对**已生成的 spec** 做注入后，既与定义顺序无关，又能用
   "清单键集合 == 文档私有键集合"这种双向相等同时抓到**漏登记**和**幽灵条目**。
2. **method 大小写错位让交叉校验空过了整整一轮**：`route.methods` 是大写 `{'DELETE'}`，
   OpenAPI 的 operation 键是小写 `delete`。最初两处共用一个小写的 `HTTP_METHODS`，于是
   `if method in HTTP_METHODS` 对 APIRoute 永远为假 —— 摊平出 17 条、比对表却是 0 条，
   **所有依赖图用例全绿**。现在拆成 `OPENAPI_METHODS` / `ROUTE_METHODS` 两个常量，
   并由 `test_expansion_actually_found_the_routes` 断言"摊平确实找到了 17 条、比对表非空"
   —— 这条不钉住，守卫失效是**静默的**。
3. **`get_openapi` 不是 `FastAPI` 的方法**（`type(app).get_openapi` AttributeError），
   它是 `fastapi.openapi.utils` 的模块级关键字参数函数。
4. **"按签名 + `hasattr` 自动派生参数"会产假基线**：`app.webhooks` 存在但它是 `APIRouter`，
   透传进去在 fastapi 内部炸成 `TypeError: 'APIRouter' object is not iterable`；
   `external_docs` 在签名里而 `app` 上根本没有；`tags` 存成了 `app.openapi_tags`。
   现在用**实测过的显式透传清单** + 一条"签名新增必填参数就 AssertionError"的守卫：
   漏传必填项会响亮失败，不可能静默产出一份缺字段的基线。
5. **落盘对照 C1 证明"合成 spec"会吞掉接线这个前提**：把 `web_main` 的接线断掉后，
   核心的"产物 ↔ 清单"核对照样绿（因为 `guarded_spec()` 自己显式注入了一遍），
   只红两条元测试。补了 `test_installed_openapi_output_matches_contract`，
   让**真实出口**与**清单侧对照**各自有归属，两份产物不能互相替代。
6. **两条对照测试原来靠环境状态而不是靠规则**（用 `ERP_CONTRACT_AUTH_STATES=0` 跑 C9 时发现）：
   `test_control_ghost_entry_also_breaks_injection` 红的原因是"开关关着所以没抛 KeyError"，
   而 `test_injection_is_idempotent` 在同一环境下**假绿**（注入提前返回，两次当然相等）。
   两处都补了显式 `patch(auth_states_enabled, True)`，红绿只由规则决定。
7. **`patched_entries(...)[12]` 这种硬下标是假归属**：C8（清单里删一条）让它抛
   `IndexError: list index out of range` —— 红是红了，指的却是"对照脚本越界"。改成按 path 取。

另外更正一处我对用户说错的数字：归属路由是 **6 条**，不是"7 条"（第 2 节问题一里的第 7 条是
`/api/download`，实现未跟上，本轮如实标 PUBLIC）。这个分布现在有 `test_owner_routes_are_six_auth_only_four_public_three` 钉着。

### 8.4 反向对照：29 次，逐条有归属

**进程内 20 次**（`TestReverseControlsInProcess`，全部断言违例**计数**并 `assertIn` 违例文案，
所以"红"能指认出是哪条规则炸的）：拆 404、塞假 401、公开路由没 reason、清单写重、
OWNER→AUTH_ONLY、AUTH_ONLY→OWNER 却不带 404、注入关掉回到基线（**17 条违例 =
1 缺 scheme + 10 缺 security + 6 缺 404**）、某条丢 security、scheme 不再是 cookie、
出现顶层 security、新路由未登记、幽灵条目（spec 侧 + 注入 KeyError 侧各一条）、
404 改 403（**只有 AST 侧能抓到**）、归属依赖被摘、降级成 `require_identity`、
公开路由反挂依赖、流式路由谎称 `depends`、scheme 泄漏真实 cookie 名、download 待办理由被擦。

**落盘 9 次**（`.tmp/zz_p4_on_disk_control.py`：备份 → 改真文件 → 跑守卫子进程 → **finally 里按原文还原并逐字校验**）：

| 编号 | 拆掉哪道防线 | 改动文件 | 结果 | 能指认的红的来源 |
|---|---|---|---|---|
| C1 | 断掉 `web_main` 的契约接线 | `web_main.py` | **3 红** | 真实出口 2 条 + 安装幂等 1 条 |
| C2 | `OWNER_REJECTION` 404 → 401 | `openapi_contract.py` | **8 红** | 清单自洽、"声明的拒绝码必须真在代码里"，加 6 条计数连带红 |
| C3 | scheme `in: cookie` → `header` | 同上 | **7 红** | `test_scheme_exists_and_is_a_cookie`、spec↔清单、真实出口，加 4 条连带 |
| C4 | 擦掉 download 的待办 reason | 同上 | **8 红** | `test_download_route_is_the_documented_pending_item`、清单自洽，加 6 条连带 |
| C5 | messages 从 OWNER 降成 AUTH_ONLY | 同上 | **8 红** | 档位分布 `5 != 6`、依赖图交叉校验、404 真实存在，加 5 条连带 |
| C6 | `DELETE /api/history/{thread_id}` 的依赖改成 `require_identity`（**动的是真路由代码**） | `api/history.py` | **4 红** | `test_dependency_graph_matches_contract`：`契约说 owner，依赖图里没有 require_thread_member` |
| C7 | `chat_stream` 函数体里的 `resolve_identity` 摘掉（**动的是真路由代码**） | `api/chat.py` | **1 红** | `test_stream_routes_resolve_identity_in_body` —— 全场**只有 AST 侧**能抓到的那一条，正是 8.1 第二条决策的价值所在 |
| C8 | 清单里整条删掉 `citations/resolve`（模拟新增私有路由忘登记） | `openapi_contract.py` | **11 红** | `出现在 OpenAPI 却没登记清单（新路由默认公开？）`、条数 `12 != 13`、私有数 `9 != 10`，加连带 |
| C9 | `ERP_CONTRACT_AUTH_STATES=0`（不碰磁盘，走开关） | — | **2 红** | 两条真实出口侧 —— 开关的作用面就是出口，与 8.3 第 6 条修掉的假归属对齐 |

"连带红"是设计的一部分：进程内对照断言的是**恰好 N 条违例**，所以磁盘上多一条真违例时它们会一起红，
并在文案里留下 `2 != 1` 这样的真实计数。每轮跑完脚本都逐字节校验还原，跑后 `git status` 只剩本轮该留的三个文件。

### 8.5 真机出口复验与数字基线

`.tmp/zz_p4_live_openapi.py` 用 `TestClient`（ASGI 进程内，不占端口）实际发 `GET /openapi.json`：
200 / `application/json`、`securitySchemes` 只有 `erp_session_cookie` 且 `in == cookie`、
13 条操作里 **10 条带 `security`**、**6 条声明 404**、分布 `{200:13, 404:6, 422:9}`、
`download` 仍无 `security`、`/docs` 与 `/redoc` 均 200、**真实 cookie 名 `erp_sid` 在文档正文里出现 0 次**
（标识名 `erp_session_cookie` 是文档用的，真实 cookie 名按 P1 口径属实现细节，不外泄）。

| 口径 | 数值 |
|---|---|
| P4 之前的离线全量 | **464** |
| 新增 `test_openapi_contract.py` | **48** 项（正向 28 + 进程内对照 20；按类：自洽 5 / 产物 9 / 依赖图 2 / 流式 AST 3 / 拒绝码真实存在 3 / 扫描器健壮性 6 / 对照 20） |
| P4 之后的离线全量 | **512**（`python -m unittest discover -s src/test -t .`，唯一 skip 仍是本机无建符号链接权限那条） |
| 记忆层（单独跑） | 34 项，本轮未动 |
| 反向对照 | 进程内 20 + 落盘 9 = **29 次**，逐条有归属 |

### 8.6 本轮明确没做

- **不写 401/403**：`resolve_identity` 里没有拒绝分支，写出来就是说谎。要它真实存在，先做严格模式（本轮已否决）。
- **不给 `/api/download` 加归属**：三个写入点都不记 owner，加半吊子判定只会让契约比代码更漂亮。
  （**P5 已收口**：写入点改为"按身份目录记 owner"，见 9.7。这条当时不做是对的 —— 归属机制要连着
  根的位置一起设计，否则真会出现这里说的"契约比代码漂亮"。）
- **不动 `trust_env`**：`net_guard` 里 `trust_env=False` 是 P3 已确认的取舍（代理会绕过逐跳校验），本轮按用户指示不碰。
- **不做 MCP token / `X-Service-Key`**：第 2 节问题一里就定成"决策记录 + 可选项"；本机进程直连 MCP 仍不经审批，
  这条与"绑定 ≠ 鉴权"的残余风险一起挂着。
- 契约只覆盖 HTTP 面。MCP(9000) 的工具清单没有等价的守卫，因为它不是 OpenAPI 消费者。

---

## 9. P5 下载归属 + 源码树隔离（2026-10-25 出稿，四项决策**同日确认**，同日实施；实施记录见 9.7）

### 9.0 这一轮要合上的三件事

1. **移根**：下载根 `DOWNLOAD_DIR` 现在算出来是 `C:\Users\16078\Desktop\ERP-AI\src\download`
   （`src/agent/download_paths.py:28`：`Path(__file__).parent.parent / "download"`），在源码树里；
   搬到运行期目录 `data/downloads/` 并进 `.gitignore`。
2. **per-user 隔离**：落成 `data/downloads/{user_id}/`，三个写入点全部写进当前身份的目录。
3. **B 档归属**：`GET /api/download/{filename}` 从 PUBLIC 变成"按身份限根"，
   A 拿 B 的文件名必须拿不到。8.6 那条"不给 `/api/download` 加归属"的待办就此收口。

### 9.1 实测现状（2026-10-25，全部数字来自本机实跑）

| 项 | 实测值 |
|---|---|
| `DOWNLOAD_DIR` | `…\ERP-AI\src\download`，`exists=True`，**条目数 0** |
| `data/` 目录 | **不存在**（顶层只有 `docs/ evals/ frontend/ src/`） |
| `.gitignore` | 第 34 行已有 `src/download/`；`git ls-files src/download` 为空 —— 从未跟踪过任何文件 |
| 迁移成本 | **0 个文件 + 0 条含下载链接的历史消息**（`display_messages` 共 8 条，正则匹配 `api/download` 命中 0 条）→ 换 URL 形态不需要迁移，旧链接本来就已经是死链 |
| `safe_child(...)` 的调用点 | **4 处**：`document_generator.py:239`（宿主回退写）、`download_sandbox_file.py:73`（沙箱分支）、`:111`（本地回退复制）、`web_main.py:138`（HTTP 读取）。**四全部用 def 期绑定的默认根**，因此扁平、无身份 |
| 写入点能不能知道身份 | **能**：`runtime_context.get_current_user_id()`（ContextVar，默认 `default_user`），`chat.py:118` 在流开始时用**服务端签发的** `identity.user_id` 绑定；`download_sandbox_file.py:33` 已经在用它选沙箱。`document_generator` 目前**没有** import 它 |
| 身份 id 的真实形态 | 服务端签发：`u_` + 12 位 hex（`auth.py:61`）。库里现存 `u_4234d291e643`（7 个会话）；另有 `review_probe_user` / `write_probe_user`（第 5 节决定原样保留的探针）与 `sandbox_cache` 里的 `default_user` / `user-001`；测试里用的是 `user-mine` / `user-other`。**结论：不能用 `^u_[0-9a-f]{12}$` 这类格式白名单当校验**，否则既拒掉探针与测试身份，又把"格式"误当成"安全" |
| 扁平根下的同名覆盖 | 实跑：同一根内两次 `safe_child("report.csv")` 返回**同一个路径**，落盘文件数 1、内容为最后一次 → 今天 A 与 B 只要文件名相同就互相覆盖，且**任何一方都能取走对方的文件**（读取点不要身份） |
| 本地回退根 | `LOCAL_FALLBACK_DIR` 默认**等于 `DOWNLOAD_DIR`**（`download_paths.py:36`），`safe_local_source` 只判"解析后在不在根内" |
| 契约侧的连带 | P4 清单里 download 是 3 条 PUBLIC 之一，`reason` 写着"待办：B 档归属"；改成私有后 `security` 数 10→**11**、声明 404 的 6→**7**、PUBLIC 3→**2**（`test_openapi_contract.py` 里 `test_private_route_count_with_security_is_ten`、`test_owner_routes_are_six_auth_only_four_public_three`、`test_download_route_is_the_documented_pending_item` 三条要同步，另有一条按 17 计数的对照要重算） |
| 消息里链接的 host | 三处写死 `http://localhost:8000/api/download/…`。实测本机 `getaddrinfo('localhost', 8000)` **把 `::1` 排在第一位**，而后端只监听 `127.0.0.1:8000`（`netstat` 复核）；`http://localhost:8000/health` 仍然 200 —— 因为客户端会回落到下一个地址。也就是说**能用，但每次先吃一次失败连接**；`frontend/src/lib/api.ts:10` 正是为此早已不再写死 `localhost:8000` |

### 9.2 四项决策（用户 2026-10-25 确认，结论与实施细节见 9.7）

**决策一：归属用什么机制。**
- **A（建议）目录即归属，URL 不变**：服务端用 cookie 身份拼根 `data/downloads/{user_id}/`，
  `{filename}` 仍只接受单段纯文件名。跨身份命中不了文件 → 与"不存在"共用 404，
  不新增信息面（P1 定 404 的口径延续）。改动面最小：4 个调用点 + 1 个新函数。
- B URL 带身份 `/api/download/{user_id}/{filename}` 并校验 `user_id == 当前身份`：
  多一条路径参数要净化，且把身份 id 写进 URL（进浏览器历史与后端日志）。零迁移成本下没有收益。
- C 文件名内嵌身份（`u_xxx__report.csv`）+ 扁平根：不改目录结构，但"隔离"退化成解析字符串，
  P0 的两条双保险之外还要再加第三条规则，回归面反而变大。

**决策二：本地回退根跟不跟着下沉（这是本轮最要紧的一条）。**
移根之后 `data/downloads` 里面**就是全部用户的目录**，若 `LOCAL_FALLBACK_DIR` 仍等于下载根，
那么"沙箱不可用时只能读回退根内已有文件"这条 P2 规则会**因为本次改动而变成跨用户读取面**：
A 的回退分支可以把 `u_B/report.csv` 复制进自己的目录并生成链接。
- **A（建议）回退根 = 当前身份的子目录**，`ERP_LOCAL_FALLBACK_DIR` 仍留给运维显式覆盖；
  `safe_local_source` 已经是**调用时**取根（`:136`），所以这条只需要把传进去的根换成 per-user，
  不用动函数本身。
- B 保持整根：等于一边修 HTTP 面的越权、一边在工具面新开一个越权，不接受。

**决策三：同一身份内同名怎么处理。**
实测今天就是"后写覆盖"。隔离之后覆盖只发生在自己目录内，不再跨人。
- **A（建议）保持覆盖**：语义与今天一致，模型重复生成同名文件就是更新，不动 URL 形态。
- B 加短随机后缀：消灭静默覆盖，但消息里的文件名不再等于模型给的那串，
  前端展示与用户预期都要跟着改。

**决策四：顺手收掉的两条相邻项（可全不做）。**
- 三处 `http://localhost:8000/api/download/…` 改成相对路径 `/api/download/…`，
  走 Next 的 rewrite（实测证据见 9.1 最后一行：`::1` 排在第一位，现在靠客户端回落才通）。
- 空的 `src/download/` 怎么处置：`web_main.py:128` 每次启动都会 `mkdir`，所以只要代码一改它就不会再生成；
  磁盘上这个空目录**我不擅自删**，需要你明确同意（`.gitignore` 第 34 行会换成 `data/downloads/`）。

### 9.3 设计（改动面，确认后实施）

`src/agent/download_paths.py` 是唯一定义根的地方（P0 就是这个理由单独立模块），所以：

1. `DOWNLOAD_DIR = Path(get_env("ERP_DOWNLOAD_DIR", <repo>/data/downloads))`，
   新增 `user_download_root(user_id) -> Path | None`：先用 `is_safe_relative_path(seg)`
   判身份段的**形态**（拒 `/`、`\`、`..`、盘符、首尾空格/点），再返回根；不合法返回 `None`，
   调用方一律当"拒绝"处理，**不许回退到扁平根**（与 P0 对 `safe_child` 的要求一致）。
   格式白名单（`^u_…`）明确不用，理由见 9.1。
2. `safe_child` 的默认根陷阱：现在 `root: Path = DOWNLOAD_DIR` 是 def 期绑定
   （`test_sandbox_ownership.py:111-112` 已被这个坑咬过一次）。改成写入点显式传
   `user_download_root(...)`，默认值只留给"确实要整根"的场景。
3. 四个调用点：`document_generator` 回退分支补 `get_current_user_id()`；
   `download_sandbox_file` 两条分支与 `web_main` 的读取点各加一次身份解析
   （读取点用 `require_identity`，**这条路由因此要挂 Depends**，P4 清单里它是唯一一条
   从 PUBLIC 改 OWNER 的，`auth_via` 从 `none` 变 `depends`）。
4. `.gitignore`：`src/download/` → `data/downloads/`（保留旧行或替换，见决策四）。
5. P4 契约同步：download 条目改 OWNER + `rejections=("404",)`，`reason` 从"待办"改写成实现说明；
   `test_download_route_is_the_documented_pending_item` 换成"归属已实现且 URL 不含身份 id"。

### 9.4 测试与反向对照计划（按规矩：拆防线必须红，且能指认是哪条规则炸的）

新增 `src/test/test_download_ownership.py`（预计 20–24 项），至少包含：

- **正向**：两个身份各写各的目录，互不可见；同身份内可下载；`data/downloads` 不在源码树内
  （断言 `DOWNLOAD_DIR` 不是 `src/` 的后代，且 `.gitignore` 里有它 —— 结构性检查，不靠文本 grep 猜）。
- **`../` 逃逸（用户点名要的那条）**：既有 4 种形态（P0 已在 `test_download_traversal.py:89-92` 钉住）
  全部继续 404；**再加一条本轮特有的"跨用户形态"**：已认证为 A 的身份去请求 B 目录里的真实文件名
  → 必须 404，且与"文件不存在"同状态码（不许变成 403 去确认"B 的文件存在"）。
- **反向对照（落盘 + 进程内各一组）**：① 把 `user_download_root` 的返回值换成扁平根 → 跨用户那条必须红；
  ② 把回退根从 per-user 改回整根 → 决策二那条必须红；③ 把读取点的 `require_identity` 摘掉 →
  P4 的依赖图交叉校验必须红（这条是 P4 守卫的第一次真实回检，顺带证明 8.2 的三方核对不是摆设）；
  ④ 把清单档位留在 PUBLIC 而代码已私有 → P4 的产物侧红；⑤ 用 `..` 形态的 user_id 造一个目录段 →
  `user_download_root` 必须返回 `None` 且**不创建任何目录**。
- 现有 25 项 `test_sandbox_ownership` 与 9 项 `test_download_traversal` 里"写入真实 DOWNLOAD_DIR
  并自己清理"的假设要跟着 per-user 根改写（`DOWNLOAD_DIR.parent` 那两处 canary 位置不再成立）。

### 9.5 预期数字（**已由 9.7 的实测值取代**，保留只为对照"出稿时的估计偏了多少"）

离线全量 512 → 约 **535**（新增 20–24，另有个位数改写）；契约侧 `security` 10 → **11**、
404 声明 6 → **7**、PUBLIC 3 → **2**；README 与 DEV_SETUP 两处总数同步（记忆里那条"每次加测试都要同步两处"）。

实测落点：全量 **555**（估计低了 20 项，因为 per-user 根这一件事同时牵出"回退根下沉""读写必须同根"
两组本该分开守的性质）；契约三项数字与估计一致。

### 9.6 本轮不做

- 下载文件的生命周期回收（现在没有任何清理：文件写下就永久留在盘上；要做得设计 TTL 与配额）。
- 跨身份共享/转发的下载链接（等于要把 P4 的 404 口径改成能力凭证，另一件事）。
- 容器侧 `download_skill.py` 的 `zf.extractall` 与 `curl … | bash` —— 按你的排序放在 P5 之后。

### 9.7 实施记录（同日，代码+测试 commit `59ee52a`，本文档单独提交）

四项决策按 9.2 的确认结果落地，**决策四的范围比稿子小**：你指定"本轮只做移根 + per-user 隔离 +
B 档归属 + 反向对照，决策四只选 1"，所以 9.3 改动清单第 4 条那句"`src/download/` → `data/downloads/`
（保留旧行或替换）"做成了**两行并存**（新根加进去，旧行保留并注明它是 P5 之前的根），
而 9.2 决策四里那个"空目录怎么处置"我没有擅自删（按规矩：磁盘上的空目录需要明文同意）。
选 1 那条（三处 `http://localhost:8000/api/download/…` 改相对路径）已做：现在三个写入点
产出的都是 `/api/download/{name}`，源码里不再有带宿主端口的下载字面量（grep 实测 0 处）。

#### 9.7.1 实测落点

| 项 | 实测值 |
|---|---|
| 新下载根 | `C:\Users\16078\Desktop\ERP-AI\data\downloads`（`ERP_DOWNLOAD_DIR` 可覆盖）；**全量测试跑完后该目录为空**，`git ls-files data` 输出为空 |
| 旧根 | `src/download/` 在磁盘上仍存在且为空目录（0 个文件，与 9.1 的实测一致）。**没有删** —— 按你定的规矩，空目录的处置需要明文同意 |
| 契约条目 | 13 条，档位分布 `OWNER 6 / OWNER_PATH 1 / AUTH_ONLY 4 / PUBLIC 2`；`security` 注入 **11** 处、声明 404 **7** 条（与 9.5 的估计一致） |
| 离线全量 | 512 → **555**（+43；`Ran 555 tests … OK (skipped=1)`，唯一 skip 仍是本机无建符号链接权限那条） |
| 按模块 | `test_download_ownership` **36**（新）/ `test_download_traversal` 9 → **11** / `test_sandbox_ownership` **25**（改写假设，条数不变）/ `test_openapi_contract` 48 → **53** |
| 记忆层 | 34 项，本轮未动 |

#### 9.7.2 反向对照（落盘 7 次 + 进程内 6 次，逐条有归属）

落盘对照脚本 `.tmp/zz_p5_reverse_controls.py`（不进 git）：对真实源码做**单 occurrence** 锚点替换，
跑真实 `python -m unittest` 子进程，按 sha256 逐字节还原；每次运行前预检 `# CONTROL` 残留标记。
分母是该控制项 `targets` 那几个模块的合计项数，"红"按**失败用例数（含 subTest 计数）**给。

| 对照 | 拆掉的防线 | 红 / 跑 | 归属与判读 |
|---|---|---|---|
| C1 | 路由摘掉 `Depends(require_identity)` **且**读取根退回总根（= P5 之前的真实状态） | 16 / 99 | HTTP 归属组 + 契约的依赖图交叉校验与 AST 用例。**这里有个必须说清的偏色**：因为写入点仍按身份拼根、读取点退回总根，16 项红里多数是"读写不同根"导致的**功能红**，而不是"读到别人的文件"那种安全红 —— 真正把跨用户读取复现出来的是进程内那条 `test_control_flat_root_reproduces_the_pre_p5_cross_user_read`（读写同时用扁平根）。教训：**换根这类改动必须让读写两侧同时进对照**，否则红项会误导人以为守卫很硬 |
| C2 | 本地回退根不跟着身份下沉（**决策二被推翻**） | 7 / 60 | 沙箱归属组 + 读写点同根组：A 能从总根读到 B 的文件、拒绝文案报的是总根而不是本人目录。这条就是 9.2 决策二里那句"不跟着下沉等于新开一个跨用户读取面"的实证 |
| C3 | 写入点落回总根（`user_download_root(...).parent`） | 9 / 60 | 写进总根 → 本人按身份根取不到刚生成的文件；顺带证明"读写必须同一个函数算出来"这条不是洁癖 |
| C4 | 清单档位留在 `PUBLIC` 而代码已私有 | 27 / 53 | 契约模块：档位计数、`security` 注入数、依赖图（PUBLIC 不许挂身份依赖）三组同时红。**P4 守卫第一次真实回检**，证明 8.2 的三方核对不是摆设 |
| C5 | 只删 `is_safe_single_segment` 里 `if name in (".", "..")` 这一行 | **0 / 46** | 全绿。结论是**这条规则不承重**：`.` 与 `..` 已被"结尾点"那条拒掉（`"..".rstrip(".") == ""`），越出根的形态另有 resolve 后归属那条兜。已把这条结论写进源码注释与 `test_the_explicit_dot_dot_line_is_not_the_load_bearing_rule`，防止下次有人把三条规则当成一条删 |
| C6 | 整条形态规则作废（函数直接 `return True`），只剩 resolve 后归属 | 4 用例 / 19 项 subTest / 46 | 形态单元用例红；**端到端越权仍绿** —— 第 2 条在兜。这就是双保险该有的样子：拆一条只红单元，不红防线 |
| C7 | 形态 + resolve 后归属**两条一起废** | 6 用例 / 23 项 subTest / 46 | `..` 形态的身份拿到总根之外的根：跨身份与非法形态两组拒绝用例、以及进程内那条双保险对照必须红。身份段的**真正单点失效需要同时拆两条**，与 C6 合起来构成 P0 那条"两条并存"论断的落盘证据 |

进程内对照 6 条（`TestReverseControlsInProcess`，随 suite 常驻，不需要改盘）：扁平根复现跨用户读、
路由不再拼身份根、写入点退回扁平根、回退根不下沉暴露邻居目录、废掉形态检查仍逃不出根、
读写根必须是同一个函数。C1 的偏色就是靠第 1 条与第 6 条补上的。

每次还原后重跑涉及的 4 个模块 **125 项全绿**（36+11+25+53），且脚本自身报告逐字节一致。
中途出过一次自己的工具事故，值得记：给脚本加 `sys.argv` 过滤时只改了 `touched/originals` 的收集范围，
循环仍遍历全部控制项，C3 在还原阶段 `KeyError` 并把 `# CONTROL C3` 留在源码里；靠事先手动拷到
`.tmp/zz_p5_backup/` 的四份源文件按哈希还原。**落盘对照脚本必须先备份、且快照范围必须覆盖全部控制项。**

#### 9.7.3 与设计稿的主动偏离（五条，都不是随手改）

1. **新档 `OWNER_PATH` 而不是把 download 标成 `OWNER`**：`OWNER` 的机器口径是
   "路径含 `{thread_id}` + 依赖里出现 `require_thread_member`"。下载路由的归属来自**目录**而不是
   thread_id，硬塞进 `OWNER` 就得放宽那条校验 —— 而放宽它等于拆掉"归属被降级成只认证"这个探测器。
   新档保留强度：私有 + 真实 404 + `auth_via="depends"` + 依赖图里必须有 `require_identity` +
   **路径不得含 `{thread_id}`**（多出来的这条防的是"将来有人把 user_id 塞进 URL"，那正是决策一否决的形态）。
2. **`is_safe_single_segment` 是新增函数，没有复用 `is_safe_relative_path`**：后者允许多段，
   身份段和文件名都必须是单段。两者各有测试，且专门钉了一条"单段规则严格于多段规则"
   （`test_single_segment_rule_is_tighter_than_the_multi_segment_one`）。
3. **`safe_child` / `safe_local_source` 的 `root` 从默认参数改成必填位置参数**：
   默认参数是 def 期绑定，patch 模块变量改不动它（`test_sandbox_ownership` 在 P2 就被这个坑咬过）。
   代价是 P0 时期的老调用点必须全部显式交根 —— 这正是想要的效果：用了哪个根在调用处一眼可见。
4. **`user_download_root` 改成"调用时"读 `DOWNLOAD_DIR`**（不是 import 时算死）：这样测试与运维换总根
   只需 patch 源模块一个全局，三个写入点、回退根、HTTP 读取点一起跟着走。
   **但按值 import 的地方不受影响**（`from ... import DOWNLOAD_DIR`），C1 的偏色就是这么来的 ——
   已写进 `test_the_root_can_be_relocated_without_touching_ownership` 与 9.7.2 的教训。
5. `FALLBACK_OVERRIDE`（`ERP_LOCAL_FALLBACK_DIR`）的语义变了：以前"不设置就等于整个下载根"，
   现在回退根默认是 `user_download_root(uid)`，运维显式设置时按设置的目录**原样**用（不再拼身份段）。
   这是决策二的直接结果，不另设"覆盖根也要拼 uid"的第三种形态。

#### 9.7.4 本轮新引入的代价（都要认账，不是"顺带优化"）

- **无 cookie 的一次 GET 也会在 `auth_sessions` 落一行**：实测 fastapi 0.143.0 下，依赖里注入的
  `Response` 对返回 `FileResponse` 的路由**不会**把 `Set-Cookie` 带出去（P1 已对 `StreamingResponse` 测过同一形状）。
  所以一个不带 cookie 的访客打 `/api/download` 会签出一个他存不住的身份。缓解靠
  `resolve_identity` 里"签发前先 purge 过期行"那一步；这条路由因此仍然值得在真上公网前改成
  "读不到身份就 404、不签身份"。已写进路由 docstring 与 `test_cookie_less_request_sees_nothing_and_leaks_nothing`。
- **同名覆盖保留**（决策三，与今天一致）：同一身份内 `report.csv` 后写覆盖先写，不产生版本目录。
- **下载文件仍没有任何生命周期回收**：文件写下就永久留在盘上，换成 per-user 目录后"按身份算配额"
  才有了落点，但本轮没做（见 9.6）。
- 前端下载链接改成相对 URL（`/api/download/{name}`）后，消息里不再带 `http://127.0.0.1:8000` 字面量，
  好处是不把宿主端口写进会持久化的消息；代价是把"前端页面所在源"变成了新的隐式依赖 ——
  现在页面与 API 经 Next rewrite 同源，成立。

---

## 10. P6 容器侧技能下载清理（2026-10-25 出稿，**同日三条口径全部确认为 A 并实施**，实施记录见 10.8）

### 10.0 一句话：这一轮要合上的不是 zip-slip，是"第二条没人管的下载路"

出稿前我先按老规矩把靶子实测了一遍，结果推翻了任务描述里的前提，所以先把结论摆前面：

1. **`zf.extractall` 的经典 Zip-Slip 逃逸，在本项目的两个 Python 上都不成立** —— 标准库已经把带 `..`
   的成员名和绝对路径成员**削进目标目录内**了（实测见 10.1）。如果我照"防路径穿越"去写守卫，
   那条守卫会永远绿，反向对照也就只能靠假靶子红 —— 这种测试不能交。
2. **真正没有守卫的是它外面的三步**：无门禁的出站下载、**先解压实后校验**、**同名静默覆盖 + 无预算**。
   这四点在宿主侧 `install_skill` 已经全部有对应防线（P3，commit `2821d54`），
   而 `download_skill.py` 是同一件事的**第二份裸实现**，且它就在容器里、模型能直接跑到。
3. **本轮最大的意外收获在底座上**：三个在跑的 warm 沙箱容器实测**一条防护都没生效**
   （只读根/cap_drop/seccomp/tmpfs 配额/资源上限全为默认），成因是 `sandbox_setup.py:136`
   把 seccomp **文件路径**当成了 profile 内容传给 Docker，500 报错后 `171-193` **静默回退 basic 模式**。
   这条不修，任何"容器里执行所以风险有限"的论证都不成立 —— 包括 P3 实施记录里那句
   "跑在容器内，不属 P3 的宿主出口面"。

所以 10.2 的三条决策是：裸脚本怎么处置、`curl | bash` 那一类教唆文本怎么处置、以及**这个静默降级
要不要在本轮一起收**。

### 10.1 实测现状（2026-10-25，全部本机实跑，无推测数字）

#### 10.1.1 `download_skill.py` 本身

| 项 | 实测结果 | 出处 |
| --- | --- | --- |
| 出站方式 | `urllib.request.urlretrieve(url, tmp_path)`，**scheme / host / 端口 / 体积 / 超时全都不判** | `src/skills/main/skill-management/download_skill.py:22` |
| 解压实现在校验之前 | 第 27 行 `zf.extractall(target_dir)`，第 32 行才开始 `os.walk` 找 `SKILL.md`，第 48-52 行才校验 frontmatter 三个字段 | 同上 `:27`、`:32`、`:48-52` |
| 校验失败的后果 | 已经解到 `target_dir` 的文件**不回滚**（`finally` 只删临时 zip），失败只打印一行 | 同上 `:20-60` |
| 落点由调用方给 | `--target` 直接进 `os.makedirs(..., exist_ok=True)` + `extractall`，文档示例就写死 `/skills/procurement/` | 同上 `:25`、`SKILL.md:18` |
| 同名文件 | `extractall` 原样覆盖，**0 提示、0 备份** | 标准库行为 + 代码无任何存在性检查 |
| 预算 | 成员数 / 解压后总量 / 压缩比 / 单文件，四项**一个都没有** | 同上 |
| 参照：宿主侧 P3 的同一组预算 | 传输 20MB、解压后 50MB、成员 ≤200、单文件 ≤5MB、压缩比 ≤100:1、端口锁 80/443、重定向 ≤3、GitHub 四主机白名单 | `src/agent/net_guard.py:25-43` |

#### 10.1.2 靶子更正：`extractall` 不逃逸（同一份探针，两边各跑一次）

探针内容：一个 zip，四个成员 —— 带 `../` 前缀的、带多级 `../` 的、以 `/` 开头的绝对路径成员、
以及一个把权限位置位成符号链接的成员（指向宿主绝对路径）。

| 环境 | Python | 目标目录外的落盘文件数 | 四个成员的实测归宿 | symlink 是否真的是 symlink |
| --- | --- | --- | --- | --- |
| 宿主机 | 3.12.9 | **0** | 全部被削进 `out/` 内：`escape.txt`、`escape2.txt`、`abs.txt`、`a/b.txt` | 否（降级为普通文件） |
| 容器 `erp-sandbox-warm-*` | 3.11.17 | **0** | 同上形态 | 否（`is_symlink()` 为 False） |

注意 `a/../../b.txt` 落成了 `out/a/b.txt`：标准库是**逐段剥掉 `..`**而不是拒绝整包。
这一条对设计有直接后果 —— 它意味着"解出来的目录结构跟打包时声明的结构不一致，而且不报错"，
所以守卫的语义必须是 **P3 已经采用的"整包拒绝"**（`_member_rel_path` → `UnsafeArchive`），
而不是"解完再检查有没有跑出去"。

#### 10.1.3 模型真的能跑到它吗 —— 能，而且不经审批

| 环节 | 实测 |
| --- | --- |
| `execute` 工具是否存在 | deepagents 的文件中间件按后端能力决定：`middleware/filesystem.py:2900-2909`，`has_execute_tool` 时取 `supports_execution(backend)`；`supports_execution` 对 `CompositeBackend` 看 `default` 是否实现 `SandboxBackendProtocol` |
| 我们的后端 | `main_agent.py:287-290` 的 `CompositeBackend(default=sandbox_backend)`，`sandbox_backend` 是 `SandboxBackendProxy`（`BaseSandbox` 子类）。实测 `issubclass(SandboxBackendProxy, SandboxBackendProtocol) = True`、`hasattr(..., "execute") = True` → **`execute` 在册** |
| 有没有审批 | `src/agent/config.py:97-133` 的 `INTERRUPT_REQUIRED_TOOLS` + `INTERRUPT_OPTIONAL_TOOLS` 只列 ERP 业务写工具（入库/出库/下单/改单/供应商/物料），**不含 `execute`** → 容器内任意 shell **不经 HITL** |
| `execute` 的实现 | `custom_opensandbox.py:121-124`：`exec_run(cmd=["bash","-c", f"cd {work_dir} && {command}"])` —— 无命令白名单、无路径限制；且函数签名收了 `timeout` 参数**但没传给 `exec_run`**（`:98-157`），所以宿主侧传的 60/120s 超时对容器执行不生效，只有输出超 100 000 字符会截断 |
| 谁能教它跑 | `skill-management/SKILL.md:17-18`（**被 `SkillCatalog` 索引、会进 `list_skills`**）第 3 行就写着"使用 download_skill.py 从 URL 下载技能包"并给出完整命令行 |

#### 10.1.4 `curl | bash` 那一类文本在哪、会不会被读到

| 项 | 实测 |
| --- | --- |
| 文件 | `src/skills/pdf-image-text-extractor.md:23,26` —— 两条"管道进 bash 执行远端安装脚本"的命令行 |
| 文件名与内容 | **名不副实**：标题叫 "SkillHub 安装与优先源配置"，与 pdf 图片文本抽取无关 |
| 会不会进系统提示 | 不会。`progressive_skills.py:123-125` 的 legacy 规则：非 `SKILL.md` 且无 frontmatter（description 落在"未提供"）→ **不进 `SkillCatalog.entries()`**（实测索引 9 个 SKILL.md，此文件不在其中） |
| 但会不会被读到 | 会。`skills_sync.py:132-136` 把 `src/skills/**` 全量上传（实测磁盘 17 个文件，跳过 3 个 `__pycache__/*.pyc`，**上传 14 个**），这个 md 原样落在容器 `/skills/pdf-image-text-extractor.md`；模型可用 `read_file` 直接取，也可用 `execute` 直接执行 |
| 结论 | 教唆面**不靠提示词注入**也成立，它是"放在共享目录里的一份可直接照抄的操作手册" |

#### 10.1.5 引用面（决定"删了会不会有事"）

- 全仓（含前端 ts/tsx）对 `download_skill` 的引用只有 **3 处**：脚本自身 docstring（`:3`）与
  `SKILL.md:17`、`:18`。**没有任何 py 代码引用它。**
- `src/test/` 对 `download_skill` 与 `pdf-image-text-extractor` 的引用：**0 处**。
- 宿主侧真正在用的安装路径是 `install_skill`（`web_fetch.py:529`，`main_agent.py:296,303` 已注册为工具），
  它自带 `_unpack_archive` / `_check_archive_budget` / `_member_rel_path` 三件套，**与这个脚本零关系**。

#### 10.1.6 底座：沙箱加固整条没生效（本轮最重要的发现）

| 证据 | 实测 |
| --- | --- |
| 代码 bug | `sandbox_setup.py:136`：`security_opts.append(f"seccomp={seccomp_path}")` —— 拼的是**路径**，而第 92-93 行明明已经把 JSON 内容读进 `seccomp_profile` 变量了，却没用 |
| Docker 侧后果 | `.tmp/backend_p25.log:8`：`Secure sandbox creation failed (500 Server Error ... /start: Internal Server Error ("Decoding seccomp profile failed: invalid character 'C' looking for beginning of value")), falling back to basic mode`。那个 `'C'` 就是 `C:\Users\...` 的首字符 —— 报错信息与 bug 完全对上 |
| 静默降级 | `:171-193`：`except Exception` → warning 一行 → 用**不带任何安全参数**的 `containers.run(...)` 再建一次，函数照常返回可用 sandbox |
| 预热池走的就是这条路 | `sandbox_manager.py:190-195`：`_create_warm_container()` → `create_secure_sandbox(config)` |
| 在跑容器的实际形态 | `erp-sandbox-warm-63ad44678743 / -fad3abc4d75d / -fd77884432c5`（Up 25-28h）**三台一致**：`ReadonlyRootfs=false`、`CapDrop` 无、`SecurityOpt` 无、`PidsLimit` 无、`Memory=0`、`NanoCpus=0`、`NetworkMode=bridge`、`User=""`、`Privileged=false` |
| 容器内实测 | `os.getuid()=0`；`/`、`/etc`、`/usr/local/lib` 的 `os.access(..., W_OK)` **全 True**；`curl`/`wget` 未安装，但 `bash` 与 `python` 在 —— 而这个脚本用的正是 `urllib`，不需要 curl |
| 网络可达 | `172.17.0.2:27017`（`erp-mongodb`，`--bind_ip_all`）**OPEN**；`https://github.com` 返回 200（容器有公网出口）；宿主回环 `172.17.0.1:8000/9000/27017` 全部拒绝 |
| 加固参数其实写全了 | `:106-138` 的 secure 分支本来就有 `read_only`、`mem 512m`、`cpu 1.0`、`pids 256`、`tmpfs /tmp 128m` + `/workspace 256m` + `/skills 128m`、`cap_drop ALL` + 四个最小 cap_add、`no-new-privileges`。也就是说这不是"没设计"，是**一行传参写错 + 一处静默回退**把整套设计废掉了 |

**这条发现回头影响 P3 的结论**：`2821d54` 的取舍里写着"`download_skill.py` 跑在容器内，不属宿主出口面"。
以当时和现在的容器形态（uid 0、根可写、有公网、无 seccomp、能直连 mongo），
"在容器里"并不构成风险隔离，只是换了个地方执行。P3 那两句仍然成立（宿主出口确实被守住了），
但**容器出口的账没人付** —— 这正是 P6 的来由。

### 10.2 三条需要确认的口径（每条给选项与实测代价）

#### 决策一：`download_skill.py` 怎么处置

| 选项 | 内容 | 实测代价 / 风险 |
| --- | --- | --- |
| **A（推荐）删掉，容器侧不再自带下载** | 删 `download_skill.py`；`SKILL.md` 的"下载技能"一节改写成"调 `install_skill` 工具"，生命周期其余三步（创建/测试/分配）保留 | 10.1.5 已证：代码引用 0、测试引用 0，删除**不影响任何现有执行路径**；`skills_sync` 上传数 14→13（少 1 个 py + 少 1 个 pyc 本来就跳）。唯一代价是"在容器里手工装离线包"这个操作手册没了 —— 而它本来就没有工具支撑 |
| B 保留脚本但"无网络化" | 去掉 `urlretrieve`，参数从 `--url` 改成 `--local-zip`；解压改为**先落 staging、整包校验（复用 P3 语义：成员名越界/symlink/非普通成员 → 整包拒绝；预算 200/50MB/100:1/5MB）通过后**再发布；目标已存在同名文件 → 拒绝覆盖 | 保住"容器里解包"能力的代价是要新写 60-90 行校验代码，且这些语义**宿主侧已经有一份**（`web_fetch.py` 的 `_member_rel_path`/`_check_archive_budget`）—— 等于在两个语言环境里维护同一套规则，正是 P3 反向对照里最容易漂移的那类重复 |
| C 只在 `extractall` 前面加"先验后解" | 保留 `urlretrieve` 与任意 `--target`，只把 `os.walk`+frontmatter 提前 | **不建议**：10.1.1 的四点里它只解掉"顺序"这一点，出站无门禁（能打内网与 mongo）、无预算（zip 炸弹）、同名覆盖三点全留。单加这一条反而给守卫一种"已经处理过了"的外观 |

我的建议是 **A**。若你认为容器内解包是必须保留的能力，则 **A + B**（删下载、留一个纯解包校验器），
**不要 C**。

#### 决策二：`curl | bash` 这类"把远端脚本直接喂给解释器"的指令怎么限制

先说清一件事：**下载与执行不该共处一行**这条约束，落在"仓库里静态存在的文本"上，
比落在"运行期命令字符串"上有效得多。原因是 10.1.3 —— 命令字符串是模型现造的，
`bash -c` 收什么我们就执行什么，任何运行期文本黑名单都能被拆字符绕过（`'c'+'url'`、变量、base64 再解），
而这轮要拦的东西**全部来自仓库里两份静态文本**，是可以被结构性钉死的集合。

| 选项 | 内容 | 实测代价 / 风险 |
| --- | --- | --- |
| **A（推荐）删文件** | `src/skills/pdf-image-text-extractor.md` 整份删除 | 10.1.4：它**不被 `SkillCatalog` 索引**（不进 `list_skills`）、文件名与内容名不副实、内容通篇是第三方 CLI 的安装与"设为优先源"话术，与本项目 ERP 采购技能库无接口关系。删除后 `skills_sync` 少传 1 个文件；**没有任何代码读它** |
| B 保留但改写 | 把两条管道命令删掉，只留"这个能力在本项目里由 `install_skill` 提供"的说明；同时给它补 frontmatter 让它变成**受索引**的正常技能 | 保住文档、去掉教唆。代价：一旦补 frontmatter 它就进 `SkillCatalog`，等于把一个第三方商店的安装话术提升为正式技能 —— 与"只允许一条安装路"的方向相反 |
| C 给 `execute` 加命令白名单 | 在 `CustomOpenSandbox.execute` 前插一层命令校验，只放行固定前缀 | **不建议单独做**：如上，文本黑名单在 `bash -c` 上没有对抗强度；而且白名单要放行 `python` / `pip install` / `find` / `grep` / `tar` 才能不破坏现有流程（实测 `custom_opensandbox.py:324`、`chart_generator.py:287`、`user_skills_restore.py:191` 三处依赖容器内 pip），放行 `python -c` 就等于把白名单旁路开回去。真正能兜住它的是决策三的容器加固，不是这层字符串匹配 |

我的建议是 **A**；若你想留着这份说明，走 B 但**不要补 frontmatter**。C 归到 10.6 本轮不做。

#### 决策三：`sandbox_setup.py` 的"seccomp 传路径 + 静默回退"要不要本轮一起修

这是本轮唯一"超出你给的题面"的决策项，但它决定了前两条的定性：只要容器仍是 uid 0 + 根可写 + 有公网，
"清理容器侧下载路"就是纯减法（少一个洞）而不是补防护。

| 选项 | 内容 | 实测代价 / 风险 |
| --- | --- | --- |
| **A（推荐）修传参 + 去掉静默** | ① `:136` 改成把**已读入的 JSON 内容**传进 `security_opt`；② `:171-193` 的回退不再返回 basic 容器 —— 加固失败就抛，让上层（预热池 `sandbox_manager.py:182` 已有 `except` 记 error）明确"这次没有沙箱" | 代码上是两行。风险是**加固真的生效后的第一连锁**：secure 分支早就为 `/tmp`、`/workspace`、`/skills` 挂了 tmpfs（`:112-118` 的注释就是为只读根写的），所以 `skills_sync` 与 `install_skill` 的落点在参数上已经可行，但**从未在真实加固容器里跑通过**。因此实施第一步必须是真机建一个加固容器，逐项验：`mkdir /skills`、`write_file`、`pip install --target /workspace/python-packages`、`tar` 解包、`execute` 的 5 个运行时探测。另外 `cap_drop ALL` + `cap_add CHOWN/SETUID/SETGID/DAC_OVERRIDE` 是否会打断 `pip`（实测宿主 `PIP_TARGET` 已注入），也只有真跑才知道。**这是本条唯一不能用离线数字担保的部分** |
| B 本轮只记录，不动代码 | 把发现与复现写进本文档，另开 P6b | 零风险。代价：本轮之后所有"容器里有防护"的表述仍然只能是反话；`test_sandbox_lifecycle`（11 项）测的也是配置对象而不是真实容器参数 |
| C 顺手再收网络 | `network_mode` 从 `bridge` 改 `none` | **不建议本轮做**：实测容器需要出站的不止这个裸脚本 —— 依赖安装至少有 3 处走容器内 `pip`（见 C 选项在决策二里列的行号），改 `none` 会当场打断 `install_skill` 的第 5 步和图表/matplotlib 兜底安装。要做也得先给"依赖安装挪到哪"一个答案 |

我的建议是 **A**，且单独成一个 commit（与"删脚本/删文档"分开），因为它的验证方式（真机建容器）与另外两条（离线 AST 守卫）完全不同。
若你希望本轮保持纯减法、不引入任何真实容器行为变化，就选 **B**，我把它原样记成待办。

### 10.3 设计（改动清单，确认口径后实施）

按"每条防线都有唯一归属、且都能被一条测试钉住"来排：

1. **删除容器侧第二份下载实现**（决策一 A）
   - 删 `src/skills/main/skill-management/download_skill.py`。
   - `SKILL.md`：第 1 节"下载技能"改成 `install_skill(url, skill_name)` 工具用法 + "宿主下载→沙箱校验→复制回宿主"
     这条唯一路径；注意事项里补一句"技能目录内不提供任何自取网络的脚本"。
2. **删除管道执行手册**（决策二 A）：删 `src/skills/pdf-image-text-extractor.md`。
3. **不新增任何运行期命令字符串校验**（决策二 C 明确不做），改为两条**离线结构性守卫**（见 10.4）。
4. **容器加固修复**（决策三 A，独立 commit）：`sandbox_setup.py:136` 传 profile 内容；
   `:171-193` 回退改为抛异常，并把原始异常信息带进 `SandboxHardeningError`（不再只有一行 warning）。
   同时给"basic 模式"这条路一个显式开关：默认关闭，只有环境变量显式声明才允许降级 ——
   这样"没防护"必须是一次有意决定，而不是一次事故。
5. **`execute` 的审批档位要成文**（不动语义，只入清单）：仿 P4 的做法，把"模型可达且不经 HITL"
   这件事写进 `docs/AUTH_DESIGN.md` 与本节的守卫清单，测试钉住"名单一致"，
   将来谁给 `execute` 加了审批、或新增了同类工具，测试要求同步声明而不是默默漂移。

### 10.4 测试与反向对照计划（规矩：拆防线必须红，且能指认是哪条规则炸的）

新模块 `src/test/test_container_skill_surface.py`，**结构守卫用 AST，不用文本 grep**；
唯一允许文本匹配的是"自然语言教唆面"那一条，理由在 10.2 决策二已经写清（它针对的是给人读的手册文本，
不是执行路径，所以不存在被拆字符绕过的问题）。

| 编号 | 守卫 | 反向对照（必须红 + 归属） |
| --- | --- | --- |
| S1 | AST 扫 `src/skills/**/*.py`：不得出现网络原语（`urllib.request.urlretrieve`/`urlopen`、`http.client`、`socket.connect`、`requests.*`、`httpx.*`）与执行原语（`subprocess.*`、`os.system`、`eval`、`exec`） | 把 `download_skill.py` 原样放回 → 红，异常文案点名 `urllib.request.urlretrieve`；再单独放回一份只有 `subprocess.run` 的假技能 → 红且点名 `subprocess`，证明两类规则各有归属而不是同一条兜底 |
| S2 | AST/结构层面：`skill-management/SKILL.md` 的"下载"一节不得再指向仓库内脚本，必须写 `install_skill`；用 frontmatter 与标题切块定位，不按整文件字符串比 | 恢复原第 17-18 行 → 红，报出命中的小节标题 |
| S3 | 教唆面（唯一文本匹配项）：`src/skills/**/*.md` 不得出现"管道进解释器"形态（`\| bash`、`\| sh`、`\| python`）与 `--url` 形式的自取下载指令 | 放回被删的那个 md → 红，报出**文件名 + 行号**；只放一行注释性的 `\| python3` → 也必须红，证明不是靠文件名匹配 |
| S4 | 同步面：用内存假 backend 记录 `SkillsSyncMiddleware` 的 `write_file` 路径集合，断言集合里**不含** `download_skill.py` 与 `pdf-image-text-extractor.md`，且总数由 14 → 13 | 在 `src/skills/` 临时补一个 `zz_probe.md` → 计数变 14，红；证明这条断言真的在数同一批文件，而不是硬编码通过 |
| S5 | （仅当决策一选 B）对保留下来的解包器跑 payload 矩阵：`..` 成员、绝对路径成员、symlink 成员、成员数 201、声明总量 60MB、压缩比 200:1、单文件 6MB、目标目录已存在同名文件 → 断言**整包拒绝 + 目标目录零落盘 + 同名不覆盖** | 逐个拆：只关预算 → 炸弹那两例红；只关成员名规则 → `..` 与绝对路径两例红；把"先解后验"改回来 → "零落盘"断言红。每例异常文案带规则名 |
| S6 | （仅当决策三选 A）`create_secure_sandbox` 的两条：① 用假 docker client 捕获 `containers.run` 的 kwargs，断言 `security_opt` 里 `seccomp=` 后面的串 `json.loads` 成功且首字符是 `{`；② 假 client 在 secure 分支抛 500 → 断言**抛出**而不是返回 sandbox 实例 | ① 改回 `f"seccomp={seccomp_path}"` → 红（`json.loads` 炸在 `'C'`，正是宿主日志里那个字符）；② 把 `raise` 换回 warning + basic 建容器 → 红。这两条是本轮**性价比最高**的：纯离线、直接钉住 10.1.6 那个真实事故 |
| S7 | 审批档位清单一致：解析 `config.py` 的 `INTERRUPT_*` 名单，断言 `execute` 处于"已知且被记录为不经审批"的状态；名单变化而未同步 → 红 | 从清单里删掉 `execute` 那一行 → 红（这测的是"漂移"，不是"拦截"，文档里要这么写清楚） |

反向对照按 P4/P5 的做法**落盘执行**（`.tmp/` 下一性次脚本 + 备份目录 + sha256 校验还原），
红/绿数字与"由对照暴露后反过来改代码或改测试"的处数一并写进 10.7 实施记录。

真机部分（只有决策三选 A 才需要）：建一个加固容器实测 10.2 决策三列的五项，
测完按规矩**只 stop 不 rm**，并把留下的容器名与状态在文档里披露。

### 10.5 预期数字（出稿时的估计，实施后以实测值替换）

- 离线基线：当前全量 **555** 项。
  - 决策一 A + 决策二 A（纯删）+ S1/S2/S3/S4/S7：预计 **+25 ~ 35**。
  - 决策一若选 B（保留解包器）：S5 的 payload 矩阵再加 **+20 ~ 28**。
  - 决策三若选 A：S6 **+2 ~ 4**（纯离线部分）。
  - 合计区间 **585 ~ 620**；记忆层 34 项与前端三条 check（45 / 21 / 17）本轮不动。
- 现有相关模块（作对照基线，不改）：`test_archive_defense` 28、`test_ssrf_net_guard` 38、
  `test_skill_command_quoting` 22、`test_sandbox_ownership` 25、`test_sandbox_lifecycle` 11、
  `test_progressive_skills` 19。
- 同步文件数：`src/skills` 磁盘 17 → 删 2 个 py/md 后 15（其中 `__pycache__` 3 个仍被跳过），
  `skills_sync` 上传 **14 → 12**；`SkillCatalog` 索引数 **9 → 8**（少 `skill-management` 里的 py 不算，md 本来就没进）。
  —— 实施后必须实测复核这两个数，别把估计当结论。

### 10.6 本轮明确不做

- **不给 `execute` 加运行期命令白名单**（决策二 C，理由与可绕过性写在 10.2）。
- **不动容器网络模式**（`bridge` → `none` 会打断三处容器内 pip 安装，见 10.2 决策三 C 的行号）。
- ~~**不修 `execute` 的 `timeout` 参数被忽略**这个问题（`custom_opensandbox.py:98-157` 收参不传参）：
  它是真缺陷，但属于沙箱资源治理，与"下载/执行面"不同一条线；决策三选 A 之后有 pids/cpu 上限兜底，
  风险降级为"慢"而不是"失控"。**记为待办**。~~ → **已由 10.11 收口**（2026-10-25 同日）。
- 不做 DNS rebinding 防护、不加 MCP token / `X-Service-Key`（沿用 P3/P5 的未做记录）。
- **不删**任何已退出容器：`docker ps -a` 实测还有 7 台 `erp-sandbox-warm-*` 处于 Exited(137)（2 周前），
  按"只 stop 不 rm"的规矩原样留着。顺带记录一个事实：本项目自己的代码里就有
  `existing.remove(force=True)`（`sandbox_setup.py:160-163`、`:179-183`），
  也就是说每次重建同名容器都会真删一台 —— 这是既有行为，本轮不改。
- 不把下载根目录、`read_file` 文本静默截断这些 P5 遗留项混进本轮。

### 10.7 附带处置：`src/download/` 空目录（用户已授权我自己定）

**决定：删。** 依据：`git ls-files src/download` 为空（从未跟踪过任何文件）、
P5 之后代码里已无一处引用该路径、`web_main.py` 的 `mkdir` 也已随 P5 换根，所以它在磁盘上只是历史残留。
用 `rmdir`（仅在目录为空时才成功）执行，不递归删任何东西。
`.gitignore:38` 那行 `src/download/` **保留** —— 它是"旧根曾经在这里"的可查证据，
第 36-37 行的注释已经说明了它的历史身份；保留成本为零，删掉反而让 P5 的换根叙事缺一处锚点。
（补充事实：git 不跟踪空目录，所以这一步不会出现在任何 diff 里。）

### 10.8 P6 实施记录（2026-10-25，三条口径同日确认为 A / A / A）

#### 10.8.1 落点与实测数字

两个 commit，按用户"每完成一次修改就提交一个"的规矩分开：

- `7241191`（决策一 + 决策二）：删 `src/skills/main/skill-management/download_skill.py`（78 行）与
  `src/skills/pdf-image-text-extractor.md`（63 行），顺带清掉一份已经对不上源码的陈旧
  `__pycache__/download_skill.cpython-312.pyc`；`SKILL.md` 第 1 节改成 `install_skill(url, skill_name)`
  的工具用法 + 守卫四步；新增 `src/test/test_container_skill_surface.py`。
- `f76c767`（决策三）：`sandbox_setup.py` 的 `security_opt` 改传**档案内容**、新增
  `SandboxHardeningError` 与 `_load_seccomp_profile` 的前置校验、取消静默降级（改为显式开关）、
  新增 `_discard_partially_created`；`seccomp.json` 补两项 syscall；新增
  `src/test/test_sandbox_hardening.py`。
- `src/download/` 空目录已按 10.7 用 `rmdir` 收掉，`.gitignore` 那行按要求保留。

数字（全部实测，不是估计）：

| 项 | P6 前 | P6 后 | 说明 |
| --- | --- | --- | --- |
| 离线全量 | 555 | **579** | `Ran 579 tests ... OK, skipped=1`（唯一 skip 仍是本机无建符号链接权限那条）。555 → 567（`7241191`）→ 579（`f76c767`） |
| 新测试 | — | **24 项**（12 + 12） | 设计稿 10.5 估的是 **30 ~ 60**，偏低的那半原因见 10.8.4 |
| 技能目录磁盘文件（不含 `__pycache__`） | 14 | **12** | 其中 9 个 `SKILL.md` + 1 个 `chart_params.md` + 2 个业务 `.py` |
| `SkillsSyncMiddleware` 上传集合 | 14 | **12** | 真机日志：`Skills synced: 12 uploaded, 0 deleted (total: 12 files)` |
| `SkillCatalog` 的 `SKILL.md` 索引数 | 9 | **9（不变）** | 10.5 写的"9 → 8"是**错的**：被删的是一份 `.py` 和一份非 `SKILL.md` 的 md，两个都不进索引 |
| seccomp 白名单名字数 | 341 | **343** | 补 `arch_prctl`、`ioctl`；diff 只有 2 行 |

#### 10.8.2 13 次落盘反向对照（驱动脚本 `.tmp/zz_p6_reverse_controls.py`，不进仓库）

每个控制只改一处 → 跑对应模块 → `finally` 按字节还原并核 sha256 → 新建的探针文件在控制内删。
**红项数按 unittest 的口径统计，subTest 级**（一条用例里 3 个 subTest 失败记 3），这一点前几轮没写明，
容易被拿去和"用例数"混着比，所以这里显式声明。

| 编号 | 拆掉的防线 | 红 | 炸的具体位置 |
| --- | --- | --- | --- |
| R1 | 从父提交原样放回 `download_skill.py` | 4 | `test_no_undeclared_primitive`（S1 点名 `net:urllib.request`）、`test_removed_files_stay_removed`、`test_p6_removed_paths_are_not_uploaded`、`test_upload_set_matches_manifest`（S4） |
| R2 | 放回那份管道执行手册 | 4 | `test_no_pipe_to_interpreter_in_any_skill_doc`（报文件:行号）+ 上面 S4/删除清单那三条 |
| R3 | 往一份**正常**的 md 末尾追加一行"远端脚本直接进 shell"的指令 | 1 | 只有 S3 红 —— 证明 S3 不是靠文件名匹配 |
| R4 | 新增一个技能目录，脚本里只放 `subprocess` | 2 | `test_no_undeclared_primitive` 点名 `exec:subprocess` + S4 集合数变 14 |
| R5 | `SKILL.md` 第 1 节改回旧的那条仓库内脚本下载指令 | 1 | `test_install_section_points_to_the_host_tool`（小节定位，不看整文件） |
| R6 | 清单里给 `fetcher.py` 多声明一种能力 | 1 | `test_manifest_has_no_drift` —— 清单↔代码双向核对里"声明了但代码里没有"那一半 |
| R7 | 把 `execute` 加进 `INTERRUPT_REQUIRED_TOOLS` | 1 | `test_execute_approval_state_matches_manifest`（测漂移，不是测拦截） |
| R8 | 从必需审批名单里改掉 `order_create` 的键名 | 1 | `test_business_write_tools_stay_approved` —— 审批名单本身也在钉，少了就是回退 |
| R9 | `security_opt` 改回传**路径** | 3 | 同一条 `test_security_opt_carries_profile_content` 的三个 subTest：可 `json.loads`、与文件文本相等、不含宿主路径形态 |
| R10 | 把"默认拒绝降级"的闸门判断改成永真 | 1 | `test_raises_and_does_not_build_unhardened_container` |
| R11 | 档案里删掉 `arch_prctl` | 1 | `test_builtin_profile_can_boot_glibc` |
| R12 | `read_only` 默认值改 `False` | 2 | `test_other_hardening_kwargs_present` + 连带 `test_use_seccomp_false_is_an_explicit_choice`（它也断言了 kwargs 形态） |
| R13 | 档案缺失时 `return None`（= 就当没开 seccomp） | 1 | `test_missing_profile_raises_before_docker`（"在 `docker.from_env` 之前"就抛） |

**13/13 红到位，23 项次红，还原 sha256 全部一致，跑完 `git status` 干净。** 两处要如实说的：

1. 前 5 个控制与后 8 个控制是**分两趟**跑的 —— 第一趟在 R6 的驱动脚本里踩了一个多写的右括号
   （正则 `unbalanced parenthesis`）而中止。崩点在该控制的 `mutate` 之前，盘上没留东西，
   R1~R5 的数来自第一趟，R6~R13 来自第二趟，两趟各自的基线都先测过是 0 红。
2. **R10 只红 1 条，比预期少。**"显式开关打开时允许降级"那两条在闸门被拆掉之后**仍然绿**：
   它们断言的只是开关打开后的形态，闸门是不是被绕过它们管不着。这不影响 R10 的结论
   （ raise 路径确实被钉住了），但它是本轮唯一一处"红得比设计稿少"，按老规矩记在案而不是抹平。

#### 10.8.3 由测试与实测反过来改代码 / 改测试的六处

1. **S1 从"一律禁止"改成"显式清单"。** 设计稿写的是 AST 禁掉技能目录里所有网络与执行原语，
   第一版实现当场红：`web-content-fetcher/fetcher.py` 与 `web-scraper/scraper.py` 是业务功能，
   确实 `requests.get` + `subprocess.check_call`（pip 装依赖）。改成清单为真相 + 双向核对（沿用 P4 的口径），
   红线仍然是硬的，只是**新增一条出口必须显式写进清单**这件事变成了必须做的动作。
2. **假 docker client 起初只在成功时记录 kwargs** → 2 条红（`1 != 2`、`0 != 1`）。
   改成**先记录再抛异常**，这才符合 Docker 的真实行为：`create` 是成功的，`start` 才返回 500。
   这一改让"原始异常被保留"这类断言有了可查的对象。
3. **两处测试自身的错**：`mock.patch(ss.sandbox_logger)` 这种字符串 patch 用法无效（改
   `mock.patch.object(ss, "sandbox_logger", logger)`）；探针把非法 JSON 写进包目录（改
   `tempfile.TemporaryDirectory()`）。另外"原始 Docker 报错文本必须传下来"这条断言原先挂在
   `logger.error` 上，挪到了抛出的异常消息上 —— 抛异常才是这条防线的产物。
4. **档案本身不可启动 —— 设计稿完全没预见，纯离线测试也测不出来。** 修完传参之后真容器
   `exit 127` + `Fatal glibc error: Cannot allocate TLS block`。二分：不带自定义 seccomp、其余加固全上（V1）
   一切正常；带仓库里那份档案（V2 多架构 / V3 仅 x86）都死 → 问题在档案内容而不是架构字段。
   根因是那份手删出来的 341 项白名单里缺 `arch_prctl`（glibc x86-64 初始化 TLS 必需）和
   `ioctl`（python 的 `isatty`、pip、git 都要）。补这两项（V4）后功能检查全过。
   落盘是 2 行 diff，并**新增一条结构性离线用例** `test_builtin_profile_can_boot_glibc`
   （断言这两个名字必须在册，docstring 里写清 V1/V2/V3 的实测证据）—— 否则这个洞下次还是只有真机能发现。
5. **探针自己的账**：那一轮报"容器内实际 14 个"而上传只有 12，是探针在同步之前自己往
   `/skills/probe/` 写了 2 个文件又被 `find /skills -type f` 数了进去。属于探针计数问题，
   已在探针里排除 `/skills/probe/*`，复跑后 **23 项全过**（10.8.5）。
6. **一次容器重启后 `/skills` 是空的**，一度像"同步没生效"。实测确认不是缺陷：`/skills` 是
   tmpfs 挂载（`rw,nosuid,nodev,size=128m`），内容按设计随容器生命周期消失，必须由
   `SkillsSyncMiddleware` 重新铺 —— 这条事实写进 10.8.6 的运维口径。

#### 10.8.4 与设计稿的偏离（连同新代价）

- 10.4 的 **S5 整行作废**：决策一选 A 之后"保留下来的解包器"并不存在，而它要防的经典 zip-slip
  靶子本身已被 10.1.2 实测证伪（宿主 3.12.9 / 容器 3.11.17 同一份探针，目标目录外落盘 0）。
- 10.5 预估 **30 ~ 60 项**，实测 **24 项**。差额几乎全在 S5 那块 payload 矩阵上；
  设计稿当时的估计是按"保留解包器"算的，这属于估计口径没跟着决策走，不是防线缩水。
- 10.4 的 S4 行写"总数由 14 → 13"，**错**：两个被删文件都真的在上传集合里，实测 14 → **12**。
- 10.5 的 `SkillCatalog` **9 → 8**，**错**：实测 9 → 9（见 10.8.1 表）。
- **新增**一处改动不在 10.3 的清单里：`seccomp.json` 补 `arch_prctl`/`ioctl`。它是实施中被真机逼出来的
  必要组成 —— 不改就一条功能都跑不起来，"修加固"会退化成"关掉加固"。

#### 10.8.5 真机复验（决策三选 A 的前置约定）

`.tmp/zz_p6_hardened_probe.py` 走的是**产线代码路径**（`create_secure_sandbox` + `SkillsSyncMiddleware`），
容器名 `zz-p6-hardened-probe3`：**合计 23 项，失败 0 项**。其中 **20 项是断言**：

- HostConfig 形态：`ReadonlyRootfs=true`、`CapDrop=['ALL']`、`PidsLimit=256`、`Memory=536870912`、
  `NanoCpus=1000000000`、三个 tmpfs（`/skills` `/tmp` `/workspace`，尺寸与设计一致）、
  `SecurityOpt` 里 `seccomp=` 后面首字符是 `{`（len=6593）且 daemon 侧可解析、`no-new-privileges:true` 与它共存。
- 容器内真实后果：`/usr/local/lib/python3.11/site-packages` **写不进去**（断言 `Read-only file system`）；
  `/skills` `/workspace` `/tmp` 可写；`python3 3.11.17` 能跑；
  `tar`、`zipfile`/`shutil`、`pip install` 到 `PIP_TARGET=/workspace/python-packages` 并可 import、
  多线程 + 子进程都在白名单内；`NoNewPrivs: 1`；`backend.write_file/read_file` 往返；
  技能同步 12 个文件、0 失败。
- 另有 **3 项按设计只记录不断言**（`record(..., True, 输出)` 这种形态）：`NetworkMode` 与容器出网面
  （`pypi.org` / 宿主网关端口实测 OPEN）—— 本轮明确不动 `network_mode`，把现状钉成可对比的证据；
  以及 `id -u; touch /etc/...` 那一条，它打印的是 uid 0 与 `/etc` 的 `Read-only file system`，
  作为证据展示而不是判定（真正的只读判定在上一条 site-packages 那里）。
  **口径要说清**：23 项里的"失败 0"是这 20 条断言的 0，不是 23 条判定。

测完 **只 stop 不 rm**。本轮为取证留下、当前全部处于 stopped/exited 的容器：
`zz-p6-hardened-probe`（档案修复前，exited 127）、`zz-p6-hardened-probe2`、`zz-p6-hardened-probe3`、
`zz-p6-v1-noseccomp`、`zz-p6-v2-multiaarch`、`zz-p6-v3-x86only`、`zz-p6-v4-patched`（后四台是 seccomp 二分用的）。
**没有删除过任何容器**；`sandbox_setup.py` 里既有的 `existing.remove(force=True)`（本轮未改）只会在
按**同名**重建时触发，本轮没有走到那条路径。

#### 10.8.6 新代价与运维口径

- **已经在跑的 3 台 warm 容器仍然无防护**：`erp-sandbox-warm-63ad44678743` / `-fad3abc4d75d` /
  `-fd77884432c5`（Up 26~28 小时，都创建在修复之前）。修复只作用于**新建**容器，
  而 `_restore_from_mongodb` 仍可能把旧容器名交回给请求。所以"容器里执行所以风险有限"这句话
  **在这批 warm 池被回收之前仍然不成立**。回收动作涉及删容器，按规矩交给人决定，本轮没有动。
- **降级现在会硬失败**：以前是静默换成 basic 容器、上层完全无感；现在抛 `SandboxHardeningError`
  并把原始 Docker 报错一起带出来。确需降级必须显式设 `SANDBOX_ALLOW_BASIC_FALLBACK=1`
  （**调用时**读取而不是 import 时取值，所以运维能在运行期打开、测试也能钉住），
  且日志是 ERROR 并含 `UNHARDENED`。取舍是：档案再次损坏时表现为"起不来"而不是"裸奔"。
  **【本条已被 10.9 推翻】**那个环境变量当天就被判定为后门并整体删除：它确实是"有意的决定"，
  但决定的粒度错了 —— 拨一次就改变这台机器上**所有后续容器**的形状，而调用方拿到的
  仍然是"沙箱已就绪"。现在的口径是"要更弱的容器只能在调用点构造 `SandboxConfig`"。
  这条记录保留原样，是为了留下"加开关"这个想法确实被认真考虑过又被否决的轨迹。
- **`/skills` 是 tmpfs**：容器重启即空，技能靠 `SkillsSyncMiddleware` 重铺；
  任何"往 `/skills` 塞东西并期望它持久"的想法都不成立。
- seccomp 白名单现在是 343 项，**按"跑通 21 项功能断言"倒推得来**，不是按最小权限正推。
  将来容器里换运行时（node、git-lfs 之类）大概率再撞白名单，处理路径应该照本轮：
  先二分确认是档案内容问题，补名字，并**给补进去的名字配一条结构性离线用例**。

### 10.9 收口第二轮（2026-10-25）：容器大扫除 + 降级开关整体删除

用户给的顺序是"先做运维再改代码"，四项：容器大扫除、拔掉降级后门、修 `read_file` 静默截断、
补 `exec_run` 的 timeout。前两项在本节，后两项在 10.10 / 10.11。

#### 10.9.1 容器大扫除（纯运维，不进 diff）

P6 落盘实测与反向对照期间留下的 **7 台 `zz-p6-*` 探针容器按用户明确授权 `docker rm` 删除**
（这是"只 stop 不 rm"规矩的一次点名例外：对象是探针容器，用户原话"直接 docker rm 掉那 7 台探针容器"）。
复核结果：`docker ps -a` 里已无任何 `zz-` 前缀容器，本项目侧只剩
`erp-sandbox-warm-63ad44678743` / `-fad3abc4d75d` / `-fd77884432c5` 与 `erp-mongodb`；
其余是别的项目（mianshiya / dify / smart-cs / ai-commerce）的在制容器，一台没碰。

**顺带把 10.8.6 第一条测实了**：那 3 台 warm 容器**至今仍是一条防护都没有**（`docker inspect` 逐台读
`HostConfig`：`ReadonlyRootfs=false`、`CapDrop`/`SecurityOpt`/`PidsLimit` 无、`Memory=0`、`NanoCpus=0`、
`net=bridge`），创建时间 2026-10-24T02:55~05:12，都早于修复。"只保留必要的 warm 容器"这条指令
让这 3 台活了下来，所以 **10.8.6 那句"容器里执行所以风险有限"到现在仍然不成立** ——
它要靠下次认领时自然老化（`_restore_from_mongodb` 只在容器健康时复用）或被人为回收才会消失。
本轮没有回收它们：删除属于不可逆动作，且 `_persist_to_mongodb` 的 user→container 映射是否还引用着
这三台，我没有逐一核对。

#### 10.9.2 为什么把 `SANDBOX_ALLOW_BASIC_FALLBACK` 删掉而不是留着

10.8.6 把它当成"降级从此是一个有意做出的决定"，取舍写的是"档案再次损坏时表现为起不来而不是裸奔"。
这个说法站不住：它把决定的**粒度**搞错了。开关是进程级的、调用时读取的，
所以它不是"这一次允许降级"，而是"从今天起这台机器上每一台新容器都无防护"，
而调用方、日志、返回值全都照常显示"沙箱已就绪" —— 和它要取代的那次静默降级只差一个人拨动环境变量。
安全沙箱的"要不要弱防护"应该是**调用点的代码事实**（`SandboxConfig(use_seccomp=False)` 可检索、可评审、
可按用例钉住），不是运行期全局状态。所以按用户口径直接删干净：环境变量、
`_basic_fallback_allowed()`、`except` 分支里那台 basic 容器和它的两条 ERROR 日志一起走，
失败只有 `SandboxHardeningError` 这一条出口。

**"删了之后有测试变红说明测试写错了"** —— 红的是 `TestNoSilentFallback` 里那两条
（`test_switch_helper_defaults_off` / `test_explicit_switch_creates_container_but_logs_error`）。
它们的断言形状是"默认关 / 设成 1 就放行并记 `UNHARDENED`"，也就是**在给后门画规格**；
留着它们等于用测试代码给后门续签。改法是期望反过来，两条合一条：

- `test_switch_is_gone_and_env_var_cannot_reopen_it`：`_basic_fallback_allowed` 属性不存在；
  `SANDBOX_ALLOW_BASIC_FALLBACK` 取 `1/true/YES/" True "` 四个值时**仍抛异常**、
  假 client 只被调用 1 次（第 2 次就是降级分支还活着）、`logger.error` 一次没调
  （不存在"降级并记 ERROR"这条路径），且原始 Docker 报错仍在异常里。
- `test_create_secure_sandbox_has_one_creation_call_site`（结构性）：
  `inspect.getsource(create_secure_sandbox)` 里 `client.containers.run(` **恰好一处**、
  函数体不含 `os.environ` / `getenv`。行为用例只能证明"这次没降级"，
  证明不了"没有第二条分支"；旧代码的形状就正是 try 建加固 + except 建 basic 两处调用点。

结构性那条一开始写成 `assertNotIn("environ", src)` 就红了 —— 函数里那个注入容器的
`environment` 字典（`PIP_TARGET` / `PYTHONPATH`）名字里就带 `environ`。断言收窄到
`os.environ` / `getenv` 才对：**这条红是测试写错，不是代码写错**，记下来是因为同一个坑
（"关键词太宽，命中了无关的好东西"）在 P5 的 C1 那轮也踩过一次。

其余核对过、不需要改的：`create_secure_sandbox` 的另两个调用点
（`sandbox_manager._create_warm_container` / `_create_for_user`）—— 前者在预热循环里
`except Exception` 记 ERROR 后继续（结果只是池子少一台，不会产出无防护容器），
后者直接把异常抛给请求方；`SandboxHardeningError` 在 `src/` 里没有其他 catch 点。
`.tmp/zz_p6_reverse_controls.py` 里那句 `text.replace("        if not _basic_fallback_allowed():", ...)`
是已完成的一次性反向对照脚本，不再对当前源码生效，留在 `.tmp/` 不动。

#### 10.9.3 新代价

- **起不来就是起不来**：档案再次损坏（例如有人改了 `seccomp.json` 的 JSON 结构）时，
  预热池 refill 会在日志里连续打 ERROR 且池子为空，请求路径则是直接失败。
  排查手段只剩在调用点临时构造 `SandboxConfig(use_seccomp=False)`，改完要记得改回来。
- **旧的 3 台无防护 warm 容器不会被这次修改影响**：修复只管新建，见 10.9.1。
- 测试净变化：`test_sandbox_hardening` 由 12 条变 12 条（删 2 加 2，其中合并的那条含 4 个 subTest）。
  实际计数以 10.11 后的全量数字为准。

### 10.10 收口第四项（2026-10-25）：`read_file` 文本截断不再静默

用户口径："修 read_file 静默截断：给个明确的截断提示，防坑。"

#### 10.10.1 这条为什么算坑，而不只是"少读了一点"

`cat` 一个超限文件时 **exit_code 仍然是 0**：`execute()` 把输出砍在
`EXECUTE_OUTPUT_CAP_CHARS`（原为函数内字面量 `100_000`）并置 `ExecuteResponse.truncated`，
但 `read_file` 从来不检查这个标志，只把文本往上抛。于是"命令成功"和"读到全文"被混成一件事，
两个后果按严重性排：

1. **`edit_file` 是读-改-写**：`content = read_file(path)` → `write_file(path, content)` 整文件覆盖。
   超限读取的内容一旦被写回，文件其余部分就**静默销毁**了。而旧代码里唯一的判据
   `old_text not in content` 拦不住这种情形 —— 要替换的片段正好落在保留的那一段里时才会真丢数据，
   命中反而意味着通得过。这是 P2 留的遗留项（`read_file_bytes` 的 docstring 里点名过），
   本轮按用户给的顺序收掉。
2. 调用方（经常是模型）拿半份内容继续判断，且 `[output truncated]` 这条裸标记不含路径、
   不含砍点、不含补救办法，多文件混读时无法归属。

#### 10.10.2 改了什么

- `EXECUTE_OUTPUT_CAP_CHARS` / `EXECUTE_TRUNCATION_MARKER` 从 `execute()` 的函数体提到模块级。
  提到模块级不是为了好看：提示文案要**如实报出砍点**，两处各写一份字面量时，
  改了上限而文案没跟上，提示就变成谎话（用例 `test_notice_quotes_the_cap_that_actually_cut_the_text`
  专门盯这个，见 10.10.3 的 R3）。
- 新增内部 `_read_text(path) -> (文本, 是否截断)`：把**标志**留给代码判断用，
  把**警告**留给 `read_file` 拼给调用方。两者混在一个返回值里迟早有人把警告写进文件。
- `read_file` / `cat`：超限时在文末追加 `[截断警告]` 段，写明"这只是前 N 个字符"、
  裸标记和它是同一次截断、要全文走 `read_file_bytes` / `download_files`、
  要分段用 `sed -n`、**别当全文写回**；同时打一条 WARNING 日志（读的人可能是模型，
  日志才是排查时的第一手）。裸标记保留，不破坏既有调用方。
- `edit_file`：读到截断就 `IOError` 拒绝写回，并在消息里给出替代路径。
  拒绝之外必须给出路，否则调用方的合理反应只是换个方式重试同一个坑。

#### 10.10.3 测试与反向对照

新模块 `src/test/test_sandbox_read_truncation.py`，11 项。假只假到 `container.exec_run`
那一层，`execute()` 的砍点、`truncated` 标志、`read_file` 的检查、`edit_file` 的守卫
全部跑仓库实现 —— 把 `execute()` 整个换成"返回定长字符串的假沙箱"也能让断言通过，
但那就没人验证上限在不在、标志有没有传到读侧（P4 那条"合成 spec 吞掉接线在不在"同一个坑）。
覆盖：未超限返回精确原文且不报警；超限的六项断言（保留段开头、裸标记、中文警告、带路径、
带补救、警告位置在正文之后）；边界三态 `cap-1 / cap / cap+1`；提示里的数字与实际砍点同源；
**中文按字符不按字节**（15 万字节 / 5 万字的中文不报警，10 万零 1 个汉字报警且文案口径是"个字符"）；
WARNING 日志；`cat` 继承；`edit_file` 拒绝且**一条写回命令都不发**（用发出去的命令数断言，
光看异常说明不了守卫有没有挡住 `write_file`）；正常编辑仍是 `cat + mkdir + echo` 三条；
非零退出仍是 `FileNotFoundError` 不是 `IOError`；以及把"守卫为什么必要"的前提单独钉一条
（`test_truncated_read_would_destroy_the_tail`：超限读取里 `old_text` 命中、尾部确实没读到）。

反向对照三次，都落盘改源码再还原（`.tmp/zz_item3_cos.bak`），对象是
`src/agent/backends/custom_opensandbox.py`：

| 轮次 | 拆掉的防线 | 红的用例 | 归属与观察 |
| --- | --- | --- | --- |
| R1 | `read_file` 摘掉提示与日志（回到旧行为） | 11 项里 **7 项红**（按 subTest 展开是 10 条红项：8 failures + 2 errors，其中"抠提示里的数字"那条是 `AttributeError`）| 仍绿的 4 项是未超限路径、非零退出形状、两条 `edit_file` 守卫用例（守卫读的是 `_read_text`，不吃这次摘除）—— 红全部落在"提示可见性"一处，归属干净。**另外 `test_sandbox_ownership` 25 项全绿**：P2 那套完全看不出这个回归，只有新模块能看见 |
| R2 | `edit_file` 回到 `read_file` 写法（守卫摘掉） | 恰好 1 红：`test_refuses_and_emits_no_write_command` | 前提那条（`_would_destroy_the_tail`）**仍绿**，这正是它独立存在的意义：它是证据，不是守卫的复读 |
| R3 | 砍点常量改成 50_000，提示文案仍写死 `100,000` | 恰好 1 红：`test_notice_quotes_the_cap_that_actually_cut_the_text` | 其余 10 项全绿 —— 它们都引用常量，所以只有"文案与实现同源"这条能抓到谎话 |

真机复验（`.tmp/zz_item3_real_read.py`，接现有 warm 容器 `erp-sandbox-warm-63ad44678743`，
只在它的 `/tmp` 里生成一个 192,000 字节探针文件，跑完 `rm` 掉；**不新建、不停、不删任何容器**）：

- 容器内 `wc -c` = 192000；`read_file` 返回 **100391** 字符 = 保留 **100000** + 裸标记 + 警告段；
  警告报的数字 = `100,000`；警告出现在正文之后；日志打了 WARNING。
- 对照组 `read_file_bytes`（tar 流）= **192000 字节，全文**。这条是"要全文该走哪"的实证。
- `edit_file` 按预期抛 `IOError`，随后 `wc -c` 仍是 192000 —— 守卫在真实链路上确实没写回。

离线全量：579 → **590**（+11）。

#### 10.10.4 顺带发现与本轮明确没做

- **新发现（真缺陷，未修）**：`write_file` 把内容 base64 后**整段塞进 `bash -c` 的那一个参数**，
  受 Linux `MAX_ARG_STRLEN`（每参数 131072 字节）约束。二分实测（`.tmp/zz_item3_argv_limit.py`）：
  能写成功的最大原文 **98,259 字节**，对应命令行 ≈ 131,012 字符；再大就
  `exec /usr/bin/bash: argument list too long`。它是**响亮失败**（抛 `IOError`），
  不像本轮修掉的那条那么阴，但形状和 P2 那个"73KB 图表读不出来"是一对 ——
  写侧也有一条隐形尺寸墙。正解是写侧也改走 `put_archive`（tar 流，与 `read_file_bytes` 对称），
  属另一轮，本轮没动。
- `glob` / `grep` 的 `head -200` / `head -100` 同样是静默截断（结果集不全却不报警），
  本轮只按用户点名的 `read_file` 收口，没扩大范围。
- `execute()` 的上限单位仍是**字符**（`errors="replace"` 之后的 str 长度），
  中文文件"10 万字符"可能是 30 万字节。这条由 `test_cap_counts_characters_not_bytes` 钉住，
  改成字节口径时那条用例会要求连文案一起改。
- `read_file` 没有换成 tar 流：换成 `read_file_bytes` + 解码能彻底消掉上限，
  但那会把"给模型看的文本读取"变成无界内容灌进上下文，属另一个决定（分页/截断策略），
  不在"给个明确的截断提示"这条口径里。

### 10.11 收口第四项（2026-10-25）：`execute(timeout=...)` 真的生效

用户口径："补 `execute` 的 `timeout`"（10.6 里挂着的那条待办）。

#### 10.11.1 事实前提（`inspect` 实测，不是回忆）

```
Container.exec_run(self, cmd, stdout, stderr, stdin, tty, privileged, user,
                   detach, stream, socket, environment, workdir, demux)
APIClient.exec_start(self, exec_id, detach, tty, stream, socket, demux)
APIClient.exec_create(self, container, cmd, stdout, stderr, stdin, tty,
                      privileged, user, environment, workdir, detach_keys)
```

三个签名里**都没有 timeout**。于是有两条推论，决定了这一刀只能这么切：

1. **宿主侧"等一会儿不等了"不是超时**。它只能做到"放弃读取"，容器里的进程照样在跑，
   而且下次 `execute` 还会撞上同一个容器 —— 那是"慢"，不是"被终止"。
2. **唯一能落到容器里的位置就是命令本身**。所以 `timeout` 必须成为命令的一部分，
   而不是 SDK 的一个参数。

这条前提被用例直接钉住：`test_reverse_control_no_wrapper_means_no_timeout_at_all`
对**真实 docker SDK** 的 `Container.exec_run` 签名断言"没有 timeout 形参"。
哪天 SDK 加了这个形参，它会红并提示重写本节 —— 那时候正解可能变成"直接传下去"。

#### 10.11.2 落地：容器内 coreutils `timeout` 当入口进程

```python
cmd=[
    "timeout", "-k", str(TIMEOUT_KILL_GRACE_SECONDS), str(seconds),
    "bash", "-c", f"cd {self._work_dir} && {command}",
]
```

三件事各有理由，缺一条就退化：

| 决定 | 理由 |
|---|---|
| `timeout` 放在 **argv[0]** | 它得是容器内那条命令的父进程，才能对**整个进程组**发信号；放到末尾就只是 `bash` 的兄弟进程，谁也收不到 |
| 传 **argv 列表**，不拼字符串 | 命令文本里的分号、竖线、反引号、`$()` 依然是 `bash -c` 的**一个**参数，不会因为多了一层包装被再解析一次（用例 `test_command_with_metacharacters_stays_a_single_argv_element` 逐字钉住） |
| `-k 5` | SIGTERM 之后 5 秒不退出就补 SIGKILL。只发 TERM 对 `trap '' TERM` 的命令无效 |

容器实测自带：`/usr/bin/timeout`（GNU coreutils 9.7，Debian 包）。
**前置条件必须写下来**：镜像若没有 coreutils，所有命令会 `exit 127` + stderr `timeout: not found`。
这是**响亮**失败（不是静默），且本项目的镜像自带，所以不加版本探测。

#### 10.11.3 判据：退出码与墙上时钟，两个都要满足

| 退出码 | 含义 |
|---|---|
| 124 | 到点，收到 SIGTERM（GNU `timeout` 的固定值） |
| 137 | 128+9：`-k` 补的 SIGKILL；**也可能是容器内进程被外部 SIGKILL（例如 OOM）杀掉** |

- **只看退出码会天天误报**：用户命令里写 `timeout 1 sleep 3`，退出码也是 124。
  真机实测：预算给 30 秒时它 1.11 秒就返回 124，此时**不能**报成本次超时
  （用例 `test_124_without_clock_hit_is_not_reported`）。
- **只看时钟会误判**：跑满预算但成功返回 0 的命令不是超时（`test_success_after_a_long_run_is_not_reported`）。
- 两个同时成立时，只能是外面那层包装动的手。容差取 `elapsed >= max(seconds - 1, 0)`：
  晚 1 秒以内仍算到点（容器调度抖动），晚 2 秒以上不算（`test_clock_tolerance_boundary` 两侧都钉）。
- `seconds == 1` 时容差为 0，任何 124 都算超时。这是**刻意**的取舍，用例
  `test_one_second_budget_counts_any_124_as_timeout` 把话说清楚：1 秒预算下
  "命令自己 124" 与 "被我们杀掉" 在时钟上无法区分，宁可多报也不漏报（漏报的代价是进程还在跑）。

#### 10.11.4 参数校验：宁报错，不静默替换

| 入参 | 行为 | 为什么 |
|---|---|---|
| `None` | 用 `self._default_timeout` | `BaseSandbox.execute` 的契约原文（"If `None`, uses the backend's default timeout"）；本轮修的就是"承诺了但没落地" |
| 显式整数 | 覆盖实例默认 | — |
| 浮点 | 按整秒截断（7.9 → 7） | docker/`timeout` 只认整秒；为 7.9 整单拒绝没有好处 |
| `0` / 负数 | `ValueError`，**一条命令都不发** | 0 想表达什么无从猜；静默换成 120 秒正是本轮在修的病。要"几乎不限"就给个大值 |
| `True` / `False` | `ValueError` | `isinstance(True, int)` 为真 —— 放过它等于把 `timeout=True` 解释成 1 秒 |
| `"30"` / 其它 | `ValueError` | 不猜字符串 |

校验发生在 `exec_run` **之前**，用例用"发出去的命令条数为 0"来断言，而不是只看异常
（只看异常说明不了命令有没有已经发出去）。

#### 10.11.5 测试与反向对照

新模块 `src/test/test_sandbox_execute_timeout.py`，**32 项**。假只假到 `container.exec_run`
那一层，`_timeout_seconds` 的校验、argv 组装、双判据、提示文案、WARNING 日志全部跑仓库实现
（理由同 10.10：把 `execute()` 整个换成假沙箱，没人验证包装在不在）。

落盘反向对照 4 轮（`.tmp/zz_1011_reverse_control.py`，备份 + sha256 逐字节还原）：

| 轮次 | 拆掉的防线 | 红的用例 | 归属与观察 |
| --- | --- | --- | --- |
| R1 | argv 回到旧形状（拆掉 `timeout` 包装） | **7 项红**：argv 形状、入口位置、元字符、`None`→默认、显式覆盖、`-k` 同源、浮点截断 | 红全部落在"包装在不在/秒数有没有传下去"一处，归属干净。**超时判定类用例仍绿**：判据不读 argv，所以这次拆解只打包装、不打判据 —— 两件事确实是分开的 |
| R2 | 双判据退回只看退出码 | **2 项红**（按 subTest 展开 3 条）：`test_124_without_clock_hit_is_not_reported`、`test_clock_tolerance_boundary` | 这正是"命令自己 124"会被误报的那条。绿的那些（其它非零码、137 文案）不受影响，说明红的位置精确 |
| R3 | 容差从 `seconds-1` 收紧到 `seconds` | **2 项红**：`test_clock_tolerance_boundary`、`test_one_second_budget_counts_any_124_as_timeout` | 容差这一行的两个方向各有一条用例守着，改任一方向都会红 |
| R4 | 去掉 bool 拒绝 | **恰好 1 项红**：`test_bool_is_rejected_even_though_it_is_an_int_subclass` | 其余 31 项绿 —— `isinstance(True, int)` 这个坑只有专门盯着它的用例能抓 |

还原后 `sha256` 一致、模块 32 项全绿。同一轮里 `test_sandbox_read_truncation`（11 项）
与 `test_sandbox_ownership`（25 项）全绿：这一刀没有碰 10.10 的读侧判据，两处提示
（截断 / 超时）在同一份输出上各留各的标记（`test_truncation_and_timeout_both_survive`）。

#### 10.11.6 真机复验（`.tmp/zz_1011_real.py`，接 warm 容器 `erp-sandbox-warm-63ad44678743`，**不新建、不停、不删任何容器**）

| 项 | 结果 |
|---|---|
| `sleep 5` + `timeout=1` | `exit=124`，墙上时钟 **1.12s**（不是 5s），含 `[已超时]`，`NEVER` 没打印 → 命令确实没跑完 |
| 后台进程是否真被杀 | `sleep 40 & wait` + `timeout=1` 之后**残留为空** → 不是宿主放弃等待（判据见下方更正） |
| 命令自己返回 124 | `timeout 1 sleep 3` + 预算 30s：`exit=124`、1.11s、**不含** `[已超时]` → 不误报 |
| 超时后容器是否可用 | `echo alive` → `exit=0`，输出 `alive` |
| `timeout=0` | `ValueError`（文案原文见 10.11.4），命令未下发 |

> **10-26 更正（这条原本是假绿）**：上面"残留为空"最初是用 `pgrep -af` 取的，
> 但这个镜像里**没有 `pgrep` / `ps` / `du`**（`command -v` 全空）。命令不存在时 shell 返回空输出，
> 而探针写的是 `pgrep ... || true` —— 于是"没有残留"永远成立，跟进程死没死无关。
> 现在改用扫 `/proc/<pid>/comm` + `/proc/<pid>/cmdline`（`.tmp/zz_1011_pip_budget.py`），
> 实测 `sleep 4321 & wait` + `timeout=1` 之后 **count=0**；`trap '' TERM; sleep 60` + `timeout=2`
> 则 **7.09s / exit=137**（2s 到点 + 5s 宽限补 SIGKILL），两个方向都成立。

#### 10.11.7 明确不做

- 不追 `setsid` / 双重 fork 逃逸出去的孙进程：`timeout` 只覆盖它自己起的那个进程组，
  要覆盖需要 cgroup 级治理（与"沙箱资源治理"同一条线，不是这一刀）。
- 不做"宿主侧超时轮询 + 断流"作为第二道：它做不到杀进程，只会造出"看起来超时了其实还在跑"
  的假象（10.11.1 推论 1）。
- 不改超时默认值口径：仍是 `DEFAULT_EXECUTE_TIMEOUT`（120s），落地位置与改法见
  `docs/DEV_SETUP.md` 的「沙箱命令超时」一节。

#### 10.11.8 收尾（2026-10-26）：bootstrap 的预算与失败留痕

10.11 合入后，第二天交叉核对时发现这一刀留了一个**下游**：`execute` 一旦真的限量，
"不传 timeout"就从"不限时"变成了"120 秒"，而 `sandbox_setup.py` 里有几条长命令原本是不传的。

事实（`ast` 遍历 `sandbox_setup.py` 全部 11 处 `sandbox.execute(`）：

| 位置 | 命令 | 改前 | 改后 |
|---|---|---|---|
| `_init_go_runtime` | `wget` Go 包 + 解压 | 显式 120 | 不变 |
| `_init_node_runtime` | `apt-get install nodejs npm` | 显式 120 | 不变 |
| `_init_java_runtime` | `apt-get install default-jdk-headless` | 显式 180，**失败无日志** | 补 `else` → WARNING |
| `_init_rust_runtime` | `curl \| sh` 装 rustup | 显式 180，**失败无日志** | 补 `else` → WARNING |
| `_init_python_runtime` | `pip install matplotlib pandas numpy`（`--no-cache-dir`） | **不传 → 吃 120s**，**失败无日志** | `timeout=RUNTIME_PIP_INSTALL_TIMEOUT_SECONDS`（**180**）+ `else` → WARNING |

两点值得记：

1. **这不是"新引入的风格争议"，是与本文件既有约定不一致。** go/node/java/rust 四条早就
   显式传了，只有 pip 这条漏了——而它恰好是最重的一条（三个 wheel + 依赖，`--no-cache-dir`
   意味着冷启动重新下载）。
2. **真正的死因是 `else` 缺失，不是阈值。** 全文件 6 处 `if resp.exit_code == 0:` 里有 3 处
   没有 `else`（pip / java / rust）。超时后 `execute()` 只打一条 WARNING、返回值里带 `[已超时]`，
   而调用方**不看返回值** → 沙箱照常"就绪"，错误推迟到第一次画图才以
   `No module named matplotlib` 的形状冒出来。所以这一刀的验收点不是"数字够不够"，
   而是"失败有没有人记"。

**预算的实测与取值**（`.tmp/zz_1011_pip_budget.py`，2026-10-26，真容器 Python 3.11.17 / pip 24.0）：

| 量什么 | 实测 | 结论 |
|---|---|---|
| `pip install …` 冷装（空 `--target`） | **81.4s**，`exit=0` | 装完 263 MB；`import matplotlib/pandas/numpy` → `3.11.2 / 3.1.0 / 2.4.6` |
| 同一 target 再跑一次（"热装"） | **74.4s** | `--no-cache-dir` 下仍要解析依赖，**别指望第二次秒回** |
| `sleep 4321 & wait` + `timeout=1` | 1.06s，`exit=124`，`/proc` 残留 **0** | 进程真的被杀 |
| `trap '' TERM; sleep 60` + `timeout=2` | **7.09s**，`exit=137`，`/proc` 残留 **0** | 到点 SIGTERM + 5s 宽限补 SIGKILL，宽限确实生效 |

据此把常量从 300 调到 **180**（2.2 倍实测，同时与同文件 java/rust 的 180 一致，不引入第二套阈值）。
判据上的取舍：120（框架默认）对 81s 的实测只剩 39s 余量，网速减半就会踩线；300 则把一次坏失败
白等两分钟。180 是"给慢一倍的网络留余量、又不掩盖问题"的那个点——真踩线时日志里会有
`install FAILED`，那行就是调大常量的依据。

测试：`src/test/test_sandbox_bootstrap.py` 5 项——pip 必须显式传值且 `> DEFAULT_EXECUTE_TIMEOUT`
（引用常量，不写字面量）、四类安装都不得吃默认值、pip/java/rust 失败必须 WARNING 且消息带退出码、
以及一条反向对照（成功路径**不许** warning，防"永远 warning"也算通过）。

> 量残留进程**不能用 `ps` / `pgrep`**：镜像里没有这两个命令，命令缺失时 shell 返回空输出，
> 看起来就像"残留 0 个"（10.11.6 那条更正就是这么发现的）。用 `/proc/<pid>/comm` + `cmdline`。

### 10.12 测试侧假红清理（附带，不属于安全面）

这一节记的是"跑分环境把 6 条无关用例染红"的根因与修法。它不改业务代码，
但**改了口径**：`Ran` 这个数字以后可以当作用例数用。

#### 10.12.1 根因一：一次环境复原失败，把整个 `os.environ` 清空

本机宿主注入了 `ACC_PRODUCT_CONFIG_V3`（长度超过 32767 字符，Windows 单变量上限）。
`unittest.mock.patch.dict(os.environ, ...)` 的复原实现是 `os.environ.clear()` +
`update(原件)`；`update` 撞到超长变量抛

```
ValueError: the environment variable is longer than 32767 characters
```

而那一刻 `os.environ` **已经被 clear 过了** —— PATH 一起没了。后果不是那一条用例红：

| 现象 | 链条 |
|---|---|
| `test_jev_router` 红 | 抛出点本身（原就被记为"已知环境失败"） |
| `test_memory_integration::test_env_defaults_are_loaded` 红 | 同一个 `patch.dict` 复原，同一个异常 |
| `test_skill_command_quoting` 的 **4 条**真 shell 用例红 | PATH 没了 → `shutil.which("sh")` 返回 None → `[None, "-c", cmd]` 进 subprocess → `TypeError: expected str... not NoneType`。单跑该模块 22 项全过，坐实是污染而非回归 |
| `TestRealContainerE2E`（4 条真容器对照）**被静默跳过** | `shutil.which("docker")` 同样返回 None → 类级 `setUpClass` 走 `skipTest`，summary 里只有一行 skipped |

最后一行是最阴的：**它不会红，它只是消失**。

#### 10.12.2 根因二：`symlink_to` 会静默不生效

受限文件系统/沙箱里 `Path.symlink_to()` 可能**不抛异常、也不建文件**。两条"根内链接指向根外必须拒"
的用例原来只在"抛 OSError"时走 junction 后备或 skip，于是它们拿着一个不存在的靶子断言"守卫应该拒绝"，
红了以后看起来像守卫漏了 —— 而其实**是环境没给它一个指向根外的链接**。

#### 10.12.3 修法

| 位置 | 改动 | 为什么放在这里 |
|---|---|---|
| `src/test/__init__.py` | 包导入期剔除值超过 32767 字符的环境变量（**只改本进程副本**，进程退出即无痕），并往 stderr 打一行"剔除了哪个" | 必须在**任何**测试模块 import 之前发生，否则就是"某个模块先跑完、另一个模块被动受害"；不静默是因为"环境被改了"这件事要留证据 |
| `test_download_traversal.py` / `test_archive_defense.py` | `symlink_to` 之后复核 `is_symlink()`；没建成则走 `mklink /J` 目录联接，再不行才 skip | `resolve()` 会同样穿过 junction，判据不变；这样"没靶子"和"守卫漏了"不再混成同一个红 |

清理本身也有测试：`test_env_sanitizer.py`（**10 项**），其中
`test_env_restore_path_no_longer_raises` 直接复现根因那两步（`clear()` + `update(原件)`），
`test_no_oversized_variable_survives_in_environ` 扫全环境而不是只看已知名字。

#### 10.12.4 数字对平（579 / 586 / 590 / 632 / 636 / 640 各是什么）

之前 `AUTH_DESIGN` 写 590、而跑出来是 586，差的 4 条不是漏回填，是**统计口径**：

| 数字 | 含义 |
|---|---|
| **579** | 10.10 之前（P6 完成时）的用例数 |
| **590** | 10.10 之后（579 + 11）。这是**加载器发现**的用例数 |
| **586** | 当时 `Ran` 打印的值。`TestRealContainerE2E` 的 4 条被类级 `setUpClass` 一次 `skipTest` 折成 1 条，所以 `Ran` 比用例数少 4 |
| **632** | 10-25 收尾：590 + 32（10.11）+ 10（环境清理自身）。当天 Docker 在跑，那 4 条真容器对照真的执行，`Ran` 与用例数对齐 |
| **636** | 10-26 上午两种状态都实测过：Docker 未起、以及 Docker 起着但 `erp-sandbox*` 容器全是 `Exited` → 640 − 4（e2e 折叠），`OK (skipped=1)` |
| **640** | bootstrap 收尾 + 语法冒烟：632 + 5（`test_sandbox_bootstrap`）+ 3（`test_module_syntax`），10-26 上午实测 |
| **664** | 现在（10.13 之后，10-26 晚实测 `Ran 664 … OK`）：640 + 17（`test_sandbox_upload_transport`，含 4 条反向对照与 3 条真容器用例）+ 7（`test_interrupt_payload`） |

**所以"632 / 640"只能配着环境说**，而且前提是"**容器**在跑"而不是"**Docker** 在跑"：

| 状态 | 输出 |
|---|---|
| Docker 守护进程在跑 + 至少一个运行中的 `erp-sandbox*` | `Ran 664 … OK`，0 skip |
| Docker 在跑但容器全是 `Exited` | `Ran 660 … OK (skipped=1)` |
| Docker 没跑 | 同上 |

差的 4 条不是失败也不是丢用例，是被类级 `skipTest` 折叠掉了
（判据：`python -m unittest src.test.test_skill_command_quoting.TestRealContainerE2E`
会打印 `Ran 0 tests … OK (skipped=1)` —— 4 条折成 1 条）。

两条链接用例在本机是靠 `mklink /J` 目录联接真正跑起来的（`resolve()` 同样会穿过 junction，
判据不变），所以它们不再是"永远 skip 的摆设"，也不再是"没靶子却断言"的假红。







### 10.13 上传通道与"宿主机后门"（2026-10-26）

这一节修的是同一句话的三个漏洞：**"代码在沙箱里执行"**。查下来它有三个地方不成立，
而每一个都表现为一条 WARNING 或者干脆没有反应。

#### 10.13.1 症状

演示前自检时发现每次建 Agent 都打：

```
Project upload to sandbox failed (non-fatal): archive upload failed: [...]
Managed Docker sandbox unavailable (project bootstrap upload failed), falling back to LocalShell
```

对话继续可用，所以一直没被当成故障——**模型生成的代码其实跑在宿主机上**。

#### 10.13.2 根因：Docker 的两个 archive API 都只认 rootfs

加固容器的可写面全是 tmpfs（`ReadonlyRootfs=true`；`/tmp`、`/workspace`、`/skills` 是
`rw,nosuid,nodev`，其中 `/tmp` 还带 `noexec`）。而 Docker 的 `put_archive` / `get_archive`
经 daemon 的 graphdriver 落盘/取盘，**不穿 tmpfs 挂载**。四个实测：

| 操作 | 结果 |
|---|---|
| `put_archive("/tmp", tar)` | `400 container rootfs is marked read-only` |
| `docker cp 文件 容器:/tmp/x` | `Error response from daemon: container rootfs is marked read-only` |
| `get_archive("/workspace/AGENTS.md")`（文件确实存在，`ls` 能看到） | `404 ... Not Found` |
| `get_archive("/workspace")` | 200，但返回的是**空挂载点**（1536 字节的 tar） |

所以：**写不进去、也读不出来**，而且两个方向都不报"我做不到"，只报一句看起来像
"文件不存在/权限问题"的错误。第一半（写）导致了 LocalShell 降级，第二半（读）牵连出
10.13.3 的第三个漏洞。

#### 10.13.3 四处改动

| # | 改动 | 为什么 |
|---|---|---|
| 1 | 新增 `write_bytes_via_exec()`：base64 分块 → 容器内 `base64 -d` → 双向校验长度 | `execute` 是在容器里跑进程，天然看得到 tmpfs。分块 60000 字符是给 Linux `MAX_ARG_STRLEN`（131072/参数）留一半余量；0.8 MB 的包 ≈ 18 块 |
| 2 | `upload_files` / `upload_directory` 按 `HostConfig.ReadonlyRootfs` 选通道 | 只读（本项目常态）走 exec；可写才用 `put_archive`。读不到 attrs 时**按只读处理**——错判的代价不对称 |
| 3 | 删掉 `LocalShellBackend` 那条回退，改为 `_acquire_managed_sandbox()` 直接抛 | 隔离失效必须是可见失败。项目已经因为"静默降级"栽过一次（seccomp 回退 basic，10.9），不该留第二个出口 |
| 4 | `AGENTS.md` 不再走 `create_deep_agent(memory=[...])`，改宿主侧读取后拼进 system prompt | 那个参数由框架的 MemoryMiddleware 经 `get_archive` 读文件 —— 在上面那条 404 上必然失败（换成容器路径也一样）。语义没变（本来也是把内容注入上下文） |

顺带修掉的两处"说了假话"：

- `_sync_project_files` 的单文件分支原来不看返回值就记 `Synced ...`，失败也报成功；
- SSE 的中断检测读的是 `interrupts`，而 LangGraph 在 values 流里放的是 **`__interrupt__`**
  （tuple of `Interrupt`）。键名不对 → **审批卡从来没弹出来过**，`done.interrupted` 恒为 false，
  但写入确实被拦住了（既不落库也不报错），于是表现为"点了没反应"。现在两个键都认，
  并把 `action_requests[0].action` 摊平成前端审批卡要的 `tool_name` / `tool_data`。

#### 10.13.4 测试：17 项，含 4 条反向对照

`src/test/test_sandbox_upload_transport.py`：

| 组 | 覆盖 |
|---|---|
| 离线分块（8 项） | 200 KB 随机二进制往返逐字节一致；单条命令 ≤ `MAX_ARG_STRLEN`；块数 = ⌈b64/60000⌉；空载荷；长度不符/缺 base64/解码失败都必须抛；相对路径拒绝 |
| 真容器（3 项） | **反向对照**：`docker cp`（内部即 `put_archive`）必须报 `read-only`；正向：150 KB 写入后容器内 sha256 与本地一致、暂存文件已清；上传的 `.py` 能在容器里 `python3` 跑出 `UPSTREAM 3.x` |
| 后门（3 项） | 拿不到沙箱必须抛且消息点名"拒绝在宿主机执行/LocalShell 已移除"；bootstrap 失败同样抛；AST 守卫：`LocalShellBackend` 不许再作为**代码**出现（注释里提到是可以的） |
| 记忆守则（3 项） | `_agents_md_prompt()` 读到真实内容；AST 守卫 `create_deep_agent` 不许再有 `memory=`；bootstrap 不再上传 AGENTS.md（传了也没人读得到） |

真容器那三条走 **`docker exec` CLI 而不是 SDK**：全量发现式跑时 `test_sandbox_ownership`
会在进程内替换 docker 客户端，补丁泄漏会让 `docker.from_env()` 变成 Mock
（与 `test_skill_command_quoting` 同一个坑）。命令走 stdin（`sh -s`）而不是 argv，
因为 Windows 的 `CreateProcess` 对整条命令行有 32767 字符上限，传 6 万字符的块会
`WinError 206`——**受限的只是测试这一层，生产走 SDK 的 HTTP，没有这个限制**。

#### 10.13.5 实测

- 上传：`Project uploaded to sandbox: /workspace/src (287 files, 3.7M)`（排除 `.tmp` 后），
  之后 `Sandbox bootstrap complete`，**再无 `falling back to LocalShell`**。
- 端到端：`Ran 657 tests … OK`（640 + 17）。**注**：这份记录写于补 `test_interrupt_payload` 之前，
  加上那 7 项后为 `Ran 664 … OK`（Docker 未跑时 660 + 1 skip）。
- 演示脚本两遍（`.tmp/demo/demo_run.py`）：
  - 只读问答「甲醇账面 vs 可用」→ 两遍都出现 **`needs_revision` → `satisfied`**
    （第二遍还连打回两次），说明审查回路真的在改答案；
  - 规则拦截：向 `SUP001`（无危化资质）买盐酸 → 正文明确"采购单未创建 + 阻断原因"，
    `order_create` 有 `tool_start` 但**没有 `tool_result`**（被规则挡在调用前）；
  - HITL：`order_create` → **`interrupt` 事件出现**（`tool_name` / `lines` / `supplier_code`
    都在），驳回后模型确认"订单没有生成"，库内仍是 **45 张**（原封不动）；
  - 巡检 `临期 51 · 失效 88 · 缺口 18 · 在途超期 12`；离线全量两遍都是 `657 … OK`（当时口径）。

#### 10.13.6 仍未解决（同一根因的另一半）

`read_file_bytes` / `download_files` 走的是 `get_archive`，在 tmpfs 上一样读不到
（10.13.2 第 3、4 行实测）。也就是说：**大文件"走 tar 流没有上限"这条承诺，在加固容器上
不成立**，只有 `execute("cat ...")` 那条能读到内容（受 10.10 的字符上限约束）。

修法与上传对称（`execute` + 分块 base64 读出），但那是另一轮：
它牵动 `read_file_bytes` 的返回契约、P5 的下载归属链和前端上传/下载入口，
不适合在"演示前一天"动。**本轮先把写侧闭环、把降级后门拔掉**，
读侧的坑记在这里，别让它继续以"没有上限"的名义存在。
