// 开发夹具：只用于人工核对引用渲染与详情抽屉，不参与任何业务逻辑。
//
// 启用条件（两者同时满足）：
//   1. process.env.NODE_ENV !== "production"
//   2. NEXT_PUBLIC_CITATION_FIXTURE=1
// 打开页面时附加 ?fixture=citation 才会载入。
//
// 为什么需要它：正常路径要真实模型产出 [cite:]，会消耗 API 额度，
// 而且 what_if（推演）在 Mock 数据集下造不出来。没有夹具，H 组核对项无法验证。
//
// 详情抽屉（F 组）需要后端可达：GET /api/citations/resolve?id=...
// 最后一条消息故意把 target.sku 写成旧值，用来验证"明细行漂移"提示。

import { ChatMessage } from "./types";

export const CITATION_FIXTURE_ENABLED =
  process.env.NODE_ENV !== "production" &&
  process.env.NEXT_PUBLIC_CITATION_FIXTURE === "1";

export const CITATION_FIXTURE_THREAD_ID = "fixture-citation";

const AS_OF = "2026-10-01";
const BASE_TS = 1760000000000;

export function citationFixtureMessages(): ChatMessage[] {
  return [
    {
      id: "fx-u1",
      role: "user",
      content: "甲醇现在多少钱？哪个品牌便宜？顺便看下 R0103 的批次。",
      timestamp: BASE_TS,
    },
    {
      // 正常引用：重复 id 复用序号、一条标记两个 id、代码块与行内代码不替换
      id: "fx-a1",
      role: "assistant",
      content: [
        "甲醇三个品牌里百灵威最便宜，参考价 50.40 元/瓶 [cite: item:R0123]，",
        "Alfa Aesar 为 88.24 元 [cite: item:R0103]，价差约 75.08% [cite: query:price_compare:甲醇@500mL]。",
        "再确认一次：百灵威仍是 50.40 元 [cite: item:R0123]。",
        "",
        "R0103 目前 3 个批次，最早到期 2027-02-25 [cite: lot:R0103/B202610010001, item:R0103]。",
        "",
        "调用示例（代码块里的标记应原样保留，不能被替换）：",
        "",
        "```python",
        'print("[cite: item:R0123]")',
        "```",
        "",
        "行内代码同理：`[cite: item:R0103]`。",
      ].join("\n"),
      timestamp: BASE_TS + 1000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "item:R0123",
          kind: "record",
          label: "甲醇 500mL · 色谱纯 · 百灵威 · ¥50.40/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0123" },
        },
        {
          index: 2,
          id: "item:R0103",
          kind: "record",
          label: "甲醇 500mL · 色谱纯 · Alfa Aesar · ¥88.24/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0103" },
        },
        {
          index: 3,
          id: "query:price_compare:甲醇@500mL",
          kind: "query",
          label: "比价 甲醇 500mL · 3 个品牌 · 价差 75.08%",
          as_of: AS_OF,
          what_if: false,
        },
        {
          index: 4,
          id: "lot:R0103/B202610010001",
          kind: "record",
          label: "甲醇 500mL 批号 B202610010001 · 剩余 147 天 · 正常 · 账面 12",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0103", batch_no: "B202610010001" },
        },
      ],
    },
    {
      id: "fx-u2",
      role: "user",
      content: "甲醇还剩多少能用？库房总货值多少？",
      timestamp: BASE_TS + 2000,
    },
    {
      // 聚合（computed，带 open）+ 纯聚合（query）+ 超过 6 条触发折叠
      id: "fx-a2",
      role: "assistant",
      content:
        "可用量 41 瓶，低于安全库存 30 的缺口是 0 [cite: item:R0103]。累计货值 128,400.00 元 [cite: query:stock_summary]。",
      timestamp: BASE_TS + 3000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "item:R0103",
          kind: "computed",
          label: "甲醇 500mL · 可用 41 · 安全 30 · 缺口 0",
          as_of: AS_OF,
          what_if: false,
          open: "stock_lots",
          open_args: { sku: "R0103" },
          target: { sku: "R0103" },
        },
        {
          index: 2,
          id: "query:stock_summary",
          kind: "query",
          label: "150 个物料 · 450 个批次 · 货值 ¥128,400.00 · 预警 18 · 临期 51 · 过期 38",
          as_of: AS_OF,
          what_if: false,
        },
        // 下面几条仅为验证"超过 6 条默认折叠"，正文未引用
        {
          index: 3,
          id: "item:R0104",
          kind: "record",
          label: "乙醇 500mL · AR · 国药 · ¥32.00/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0104" },
        },
        {
          index: 4,
          id: "item:R0105",
          kind: "record",
          label: "乙腈 4L · 色谱纯 · Merck · ¥612.00/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0105" },
        },
        {
          index: 5,
          id: "item:R0106",
          kind: "record",
          label: "丙酮 500mL · AR · 国药 · ¥28.50/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0106" },
        },
        {
          index: 6,
          id: "item:R0107",
          kind: "record",
          label: "盐酸 500mL · AR · 国药 · ¥19.80/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0107" },
        },
        {
          index: 7,
          id: "item:R0108",
          kind: "record",
          label: "硫酸 500mL · AR · 国药 · ¥22.40/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0108" },
        },
        {
          index: 8,
          id: "item:R0109",
          kind: "record",
          label: "氢氧化钠 500g · AR · 国药 · ¥26.00/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0109" },
        },
      ],
    },
    {
      id: "fx-u3",
      role: "user",
      content: "这条回答里有个引用查不到，看下怎么显示。",
      timestamp: BASE_TS + 4000,
    },
    {
      // 无效引用：正文应出现灰色 [?]，脚注区给一行说明
      id: "fx-a3",
      role: "assistant",
      content:
        "这一条有据可查 [cite: item:R0123]，下面这条是模型编的 [cite: item:R9999]。",
      timestamp: BASE_TS + 5000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "item:R0123",
          kind: "record",
          label: "甲醇 500mL · 色谱纯 · 百灵威 · ¥50.40/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0123" },
        },
      ],
      invalidCitations: [
        {
          id: "item:R9999",
          reason: "unknown",
          message: "该引用未在本次会话的工具结果中出现",
        },
      ],
    },
    {
      id: "fx-u4",
      role: "user",
      content: "如果下个月才到货，那时候还剩多少？",
      timestamp: BASE_TS + 6000,
    },
    {
      // H-1：单条推演，全部 what_if，不应出现混用警告
      id: "fx-a4",
      role: "assistant",
      content:
        "按 2026-11-01 推演，该批次届时剩余 117 天，仍属正常 [cite: lot:R0103/B202610010001]。",
      timestamp: BASE_TS + 7000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "lot:R0103/B202610010001",
          kind: "record",
          label: "甲醇 500mL 批号 B202610010001 · 剩余 117 天 · 正常 · 账面 12",
          as_of: "2026-11-01",
          what_if: true,
          target: { sku: "R0103", batch_no: "B202610010001" },
        },
      ],
    },
    {
      // H-2：推演与实盘混排，脚注区必须出现混用警告
      id: "fx-a5",
      role: "assistant",
      content:
        "当前可用 41 瓶 [cite: item:R0103]，若延到 2026-11-01 则只剩 29 瓶 [cite: lot:R0103/B202610010001]。",
      timestamp: BASE_TS + 8000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "item:R0103",
          kind: "computed",
          label: "甲醇 500mL · 可用 41 · 安全 30 · 缺口 0",
          as_of: AS_OF,
          what_if: false,
          open: "stock_lots",
          open_args: { sku: "R0103" },
          target: { sku: "R0103" },
        },
        {
          index: 2,
          id: "lot:R0103/B202610010001",
          kind: "record",
          label: "甲醇 500mL 批号 B202610010001 · 剩余 117 天 · 正常 · 账面 12",
          as_of: "2026-11-01",
          what_if: true,
          target: { sku: "R0103", batch_no: "B202610010001" },
        },
      ],
    },
    {
      id: "fx-u6",
      role: "user",
      content: "PO20260001 第 2 行当时买的是什么？",
      timestamp: BASE_TS + 9000,
    },
    {
      // F5 漂移样本：target.sku 故意写成旧值 S0711，而该单第 2 行现在是 R2511，
      // 打开抽屉应提示"该明细行已变更：引用时为 S0711，当前为 R2511"。
      id: "fx-a7",
      role: "assistant",
      content:
        "PO20260001 第 2 行是移液器吸头 10μL，4 支 [cite: order:PO20260001#line:2]。",
      timestamp: BASE_TS + 10000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "order:PO20260001#line:2",
          kind: "record",
          label: "PO20260001 第2行 · S0711 移液器吸头 10μL · 4 × ¥18.00",
          as_of: AS_OF,
          what_if: false,
          target: { order_no: "PO20260001", line_no: 2, sku: "S0711" },
        },
      ],
    },
    {
      id: "fx-u7",
      role: "user",
      content: "这条单还查得到吗？",
      timestamp: BASE_TS + 11000,
    },
    {
      // F4 已不存在的样本：单号不存在 → 抽屉显示后端 message，不报错
      id: "fx-a8",
      role: "assistant",
      content: "该采购单当时金额 1,240.00 元 [cite: order:PO20990001]。",
      timestamp: BASE_TS + 12000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "order:PO20990001",
          kind: "record",
          label: "PO20990001 · 阿拉丁 · ¥1,240.00 · 已完成",
          as_of: AS_OF,
          what_if: false,
          target: { order_no: "PO20990001" },
        },
      ],
    },
    {
      // 老消息：没有 citations 字段（Commit B 之前入库的形状）
      id: "fx-a6",
      role: "assistant",
      content: "这是迁移前的一条回答，没有引用字段，应当正常显示且不出脚注区。",
      timestamp: BASE_TS + 13000,
    },
    {
      // D3：竖线语法 + 表格单元格里的引用。
      // 注意：项目没有装 remark-gfm，react-markdown 不会把这段渲染成 <table>，
      // 而是当普通段落。所以这里验的是"结构不被破坏 + 引用仍然替换"，
      // MessageBubble 里注册的 td / th 分支目前没有渲染路径（见清单记录）。
      id: "fx-a9",
      role: "assistant",
      content: [
        "采购单摘要：",
        "",
        "| 项目 | 内容 |",
        "| --- | --- |",
        "| 供应商 | 百灵威 [cite: item:R0123] |",
        "| 数量 | 12 瓶 |",
      ].join("\n"),
      timestamp: BASE_TS + 14000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "item:R0123",
          kind: "record",
          label: "甲醇 500mL · 色谱纯 · 百灵威 · ¥50.40/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0123" },
        },
      ],
    },
    {
      // E4：citation_verified = false（会话上下文被重置，无法回查校验）。
      // 期望：[?] 的 tooltip 换成"未能校验"那套话术，脚注区顶部出现琥珀色提示。
      id: "fx-a10",
      role: "assistant",
      content:
        "上下文重置后这条引用没法回查验证了 [cite: item:R0123]，另一条更是查不到 [cite: item:R9998]。",
      timestamp: BASE_TS + 15000,
      citationVerified: false,
      citations: [
        {
          index: 1,
          id: "item:R0123",
          kind: "record",
          label: "甲醇 500mL · 色谱纯 · 百灵威 · ¥50.40/瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0123" },
        },
      ],
      invalidCitations: [
        {
          id: "item:R9998",
          reason: "unknown",
          message: "该引用未在本次会话的工具结果中出现",
        },
      ],
    },
    {
      // I1：超长 label（约 130 字），验证不撑破气泡。
      id: "fx-a11",
      role: "assistant",
      content: "这条引用带一个特别长的描述 [cite: lot:R0103/B202610010002]，看会不会把气泡撑开。",
      timestamp: BASE_TS + 16000,
      citationVerified: true,
      citations: [
        {
          index: 1,
          id: "lot:R0103/B202610010002",
          kind: "record",
          label:
            "甲醇 500mL 批号 B202610010002 · 色谱纯 ≥99.9% · 百灵威 · 危化品库-B架-2层 · 到货 2026-08-12 · 有效期至 2027-08-12 · 开瓶 2026-09-01 · 开瓶有效期 2026-10-01 · 剩余 315 天 · 状态正常 · 账面 12 瓶 · 可用 12 瓶",
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0103", batch_no: "B202610010002" },
        },
      ],
    },
    {
      // I2：22 条脚注，验证默认折叠为「展开其余 16 条」、展开后不挤爆正文。
      id: "fx-a12",
      role: "assistant",
      content: "这次一口气查了 22 个批次 [cite: lot:R0103/B202610000001]，先看折叠效果。",
      timestamp: BASE_TS + 17000,
      citationVerified: true,
      citations: Array.from({ length: 22 }, (_, i) => {
        const n = i + 1;
        return {
          index: n,
          id: `lot:R0103/B20261000${String(n).padStart(2, "0")}`,
          kind: "record" as const,
          label: `甲醇 500mL 批号 B20261000${String(n).padStart(2, "0")} · 账面 ${n} · 正常`,
          as_of: AS_OF,
          what_if: false,
          target: { sku: "R0103", batch_no: `B20261000${String(n).padStart(2, "0")}` },
        };
      }),
    },
  ];
}
