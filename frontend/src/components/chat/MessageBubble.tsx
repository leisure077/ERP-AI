"use client";

import { Children, useCallback, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown, { Components } from "react-markdown";
import { Bot, User } from "lucide-react";
import { ChatMessage, Citation } from "@/lib/types";
import {
  buildCitationIndex,
  normalizeCitations,
  normalizeInvalidCitations,
  parseCitationSegments,
} from "@/lib/citations";
import ToolCallDisplay from "./ToolCallDisplay";
import StreamingText from "./StreamingText";
import CitationMarker from "./CitationMarker";
import CitationFootnotes from "./CitationFootnotes";
import CitationDetail from "./CitationDetail";

interface Props {
  message: ChatMessage;
  isStreaming?: boolean;
  showToolCalls?: boolean;
}

export default function MessageBubble({
  message,
  isStreaming,
  showToolCalls = true,
}: Props) {
  const isUser = message.role === "user";

  // 引用数据全部来自消息快照（实时来自 done 事件，历史来自数据库）
  const citations = useMemo(() => normalizeCitations(message.citations), [message.citations]);
  const invalid = useMemo(
    () => normalizeInvalidCitations(message.invalidCitations),
    [message.invalidCitations]
  );
  const verified = message.citationVerified !== false;

  const indexById = useMemo(() => buildCitationIndex(citations), [citations]);
  const byIndex = useMemo(() => {
    const map = new Map<number, Citation>();
    for (const citation of citations) map.set(citation.index, citation);
    return map;
  }, [citations]);

  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const [selected, setSelected] = useState<Citation | null>(null);

  const hasMarkers = message.content.includes("[cite:");

  /**
   * 把读者带到脚注行并高亮 2 秒。
   * 只做"定位"，不打开抽屉——脚注行自己点自己时不该弹窗，那会打断阅读。
   *
   * 定时器必须自己持有并清掉：否则连点两次同一个序号时，上一次的定时器会在
   * 2 秒后把这一次的高亮清掉，表现为"点了没反应"（序号相同时旧写法尤其明显）。
   */
  const highlightTimer = useRef<number | null>(null);
  const locate = useCallback(
    (index: number) => {
      setActiveIndex(index);
      if (highlightTimer.current !== null) window.clearTimeout(highlightTimer.current);
      highlightTimer.current = window.setTimeout(() => {
        setActiveIndex(null);
        highlightTimer.current = null;
      }, 2000);
      const el = document.getElementById(`cite-${message.id}-${index}`);
      el?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    },
    [message.id]
  );

  // 卸载时清掉定时器，避免对已卸载组件 setState
  useEffect(
    () => () => {
      if (highlightTimer.current !== null) window.clearTimeout(highlightTimer.current);
    },
    []
  );

  /** 正文上标点击：定位 + 打开详情抽屉（详情请求只在这里发）。 */
  const handleSelect = useCallback(
    (index: number) => {
      locate(index);
      setSelected(byIndex.get(index) ?? null);
    },
    [locate, byIndex]
  );

  /**
   * 只处理文本节点。
   * 代码块与行内代码由各自的组件原样返回 children，不进入这里，
   * 所以代码里的 [cite: ...] 不会被替换成 [1]。
   */
  const decorate = useCallback(
    (children: React.ReactNode): React.ReactNode => {
      if (!hasMarkers) return children;
      return Children.map(children, (child) => {
        if (typeof child !== "string") return child;
        const segments = parseCitationSegments(child, indexById);
        if (segments.length === 1 && segments[0].kind === "text") return child;

        return segments.map((segment, i) => {
          if (segment.kind === "text") return segment.value;
          const resolved = segment.indexes
            .map((n) => byIndex.get(n))
            .filter((c): c is Citation => Boolean(c));
          return (
            <CitationMarker
              key={`cite-${i}`}
              citations={resolved}
              unknownIds={segment.unknownIds}
              verified={verified}
              onSelect={handleSelect}
            />
          );
        });
      });
    },
    [hasMarkers, indexById, byIndex, verified, handleSelect]
  );

  // 代码块与行内代码：原样返回，绝不替换
  const markdownComponents = useMemo<Components>(
    () => ({
      p: ({ children }) => <p>{decorate(children)}</p>,
      li: ({ children }) => <li>{decorate(children)}</li>,
      td: ({ children }) => <td>{decorate(children)}</td>,
      th: ({ children }) => <th>{decorate(children)}</th>,
      strong: ({ children }) => <strong>{decorate(children)}</strong>,
      em: ({ children }) => <em>{decorate(children)}</em>,
      a: ({ href, children }) => (
        <a href={href} target="_blank" rel="noreferrer">
          {decorate(children)}
        </a>
      ),
      blockquote: ({ children }) => <blockquote>{decorate(children)}</blockquote>,
      code: ({ className, children }) => <code className={className}>{children}</code>,
      pre: ({ children }) => <pre>{children}</pre>,
    }),
    [decorate]
  );

  return (
    <div
      className={`flex gap-3 animate-fade-in ${isUser ? "justify-end" : "justify-start"}`}
    >
      {!isUser && (
        <div className="w-8 h-8 rounded-full bg-blue-100 flex items-center justify-center shrink-0 mt-1">
          <Bot size={16} className="text-blue-600" />
        </div>
      )}

      <div
        className={`max-w-[75%] rounded-2xl px-4 py-3 ${
          isUser
            ? "bg-[#2563EB] text-white rounded-br-md"
            : "bg-white border border-gray-200 text-gray-800 rounded-bl-md shadow-sm"
        }`}
      >
        {/* 工具调用展示 */}
        {!isUser && showToolCalls && message.toolCalls && message.toolCalls.length > 0 && (
          <div className="mb-2">
            {message.toolCalls.map((tc) => (
              <ToolCallDisplay key={tc.id} toolCall={tc} />
            ))}
          </div>
        )}

        {/* 消息内容 */}
        {isUser ? (
          <p className="text-sm whitespace-pre-wrap">{message.content}</p>
        ) : isStreaming && !message.content ? (
          <StreamingText text="" />
        ) : isStreaming ? (
          <div className="text-sm markdown-body">
            <StreamingText text={message.content} />
          </div>
        ) : (
          <div className="text-sm markdown-body">
            <ReactMarkdown components={markdownComponents}>{message.content}</ReactMarkdown>
          </div>
        )}

        {/* 引用脚注：只渲染快照，不查库；无引用时组件自己返回 null */}
        {!isUser && (
          <CitationFootnotes
            citations={citations}
            invalid={invalid}
            verified={verified}
            activeIndex={activeIndex}
            messageId={message.id}
            onSelect={locate}
          />
        )}

        {/* 来源标识 */}
        {!isUser && message.source && message.source !== "main" && (
          <div className="mt-2 pt-1.5 border-t border-gray-100">
            <span className="text-[10px] text-gray-400">
              来自: {message.source === "analyst" ? "耗材分析专家" : "采购单专家"}
            </span>
          </div>
        )}
      </div>

      {isUser && (
        <div className="w-8 h-8 rounded-full bg-gray-200 flex items-center justify-center shrink-0 mt-1">
          <User size={16} className="text-gray-600" />
        </div>
      )}

      {/* 详情抽屉：只读、实时取数；citation 为空时不渲染 */}
      <CitationDetail citation={selected} onClose={() => setSelected(null)} />
    </div>
  );
}
