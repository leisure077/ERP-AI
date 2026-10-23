// 引用标记的解析与归一化（纯函数，无 React 依赖）。
//
// 为什么只在这里做正则、不在渲染时对整段 content 直接 replace：
// 正文是 Markdown，代码块里的 [cite: ...] 是用户要复制的内容，不能被换成 [1]。
// 所以这里只负责"把一段纯文本切成 文本 / 标记 两类片段"，
// 由调用方（MessageBubble 的 markdown 组件）只对文本节点调用。

import { Citation, InvalidCitation } from "./types";

export type CitationSegment =
  | { kind: "text"; value: string }
  | { kind: "cite"; indexes: number[]; unknownIds: string[] };

function citeRegex(): RegExp {
  // 与后端 citation_render.CITE_PATTERN 保持一致
  return /\[cite:\s*([^\]]*?)\s*\]/g;
}

/** 把 citation 列表建成 id → Citation 的索引表。 */
export function buildCitationIndex(citations: Citation[]): Map<string, Citation> {
  const map = new Map<string, Citation>();
  for (const citation of citations) {
    if (citation && typeof citation.id === "string") {
      map.set(citation.id, citation);
    }
  }
  return map;
}

/**
 * 把一段纯文本按 [cite: id] 切分。
 * 同一标记内的多个 id 会合并去重；解析不到的 id 进入 unknownIds。
 */
export function parseCitationSegments(
  text: string,
  index: Map<string, Citation>
): CitationSegment[] {
  if (!text) return [];

  const segments: CitationSegment[] = [];
  const regex = citeRegex();
  let cursor = 0;
  let match: RegExpExecArray | null;

  while ((match = regex.exec(text)) !== null) {
    if (match.index > cursor) {
      segments.push({ kind: "text", value: text.slice(cursor, match.index) });
    }

    const indexes: number[] = [];
    const unknownIds: string[] = [];
    for (const raw of match[1].split(/[,，]/)) {
      const id = raw.trim().replace(/`/g, "");
      if (!id) continue;
      const citation = index.get(id);
      if (citation) {
        if (!indexes.includes(citation.index)) indexes.push(citation.index);
      } else if (!unknownIds.includes(id)) {
        unknownIds.push(id);
      }
    }

    if (indexes.length > 0 || unknownIds.length > 0) {
      segments.push({ kind: "cite", indexes, unknownIds });
    }
    cursor = match.index + match[0].length;
  }

  if (cursor < text.length) {
    segments.push({ kind: "text", value: text.slice(cursor) });
  }
  return segments;
}

/**
 * 流式阶段用：去掉标记与未写完的标记残片。
 * 打字机效果会把 [cite: item:R0123] 一个字一个字吐出来，不处理就会看到裸标记。
 */
export function stripCitationMarkers(text: string): string {
  if (!text) return "";
  const withoutComplete = text.replace(citeRegex(), "");
  // 未闭合的尾巴也去掉，避免显示 "[cite: item:R0" 这种碎片
  return withoutComplete.replace(/\[cite:[^\]]*$/i, "");
}

/**
 * 一条标记的纯文本形态，例如 `[4,2]` / `[?]` / `[1,?]`。
 *
 * 为什么单独抽出来：标记在界面上是由多个可点按钮拼出来的，
 * 视觉上看起来是一串 "[4][2]"。学术脚注的写法是 "[4,2]"——数字在**同一个**
 * 方括号里、逗号分隔。这个格式必须可断言，否则下次改样式很容易退回旧写法。
 * 同时它也用作 <sup> 的 aria-label：屏幕阅读器不该念成一堆独立按钮。
 */
export function markerText(indexes: number[], unknownCount: number): string {
  const parts: string[] = indexes.map((n) => String(n));
  for (let i = 0; i < unknownCount; i += 1) parts.push("?");
  return parts.length === 0 ? "" : `[${parts.join(",")}]`;
}

/** 判断是否混用了推演与实盘数据（用于脚注区顶部的警告）。 */
export function hasMixedProvenance(citations: Citation[]): boolean {
  let seenLive = false;
  let seenWhatIf = false;
  for (const citation of citations) {
    if (citation.what_if) seenWhatIf = true;
    else seenLive = true;
    if (seenLive && seenWhatIf) return true;
  }
  return false;
}

// ===== 归一化：历史消息来自数据库，形状不可信 =====

export function normalizeCitations(raw: unknown): Citation[] {
  if (!Array.isArray(raw)) return [];
  const result: Citation[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    if (typeof record.id !== "string" || typeof record.index !== "number") continue;
    result.push({
      index: record.index,
      id: record.id,
      kind: (record.kind as Citation["kind"]) ?? "record",
      label: typeof record.label === "string" ? record.label : "",
      as_of: typeof record.as_of === "string" ? record.as_of : "",
      what_if: record.what_if === true,
      ...(typeof record.open === "string" ? { open: record.open } : {}),
      ...(record.open_args && typeof record.open_args === "object"
        ? { open_args: record.open_args as Record<string, unknown> }
        : {}),
      ...(record.target && typeof record.target === "object"
        ? { target: record.target as Record<string, unknown> }
        : {}),
    });
  }
  return result;
}

export function normalizeInvalidCitations(raw: unknown): InvalidCitation[] {
  if (!Array.isArray(raw)) return [];
  const result: InvalidCitation[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    if (typeof record.id !== "string") continue;
    result.push({
      id: record.id,
      reason: typeof record.reason === "string" ? record.reason : "unknown",
      message:
        typeof record.message === "string"
          ? record.message
          : "该引用未在本次会话的工具结果中出现",
    });
  }
  return result;
}
