"use client";

import { useCallback, useEffect, useRef } from "react";
import Sidebar from "@/components/sidebar/Sidebar";
import ChatArea from "@/components/chat/ChatArea";
import { useChat } from "@/hooks/useChat";
import { useHistory } from "@/hooks/useHistory";
import { getMessages } from "@/lib/api";
import {
  HISTORY_REFRESH_DELAY_MS,
  shouldRefreshAfterStream,
} from "@/lib/historyPolicy";
import { normalizeCitations, normalizeInvalidCitations } from "@/lib/citations";
import {
  CITATION_FIXTURE_ENABLED,
  CITATION_FIXTURE_THREAD_ID,
  citationFixtureMessages,
} from "@/lib/citation-fixture";
import { ChatMessage } from "@/lib/types";

export default function Home() {
  const chat = useChat();
  const history = useHistory();
  const wasStreaming = useRef(false);

  // 开发夹具：仅 NODE_ENV !== production 且 NEXT_PUBLIC_CITATION_FIXTURE=1 时生效。
  // 用于人工核对引用渲染，不参与任何业务逻辑，上线环境为死代码。
  const { loadThread } = chat;
  const fixtureLoaded = useRef(false);
  useEffect(() => {
    if (fixtureLoaded.current || !CITATION_FIXTURE_ENABLED) return;
    const params = new URLSearchParams(window.location.search);
    if (params.get("fixture") !== "citation") return;
    fixtureLoaded.current = true;
    loadThread(CITATION_FIXTURE_THREAD_ID, citationFixtureMessages());
  }, [loadThread]);

  // 聊天结束后刷新历史列表 —— 只在那一次"由播完断"的边沿上触发。
  //
  // 旧写法有两个自我维持的毛病，合起来是实测到的 ~1 请求/秒（10 次/10 秒）：
  // 1. 命中分支时 `return` 掉了，`wasStreaming.current` 从没被写回 false，
  //    于是条件永远为真；
  // 2. 依赖里放的是整个 `history` 对象（每次渲染都是新的），effect 每帧重跑。
  // 现在：先无条件写回 ref，再判断边沿；依赖换成稳定的 `history.refresh`
  // （useHistory 里是 useCallback([]) 的返回值，引用不变）。
  const refreshHistory = history.refresh;
  useEffect(() => {
    const finished = shouldRefreshAfterStream(wasStreaming.current, chat.streaming);
    wasStreaming.current = chat.streaming;
    if (!finished) return;
    // 延迟一点等后端把 display_messages 落库完成
    const timer = setTimeout(refreshHistory, HISTORY_REFRESH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [chat.streaming, refreshHistory]);

  const handleSelectThread = useCallback(
    async (threadId: string) => {
      try {
        const data = await getMessages(threadId);
        const msgs: ChatMessage[] = (data.messages || data || []).map(
          (m: Record<string, unknown>, idx: number) => ({
            id: (m.id as string) || `msg-${idx}`,
            role: (m.role as "user" | "assistant") || "assistant",
            content: (m.content as string) || "",
            source: m.source as string | undefined,
            toolCalls: m.toolCalls as ChatMessage["toolCalls"],
            timestamp: (m.timestamp as number) || Date.now(),
            // 引用快照必须显式保留：这个映射只挑选需要的字段，其余会被丢弃。
            // 漏掉这两行，表现是"实时对话有脚注、刷新后没了"，且不报错。
            citations: normalizeCitations(m.citations),
            invalidCitations: normalizeInvalidCitations(m.invalidCitations),
            citationVerified: m.citationVerified !== false,
          })
        );
        chat.loadThread(threadId, msgs);
      } catch {
        // 加载失败静默处理
      }
    },
    [chat]
  );

  const handleDeleteThread = useCallback(
    (threadId: string) => {
      history.remove(threadId);
      if (threadId === chat.threadId) {
        chat.newChat();
      }
    },
    [history, chat]
  );

  const handleSupplement = useCallback(
    (text: string) => {
      chat.resumeWith({ supplement: text });
    },
    [chat]
  );

  const handleApprove = useCallback(() => {
    chat.resumeWith({ decisions: [{ type: "approve" }] });
  }, [chat]);

  const handleReject = useCallback(() => {
    chat.resumeWith({ decisions: [{ type: "reject" }] });
  }, [chat]);

  return (
    <div className="flex h-screen overflow-hidden">
      <Sidebar
        conversations={history.conversations}
        activeThreadId={chat.threadId}
        searchQuery={history.searchQuery}
        onSearchChange={history.setSearchQuery}
        onNewChat={chat.newChat}
        onSelectThread={handleSelectThread}
        onDeleteThread={handleDeleteThread}
        archiveAvailable={history.archiveAvailable}
        claiming={history.claiming}
        onClaimArchive={history.claimLegacy}
      />
      <ChatArea
        messages={chat.messages}
        streaming={chat.streaming}
        thinking={chat.thinking}
        interrupted={chat.interrupted}
        interruptData={chat.interruptData}
        error={chat.error}
        todoItems={chat.todoItems}
        todoVisible={chat.todoVisible}
        pendingQueue={chat.pendingQueue}
        phase={chat.phase}
        phaseLabel={chat.phaseLabel}
        onSend={chat.sendMessage}
        onSupplement={handleSupplement}
        onApprove={handleApprove}
        onReject={handleReject}
        onDismissError={chat.dismissError}
      />
    </div>
  );
}
