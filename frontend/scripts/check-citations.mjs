// 引用解析纯函数的断言脚本（无测试框架，只用 node + 已装的 typescript）。
//
//   npm run check:citations
//
// 为什么要有它：引用标记的渲染格式是"约定"，很容易在改样式时悄悄退回旧写法
// （曾经就是 [4][2] 并排两个括号）。这类回归不会报错，只会看起来"有点怪"，
// 所以必须有一条能跑的命令守住，而不是靠肉眼。
//
// 做法：先用项目自带的 tsc 把 src/lib/citations.ts 单独编译到 .tmp/，
// 再 require 编译产物跑断言。不引入任何新依赖。

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdirSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outDir = path.join(root, ".tmp", "check-citations");

rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });

execFileSync(
  process.execPath,
  [
    path.join(root, "node_modules", "typescript", "bin", "tsc"),
    path.join("src", "lib", "citations.ts"),
    "--outDir",
    ".tmp/check-citations",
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
const {
  markerText,
  parseCitationSegments,
  buildCitationIndex,
  stripCitationMarkers,
  hasMixedProvenance,
  normalizeCitations,
} = require(path.join(outDir, "citations.js"));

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

const cite = (index, id, what_if = false) => ({
  index,
  id,
  kind: "record",
  label: `label-${id}`,
  as_of: "2026-10-01",
  what_if,
});

// ---- 1. 标记文本格式（本轮重点：[4,2] 而不是 [4][2]） ----
check("单引用渲染为 [1]", markerText([1], 0), "[1]");
check("多引用合并为 [4,2]", markerText([4, 2], 0), "[4,2]");
check("三个引用 [1,2,3]", markerText([1, 2, 3], 0), "[1,2,3]");
check("纯未知渲染为 [?]", markerText([], 1), "[?]");
check("有效+未知渲染为 [1,?]", markerText([1], 1), "[1,?]");
check("空标记不产文本", markerText([], 0), "");

// ---- 2. 标记切分 ----
const index = buildCitationIndex([cite(1, "item:A"), cite(2, "item:B"), cite(4, "lot:L1")]);

const multi = parseCitationSegments("价差 [cite: lot:L1, item:B]。", index);
check("一条标记多个 id 合成一个 segment", multi.filter((s) => s.kind === "cite").length, 1);
check("多 id 顺序保留", multi.find((s) => s.kind === "cite").indexes, [4, 2]);

const dup = parseCitationSegments("[cite: item:A, item:A]", index);
check("同一标记内重复 id 去重", dup.find((s) => s.kind === "cite").indexes, [1]);

const unknown = parseCitationSegments("[cite: item:ZZZ]", index);
check("未知 id 进入 unknownIds", unknown.find((s) => s.kind === "cite").unknownIds, ["item:ZZZ"]);

const backtick = parseCitationSegments("[cite: `item:A`]", index);
check("容忍 id 外的反引号", backtick.find((s) => s.kind === "cite").indexes, [1]);

// ---- 3. 流式与兜底 ----
check(
  "流式去标记（含未闭合残片）",
  stripCitationMarkers("价格 12 元 [cite: item:A] 还有 [cite: item:B"),
  "价格 12 元  还有 "
);

const mixed = parseCitationSegments("混排 [cite: item:A, item:ZZZ]", index);
check(
  "有效与未知可同时出现在一条标记",
  [mixed.find((s) => s.kind === "cite").indexes, mixed.find((s) => s.kind === "cite").unknownIds],
  [[1], ["item:ZZZ"]]
);

// ---- 4. 推演混排检测 ----
check("全实盘不告警", hasMixedProvenance([cite(1, "a"), cite(2, "b")]), false);
check("全推演不告警", hasMixedProvenance([cite(1, "a", true), cite(2, "b", true)]), false);
check("实盘+推演告警", hasMixedProvenance([cite(1, "a"), cite(2, "b", true)]), true);

// ---- 5. 历史脏数据 ----
check(
  "normalizeCitations 丢弃非法项",
  normalizeCitations([{ index: 1, id: "x" }, null, "bad", { id: 42 }]).length,
  1
);

console.log("");
if (failures.length > 0) {
  console.log(`${passed} passed, ${failures.length} FAILED: ${failures.join(", ")}`);
  process.exit(1);
}
console.log(`${passed} passed`);
