// 历史列表的"什么时候再拉一次"规则（P2.5 收口 1 次/秒轮询时抽出来的纯函数）。
//
// 抽出来的理由不是好看：这条规则本身有状态（上一次的 streaming、失败次数），
// 而它出过的 bug 恰恰是状态没写回去。把判定做成纯函数，断言就能真跑
// （frontend/scripts/check-history-refresh.mjs 直接编译这个文件按渲染序列调用），
// 而 hook/组件里只剩"接没接上"这一类接线检查。

/** 一次对话结束后等后端落库完成再刷新列表的延迟。 */
export const HISTORY_REFRESH_DELAY_MS = 500;

/** 首次失败后的重试间隔基准，之后指数退避。 */
export const RETRY_BASE_MS = 3000;

/** 退避上限：3s → 6s → 12s → 24s → 30s → 30s。 */
export const RETRY_CAP_MS = 30_000;

/** 连续失败到这个次数就停：窗口重新获得焦点时仍会拉一次，不该无限打后端。 */
export const MAX_RETRY_ATTEMPTS = 6;

/**
 * 只在 `streaming` 由 true 翻到 false 的那一次请求历史。
 *
 * 旧写法是 `if (wasStreaming.current && !chat.streaming) { 排刷新; return }`
 * 然后**只在没命中的分支**里写回 `wasStreaming.current = chat.streaming` ——
 * 于是命中那次之后 ref 永远停在 true，每次渲染都再排一次刷新，
 * 而刷新自身的 setState 又触发渲染：实测自我维持的 ~1 请求/秒（10 次/10 秒）。
 * 调用方必须在拿到结果后无条件把当前值写回 ref（这条由接线断言守住）。
 */
export function shouldRefreshAfterStream(
  prevStreaming: boolean,
  streaming: boolean
): boolean {
  return prevStreaming === true && streaming === false;
}

/**
 * 第 `attempt` 次（从 0 计）连续失败之后还要不要重试、等多久。
 * 返回 null 表示不再自动重试。成功一次就把 attempt 归零，由调用方负责。
 */
export function nextRetryDelayMs(attempt: number): number | null {
  if (!Number.isFinite(attempt) || attempt < 0 || attempt >= MAX_RETRY_ATTEMPTS) {
    return null;
  }
  return Math.min(RETRY_BASE_MS * 2 ** attempt, RETRY_CAP_MS);
}
