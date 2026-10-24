// 历史列表刷新与"认领本机旧会话"的断言脚本（无测试框架，只用 node + 已装的 typescript）。
//
//   npm run check:history
//
// 背景（两轮都是实测，不是推断）：
//   · 1 次/秒轮询：2026-10-24 用真浏览器数出来的 —— 完成过一次对话之后，
//     /api/history 每 1 秒一次（观测 10 次/10 秒）。成因是 page.tsx 那个 effect
//     命中分支时 `return` 掉了、`wasStreaming.current` 从没写回 false，
//     而依赖里放的是每次渲染都新建的 `history` 对象。
//   · 无 cookie 抢占：无痕窗口打开一次侧栏就把这台机器的旧会话整片继承走
//     （两次复现 10:51、11:06:25）。P2.5 后端把自动采纳删了，前端必须配合成
//     "空列表 + 一个显式按钮"，否则旧数据就真找不回来了。
//
// 分层说明（照 check-stream-error 的口径，别把这个脚本当成它做不到的事）：
//   1. 行为断言：src/lib/historyPolicy.ts 是真编译真跑的纯函数 —— 边沿判定和
//      退避表都由它给出确定值。
//   2. 接线断言：page.tsx / useHistory.ts 里"有没有无条件写回 ref"、"依赖数组放的是
//      不是那个稳定 callback"这类只能读源码检查。没有 React 测试环境（本项目不装
//      dev 依赖），自己拼一个假 React 只会测我自己写的假件。
//   3. 契约断言：后端那两个归档路由的形态（GET 只报数量、转移走 POST、
//      自动采纳的常量已经不存在）—— 前端改名或后端改形状时这里会红。
//   4. 类型检查：npx tsc --noEmit 全项目。
//   真实浏览器里的请求计数仍然单独复测一次（DEV_SETUP 里写了测法）。

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdirSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outDir = path.join(root, ".tmp", "check-history");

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

// ---- 1. 行为：真跑 historyPolicy ----
rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });

execFileSync(
  process.execPath,
  [
    path.join(root, "node_modules", "typescript", "bin", "tsc"),
    path.join("src", "lib", "historyPolicy.ts"),
    "--outDir",
    ".tmp/check-history",
    "--module",
    "commonjs",
    "--target",
    "es2020",
    "--skipLibCheck",
  ],
  { cwd: root, stdio: "inherit" }
);

const require = createRequire(import.meta.url);
const policy = require(path.join(outDir, "historyPolicy.js"));

check("边沿真值表 tt", policy.shouldRefreshAfterStream(false, false), false);
check("边沿真值表 tf", policy.shouldRefreshAfterStream(true, false), true);
check("边沿真值表 ft", policy.shouldRefreshAfterStream(false, true), false);
check("边沿真值表 ff（流式进行中不刷新）", policy.shouldRefreshAfterStream(true, true), false);

// 一次完整对话的渲染序列：只有"结束那一次"该被数进来。
// 旧实现的毛病就在这串里 —— true 之后一直是 true，于是后面每次渲染都命中。
const streamOnce = [false, true, true, true, false, false, false, false];
const hits = [];
for (let i = 1; i < streamOnce.length; i += 1) {
  if (policy.shouldRefreshAfterStream(streamOnce[i - 1], streamOnce[i])) hits.push(i);
}
check("一轮对话只触发 1 次刷新", hits.length, 1);
check("触发点就是 streaming 变 false 那一帧", hits, [4]);

// 连续渲染（streaming 一直 false）一次都不该触发：这就是"不再盲目轮询"
const idle = Array.from({ length: 50 }, () => false);
let idleHits = 0;
for (let i = 1; i < idle.length; i += 1) {
  if (policy.shouldRefreshAfterStream(idle[i - 1], idle[i])) idleHits += 1;
}
check("空闲 50 帧刷新次数为 0（旧实现这里是 49）", idleHits, 0);

check("退避 0 次失败后 3s", policy.nextRetryDelayMs(0), 3000);
check("退避 1 次后 6s", policy.nextRetryDelayMs(1), 6000);
check("退避 2 次后 12s", policy.nextRetryDelayMs(2), 12000);
check("退避 3 次后 24s", policy.nextRetryDelayMs(3), 24000);
check("退避封顶 30s", policy.nextRetryDelayMs(4), 30000);
check("第 6 次（索引 5）仍在 30s", policy.nextRetryDelayMs(5), 30000);
check("超过上限就不再重试", policy.nextRetryDelayMs(6), null);
check("负数不重试", policy.nextRetryDelayMs(-1), null);
check("NaN 不重试", policy.nextRetryDelayMs(Number.NaN), null);
check(
  "重试总次数由 MAX_RETRY_ATTEMPTS 决定",
  policy.MAX_RETRY_ATTEMPTS,
  6
);

// ---- 2. 接线：effect 必须无条件写回 ref，依赖必须是稳定 callback ----
const page = readFileSync(path.join(root, "src", "app", "page.tsx"), "utf8");
const effectStart = page.indexOf("const refreshHistory = history.refresh;");
checkTrue("取了稳定的 refreshHistory", effectStart >= 0);
const effect = page.slice(effectStart, page.indexOf("}, [chat.streaming", effectStart));
checkTrue(
  "effect 里用了边沿判定函数",
  /shouldRefreshAfterStream\(\s*wasStreaming\.current\s*,\s*chat\.streaming\s*\)/.test(effect),
  "没走 historyPolicy 的话，这个 effect 就又变成手写状态机了"
);
const writeIdx = effect.indexOf("wasStreaming.current = chat.streaming;");
const guardIdx = effect.search(/if \(!finished\)\s*return/);
checkTrue(
  "ref 写回在早退之前（旧 bug 就是命中分支直接 return，ref 永远停在 true）",
  writeIdx >= 0 && guardIdx >= 0 && writeIdx < guardIdx,
  `写回位置 ${writeIdx}，早退位置 ${guardIdx}`
);
checkTrue(
  "依赖数组里没有 history 对象",
  /\}, \[chat\.streaming, refreshHistory\]\);/.test(
    page.slice(effectStart, page.indexOf("const handleSelectThread"))
  ),
  "把整个 history 放进依赖 = 每次渲染重跑 effect"
);
checkTrue(
  "刷新延迟取自常量而不是裸 500",
  /setTimeout\(refreshHistory, HISTORY_REFRESH_DELAY_MS\)/.test(page)
);
checkTrue(
  "清理函数仍会 clearTimeout（卸载时不留定时器）",
  /return \(\) => clearTimeout\(timer\)/.test(page)
);
checkTrue(
  "侧栏拿到了归档提示的三个 props",
  /archiveAvailable=\{history\.archiveAvailable\}/.test(page) &&
    /onClaimArchive=\{history\.claimLegacy\}/.test(page)
);

const useHistory = readFileSync(path.join(root, "src", "hooks", "useHistory.ts"), "utf8");
checkTrue(
  "重试间隔来自 nextRetryDelayMs",
  /nextRetryDelayMs\(failures\.current\)/.test(useHistory)
);
checkTrue(
  "没有那个无条件的 3 秒兜底重试了",
  !/setTimeout\(\(\) => refresh\(\), 3000\)/.test(useHistory) &&
    !/setTimeout\(\(\) => refresh\(\),\s*3000\)/.test(useHistory),
  "旧写法在后端正常时也一样每 3 秒打一次 /api/history"
);
checkTrue(
  "成功时把失败计数归零",
  /failures\.current = 0/.test(useHistory)
);
checkTrue(
  "只有一个在途重试定时器（不会被排成一片）",
  /if \(delay !== null && pendingRetry\.current === null\)/.test(useHistory)
);
checkTrue(
  "卸载时清掉待重试定时器",
  /clearTimeout\(pendingRetry\.current\)/.test(useHistory)
);
checkTrue(
  "refresh 是无依赖的 useCallback（引用稳定）",
  /const refresh = useCallback\(async \(\) => \{[\s\S]*?\}, \[\]\);/.test(useHistory)
);
checkTrue(
  "归档计数只在列表为空时去问",
  /if \(data\.length === 0\)[\s\S]{0,200}getArchiveCount\(\)/.test(useHistory)
);
checkTrue(
  "列表非空时把计数清零（认领成功后提示要消失）",
  /setArchiveAvailable\(0\)/.test(useHistory)
);
checkTrue(
  "claimLegacy 点完之后刷新列表",
  /const claimLegacy = useCallback\(async \(\) => \{[\s\S]*?await claimArchive\(\);[\s\S]*?await refresh\(\);/.test(
    useHistory
  )
);

const list = readFileSync(
  path.join(root, "src", "components", "sidebar", "HistoryList.tsx"),
  "utf8"
);
checkTrue(
  "提示只在 archiveAvailable > 0 时渲染",
  /archiveAvailable > 0 && onClaimArchive/.test(list)
);
checkTrue("提示挂在空列表分支里", list.indexOf("archiveAvailable > 0") < list.indexOf("conversations.map"));
checkTrue("按钮有 disabled（点一次就锁住，避免重复 POST）", /disabled=\{claiming\}/.test(list));

// ---- 3. 契约：后端归档路由的形状 ----
const apiTs = readFileSync(path.join(root, "src", "lib", "api.ts"), "utf8");
checkTrue(
  "状态用 GET /history/archive",
  /fetch\(`\$\{BASE_URL\}\/history\/archive`\)/.test(apiTs)
);
checkTrue(
  "转移用 POST 而不是 GET",
  /fetch\(`\$\{BASE_URL\}\/history\/archive\/claim`,\s*\{\s*method: "POST"/.test(apiTs)
);

const historyPy = readFileSync(
  path.resolve(root, "..", "src", "api_view", "api", "history.py"),
  "utf8"
);
checkTrue("后端有 GET /archive 状态路由", /@router\.get\("\/archive"\)/.test(historyPy));
checkTrue("后端有 POST /archive/claim 转移路由", /@router\.post\("\/archive\/claim"\)/.test(historyPy));
const statusBody = historyPy.slice(
  historyPy.indexOf('async def archive_status'),
  historyPy.indexOf('async def claim_archive')
);
checkTrue(
  "状态路由只回数量，不回标题/列表（否则未登录访客仍能读走内容概要）",
  /return \{"available"/.test(statusBody) && !/conversations"/.test(statusBody)
);

const loaderPy = readFileSync(
  path.resolve(root, "..", "src", "api_view", "agent_loader.py"),
  "utf8"
);
// 一律用"形状"而不是"这个词有没有出现"：agent_loader 的 docstring 里就在讲
// ADOPTED_LEGACY 的来历，纯文本匹配会把解释当成回归（P2 的沙箱静态守卫踩过同一坑）。
checkTrue(
  "ADOPTED_LEGACY 不再是后端定义的常量",
  !/^\s*ADOPTED_LEGACY\s*=/m.test(loaderPy)
);
const claimOk = loaderPy.match(/^CLAIM_OK\s*=\s*frozenset\(\{([^}]*)\}\)/m);
checkTrue(
  "CLAIM_OK 只放行 CLAIMED_NEW / ALREADY_OWNER",
  claimOk && claimOk[1].replace(/\s|"/g, "") === "CLAIMED_NEW,ALREADY_OWNER",
  `实际写法：${claimOk ? claimOk[1] : "没匹配到 CLAIM_OK 定义"}`
);
checkTrue(
  "后端归档过滤条件写死 local_archive（不碰占位 owner）",
  /claim_archive_conversations[\s\S]*?\{"user_id": LOCAL_ARCHIVE_OWNER\}/.test(loaderPy)
);

// ---- 4. 类型 ----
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
