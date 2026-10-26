// ===== SSE 事件类型 =====
export interface SSETokenEvent {
  type: "token";
  content: string;
  source: "main" | "analyst" | "order";
}

export interface SSEToolStartEvent {
  type: "tool_start";
  name: string;
  id: string;
}

export interface SSEToolArgsEvent {
  type: "tool_args";
  args: string;
}

export interface SSEToolResultEvent {
  type: "tool_result";
  name: string;
  content: string;
}

export interface SSEToolEndEvent {
  type: "tool_end";
  id: string;
}

export interface SSEInterruptEvent {
  type: "interrupt";
  interrupt_type: "hitl_approval" | "order_info_supplement";
  //: 可选：后端目前的 SSE 是**扁平结构**（interrupt_type/tool_name/order_data 都在顶层），
  //: 没有 data 字段。这里保留可选是为了兼容将来若改成嵌套包装的形态。
  //: 读取处必须写成 `event.data ?? event`，否则会像以前那样拿到 undefined，
  //: 导致审批卡永远不渲染（`docs/AUTH_DESIGN.md` 10.14）。
  data?: InterruptData;
}

// ===== 引用溯源 =====
// 字段名与后端 src/agent/citation_policy.py 的 Citation.to_dict() 逐字一致。
// 注意：SSE 走 snake_case（invalid_citations / citation_verified），
// 持久化消息走 camelCase（invalidCitations / citationVerified），
// 两个来源不同名，映射处不可混用。
export type CitationKind = "record" | "computed" | "query";

export interface Citation {
  index: number;
  id: string;
  kind: CitationKind;
  label: string;
  as_of: string;
  what_if: boolean;
  // 仅 kind === "computed" 时出现：点击后应打开哪个工具看来源
  open?: string;
  open_args?: Record<string, unknown>;
  // 取数参数：详情接口用它定位记录，行级引用还用它比对"当前行是否变了"
  target?: Record<string, unknown>;
}

export interface CitationResolveResult {
  id: string;
  kind?: string;
  found: boolean;
  reason?: string;
  message?: string;
  as_of?: string;
  data?: Record<string, unknown>;
  line?: Record<string, unknown>;
}

export interface InvalidCitation {
  id: string;
  reason: string;
  message: string;
}

export interface SSEDoneEvent {
  type: "done";
  thread_id: string;
  interrupted: boolean;
  // 后端可能不带这些字段（旧版本 / 渲染失败），一律按可选处理
  citations?: Citation[];
  invalid_citations?: InvalidCitation[];
  citation_verified?: boolean;
}

export interface SSEThinkingEvent {
  type: "thinking";
  status: "start" | "end";
}

export interface SSETodoUpdateEvent {
  type: "todo_update";
  phase?: string;
  todos?: { id: string; content: string; status: string }[];
  status_change?: string;
  // legacy fields
  tool?: string;
  args?: string;
  result?: string;
}

export interface SSEPhaseEvent {
  type: "phase";
  phase: "thinking" | "planning" | "executing" | "reviewing" | "done";
  label: string;
}

/**
 * 带内错误：后端在**同一个 200 的 SSE 响应里**发 `event: error`，紧跟一个 `event: done`。
 *
 * 它和"fetch 被拒"是两条不同的失败通道：后者由 useSSE 的 onError 处理，
 * 前者必须在这个联合类型里有分支，否则事件被解析出来却被 switch 丢掉，
 * 表现是"✅ 完成"配着一个永远停在"正在深度思考"的气泡。
 * （2026-10-24 浏览器实测就是这个状态。）
 */
export interface SSEErrorEvent {
  type: "error";
  // 后端用 f-string 截断到 200 字符，理论上可能为空串，消费方必须兜底。
  message?: string;
}

export type SSEEvent =
  | SSETokenEvent
  | SSEToolStartEvent
  | SSEToolArgsEvent
  | SSEToolResultEvent
  | SSEToolEndEvent
  | SSEInterruptEvent
  | SSEDoneEvent
  | SSEThinkingEvent
  | SSETodoUpdateEvent
  | SSEPhaseEvent
  | SSEErrorEvent;

// ===== 中断数据 =====
export interface InterruptData {
  interrupt_type: string;
  // order_info_supplement
  extracted_data?: Record<string, unknown>;
  missing_fields?: string[];
  message?: string;
  // hitl_approval
  order_data?: Record<string, unknown>;
  tool_name?: string;
  tool_args?: Record<string, unknown>;
}

// ===== 消息类型 =====
export interface ToolCallInfo {
  id: string;
  name: string;
  args: string;
  result?: string;
  status: "running" | "done" | "error";
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  source?: string;
  toolCalls?: ToolCallInfo[];
  timestamp: number;
  // 引用快照：随消息持久化，渲染时只读这份数据，不查库、不补算。
  // 老消息没有这两个字段，读取时归一化为空数组。
  citations?: Citation[];
  invalidCitations?: InvalidCitation[];
  citationVerified?: boolean;
}

// ===== TODO 任务列表 =====
export interface TodoItem {
  id: string;
  content: string;
  status: "pending" | "in_progress" | "complete" | "cancelled";
}

export interface TodoState {
  items: TodoItem[];
  visible: boolean;
}

// ===== 会话历史 =====
export interface Conversation {
  thread_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

// ===== 请求/响应 =====
export interface ChatRequest {
  message: string;
  thread_id: string;
  user_id: string;
  username: string;
}

export interface ResumeRequest {
  thread_id: string;
  resume_data: Record<string, unknown>;
}

// ===== 功能卡片 =====
export interface CapabilityCard {
  icon: string;
  title: string;
  description: string;
  prompt: string;
}
