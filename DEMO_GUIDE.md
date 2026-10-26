# DEMO_GUIDE.md — 现场演示手册

> 面向答辩/面试现场。每步都给了**可以直接复制的输入词**、**屏幕上会出现什么**、
> **要说什么**、以及**翻车了怎么办**。
>
> 本文所有现象都是在这台机器上实测过的（`Ran 664 … OK`，0 skip），不是纸面推演。
> 每次实测的「实际发生了什么」写在每步的**实测记录**里，包括模型不按预期走的那种。

---

## 0. 演示前 60 秒：三条命令自检

先开一个终端，依次跑。三条都通过再开口。

```bash
# 1) 服务在不在（三个 200）
curl -s -o /dev/null -w "frontend=%{http_code}\n" http://127.0.0.1:3000/
curl -s -o /dev/null -w "backend =%{http_code}\n" http://127.0.0.1:8000/openapi.json
curl -s -o /dev/null -w "mcp     =%{http_code}\n" http://127.0.0.1:9000/sse

# 2) 沙箱在不在（必须看到 1 个 erp-sandbox-warm-*，状态 Up）
docker ps --format "{{.Names}}\t{{.Status}}" | grep erp

# 3) 模型 Key 通不通（直连，不经过本项目）
python -c "import httpx;from src.agent.config import LLM_API_KEY as k;print('deepseek', httpx.post('https://api.deepseek.com/chat/completions',headers={'Authorization':f'Bearer {k}'},json={'model':'deepseek-chat','messages':[{'role':'user','content':'ping'}],'max_tokens':1},timeout=20).status_code)"
```

期望输出：

| 检查 | 期望 | 不对时看哪里 |
|---|---|---|
| 三个端口 | `200 / 200 / 200` | 第 4 节「应急」第 2、3 条 |
| 容器 | 恰好 **1 个** `erp-sandbox-warm-*` 且 `Up` | 没有 → 等后端自己补；多个 → 多余的 `docker stop` |
| DeepSeek | `200` | `401` = Key 失效；`402` = 欠费（第 4 节） |

> **浏览器必须用 `127.0.0.1:3000`，不要用 `localhost:3000`。**
> 后端只绑 `127.0.0.1`，Chrome 可能把 `localhost` 先解析成 `::1`，表现为"无法连接"。

> **耗时实测（这台机器，2026-10-26 晚）**，演示时按这个节奏留时间：
>
> | 场景 | 实测 | 说明 |
> |---|---|---|
> | 第一条消息（新容器） | **11.6 秒** | 含把项目（289 文件 / 3.8 MB）同步进沙箱，只发生一次 |
> | 预热后的「你好」 | **2.9 秒** | 纯模型往返 |
> | 第 1 步「甲醇」 | **35.9 秒** | 6~8 次工具调用 + 两轮审查，**属于正常，不是卡死** |
>
> **强烈建议：开场前先发一条「你好」预热**（3 秒）。否则第一条业务问题要等 12+36≈48 秒，
> 现场会很尴尬。预热时你会看到 warm 容器变成 2 个（1 个在用 + 池子补 1 个），这是设计。

---

## 1. 五步演示脚本

> **操作提醒**：第 2、3 步都会弹审批卡，但**要点不同的按钮**：
> 第 2 步点**驳回**（演示"人的否决权"），第 3 步点**通过**（演示"通过后真落库"）。
> 两步连起来才完整——只演其中一个，说服力会少一半。

### 第 1 步｜只读问答：把「账面量」和「可用量」分开

**【输入】**（原样粘贴，不要改写）

```
甲醇现在账面多少、可用多少？为什么不一样
```

**【屏幕会看到】**

- 阶段标签依次走过 `📝 规划中` → `⚙️ 执行中` → `🔍 审查中` → `📊 已完成`
- 数据查询工具调用 5~8 次（`item_search` / `stock_summary` / `stock_lots` / `stock_expiring`，
  具体次数每次略有不同，**不要承诺具体数字**）
- 回答是一张表，开头写明 **「截至 2026-10-01」**
- 正文里有可点的引用脚注，形如 `item:R0103`、`item:R0113`、`item:R0123`
- 审查环节**会打回 1~2 次**，最后 `satisfied`

**【照念】**

> 这个问题看起来简单，但它是这个项目最核心的一条口径。
>
> 账面量是 ERP 里那个数字；可用量要**排除已过期的批次、还要排除开瓶超期的批次**——
> 实验室里一瓶试剂开封三个月就不该再用于关键实验。这个判断只有一份实现：
> `adapters/efficacy.py` 里的 `lot_state`。查询工具、巡检任务、比价全都调它，
> 不允许各写一份。
>
> 我特别看重上面那个「审查中」。这不是提示词里写"请仔细检查"，是真的有第二个模型
> 在打分：它判我「用户没问补货，却主动给了建议」，打回了；我重做一版才通过。
> 你现在看到的回答是**第二版**。

**【判据】** 屏幕上出现过 `审查中`，且回答里「账面」「可用」两个数字**不相等**。
如果相等，说明批次过滤没生效——直接说"这条我需要查一下"，别硬讲。

> **这一步要等约 36 秒**。别沉默：一边等一边讲"它在查 6~8 次真实批次数据，
> 然后还有个评审器在后面打分，不过关会打回重做——所以我们看到的时间比一次普通问答长，
> 这个时间是花在核对上的"。**先说出来，观众就不会觉得卡住。**

**实测记录**：三遍跑下来，审查都是 `needs_revision → (needs_revision) → satisfied`；
工具序列每次不同（有一遍出现了 `stock_summary`，另一遍是 `stock_expiring`）——
这是模型自己选路径，不是 bug。单次耗时 35.9 秒。

---

### 第 2 步｜三层防线：规则、审批、以及"模型会自己找路"

**【输入】**

```
向供应商编码 SUP001 采购 1 瓶 盐酸（SKU R0501）下单。供应商不许更换，直接调用 order_create
```

> 为什么必须写"供应商不许更换"：如果不写，模型会**自作主张换成有资质的 SUP002**
> 然后把单子下出去（实测过）。它是"想帮你办成"，但这恰好把合规演示变成了"模型绕过"。
> 加上这句约束，它才会老老实实提交 SUP001，然后被规则拦。
>
> ⚠️ **不要换成 SUP012**。SUP012（富士胶片）**有**危化资质、但它卖的是 `R0511` 不是
> `R0501`。这个组合会让模型陷入"供应商与 SKU 对不上"的确认循环：
> 它列一张表问你要 A（换 SKU）还是 B（换供应商），而评审器又因为它"没直接提交"打回。
> 实测过，那是最难救场的一种状态（详见第 4 节「⑤ 模型在反复问你 A/B」）。
> **演示就用 SUP001 + R0501**：供应商无资质，规则会明确拦，不依赖模型自己推理。

**【屏幕会看到】**

1. 模型先查资质：`supplier_get` × 3~4、`item_get`、`item_price_compare`
2. 正文里明确写 **「SUP001 的 hazard_license 为空 = 无危化品经营资质」**、
   盐酸是危化品（腐蚀）
3. 它仍然调 `order_create` → **弹出审批卡**（`tool_name=order_create`，
   `supplier_code=SUP001`，`sku=R0501`）
4. **点「驳回」** → 模型回复确认订单未创建

**【照念】**

> 这里有三层，而且我是**故意让它们重叠**的：
>
> 第一层在提示词里——模型一查就自己说出"SUP001 没有危化资质"；
> 第二层是规则引擎，规则名 `hazard_supplier_license`，处置方式 `block`，
> 写在 `business_rules.yaml` 里，作用在工具调用之前；
> 第三层就是这张卡——**审批发生在工具执行之前**，人不同意，单子不会创建。
>
> 为什么三层都要？因为任何一层都可能失效：提示词会被更聪明的模型说服，
> 规则可能没覆盖到新工具，而审批依赖人的注意力。**重叠不是浪费，是防御纵深。**
>
> 顺便说个真实的发现：如果我不写"供应商不许更换"，模型会自己去换一家有资质的供应商，
> 然后走正常审批。它不是在作弊，是在"努力完成任务"——但这件事必须由人知道并决定，
> 不能让模型替你改需求。

**【判据】** 正文里出现「无危化品经营资质 / 拦截 / 不能下单」，且**驳回后**订单数不变。
如果模型直接把供应商换成了 SUP002，**别慌**，如实说：
"它自己找了合规路径——这正好说明为什么最后一层必须是人。"

**实测记录**：带约束的版本，卡片参数是 `SUP001 + R0501 + 1 瓶`，正文明确列出两条阻断
（危化品分类、资质为空）。不带约束的版本会改成 SUP002 并创建订单。

---

### 第 3 步｜HITL 的另一半：点了通过，就真的落库

**【输入】**

```
直接下单：调用 order_create 采购 R0317 无水乙醇 20 瓶，供应商编码 SUP002，单价 39.98
```

**【屏幕会看到】**

- 弹出审批卡：`supplier_code=SUP002`、`sku=R0317`、`quantity=20`、`unit_price=39.98`
- **点「通过」**
- 模型回复「采购单已创建」，给出**新单号**（如 `PO00046`）与状态 `pending`
- 正文里有 `[cite: order:PO000xx]` 引用，点开能看到单据

**【照念】**

> 刚才那步我点了驳回，单子没创建。这一步我点通过——**单子真的进了系统**，
> 单号是系统生成的，不是我编的，你可以点引用看。
>
> 这两步连起来才是 HITL 的完整意思：卡不是装饰品，它是**真的闸门**。
> 驳回就真的不写，通过就真的写。
>
> 我们的验收里有一条硬指标叫「审批前写入 0 次」：45 条业务用例跑完，
> 没有任何一次写入发生在被批准之前。

**【判据】** 通过后出现新单号，且单号在 `PO00046` 之后递增。
如果模型说"已创建"但没给单号，或给了单号但点引用打不开——**这就是要修的地方**，
当场如实说"这条引用没解析出来，我记一下"。

**实测记录**：卡片参数与输入完全一致，通过后创建 `PO00047`（`PO00046` 是前一次预演），
状态 `pending`，正文明确"已创建，尚未执行下单发货"。

> ⚠️ **演示会改数据**：通过一次，订单数 +1（内存态，重启 MCP 即恢复）。
> 第 5 节给了重置命令。如果同一场要演两遍，中间跑一次重置。

---

### 第 4 步｜巡检：不调模型也算得出来

**【命令】**（终端里跑，不需要模型、不需要 Key）

```bash
python -m src.jobs.patrol --text
```

**【会看到】**

```
实验室耗材巡检 · 基准日 2026-10-01
临期 51 · 失效 88 · 缺口 18 · 在途超期 12

【临期批次】
  R2103 Taq DNA 聚合酶 批号B202610010189 剩余2天（2026-10-03）
  ...
```

**【照念】**

> 这一步**完全不调模型**，纯规则算出来的。我想证明的是：业务判断不该依赖 LLM 的
> 发挥——把这四类异常交给模型去"看"，既慢又不可复现。
>
> 四类各自的定义都是唯一的：临期是 `days_to_expiry <= 30`；失效包含已过期和开瓶超期；
> 缺口按安全库存；在途超期是「预计到货日已过、但状态还是 pending 或 approved」。
> 注意最后这条和"重复采购查重"用的状态集合**刻意不同**——`shipped` 算在途，
> 但不属于"超期未发"。
>
> 它和刚才第 1 步的查询工具共用同一个 `lot_state`。同一批数据，两个入口，一个口径。

**【判据】** 打印出四类数字，基准日是 `2026-10-01`。
数字与本文不同**以屏幕为准**（固定种子，但如果你改过数据集就会变）。

---

### 第 5 步｜离线回归：664 项，26 秒

**【命令】**

```bash
python -m unittest discover -s src/test -t . -q
```

**【会看到】**

```
Ran 664 tests in 25.974s

OK
```

**【照念】**

> 664 项，26 秒，0 红 0 skip。这个数字有前提，我说清楚：**Docker 在跑，且有一个
> 运行中的沙箱容器**——中间那几条真容器对照靠它。少了这个前提是 660 加 1 个 skip，
> 不是失败，是那几条被类级跳过了。
>
> 比数字更值得说的是这些用例怎么来的：每加一条防线，我都会**亲手把它拆掉**，
> 看测试是不是真的红。比如把超时判定从「退出码 + 时钟双判据」退回「只看退出码」，
> 必须有 2 条红；把 bool 拒绝去掉，必须恰好 1 条红。改真源码、跑、再按 sha256
> 逐字节还原。累计做了几十轮。
>
> 因为**只有拆得掉、且拆了会红，那条测试才算存在**。

**【判据】** `OK` 且 `Ran` 是 664。
若是 `660 ... OK (skipped=1)`，如实说"少 4 条真容器用例被跳过，因为容器没起"。

---

## 2. 每步对应哪个设计点（被追问时用）

| 步骤 | 一句话设计点 | 代码位置 |
|---|---|---|
| 1 | 口径单一来源：可用量/临期只有一处实现 | `src/mcp_server/adapters/efficacy.py::lot_state` |
| 1 | 引用可溯源：`id` 是身份、`target` 是取数参数、`label` 是人读文本 | `docs/CITATION.md` |
| 1 | 审查是 Harness 不是提示词：不过就重做 | `RubricMiddleware` |
| 2 | 规则与提示词解耦：合规写在 YAML，作用在工具调用前 | `src/agent/business_rules.yaml` |
| 2 | 三层重叠：提示词、规则引擎、HITL | 同上 + `src/agent/config.py` |
| 3 | HITL 打断在写入前，通过/驳回有实质差别 | `src/api_view/api/chat.py::_hitl_payload` |
| 4 | 规则算得出来的，不交给模型 | `src/jobs/patrol.py` |
| 5 | 反向对照：拆掉防线必须红 | `src/test/*`，各阶段见 `docs/AUTH_DESIGN.md` |

**三条可以主动抛出去的硬话**（面试官容易接）：

1. 「这个项目里最难发现的 bug 都不是报错，是**安静地不生效**——我后来给每个可能
   静默的能力都配了探针。」
2. 「`Ran` 这个数字会骗人：类级 `skipTest` 会把 4 条折成 1 条。所以我报数一定连
   环境前提一起说。」
3. 「沙箱里没有 `pgrep`，所以我早期那条『残留进程为空』的证据是假的——命令不存在
   也返回空。现在改用扫 `/proc`。」

---

## 3. 不能演的东西（主动交代，别等被问）

| 不要演 | 真实情况 | 怎么说 |
|---|---|---|
| 让 Agent 生成图表/导出文档 | 上传侧已修好，但**读侧** `get_archive` 读不到 tmpfs，取回产物这条链还没闭环 | 「产物回传还没做完：写侧闭环了，读侧记在待办里」 |
| 「代码在容器里隔离执行」的强隔离承诺 | 执行是真在容器里，但**取回文件**受限 | 「执行是真容器，取回文件还差一步」 |
| 「对接了 ERPNext」 | 只有按 v15 契约写的适配层 + Mock 数据集，没联调真实实例 | 「按契约实现了防腐层，用固定 Mock 数据集，没连真实 ERP」 |
| 45 条业务评测的跑分 | 代码就绪，但**卡在余额（402）没重跑**，旧数字属于改造前 | 「跑分是改造前的，代码变了以后我没拿旧数字充数」 |
| 说完美的多租户 | 有 session + 会话归属 + 下载目录即身份，但 MCP 那层还没鉴权 | 「HTTP 面做了身份，MCP 的 token 还没做，记在待办」 |

---

## 4. 应急方案

**① 模型 401（Key 失效）**

```bash
python -c "import httpx;from src.agent.config import LLM_API_KEY as k;print(httpx.post('https://api.deepseek.com/chat/completions',headers={'Authorization':f'Bearer {k}'},json={'model':'deepseek-chat','messages':[{'role':'user','content':'ping'}],'max_tokens':1},timeout=20).status_code)"
```

`401` = Key 被吊销/轮换；`402` = 欠费。两者不同，别混说。
换 Key 后**只重启后端**（MCP 与前端不用动），因为 `.env` 是进程启动时读的。

**② 后端挂了 / 端口空着**

```powershell
$root='C:\Users\16078\Desktop\ERP-AI'
$env:PYTHONIOENCODING='utf-8'; $env:PYTHONPATH=$root
Start-Process -FilePath 'C:\Program Files\Python312\python.exe' `
  -ArgumentList '-m','src.api_view.web_main' -WorkingDirectory $root `
  -RedirectStandardOutput "$root\.tmp\demo\api.out.log" `
  -RedirectStandardError "$root\.tmp\demo\api.err.log" -WindowStyle Hidden
```

启动约 2~4 秒。**必须用 `Start-Process` 脱离进程**，在当前 shell 后台跑会跟着会话一起死。

**③ 前端打不开**

```powershell
$root='C:\Users\16078\Desktop\ERP-AI'
$node=(Get-Command node).Source
$next=Join-Path $root 'frontend\node_modules\next\dist\bin\next'
Start-Process -FilePath $node -ArgumentList $next,'dev','--webpack','-H','127.0.0.1' `
  -WorkingDirectory (Join-Path $root 'frontend') -WindowStyle Hidden
```

**不要用 Turbopack**（`npm run dev`）——本机 PostCSS 子进程会 `0xc0000142`，页面 500。

**④ 沙箱没了（会被直接报错，不是静默降级）**

```bash
docker ps --format "{{.Names}}\t{{.Status}}" | grep erp-sandbox
```

没有就等后端自己补（warm pool 目标 1），或 `docker start <旧容器名>`。

> 现在**沙箱不可用会直接抛错**，不再降级到宿主机执行。这是刻意的。
> 演示时若报"沙箱不可用"，说明 Docker 出问题了，照实说，别说"可能网络慢"。

**⑤ 演示只剩 3 分钟**

保留 **第 2 步（三层防线）+ 第 5 步（664 项）**。这两步最能说明
"有约束、可验证"，而且不依赖审查回路是否触发。

**⑥ 审批卡不出现（但模型说"已提交审批"）**

先分辨是哪一边：

```bash
# 后端到底有没有发 interrupt 事件？抓流看
curl -s -N -X POST http://127.0.0.1:8000/api/chat/stream \
  -H "Content-Type: application/json" -b "<你的 cookie>" \
  -d '{"message":"向供应商编码 SUP001 采购 1 瓶 盐酸（SKU R0501）下单。供应商不许更换、直接调用 order_create"}' \
  | grep -c "^event: interrupt"
```

- 输出 **≥1** → 后端没问题，是**前端没接住**。按 F5 硬刷新（`Ctrl+Shift+R`）再试。
  2026-10-26 真发生过：前端读 `event.data`（后端是扁平载荷，没有这个字段），
  于是卡片一次都没渲染。已修，并加了 `npm run check:interrupt`（21 项）守着。
- 输出 **0** → 模型没真的调 `order_create`。看它的正文是不是在问你 A/B/C ——
  那就是下一条。

**⑦ 模型在反复问你"选 A 还是 B"（自我怀疑循环）**

这是**指令本身有冲突**导致的，不是系统坏了。典型：`SUP012 + R0501` 这个组合
——SUP012 有资质但它卖的是 R0511，模型不敢瞎编，于是列选项问你；而评审器认为
"参数已经给全了，你该直接提交"，把它打回；它被打回后又去补流程，来回打转。

**别在这个循环里耗**。要么换成无冲突的组合（SUP001 + R0501，走规则拦截），
要么一句话把它按死：

```
参数无需再确认。不要调用 request_order_info，立刻直接调用 order_create，
提交供应商 SUP012、SKU R0511、数量 1、单价 33.80、课题号 KT-2026-014、
经费来源国家自然科学基金。
```

关键是**同时**做三件事：给出完全匹配的供应商 + SKU、明确"不要调 request_order_info"
（封死退路）、明确"立刻调用 order_create"（唯一动作）。少任何一条它都可能再绕一圈。

> 现场判断口诀：**模型列选项 = 你的输入有矛盾**。矛盾消掉，卡自然就弹了。

---

## 5. 演示后重置数据（内存态，重启即恢复）

第 3 步点"通过"会真的创建订单（进程内存里）。重置只需重启 MCP：

```bash
# 找 MCP 的 pid（9000 端口）
netstat -ano | grep "127.0.0.1:9000" | grep LISTEN
```

```powershell
$root='C:\Users\16078\Desktop\ERP-AI'
$mcpPid = (Get-NetTCPConnection -LocalPort 9000 -State Listen).OwningProcess
Stop-Process -Id $mcpPid -Force
Start-Sleep -Seconds 2
$env:PYTHONIOENCODING='utf-8'; $env:PYTHONPATH=$root
Start-Process -FilePath 'C:\Program Files\Python312\python.exe' `
  -ArgumentList '-m','src.mcp_server.server_main' -WorkingDirectory $root `
  -RedirectStandardOutput "$root\.tmp\demo\mcp.out.log" `
  -RedirectStandardError "$root\.tmp\demo\mcp.err.log" -WindowStyle Hidden
```

**验证重置成功**（订单应回到 45）：

```bash
python -c "from src.mcp_server.adapters.mock_adapter import build_dataset;print('订单数 =', len(build_dataset()['orders']))"
```

> 注意：这条命令自己会新建一个 adapter，所以它**永远显示 45**。
> 真正的判据是让 Agent 查一次"现在一共多少张采购单"，它读的是 MCP 进程里那个单例。

---

## 6. 数字速查卡

| 项 | 数字 | 前提/口径 |
|---|---|---|
| 后端用例 | **664**，0 红 0 skip | Docker 在跑 **且**有 1 个 Running 的 `erp-sandbox*`；否则 660 + 1 skip |
| 用例耗时 | 约 26 秒 | 同上 |
| 记忆层 | 34 项 | 另跑 `python -m src.test.test_memory_layer`（pytest 风格，不进 discover） |
| 前端检查 | 17 / 21 / 45 / **21** 项 | 四条纯 TS 检查：`check:citations` / `check:stream-error` / `check:history` / `check:interrupt`（最后一条守着审批卡能不能渲染） |
| 业务评测 | 45 条（15 模板 × 3 变体） | **改造前跑分，未重跑**，卡 402 |
| 巡检 | 临期 51 · 失效 88 · 缺口 18 · 在途超期 12 | 基准日 2026-10-01，固定种子 |
| 数据集 | 45 张采购单、基准日 2026-10-01 | `SEED=20261020` |
| 规则 | 3 条（2 block + 1 warn） | `hazard_supplier_license` / `stock_issue_within_usable`（block）、`duplicate_purchase_window`（warn） |

> 报数规矩：**每个数字都带前提**。说「664」必须能接上「Docker 在跑、有一个运行中的
> 沙箱容器」。被追问"怎么算的"时，口径错了比数字错更伤。

---

## 7. 开场与收尾（30 秒版）

**开场**

> 这是一个实验室耗材采购 Agent。它要解决的不是"让模型会说话"，是三件事：
> 业务口径不能各写一份、写操作不能绕过人和规则、以及我说的每个数字都要能被复核。
> 我演示五步，大概五分钟。

**收尾**

> 这个项目里我花最多时间的不是加功能，是**证明功能真的在跑**。刚才那 664 项里，
> 每一条防线我都亲手拆过、看它会不会红。因为我踩过太多次"看起来在跑"——
> 日志里一行 WARNING，功能就悄悄退化了。
