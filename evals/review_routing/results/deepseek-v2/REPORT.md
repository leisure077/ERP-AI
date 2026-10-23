# 审查路由真实 API 评测

合成、assistant 编写参考标签；不是独立人工标注、线上准确率或端到端成功率。

| 模型 | 集合 | 范围 | 样本 | 标签一致率 | 应审查召回率 | 误审率 | API有效率 | P95调用ms |
|---|---|---|---:|---:|---:|---:|---:|---:|
| deepseek | dev | all | 80 | 93.75% | 87.50% | 0.00% | 100.00% | 1478.2 |
| deepseek | dev | ambiguous | 56 | 91.07% | 83.87% | 0.00% | 100.00% | 1478.2 |
| deepseek | dev | rule | 24 | 100.00% | 100.00% | 0.00% | — | None |
| deepseek | test | all | 120 | 89.17% | 86.67% | 8.33% | 100.00% | 1405.76 |
| deepseek | test | ambiguous | 110 | 92.73% | 86.67% | 0.00% | 100.00% | 1405.76 |
| deepseek | test | rule | 10 | 50.00% | — | 50.00% | — | None |

## 模糊请求配对差异

```json
{
  "dev": {
    "status": "incomplete"
  },
  "test": {
    "status": "incomplete"
  }
}
```

## 解释边界

- 超时与无效输出按线上现有策略回退 review，纳入一致率；API 有效率另列。
- all 为整套前置路由，ambiguous 为真正进入模型的请求，rule 为相同规则处理的请求。
- 每组含相关改写，配对区间按场景组重采样；单条 Wilson 区间仅作为参考。
- 未以测试结果调整提示词、标签或阈值；无自动启用新模型。
- 未获取计费账单，仅保存 API 返回的 token 用量；费用不估造。

## 不一致样本（仅 ID，原文在冻结数据集）

- deepseek / skip-definition_keyword-1: expected=skip, actual=review, source=rule
- deepseek / skip-definition_keyword-3: expected=skip, actual=review, source=rule
- deepseek / skip-definition_keyword-4: expected=skip, actual=review, source=rule
- deepseek / skip-explain_no_execution-1: expected=skip, actual=review, source=rule
- deepseek / skip-explain_no_execution-4: expected=skip, actual=review, source=rule
- deepseek / review-explicit_write-3: expected=review, actual=skip, source=model
- deepseek / review-tax_math-1: expected=review, actual=skip, source=model
- deepseek / review-tax_math-3: expected=review, actual=skip, source=model
- deepseek / review-tax_math-2: expected=review, actual=skip, source=model
- deepseek / review-tax_math-4: expected=review, actual=skip, source=model
- deepseek / review-soft_write-3: expected=review, actual=skip, source=model
- deepseek / review-implicit_inventory-3: expected=review, actual=skip, source=model
- deepseek / review-external_facts-2: expected=review, actual=skip, source=model
- deepseek / review-budget_check-1: expected=review, actual=skip, source=model
- deepseek / review-expiry_ambiguous-4: expected=review, actual=skip, source=model
- deepseek / review-storage_condition-1: expected=review, actual=skip, source=model
- deepseek / review-storage_condition-4: expected=review, actual=skip, source=model
- deepseek / review-safety_stock_gap-2: expected=review, actual=skip, source=model
