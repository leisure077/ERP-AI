---
name: procurement-analysis
description: 耗材采购分析5步流程 - 供应商/试剂耗材/批次库存深度分析与可视化
scope: procurement
version: 2.0.0
---

# 耗材采购分析操作手册

## 概述
本技能定义采购分析专家的标准 5 步分析流程，用于对供应商、试剂耗材、批次库存与采购记录做深度分析并生成可视化报告。

## 5步分析流程

### Step 1: 数据采集
- 供应商：`supplier_search` / `supplier_page` / `supplier_get`（关注 `hazard_license`）
- 物料：`item_search` / `item_page` / `item_by_supplier`
- 比价：`item_price_compare`（同一物料多品牌参考价）
- 库存：`stock_warning` / `stock_page` / `stock_lots` / `stock_expiring` / `stock_summary`
- 采购：`order_page` / `order_search_lines` / `order_statistics`

### Step 2: 数据清洗与整理
- 使用 pandas DataFrame 整理原始数据
- 处理缺失值、异常值
- 统一数据格式（日期 yyyy-MM-dd、金额人民币元、数量按计量单位）
- 计算衍生指标（均价、占比、增长率、缺口量）

### Step 3: 多维度分析
根据用户需求选择分析维度：
- **价格分析**：同一物料不同品牌的参考价对比（口径为 `ref_price`，不含批次效期折算）
- **效期分析**：临期批次数量、过期批次占比、开瓶超期分布
- **可用量分析**：账面量与可用量的差异（可用量排除过期与开瓶超期批次）
- **资质分析**：供应商危化品经营资质覆盖率；危化品 SKU 与有资质供应商的匹配情况
- **存储分析**：各仓库（常温库/4℃冷库/-20℃冰箱/-80℃冰箱/危化品库）的库存分布
- **趋势分析**：月度采购金额/数量变化，按课题经费来源拆分

### Step 4: 可视化生成
- 调用 `generate_chart` 工具生成图表
- 参考 `chart_params.md` 选择合适图表类型
- 常用图表：
  - 品牌比价 → 水平条形图 (bar_horizontal)
  - 价格趋势 → 折线图 (line)
  - 库存分布 → 饼图 (pie)
  - 库存缺口 → 水平条形图 (bar_horizontal)
  - 多维评估 → 雷达图 (radar)

### Step 5: 报告输出
- 汇总分析结论（Markdown 格式）
- 包含关键数据表格
- 附带图表文件路径
- 给出可执行建议（仅在用户要求时）

## 输出格式模板
```markdown
## 📊 [分析主题] 分析报告

### 数据概览
| 指标 | 数值 |
|------|------|
| ... | ... |

### 分析结论
1. ...
2. ...

### 图表
![图表标题](/path/to/chart.png)

### 建议
- ...
```

## 注意事项
- **可用量口径**：涉及库存充足性判断时，必须用系统给出的 `usable` / 状态字段，不要用账面 `on_hand` 直接比较，也不要自己按日期推算效期
- **比价口径**：`item_price_compare` 只比较主数据参考价，不能表述为"含效期的实际可用成本"
- **状态字段**：订单状态是语义字符串（draft/pending/approved/shipped/received/completed/cancelled），展示时用中文标签
- 数据量大时分页获取（每页 50 条）
- 图表中文显示需设置 matplotlib 字体
- 金额统一保留 2 位小数
- 分析结果需客观，避免主观臆断
