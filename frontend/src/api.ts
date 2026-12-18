export type RagMode = "simulation" | "live";
export type RagChoice = { mode: RagMode; scope: string };
export type Employee = {
  policy_extraction?: boolean;
  hybrid_search?: { label: string; strategy: string };
  policy_agent?: { label: string; strategy: string };
  rag?: RagChoice;
  user_ref: string;
  role?: "it" | "employee" | "engineer";
  name: string;
  csrf_token: string;
  provider_scope?: string;
  model_label?: string | null;
};
export type Conversation = {
  id: string;
  title: string;
  updated_at: string;
  active_run_id?: string;
  has_failure?: number;
};
export type Page<T> = { items: T[]; next_cursor: string | number | null };
export type Citation = {
  id: string;
  title: string;
  filename: string;
  claim_no: number;
  preview?: string;
  revision: number;
  heading: string;
  first_paragraph: number;
  last_paragraph: number;
  format?: string;
};
export type Pending = {
  agent?: boolean;
  reply_to_run_id?: string;
  rag?: RagChoice;
  knowledge?: boolean;
  hybrid?: boolean;
  client_message_id: string;
  key: string;
  text: string;
  paused?: boolean;
  unsent?: boolean;
  acceptedRunId?: string;
};
export type Message = {
  request_id?: string;
  proposal?: "create_ticket" | "create_application";
  confirmation_id?: string;
  steps?: { seq: number; tool_label: string; safe_summary: string }[];
  choices?: string[];
  valid_until?: number;
  rag_mode?: RagMode;
  hybrid?: boolean;
  retrieval_strategy?: string;
  channel?: "chat" | "knowledge" | "agent";
  tool?: {
    name: "list_my_devices" | "get_ticket" | "list_my_tickets";
    count: number;
    observed_at: string;
  };
  citations?: Citation[];
  id: string;
  role: "user" | "assistant";
  text: string;
  run_id: string;
  client_message_id: string | null;
  status: string;
  partial_text: string;
  error: string | null;
  provider_mode: string;
};
export type Snapshot = {
  progress?: string;
  rag_mode?: RagMode;
  hybrid?: boolean;
  retrieval_strategy?: string;
  channel?: "chat" | "knowledge" | "agent";
  id: string;
  last_seq: number;
  partial_text: string;
  status: string;
  output_message_id: string | null;
  error: string | null;
  usage: unknown;
};
export function workspaceKey(user: Employee, mode: string) {
  return "wm:" + user.user_ref + ":" + (user.provider_scope || mode) + ":";
}
export const active = (s: string) => s === "queued" || s === "running";
const failures: Record<string, string> = {
  agent_unsupported:
    "仅支持查询本人记录、库存、制度或排查内网，暂不支持代办或写入",
  agent_rejected: "未找到可访问的记录，或工具校验未通过",
  agent_expired: "身份或等待时间已失效，请重新查询",
  agent_unavailable: "查询暂不可用，状态未知。请稍后重查或联系 IT",
  agent_limit: "本次排查已达上限，请联系 IT",
  TASK_CHANGED: "依据已变化，请重新查询",
  TASK_CLOSED: "本次追问已关闭，请重新查询",
  agent_changed: "归属或记录已变化，请重新查询",
  rag_low: "没有足够相关的制度依据，已停止",
  rag_rejected: "百炼知识问答未能核实有效依据，已停止",
  timeout: "响应超时",
  network: "网络连接失败",
  server: "模型服务暂时不可用",
  rate_limit: "模型请求过于频繁",
  blocked: "模型拦截了回答",
  length: "回答达到长度上限",
  empty: "没有有效回答",
  protocol: "模型响应格式异常",
  configuration: "模型未配置，无法生成",
  auth: "模型身份验证失败",
  storage: "数据库写入失败",
  continuation: "回答需要续接，已停止",
  retry_budget: "服务要求的等待时间超过剩余预算，请稍后重试",
  redirect: "模型服务返回了意外重定向，已终止请求",
};
const interruptions: Record<string, string> = {
  restart: "服务重启，生成已中断",
  mode_changed: "模型配置变更，运行已中断",
  orphan: "任务意外中断",
};
const reasons: Record<string, string> = {
  ...failures,
  ...interruptions,
  cancelled: "已停止生成",
  SETTLING: "数据库写入受阻，正在恢复，请稍后重新连接",
  STORAGE: "数据库暂不可用",
  WORKER_STOPPED: "任务调度已停止，请重启本机服务",
  CONFIGURATION: "模型未配置",
  RAG_CHANGED: "百炼知识问答配置已变化，请刷新核对",
  RAG_UNSUPPORTED: "仅支持虚构换机制度的条件、例外及审核问题",
  RAG_CLOSED: "本次百炼知识问答授权不可用或已使用",
  MODE_CHANGED: "模型配置已变更，请刷新页面核对",
  MODE_CONFLICT: "数据库包含其他模式的历史，请检查本机数据库配置",
  REQUEST_TIMEOUT: "请求超时，请检查本机服务",
  SILENT: "连接持续静默，请重新连接",
  SESSION_EXPIRED: "演示身份已过期，请刷新页面",
  CSRF: "身份已变更，请刷新页面",
  BUSY: "这个对话仍在生成，请先恢复进度",
  RATE_LIMIT: "消息发送过于频繁，请稍后再试",
  TOO_LONG: "每条消息最多 4000 字",
  NOT_FOUND: "当前身份无法访问这段对话",
  KEY_CONFLICT: "请求内容有变化，请核对消息",
  MESSAGE_CONFLICT: "消息编号冲突",
  STALE_CARD: "核对内容或依据已经变化，请重新查询",
  ALREADY_PROPOSED: "这次查询已生成确认卡，请查看会话记录",
  INELIGIBLE: "条件不满足或已有申请，请重新核对",
  RULE_CHANGED: "没有匹配的有效换机规则，请联系 IT",
  HASH_MISMATCH: "确认内容不匹配，请重新读取卡片",
  PERFORMANCE_REQUIRED:
    "请填写实际性能问题和工作影响，例如制表时频繁卡顿。性能正常或仅想升级不能申请。",
  DECISION_CONFLICT: "该卡已处理，请查看原记录",
  OUT_OF_STOCK: "可供库存不足，未预留",
  STALE_VERSION: "记录已更新，请刷新核对",
  INVALID_INPUT: "请检查输入内容",
};
// SSE and history share the same status-specific, local messages.
export function incompleteText({
  status,
  error,
}: Pick<Snapshot, "status" | "error">) {
  const known = (labels: Record<string, string>) =>
    typeof error === "string" && Object.hasOwn(labels, error)
      ? labels[error]
      : undefined;
  const reason =
    status === "cancelled"
      ? reasons.cancelled
      : status === "interrupted"
        ? (known(interruptions) ?? "生成已中断")
        : (known(failures) ?? "生成失败");
  return reason + " · 回答未完成 · 未纳入上下文";
}

export class ApiError extends Error {
  constructor(
    public status: number,
    code: string,
    ref = "",
  ) {
    super(
      (reasons[code] || "服务暂时不可用") +
        (ref ? " · " + ref.slice(0, 8) : ""),
    );
  }
}
export function errorText(e: unknown) {
  return e instanceof ApiError ? e.message : "连接中断，请检查本机服务";
}
// Cover both the response headers and the body. An SSE reader has its own
// renewable idle deadline and never goes through this JSON helper.
const REQUEST_TIMEOUT_MS = 12000;
async function bounded<T>(
  parent: AbortSignal | undefined,
  read: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  if (parent?.aborted) throw parent.reason;
  const ctrl = new AbortController();
  const abort = () => ctrl.abort(parent?.reason);
  parent?.addEventListener("abort", abort, { once: true });
  const timer = window.setTimeout(
    () => ctrl.abort(new ApiError(504, "REQUEST_TIMEOUT")),
    REQUEST_TIMEOUT_MS,
  );
  let onAbort: () => void;
  const interrupted = new Promise<never>((_, reject) => {
    onAbort = () => reject(ctrl.signal.reason);
    ctrl.signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    return await Promise.race([read(ctrl.signal), interrupted]);
  } finally {
    window.clearTimeout(timer);
    parent?.removeEventListener("abort", abort);
    ctrl.signal.removeEventListener("abort", onAbort!);
  }
}

export async function request<T>(
  path: string,
  signal?: AbortSignal,
  write?: {
    read?: boolean;
    csrf?: string;
    body?: unknown;
    key?: string;
    scope?: string;
    logout?: boolean;
    ifMatch?: number;
  },
): Promise<T> {
  const headers = new Headers();
  if (write) {
    headers.set("Content-Type", "application/json");
    if (write.ifMatch !== undefined)
      headers.set("If-Match", `"${write.ifMatch}"`);
    if (write.csrf) headers.set("X-CSRF-Token", write.csrf);
    if (write.scope) headers.set("X-Provider-Scope", write.scope);
    if (write.key) headers.set("Idempotency-Key", write.key);
  }
  return bounded<T>(signal, async (current) => {
    const res = await fetch("/api/v1" + path, {
      method:
        write?.logout || write?.ifMatch !== undefined
          ? "DELETE"
          : write && !write.read
            ? "POST"
            : "GET",
      headers,
      signal: current,
      body: JSON.stringify(write?.body),
    });
    if (!res.ok) {
      const info = await res.json().catch(() => null);
      if (!current.aborted && res.status === 401 && path != "/me")
        window.dispatchEvent(new Event("wm-expired"));
      throw new ApiError(res.status, info?.error?.code, info?.request_id);
    }
    return res.status === 204 ? (undefined as T) : res.json();
  });
}
