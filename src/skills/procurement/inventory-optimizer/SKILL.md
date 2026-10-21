---
name: inventory-optimizer
description: 库存优化 - 可用量缺口分析与补货建议
scope: procurement
version: 2.0.0
---

# 库存优化技能

## 概述
基于可用量、安全库存与历史采购记录，识别缺口并给出补货顺序。

## 核心功能
1. **缺口分析**：`stock_warning` 已按物料聚合，返回 `usable_on_hand` / `safety_stock` / `gap`
2. **补货排序**：按 `gap` 降序，结合 `ref_price` 估算补货金额
3. **效期优先消耗**：`stock_expiring` 列出临期批次，处理顺序应是"先用临期、再补货"
4. **呆滞与失效识别**：`stock_lots` 中 `state` 为 `expired` / `opened_expired` 的批次属于已失效资产
5. **ABC 分类**：按货值（`on_hand × ref_price`）对物料分级管理

## 使用方式
1. 调用 `stock_warning` 获取缺口清单
2. 调用 `stock_expiring` 获取临期批次，优先安排领用
3. 结合 `order_statistics` 看历史消耗趋势，判断是真短缺还是季节性波动
4. 需要按仓库分布看时，用 `stock_summary` 与 `stock_page(warehouse=...)`

## 口径约束（重要）
- **必须用可用量口径**：`usable_on_hand` 已排除过期与开瓶超期批次，不要用账面 `on_hand` 判断是否缺货
- 同一物料可能"账面充足但全部过期"，这种情况仍算缺口，且应作为失效资产单独提示
- 不要自行按日期推算效期，系统已在批次对象上给出 `usable` / `state` / `days_to_expiry`

## 输出要求
- 缺口表格：物料编码、名称、可用量、安全库存、缺口
- 补货建议按缺口排序，不夸大紧急程度
- 明确指出哪些是"已失效"而非"即将缺货"——两者处理方式不同
