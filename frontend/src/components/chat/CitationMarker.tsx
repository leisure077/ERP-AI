"use client";

import { Citation } from "@/lib/types";
import { markerText } from "@/lib/citations";

interface Props {
  citations: Citation[];
  unknownIds: string[];
  verified: boolean;
  onSelect: (index: number) => void;
}

/**
 * 正文里的引用上标。
 *
 * 格式是学术脚注的写法：一条标记里的多个引用放在**同一个**方括号里、逗号分隔
 * （`[4,2]`），而不是并排两个括号（`[4][2]`）。后者容易被读成"第 4 条，第 2 条"
 * 两条独立的引用，且行内会显得零碎。数字各自可点，逗号与方括号只是装饰。
 *
 * 点击会打开详情抽屉（见 MessageBubble.handleSelect），详情请求只在那里发；
 * 本组件保持纯展示，不发任何请求。
 */
export default function CitationMarker({ citations, unknownIds, verified, onSelect }: Props) {
  const unknownTitle = verified
    ? "该引用未在本次会话的工具结果中出现"
    : "本次回答的引用未能校验（会话上下文已重置）";

  const label = markerText(
    citations.map((citation) => citation.index),
    unknownIds.length
  );

  return (
    <sup className="citation-marker whitespace-nowrap" aria-label={label}>
      <span className="text-gray-400">[</span>
      {citations.map((citation, i) => {
        const title = citation.what_if
          ? `推演 · ${citation.label}（基准日 ${citation.as_of}，非实盘）`
          : `${citation.label}（基准日 ${citation.as_of}）`;
        return (
          <span key={`c-${citation.id}`}>
            {i > 0 && <span className="text-gray-400">,</span>}
            <button
              type="button"
              title={title}
              onClick={() => onSelect(citation.index)}
              className={
                "align-super text-[10px] leading-none px-0.5 text-blue-600 hover:underline cursor-pointer " +
                (citation.what_if ? "border-b border-dashed border-amber-500 text-amber-600" : "")
              }
            >
              {citation.index}
            </button>
          </span>
        );
      })}
      {unknownIds.map((id, i) => (
        <span key={`u-${id}`}>
          {(citations.length > 0 || i > 0) && <span className="text-gray-400">,</span>}
          <span
            title={unknownTitle}
            className="align-super text-[10px] leading-none px-0.5 text-gray-400 cursor-help"
          >
            ?
          </span>
        </span>
      ))}
      <span className="text-gray-400">]</span>
    </sup>
  );
}
