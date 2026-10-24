"use client";

import { useState, useCallback, useEffect, useRef } from "react";
import { Conversation } from "@/lib/types";
import {
  claimArchive,
  deleteConversation,
  getArchiveCount,
  getConversations,
} from "@/lib/api";
import { nextRetryDelayMs } from "@/lib/historyPolicy";

export function useHistory() {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [loading, setLoading] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  // 本机归档里还有多少条未归属的旧会话。只在列表为空时才去问一次，
  // 有会话的人永远看不到这个提示，也就不为该状态多发请求。
  const [archiveAvailable, setArchiveAvailable] = useState(0);
  const [claiming, setClaiming] = useState(false);

  // 连续失败次数与挂在途中的重试定时器。这两个必须是 ref：
  // 放进 state 的话"安排重试"本身又会触发一次渲染。
  const failures = useRef(0);
  const pendingRetry = useRef<ReturnType<typeof setTimeout> | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    let data: Conversation[] | null = null;
    try {
      data = await getConversations();
      setConversations(data);
    } catch {
      // 静默失败，但记下次数：只有失败才会排下一次
    } finally {
      setLoading(false);
    }

    if (data !== null) {
      failures.current = 0;
      if (pendingRetry.current !== null) {
        clearTimeout(pendingRetry.current);
        pendingRetry.current = null;
      }
      // 列表为空才去问归档：这一句同时是"认领成功后提示消失"的来源
      // （claimLegacy 之后 refresh 会拿到非空列表，计数归 0）。
      if (data.length === 0) {
        try {
          setArchiveAvailable(await getArchiveCount());
        } catch {
          setArchiveAvailable(0);
        }
      } else {
        setArchiveAvailable(0);
      }
      return;
    }

    // 失败才退避重试（3s → 6s → 12s → … → 30s，最多 6 次后停）。
    // 旧写法是无条件 `setTimeout(refresh, 3000)`：后端正常时也照样每 3 秒打一次，
    // 和 page.tsx 那个 1 次/秒的效应叠在一起就是"侧栏开着就在轮询"。
    const delay = nextRetryDelayMs(failures.current);
    failures.current += 1;
    if (delay !== null && pendingRetry.current === null) {
      pendingRetry.current = setTimeout(() => {
        pendingRetry.current = null;
        refresh();
      }, delay);
    }
  }, []);

  useEffect(() => {
    refresh();
    // 窗口重新获得焦点时拉一次：这是事件驱动，不是轮询，也是重试放弃之后的兜底。
    const onFocus = () => refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      if (pendingRetry.current !== null) {
        clearTimeout(pendingRetry.current);
        pendingRetry.current = null;
      }
    };
  }, [refresh]);

  const remove = useCallback(
    async (threadId: string) => {
      try {
        await deleteConversation(threadId);
        setConversations((prev) =>
          prev.filter((c) => c.thread_id !== threadId)
        );
      } catch {
        // 静默失败
      }
    },
    []
  );

  const claimLegacy = useCallback(async () => {
    setClaiming(true);
    try {
      await claimArchive();
      await refresh();
    } catch {
      // 失败就保持提示可见：用户能看到按钮还在，比静默什么都不发生好
    } finally {
      setClaiming(false);
    }
  }, [refresh]);

  const filtered = searchQuery.trim()
    ? conversations.filter((c) =>
        c.title.toLowerCase().includes(searchQuery.toLowerCase())
      )
    : conversations;

  return {
    conversations: filtered,
    loading,
    searchQuery,
    setSearchQuery,
    refresh,
    remove,
    archiveAvailable,
    claiming,
    claimLegacy,
  };
}
