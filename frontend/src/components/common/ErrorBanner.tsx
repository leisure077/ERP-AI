"use client";

import { AlertTriangle, X } from "lucide-react";

interface Props {
  message: string;
  onDismiss: () => void;
}

/**
 * 流式对话失败提示。
 *
 * 之前 useChat 已经拿到了 error，但没有一个组件渲染它：审批恢复 422 时用户看到的
 * 是聊天区静默停止、输入框重新可点，没有任何地方说明失败过。
 */
export default function ErrorBanner({ message, onDismiss }: Props) {
  return (
    <div className="mx-6 mb-3 animate-fade-in" role="alert">
      <div className="max-w-3xl mx-auto border border-red-200 bg-red-50 rounded-xl p-4">
        <div className="flex items-start gap-2">
          <AlertTriangle size={16} className="text-red-600 mt-0.5 shrink-0" />
          <div className="flex-1 min-w-0">
            <span className="text-sm font-medium text-red-800">
              本次请求没有完成
            </span>
            <p className="text-xs text-red-700 mt-1 break-words">{message}</p>
            <p className="text-xs text-red-600/80 mt-1">
              回答已中断，上方内容可能不完整。可重新发送或换一种说法再试。
            </p>
          </div>
          <button
            onClick={onDismiss}
            aria-label="关闭提示"
            className="text-red-500 hover:text-red-700 p-1 shrink-0 transition-colors"
          >
            <X size={14} />
          </button>
        </div>
      </div>
    </div>
  );
}
