// 带内 SSE 错误事件的断言脚本（无测试框架，只用 node + 已装的 typescript）。
//
//   npm run check:stream-error
//
// 为什么要有它：2026-10-24 用真浏览器验证鉴权 cookie 时顺手发现的静默失败 ——
// 后端在 200 的 SSE 流里发 `event: error`，`SSEParser` 把它好好解析出来了，
// 但 `useChat` 的 `switch (event.type)` 当时**没有 `case "error"`**，事件在 switch
// 里无声消失。表现是"✅ 完成"配一个永远停在"正在深度思考"的气泡：用户以为还在跑，
// 其实那次请求已经失败了。`d485f65` 只修了 fetch 被拒（网络断/非 2xx）那条通道。
//
// 分层说明（避免把这个脚本当成它做不到的事）：
//   1. 行为断言：把 src/lib/sse-parser.ts 用项目自带的 tsc 单独编译后真跑，
//      证明后端那串字节确实变成 `{type:"error", message:"…"}` 交到 switch 手上。
//   2. 接线断言：读 useChat.ts 源码，确认 switch 里有分支消费它、且 done 尊重失败闸门。
//      这一层只能是源码检查 —— hook 里的 setState 序列没有 React 测试环境（本项目
//      不装 dev 依赖），硬凑一个假 React 只会测我自己写的假件。
//   3. 契约断言：后端确实还在发 `event: error` + `message` 字段（改名不报错，只会退回兜底文案）。
//      线格式的端到端保证在 Python 侧 src/test/test_stream_error_contract.py。
//   4. 类型检查：npx tsc --noEmit，保证 SSEErrorEvent 真进了联合类型。

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdirSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outDir = path.join(root, ".tmp", "check-stream-error");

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
    ".tmp/check-stream-error",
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

// 与后端 sse_event("error", {...}) 的输出逐字节对齐（"event: " 带空格、末尾空行）
const wire = 'event: error\ndata: {"message": "服务内部错误: 上游 401"}\n\nevent: done\ndata: {"thread_id": "t-1", "interrupted": false}\n\n';

const parser = new SSEParser();
const events = parser.parse(wire);
check("后端那串字节被解析成 2 个事件", events.length, 2);
check("第一个事件的 type 是 error", events[0].type, "error");
check("error 事件带出 message 文本", events[0].message, "服务内部错误: 上游 401");
check("error 之后紧跟 done（顺序就是契约）", events[1].type, "done");

// 分片：一次 TCP 读只到半条事件时，解析器不应凭空造出事件
const p2 = new SSEParser();
const partial = p2.parse('event: error\ndata: {"mess');
check("半条事件不产生事件", partial.length, 0);
const rest = p2.parse('age": "x"}\n\n');
// 这是**已知缺陷的取证断言**，不是期望行为：currentEvent/currentData 是 parse() 的
// 局部变量，跨 chunk 时 `event:` 行已经在上一轮被消费掉，补齐后只剩 data: 前缀、
// 事件名丢了，于是整条事件被丢弃（DEV_SETUP/项目记忆里那条"sse-parser 丢跨分片事件"）。
// 对错误提示的影响：若 TCP 边界正好落在 error 事件中间，前端仍然看不到失败。
// 谁把解析器修好，这条就会红 —— 那时把它改成期望 ["error"]。
check("已知缺陷：跨分片的 error 事件整条被丢（修复后请反过来）", rest.map((e) => e.type), []);

// ---- 2. 接线：useChat 的 switch 必须消费它 ----
const useChat = readFileSync(path.join(root, "src", "hooks", "useChat.ts"), "utf8");
const switchBody = useChat.slice(useChat.indexOf("switch (event.type)"));

const errorCase = switchBody.match(/case "error":\s*\{([\s\S]*?)\n        \}/);
checkTrue("switch 里有 case \"error\"", errorCase, "缺这一条就是本轮修的 bug");
const branch = errorCase ? errorCase[1] : "";
checkTrue("error 分支把消息写进 error 状态", /setError\(/.test(branch));
checkTrue("error 分支读取 event.message", /event\.message/.test(branch));
checkTrue("error 分支收掉 streaming", /setStreaming\(false\)/.test(branch));
checkTrue("error 分支收掉 thinking（否则卡在'深度思考中'）", /setThinking\(false\)/.test(branch));
checkTrue("error 分支把失败标记置为 true", /failedRef\.current = true/.test(branch));
checkTrue("error 分支清空排队队列（失败后不自动发下一条）", /pendingQueueRef\.current = \[\]/.test(branch));

// done 分支的位置比较用全局下标，不用正则截块：块里嵌套了 if 和对象字面量，
// 靠缩进配对花括号会截断（第一版就是这么把断言写成假红的）。
const doneStart = switchBody.indexOf('case "done":');
const gateIdx = switchBody.indexOf("if (failedRef.current)");
const doneIdx = switchBody.indexOf('setPhase("done")');
checkTrue(
  "失败闸门在 case \"done\" 里面",
  doneStart >= 0 && gateIdx > doneStart,
);
checkTrue(
  "闸门排在写'✅ 完成'之前（顺序反了就把失败渲染成成功）",
  gateIdx >= 0 && doneIdx >= 0 && gateIdx < doneIdx,
);
// 四个入口都要复位闸门，漏一个的表现是"下一次成功也显示成失败"
checkTrue(
  "每次开始新一轮都复位 failedRef",
  (useChat.match(/failedRef\.current = false/g) || []).length >= 4,
  `实际出现 ${(useChat.match(/failedRef\.current = false/g) || []).length} 次，至少需要 4 次（doSend / resumeWith / newChat / loadThread）`,
);

// ---- 3. 契约：后端还在发这个事件吗 ----
const chatPy = readFileSync(
  path.resolve(root, "..", "src", "api_view", "api", "chat.py"),
  "utf8"
);
checkTrue(
  "后端仍用 sse_event(\"error\", {\"message\": …}) 发送",
  /sse_event\(\s*"error"\s*,\s*\{\s*"message"/.test(chatPy),
  "字段名改成别的，前端的 event.message 就永远兜底，错误详情静默丢失"
);
checkTrue(
  "异常原文被截断而不是整条回显",
  /str\(e\)\[:\d+\]/.test(chatPy),
);

// ---- 4. 类型：error 变体必须在联合类型里 ----
const types = readFileSync(path.join(root, "src", "lib", "types.ts"), "utf8");
checkTrue("types.ts 声明了 SSEErrorEvent", /interface SSEErrorEvent\b/.test(types));
checkTrue(
  "SSEErrorEvent 进了 SSEEvent 联合",
  /export type SSEEvent =[\s\S]*\|\s*SSEErrorEvent\s*;/.test(types),
);

console.log("  RUN   tsc --noEmit（全项目类型检查）");
let tscOk = true;
try {
  execFileSync(
    process.execPath,
    [path.join(root, "node_modules", "typescript", "bin", "tsc"), "--noEmit"],
    { cwd: root, stdio: "inherit" }
  );
} catch {
  tscOk = false;
}
checkTrue("tsc --noEmit 通过", tscOk);

rmSync(outDir, { recursive: true, force: true });

console.log("");
if (failures.length > 0) {
  console.log(`${passed} passed, ${failures.length} FAILED: ${failures.join(", ")}`);
  process.exit(1);
}
console.log(`${passed} passed`);
