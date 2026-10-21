---
name: supplier-analysis
description: 供应商分析 - 资质、信用与供货能力多维对比
scope: procurement
version: 2.0.0
---

# 供应商分析技能

## 概述
对供应商的资质、信用评级、供货范围与价格水平做多维度分析和对比。

## 分析维度
1. **危化品资质**：`hazard_license` 是否为空。这是实验室场景的硬门槛——无资质的供应商不得供应危化品
2. **代理品牌覆盖**：`authorized_brands` 与在库 SKU 的品牌分布是否匹配
3. **信用评级**：A/B/C/D 分布，合作状态（active/inactive）
4. **价格水平**：同一物料在该供应商与其他供应商之间的 `ref_price` 差异
5. **综合评分**：多维度加权，权重需在报告中明示

## 使用方式
1. `supplier_page` / `supplier_search` 获取供应商清单
2. `supplier_get` 取单个供应商详情（含资质与代理品牌）
3. `item_by_supplier` 看该供应商供应的物料范围
4. `item_price_compare` 做同条目跨品牌比价
5. `generate_chart` 生成对比图表（雷达图适合综合评分）

## 口径约束（重要）
- 资质判断看 `hazard_license` 是否为 null，不要从供应商名称或品牌推测
- 比价只比 `ref_price`，与库存效期无关
- 交付准时率若需计算，用 `order_search_lines` 的 `created_at` 与 `expected_date` 比对；系统当前未提供实际到货日期，因此**不能声称已算出准时率**，只能给出"已到货/在途"的状态分布

## 输出要求
- 对比表至少含：供应商、信用评级、合作状态、危化品资质（有/无）、代理品牌数
- 明确指出"不能供应危化品"的供应商，这类信息对采购决策影响最大
