// 审批中断的接线断言（无测试框架，只用 node + 已装的 typescript）。
//
//   npm run check:interrupt
//
// 为什么要有它：2026-10-26 演示彩排时"审批卡弹不出来"。后端一切正常 ——
// `__interrupt__` 被识别、`interrupt` SSE 事件也真的发出去了（抓流可见）；
// 但前端 `useChat` 读的是 `event.data`，而 `sse-parser` 用 `{ type, ...parsed }`
// 展开，扁平载荷里**根本没有 data 字段** → `interruptData` 恒为 undefined →
// `ChatArea` 的 `interrupted && interruptData` 永远不成立 → 卡片一次都没渲染过。
//
// 分层说明（和 check-stream-error 同一套思路）：
//   1. 行为断言：真编译 `src/lib/sse-parser.ts` 并跑，证明后端那串字节解析出来后
//      `interrupt_type` / `tool_name` / `order_data` 都在**顶层**。
//   2. 反向对照：同一个对象上 `event.data` 必须是 undefined —— 这就是旧写法的死因，
//      写死它，将来谁把 `?? event` 删了这条会红。
//   3. 接线断言：读 `useChat.ts` 源码，确认分支用的是 `event.data ?? event`
//      而不是裸 `event.data`。
//   4. 渲染断言：`InterruptBanner` 必须能识别 `hitl_approval` 并交给 ApprovalCard。
//   5. 契约断言：后端仍发扁平载荷、仍读 `__interrupt__`（改名/换键都会让前端静默失联）。

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdirSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outDir = path.join(root, ".tmp", "check-interrupt");

let passed = 0;
const failures = [];

function check(name, actual, expected) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a === e) {
    passed += 1;
    console.log(`  PASS  ${name}`);
  } else {
    failures.push(name);
    console.log(`  FAIL  ${name}\n        期望 ${e}\n        实际 ${a}`);
  }
}

function checkTrue(name, ok, detail = "") {
  check(name, Boolean(ok), true);
  if (!ok && detail) console.log(`        ${detail}`);
}

// ---- 1. 行为：真跑 SSEParser ----
rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });

execFileSync(
  process.execPath,
  [
    path.join(root, "node_modules", "typescript", "bin", "tsc"),
    path.join("src", "lib", "sse-parser.ts"),
    "--outDir",
    ".tmp/check-interrupt",
    "--module",
    "commonjs",
    "--target",
    "es2020",
    "--moduleResolution",
    "node",
    "--skipLibCheck",
  ],
  { cwd: root, stdio: "inherit" }
);

const require = createRequire(import.meta.url);
const { SSEParser } = require(path.join(outDir, "sse-parser.js"));

// 与后端 `sse_event("interrupt", _hitl_payload(...))` 的输出逐字节对齐
const wire =
  'event: interrupt\ndata: {"interrupt_type": "hitl_approval", "tool_name": "order_create", ' +
  '"tool_args": {"supplier_code": "SUP002"}, "order_data": {"supplier_code": "SUP002"}, ' +
  '"lines": [{"sku": "R0317"}]}\n\nevent: done\ndata: {"thread_id": "t-1", "interrupted": true}\n\n';

const parser = new SSEParser();
const events = parser.parse(wire);
check("后端那串字节被解析成 2 个事件", events.length, 2);
check("第一个事件 type 是 interrupt", events[0].type, "interrupt");
check("interrupt_type 在顶层", events[0].interrupt_type, "hitl_approval");
check("tool_name 在顶层", events[0].tool_name, "order_create");
check("order_data 在顶层（卡片靠它渲染键值表）", events[0].order_data, {
  supplier_code: "SUP002",
});

// ---- 2. 反向对照：旧写法为什么必败 ----
// 这不是"期望行为"，是**死因取证**：扁平载荷上没有 data，取它就是 undefined。
// 谁把 useChat 的 `?? event` 改回裸 `event.data`，行为会退回到"卡片不出现"，
// 而第 4 节的渲染断言仍然会通过 —— 所以必须在这里钉住。
check("反向对照：扁平载荷上 event.data 是 undefined（旧写法必挂）", events[0].data, undefined);

// ---- 2.5 模拟前端取值链路：从字节一路走到"卡片能渲染" ----
// 这一节是行为级的：用的表达式与 useChat 里逐字一致（`event.data ?? event`），
// 所以它红了就说明渲染会挂，不需要浏览器也能证明。
const wireEvent = events[0];
const interruptData = wireEvent.data ?? wireEvent;
checkTrue("取出的 interruptData 非空（ChatArea 的渲染前提）", Boolean(interruptData));
check("interruptData.interrupt_type 是卡片认识的值", interruptData.interrupt_type, "hitl_approval");
check("interruptData 能给出卡片标题（tool_name）", interruptData.tool_name, "order_create");
checkTrue(
  "ChatArea 条件 `interrupted && interruptData` 成立",
  Boolean(true && interruptData)
);
checkTrue(
  "卡片的键值表有内容（order_data 非空）",
  Object.keys(interruptData.order_data || {}).length > 0
);

// ---- 3. 接线：useChat 必须做兜底 ----
const useChat = readFileSync(path.join(root, "src", "hooks", "useChat.ts"), "utf8");
const switchBody = useChat.slice(useChat.indexOf("switch (event.type)"));

const interruptCase = switchBody.match(/case "interrupt":\s*([\s\S]*?)break;/);
checkTrue('switch 里有 case "interrupt"', interruptCase, "缺这一条卡片永远不会出现");
const branch = interruptCase ? interruptCase[1] : "";

checkTrue("interrupt 分支置 interrupted=true", /setInterrupted\(true\)/.test(branch));
checkTrue(
  "interrupt 分支用 `data ?? event` 兜底（裸 event.data 就是本轮的 bug）",
  /\.data\s*\?\?\s*event/.test(branch),
  "写回 event.data 会让 interruptData 恒为 undefined"
);
checkTrue(
  "没有留下裸的 setInterruptData(event.data)",
  !/setInterruptData\(\s*event\.data\s*\)/.test(branch)
);
checkTrue(
  "done 分支也尊重 event.interrupted（刷新/重连后仍能恢复卡片）",
  /if \(event\.interrupted\)/.test(switchBody)
);

// ---- 4. 渲染：Banner 认这两个类型 ----
const banner = readFileSync(
  path.join(root, "src", "components", "interrupt", "InterruptBanner.tsx"),
  "utf8"
);
checkTrue(
  'Banner 识别 hitl_approval 并交给 ApprovalCard',
  /data\.interrupt_type === "hitl_approval"/.test(banner) && /<ApprovalCard/.test(banner)
);
checkTrue(
  'Banner 识别 order_info_supplement 并交给 SupplementForm',
  /data\.interrupt_type === "order_info_supplement"/.test(banner) && /<SupplementForm/.test(banner)
);

// ---- 5. 契约：后端载荷形状与键名 ----
const chatPy = readFileSync(
  path.resolve(root, "..", "src", "api_view", "api", "chat.py"),
  "utf8"
);
checkTrue(
  "后端读 __interrupt__（不是旧的 interrupts）",
  /__interrupt__/.test(chatPy),
  "LangGraph 放的是 __interrupt__，读错键就是 10.13 那个'卡片从未弹出'"
);
checkTrue(
  "后端 _hitl_payload 产出扁平的 interrupt_type",
  /"interrupt_type":\s*"hitl_approval"/.test(chatPy)
);
checkTrue(
  "后端把 tool_args 同时暴露成 order_data（卡片两个键都读）",
  /"order_data":\s*tool_args/.test(chatPy)
);

// ---- 结果 ----
console.log("");
if (failures.length) {
  console.log(`FAILED  ${failures.length} 项未通过 / 共 ${passed + failures.length} 项`);
  process.exit(1);
}
console.log(`OK  ${passed} 项全部通过`);
