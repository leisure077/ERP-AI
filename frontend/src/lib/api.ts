import {
  Conversation,
  ChatRequest,
  ResumeRequest,
  CitationResolveResult,
} from "./types";

// 默认走同源 `/api`，由 next.config.ts 的 rewrite 转发到后端。
//
// 为什么不再写死 http://localhost:8000：
// Chrome 解析 localhost 时可能优先走 IPv6（::1），而后端通常只监听 IPv4，
// 于是 fetch 直接 ECONNREFUSED。前端只能把它归进"连不上服务"分支，
// 表现和"后端真的挂了"一模一样——排查时极容易被误导。
// 同源请求 + 服务端 rewrite（目标显式写 127.0.0.1）可以彻底避开地址族差异，
// 顺带也不需要 CORS。需要连远端时用 NEXT_PUBLIC_API_BASE 覆盖。
const BASE_URL = process.env.NEXT_PUBLIC_API_BASE ?? "/api";

// ===== 对话 API =====
export async function streamChat(
  request: ChatRequest,
  onChunk: (chunk: string) => void,
  signal?: AbortSignal
): Promise<void> {
  const response = await fetch(`${BASE_URL}/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    signal,
  });

  if (!response.ok) {
    throw new Error(`Stream failed: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) throw new Error("No response body");

  const decoder = new TextDecoder();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    onChunk(decoder.decode(value, { stream: true }));
  }
}

export async function resumeChat(
  request: ResumeRequest,
  onChunk: (chunk: string) => void,
  signal?: AbortSignal
): Promise<void> {
  const response = await fetch(
    `${BASE_URL}/chat/${request.thread_id}/resume`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
      signal,
    }
  );

  if (!response.ok) {
    throw new Error(`Resume failed: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) throw new Error("No response body");

  const decoder = new TextDecoder();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    onChunk(decoder.decode(value, { stream: true }));
  }
}

export async function getChatState(threadId: string) {
  const res = await fetch(`${BASE_URL}/chat/${threadId}/state`);
  if (!res.ok) throw new Error(`State failed: ${res.status}`);
  return res.json();
}

// ===== 引用详情 =====
// 只读接口。查不到时后端仍返回 200 + found=false，
// 因此这里抛异常只代表"连不上/服务出错"，与"记录已不存在"是两件事。
export async function resolveCitation(id: string): Promise<CitationResolveResult> {
  const res = await fetch(`${BASE_URL}/citations/resolve?id=${encodeURIComponent(id)}`);
  if (!res.ok) throw new Error(`Resolve failed: ${res.status}`);
  return res.json();
}

// ===== 历史 API =====
const USER_ID = "user-001";

export async function getConversations(): Promise<Conversation[]> {
  const res = await fetch(`${BASE_URL}/history?user_id=${USER_ID}`);
  if (!res.ok) throw new Error(`History failed: ${res.status}`);
  const data = await res.json();
  return data.conversations ?? [];
}

export async function getMessages(threadId: string) {
  const res = await fetch(`${BASE_URL}/history/${threadId}/messages`);
  if (!res.ok) throw new Error(`Messages failed: ${res.status}`);
  const data = await res.json();
  return data.messages ?? [];
}

export async function deleteConversation(threadId: string): Promise<void> {
  const res = await fetch(`${BASE_URL}/history/${threadId}`, {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(`Delete failed: ${res.status}`);
}
