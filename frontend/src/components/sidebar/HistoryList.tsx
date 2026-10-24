"use client";

import { Conversation } from "@/lib/types";
import HistoryItem from "./HistoryItem";

interface Props {
  conversations: Conversation[];
  activeThreadId: string;
  onSelect: (id: string) => void;
  onDelete: (id: string) => void;
  /** 本机归档里未归属的旧会话条数（P2.5）。0 时不显示任何认领入口。 */
  archiveAvailable?: number;
  claiming?: boolean;
  onClaimArchive?: () => void;
}

export default function HistoryList({
  conversations,
  activeThreadId,
  onSelect,
  onDelete,
  archiveAvailable = 0,
  claiming = false,
  onClaimArchive,
}: Props) {
  if (conversations.length === 0) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center gap-3 px-4">
        <p className="text-sm text-gray-400">暂无对话记录</p>
        {archiveAvailable > 0 && onClaimArchive && (
          // 只有显式点这个按钮才会转移归属。后端对"自动采纳"的收口就在这里体现：
          // 新身份看到的本来是空列表，旧会话不会自己冒出来。
          <div className="w-full rounded-md border border-gray-200 bg-white px-3 py-2.5">
            <p className="text-xs leading-relaxed text-gray-500">
              本机有 <span className="font-medium text-gray-700">{archiveAvailable}</span>{" "}
              条尚未归属的旧会话（鉴权改造之前的演示数据）。
            </p>
            <button
              type="button"
              onClick={onClaimArchive}
              disabled={claiming}
              className="mt-2 w-full rounded-md bg-gray-800 px-3 py-1.5 text-xs text-white hover:bg-gray-700 disabled:opacity-60"
            >
              {claiming ? "认领中…" : "认领为本机历史"}
            </button>
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto py-1">
      {conversations.map((conv) => (
        <HistoryItem
          key={conv.thread_id}
          conversation={conv}
          active={conv.thread_id === activeThreadId}
          onSelect={onSelect}
          onDelete={onDelete}
        />
      ))}
    </div>
  );
}
