# JEV 审查路由适配与离线配对评测

## 运行位置与回滚

WSL 项目：`/home/administrator/projects/ERP-AGENT-open-source`。
开发分支：`codex/jev-review-evaluation`。
改造前标签：`baseline/pre-jev-20260925`（`c317699`）。
本次只扩展模糊请求路由模型的选择，不改原 `review_policy.py`、执行门控或 HITL。
默认仍为 DeepSeek。修改配置后需重启后端，让已有 Agent Session 重建。

## 配置

在项目根目录未提交的 `.env` 中设置：

```dotenv
REVIEW_ROUTER_PROVIDER=deepseek
TYPESAFE_API_KEY=填写自己的密钥
TYPESAFE_MODEL=jev-1.13.0
```

想试用 JEV 时将 `REVIEW_ROUTER_PROVIDER` 改为 `jev`；回退时改回 `deepseek`。
这不切换主 Agent 或 Grader，也不关闭人工审批。勿提交 `.env`，勿在日志打印密钥。
缺 Key、超时、HTTP 错误、无效结构仍走原保守审查。默认不重试、不自动降级二次调用 DeepSeek。

JEV 使用官方 HTTPS 端点，不接受配置任意 URL，不跟随重定向；适配器不读取环境代理。
如果网络必须经代理，需另外设计受信代理配置，勿将 Key 发送到不明代理。
同步入口使用 HTTP 超时；实际异步主链路另有原 `asyncio.wait_for` 总时限。
没有新增 SDK 依赖，复用项目 `httpx`。

## 为什么是适配器而非替换聊天模型

JEV 接收相同的有界 recent_messages/plan/todos。
一次请求独立询问 7 个问题：decision、task_type 两个 Choice，以及五个检查维度 Noul。
各问题独立评估，再映射为现有 `ReviewRoute`；`reason` 是适配器生成的决策说明，不是模型的自然语言理由。
Choice 的 confidence 不能当业务准确率。首轮阈值为 0.0，不额外覆盖返回的 choice；uncertain 仍保守 review。
Noul 检查项固定以 0.5 纳入。检查项质量未单独标注，当前评测只衡量 review/skip 路由标签。

## 复现

```bash
cd /home/administrator/projects/ERP-AGENT-open-source
.venv/bin/python -m unittest src.test.test_jev_router src.test.test_hybrid_review -q
# 真实调用，消耗两家 API 额度；先少量连通性验证
.venv/bin/python -m evals.review_routing.run --smoke --output evals/review_routing/results/my-smoke
# 一次完整运行；不执行业务工具，每个模型最多 200 次调用
.venv/bin/python -m evals.review_routing.run --output evals/review_routing/results/my-paired
```

`--dataset` 选择数据版本，默认 `v1`（保持既有复现命令不变）：

```bash
# 实验室耗材领域（v2），务必使用新的输出目录
python -m evals.review_routing.run --dataset v2 --output evals/review_routing/results/paired-v2
```

跑之前先过预检（不需要 Key）：`python -m evals.preflight`。
它会核对两版的规模与划分（200 条 / dev 80 / test 120 / 标签 100:100）、
v1 是否与已发布 manifest 的哈希一致、v2 是否与生成器逐字一致。

每个样本两种模型交错运行，默认总并发 2；不要与高负载任务同时跑延迟测试。
相同参数和输出目录可续跑，已有结果不再次请求；更改配置/模型/样本请使用新目录。
401/402/403 停止后续任务，最多可能有其他已在途任务；429/529 无重试，计入失败。
进程强行终止后若末行不完整，应保留原日志、检查末行后再恢复，不能偷偷删除失败记录。
数据生成器只用于首次生成，拒绝覆盖已冻结 JSONL。标签版本、方法与局限见 [LABELING.md](LABELING.md)。

## 数据集版本

| 版本 | 文件 | 领域 | 状态 |
|---|---|---|---|
| v1 | `dataset_v1.jsonl` | 摩托车零部件采购 | **冻结**，已发布结果见 `results/paired-v1` |
| v2 | `dataset_v2.jsonl` | 实验室耗材采购 | 已跑分（2026-10-23，DeepSeek 单模型）见 `results/deepseek-v2` |

v2 是同一套分类学（50 个场景族 × 4 句改写 = 200 条，dev 80 / test 120）的领域移植，
因此两版指标可对照。替换的 5 个家族是本领域特有的模糊请求：
`expiry_ambiguous`（临期试剂还能不能用）、`hazard_license_check`（这家能否供危化品）、
`batch_usable`（扣掉过期批次还剩多少）、`storage_condition`（深冷冰箱里有什么）、
`safety_stock_gap`（够不够用）。

相应地移除了 5 个通用家族：`unit_conversion`、`decision_continuation`、
`retry_after_error`、`delivery_promise`、`inventory_movement`。基础算术与单步操作
由业务评测（`evals/business`）覆盖，路由评测不再重复。

**v1 不得改动**。`src/test/test_review_routing_dataset.py` 会读 `results/paired-v1/manifest.json`
里记录的哈希，与 `dataset_v1.jsonl` 比对，任何手改都会让测试失败。
新增样本请走 v3，不要原地改 v2。

生成 v2：`python -m evals.review_routing.dataset_v2`（文件已存在会拒绝覆盖）。

> 已知缺陷（本轮修复）：`manifest.dataset_sha256` 原先对原始字节取哈希，
> 同一份冻结数据在 Windows 检出为 CRLF 后哈希会变，丧失"是否同一数据集"的判定能力。
> 现改为 CRLF→LF 归一化后再哈希，并在 manifest 中标注 `dataset_sha256_note`。
> v1 已发布 manifest 中的哈希是 LF 口径，与归一化结果一致，可直接比对。


## 输出与结论边界

- `manifest.json`：数据哈希、模型配置、样本 ID、Git 基线。
- `results.jsonl`：真实请求逐题结果，含回退、耗时、模型版本与用量；不保存密钥。
- `summary.json` / `REPORT.md`：开发/测试集分别报告整体、模糊与规则子集指标。
- `paired_ambiguous`：按场景组 bootstrap 的标签一致率差异区间。

API 有效率与标签一致率是不同指标。完整链路任务成功率、实际费用与中文生产分布上的质量尚需独立测量。
这是一轮合成场景测试，不能据此承诺线上提升或对 200 个变体声称独立统计显著性。
人工复核与新增真实脱敏样本，应形成新版本与新的冻结测试集，不为改善分数修改 v1。

## 官方资料

- https://docs.typesafe.ai/introduction/quickstart
- https://docs.typesafe.ai/api
- https://docs.typesafe.ai/introduction
