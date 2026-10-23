"use client";

import { useState } from "react";
import { Citation, InvalidCitation } from "@/lib/types";
import { hasMixedProvenance } from "@/lib/citations";

interface Props {
  citations: Citation[];
  invalid: InvalidCitation[];
  verified: boolean;
  activeIndex: number | null;
  messageId: string;
  onSelect: (index: number) => void;
}

// 超过这个数量默认折叠：一条回答有 20 条引用时，展开会占满整屏
const COLLAPSE_THRESHOLD = 6;

/**
 * 脚注区。只渲染消息里携带的快照，不查库。
 * 因此"记录已被删除"不会让这里报错——它展示的本来就是当时看到的样子。
 */
export default function CitationFootnotes({
  citations,
  invalid,
  verified,
  activeIndex,
  messageId,
  onSelect,
}: Props) {
  const [expanded, setExpanded] = useState(false);


  // 老消息（citations 为空）与无引用回答：完全不渲染，不留空容器
  if (citations.length === 0 && invalid.length === 0 && verified) return null;

  const collapsed = citations.length > COLLAPSE_THRESHOLD && !expanded;
  const visible = collapsed ? citations.slice(0, COLLAPSE_THRESHOLD) : citations;
  const hiddenCount = citations.length - visible.length;
  const mixed = hasMixedProvenance(citations);

  return (
    <div className="mt-2 pt-2 border-t border-gray-100">
      {!verified && (
        <p className="text-[11px] text-amber-600 mb-1">
          本次回答的引用未能校验（会话上下文已重置），标记显示为 [?]。
        </p>
      )}

      {mixed && (
        <p className="text-[11px] text-amber-600 mb-1">
          本次回答混用了推演与实盘数据：带「推演」标记的行不是当前库存事实，请勿据此直接下单。
        </p>
      )}

      <ul className="space-y-0.5">
        {visible.map((citation) => {
          const active = activeIndex === citation.index;
          return (
            <li
              key={citation.id}
              id={`cite-${messageId}-${citation.index}`}
              className={
                "text-[11px] leading-relaxed rounded px-1 -mx-1 transition-colors " +
                (active ? "bg-blue-50 " : "") +
                (citation.what_if ? "border border-dashed border-amber-300 " : "")
              }
            >
              <button
                type="button"
                onClick={() => onSelect(citation.index)}
                className="text-left w-full"
                title={citation.id}
              >
                <span className="text-blue-600 mr-1">[{citation.index}]</span>
                {citation.what_if && (
                  <span className="text-[10px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-1 mr-1">
                    推演
                  </span>
                )}
                <span className="text-gray-600">{citation.label}</span>
                {citation.as_of && (
                  <span className="text-gray-400 ml-1">（基准日 {citation.as_of}）</span>
                )}
                {citation.kind === "computed" && citation.open && (
                  <span className="text-gray-400 ml-1">
                    · 来源：{citation.open}
                    {citation.open_args && typeof citation.open_args.sku === "string"
                      ? `(${citation.open_args.sku})`
                      : ""}
                  </span>
                )}
              </button>
            </li>
          );
        })}

        {hiddenCount > 0 && (
          <li>
            <button
              type="button"
              onClick={() => setExpanded(true)}
              className="text-[11px] text-blue-600 hover:underline"
            >
              展开其余 {hiddenCount} 条
            </button>
          </li>
        )}

        {invalid.map((item, idx) => (
          <li
            key={`invalid-${item.id}-${idx}`}
            className="text-[11px] leading-relaxed text-gray-400 px-1 -mx-1"
            title={item.id}
          >
            <span className="mr-1">[?]</span>
            <span>{item.message}</span>
            <span className="ml-1 text-gray-300">{item.id}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
