"use client";

import { Citation } from "@/lib/types";

interface Props {
  citations: Citation[];
  unknownIds: string[];
  verified: boolean;
  onSelect: (index: number) => void;
}

/**
 * 正文里的引用上标。
 *
 * 只渲染纯展示内容：不发起任何请求。
 * 点击只是把读者带到同一条回答下方的脚注行——
 * 实时拉取详情需要后端 detail 接口，本轮没有，因此不做假的"打开详情"。
 */
export default function CitationMarker({ citations, unknownIds, verified, onSelect }: Props) {
  const unknownTitle = verified
    ? "该引用未在本次会话的工具结果中出现"
    : "本次回答的引用未能校验（会话上下文已重置）";

  return (
    <sup className="citation-marker">
      {citations.map((citation) => {
        const title = citation.what_if
          ? `推演 · ${citation.label}（基准日 ${citation.as_of}，非实盘）`
          : `${citation.label}（基准日 ${citation.as_of}）`;
        return (
          <button
            key={`c-${citation.id}`}
            type="button"
            title={title}
            onClick={() => onSelect(citation.index)}
            className={
              "align-super text-[10px] leading-none px-0.5 ml-0.5 text-blue-600 hover:underline cursor-pointer " +
              (citation.what_if ? "border-b border-dashed border-amber-500 text-amber-600" : "")
            }
          >
            [{citation.index}]
          </button>
        );
      })}
      {unknownIds.length > 0 && (
        <span
          title={unknownTitle}
          className="align-super text-[10px] leading-none px-0.5 ml-0.5 text-gray-400 cursor-help"
        >
          [?]
        </span>
      )}
    </sup>
  );
}
