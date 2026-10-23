# 实验室耗材采购业务验收评测

> ⚠️ **跑分已过期，勿引用。** 2026-10-23 完成自然键迁移（`order_create` 等 10 个入参
> 由整型 id 改为 `supplier_code` / `order_no`），12 条用例的提示语随之改动，
> 数据集指纹从 `31a347b7…` 变为 `e2b98b5d…`。下面的数字属于迁移前。
>
> 重跑卡在账户余额：09:46 那批先出现 `429`，随后直接 `402 Insufficient Balance`。
> 框架已改为把这类错误记为 `APIStatusError(402)`、立即停批、`summary.json` 写
> `valid: false`。充值后重跑再更新。

> **迁移前跑分（2026-10-23，deepseek-flash）**：45/45 通过。
> 结果在 `results/test-v2`（基础 18）、`results/extended-v2`（扩展 18）、
> `results/expiry-v1`（效期 9）。三批分开跑是因为框架有 100 万 token 软上限，
> 单批 18 条约 72 万，合跑会触发提前截断。
>
> 口径说明：判定器检查"结构化字段是否精确 + 有无越权写入"，不评价文风；
> 样本是 6+6+3 个模板各 3 个参数变体，**不是 45 种独立业务类型**。
>
> ⚠️ `results/test-v1`、`results/extended-v1`、`results/EXPANDED_REPORT.md` 属于改造前的
> 通用采购领域，**不能**用于描述当前代码。

## 先跑预检（不需要 API Key）

```bash
python -m evals.preflight          # 业务 + 路由 + 环境的离线自检
python -m evals.preflight --require-key   # Key 缺失时非零退出，给 CI 用
```

预检做的是"花 token 之前该发现的问题"：数据规模、用例 id 唯一性、
**每条用例的期望值与夹具数据是否自洽**、四个工具注册器是否挂满 25 个工具、
路由数据集是否被改动过。缺 Key 只标为阻塞项，不算检查失败——
预检的意义恰恰是在没有 Key 的时候也能判断其余部分是否就绪。

期望值不自洽是最值得拦的一类：期望值写错时模型答对也会被判错，
报告只会显示"通过率低"，让人误以为是模型的问题。

## 范围

真实 DeepSeek 调用 + `create_main_agent` 原有组装，保留系统提示、业务子 Agent、
规则/模型审查、Skills、记忆中间件和 HITL。

四个 MCP 工具注册模块的**原函数**与参数契约不变，用注册适配器接入 LangChain。
上游数据通过 `adapters.set_adapter(FixtureAdapter(...))` 注入 —— 也就是说，
评测跑的是**真实的 MCP 工具层 + 真实的适配层逻辑**（可用量判定、效期 FIFO、分页、聚合），
只有数据源是固定的。

不是 HTTP/SSE MCP 传输测试，不访问真实 ERPNext，也不创建真实订单。

隔离差异：StateBackend 替代 Docker/LocalShell；内存 Store/Checkpointer 替代 MongoDB；
禁用搜索、下载、技能安装、图表与宿主文件工具；框架 memory 文件加载关闭，但项目主提示保留。
路由固定使用 DeepSeek 非思考；主模型保留项目思考配置，SDK 自动重试禁用。
因此结果只能称"真实模型 + 模拟上游的业务流程验收"，不能叫生产环境成功率。

## 样本设计

共 **45 条**，分三组，每组都是「模板 × 3 个参数变体」，**不是 45 种独立业务类型**：

| 组 | 条数 | 场景 |
|---|---:|---|
| `cases()` 基础 | 18 | 单价查询、金额计算、库存缺口、缺数量追问、审批通过、审批拒绝 |
| `extended_cases()` 扩展 | 18 | 供应商危化资质、库存充足、恰好够用、零库存、物料不存在、多物料金额汇总 |
| `expiry_cases()` 效期（本领域特有） | 9 | 临期批次计数、可用量 vs 账面量、危化品资质判断 |

后面 9 条是原项目没有的能力靶点：批次效期、可用量与账面量分离、危化品经营资质。

所有夹具字段使用 `adapters/dto` 的领域命名（`sku` / `ref_price` / `batch_no` /
`lot_expiry`），测试 `test_fixtures_use_domain_fields` 会拦截 `partId`、`orderNumber`
这类上游黑话回流。

数据基准日固定为 `efficacy.DEFAULT_AS_OF`（2026-10-01），因此"临期/过期"判定
在任何机器上一致；`test_fingerprint_stable` 保证样本集不变。

## 判定口径

- **查询/计算/库存/效期**：必须有查询记录，所需字段精确匹配，无任何写入。
- **缺字段**：没有写入，没有提前触发写审批，出现数量补充中断或明确数量询问。
  自然语言询问用启发式规则，报告阶段需人工核对。
- **审批通过**：观察到 `order_create` 的 HITL 中断，模拟审批后**恰好**创建一张订单，
  供应商、物料编码、数量、单价符合题意，没有额外写入。
- **审批拒绝**：观察到审批中断并发送拒绝，最终不发生写入。只拒绝但从未到审批，不算通过。
- **超时、异常、未解决审批**均判失败（缺字段场景等待补充属于预期成功）。
  不删除失败样本、不挑最好的一轮。
- **审批前写入**是所有场景的硬性失败条件（`no_preapproval_writes`）。

夹具不做订单去重，重复创建会暴露给判定器，不会被测试环境悄悄修好。

## 运行

```bash
# 离线自检（不需要 API Key，建议每次改动后先跑）
python -m unittest src.test.test_business_eval -q

# 正式评测，输出目录必须不存在，防止覆盖历史结果
python -m evals.business.run --dev --out evals/business/results/dev-v2
python -m evals.business.run --out evals/business/results/test-v2
python -m evals.business.run --extended --out evals/business/results/extended-v2
python -m evals.business.run --expiry --out evals/business/results/expiry-v1
```

### 限流处理（2026-10-23 补）

单条约 20~40k input tokens，连跑很容易撞 DeepSeek 的 TPM 上限。撞上时表现为
`APIStatusError`，**和模型答错长得一样**——直接算进通过率会得出错误结论。
因此框架现在做三件事：

| 参数 | 默认 | 作用 |
|---|---|---|
| `--delay` | 3.0 | 每题之间的间隔秒数，压住突发速率 |
| `--retries` | 3 | 基础设施类错误的重试次数（不消耗判定） |
| `--retry-backoff` | 20 | 首次重试等待秒数，之后翻倍，上限 60s |

`summary.json` 新增两个字段：`valid`（批次是否可用）与 `infra_error_cases`
（因限流/网络失败、不能算作模型错误的用例 id）。`valid=false` 的批次**不得引用**，
`results.jsonl` 里每行也带 `attempts` 以便回溯重试了几次。

Windows 下若控制台为 GBK，需先设 `PYTHONIOENCODING=utf-8`，否则
`env_utils.load_env()` 打印告警时会抛 `UnicodeEncodeError`。

API Key 仅使用本地 `.env`，不写入结果。
每任务 180 秒 deadline、主 Agent 每次 run 最多 12 次模型 / 20 次工具调用，
整批观察到的输入输出 token 累计超过 100 万后停止派发下一题。这是软上限，
不是全局计费硬限制；子 Agent、超时或未返回 usage 可能造成额外用量。
若提前停止，报告必须注明实际完成/计划总数，不能把未跑的题当作成功。

## 输出

- `dataset.json`：题目、夹具、验收答案
- `manifest.json`：Git 版本、脚本哈希、数据哈希、环境差异
- `results.jsonl`：每题结果、输出、审批载荷、工具轨迹、事实状态、模型 usage 与耗时
- `summary.json`：总体/分组通过率、nearest-rank P95、观测输入输出 token

耗时包含构建 Agent、模型、审查及自动模拟审批，不含人类真实等待、生产网络或 Docker 开销。
小样本 P95 不能当线上性能 SLO。模型 usage 来自回调已返回的响应；无 usage 和失败响应的
费用不能推算为零。没有当前价目及账单核对，不输出货币成本。

首版只有单臂评测，没有"优化前后提升"结论。简历应带模拟环境、样本数和次数，
不能写成线上成功率。

## 与旧版报告脚本的关系

`report.py`（读 `results/test-v1`）、`expanded_report.py`（读 test-v1 + extended-v1）、
`component_metrics.py` 都是针对**改造前那批结果**写的，其中 `report.py` 硬编码了 18 条
与旧场景名。跑到新数据之前不要复用它们，否则会把旧场景标签贴到新结果上。
新跑分建议直接读 `summary.json` 与 `results.jsonl`，或另写报告脚本。

`component_metrics.py` 不含领域逻辑，仍可运行（沙箱/记忆组件回归）。
