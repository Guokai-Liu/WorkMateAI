import { useState, useEffect, useRef } from "react";
import Markdown from "react-markdown";
import { Copy, Check, RefreshCw } from "lucide-react";
import { Sources } from "./Sources";
import {
  request,
  errorText,
  type Employee,
  type Citation,
  type Message,
} from "./api";
import { Brand } from "./Brand";
export function Answer({
  text,
  again,
  mode,
  channel,
  hybrid,
  retrievalStrategy,
  ragMode,
  tool,
  task,
  resume,
  propose,
  disabled,
  citations,
  deny,
}: {
  ragMode?: "simulation" | "live";
  tool?: Message["tool"];
  task?: Message;
  propose?: (reason: string, key: string) => void;
  resume?: (text?: string) => void;
  disabled?: boolean;
  channel?: string;
  hybrid?: boolean;
  retrievalStrategy?: string;
  citations?: Citation[];
  deny?: () => void;
  text: string;
  again: () => void;
  mode: string;
}) {
  const [reason, edit] = useState("");
  const requestKey = useRef("");
  const [copied, set] = useState("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      set("已复制");
    } catch {
      set("请手动复制");
    }
    setTimeout(() => set(""), 2000);
  }
  return (
    <article>
      <div className="by">
        <Brand />
        企知助手
        {channel === "agent" ? (
          <small>Agent · 模拟提议</small>
        ) : hybrid ? (
          <small>
            离线混合检索 ·{" "}
            {retrievalStrategy ?? "本地 Qdrant + BM25 + RRF + 重排"}
          </small>
        ) : ragMode ? (
          <small>
            百炼知识问答 · {ragMode === "simulation" ? "模拟" : "真实服务"}
          </small>
        ) : (
          mode === "mock" && (
            <small>
              {channel === "knowledge" ? "制度核对 · 离线模拟" : "模拟回答"}
            </small>
          )
        )}
      </div>
      <div className="prose" data-testid="answer">
        <Markdown skipHtml disallowedElements={["img", "a"]} unwrapDisallowed>
          {text}
        </Markdown>
      </div>
      {task && (
        <section className="task-trace">
          {!!task.steps?.length && (
            <ol aria-label="本轮查询步骤">
              {task.steps.map((s) => (
                <li key={s.seq}>
                  {s.seq} · {s.tool_label} · {s.safe_summary}
                </li>
              ))}
            </ol>
          )}
          {task.choices && (
            <div>
              <strong>等待你的反馈</strong>
              {task.choices.map((v) => (
                <button key={v} disabled={disabled} onClick={() => resume?.(v)}>
                  {v}
                </button>
              ))}
              <button disabled={disabled} onClick={() => resume?.()}>
                取消排查
              </button>
            </div>
          )}
        </section>
      )}
      {task?.proposal && (
        <section className="human-action">
          {task.proposal === "create_application" && (
            <label>
              性能问题及工作影响
              <textarea
                maxLength={500}
                placeholder="例如，使用表格时频繁卡顿，影响工作"
                value={reason}
                onChange={(e) => {
                  edit(e.target.value);
                  requestKey.current = "";
                }}
              />
            </label>
          )}
          <button
            disabled={
              disabled ||
              (task.proposal === "create_application" && !reason.trim())
            }
            onClick={() =>
              propose?.(
                reason.trim(),
                (requestKey.current ||= crypto.randomUUID()),
              )
            }
          >
            {task.proposal === "create_ticket"
              ? "核对报障内容"
              : "核对换机申请"}
          </button>
          <small>仅生成确认卡，尚未提交</small>
        </section>
      )}
      {tool && (
        <div className="device-proof">
          {tool.name === "list_my_devices"
            ? `本地设备台账 · 只读查询 ` + tool.count + " 台"
            : "本地工单 · 查询时快照 " + tool.count + " 条"}{" "}
          <code>{tool.name}</code>
          <time dateTime={tool.observed_at}>
            {new Date(tool.observed_at).toLocaleString("zh-CN")}
          </time>
        </div>
      )}
      {citations?.length && deny ? (
        <Sources items={citations} deny={deny} />
      ) : null}
      <div className="actions">
        <button aria-label="复制回答" title="复制回答" onClick={copy}>
          {copied === "已复制" ? <Check /> : <Copy />}
          {copied}
        </button>
        {!ragMode && !task && (
          <button title="重新生成" aria-label="重新生成" onClick={again}>
            <RefreshCw />
          </button>
        )}
      </div>
    </article>
  );
}
type Card = {
  id: string;
  actor_id: string;
  run_id: string;
  source_run_id: string;
  action: "create_ticket" | "create_application";
  schema_version: number;
  expires_at: string;
  status: "pending" | "cancelled" | "stale" | "expired" | "committed";
  result_ref: null | { number: string; type: string; status: string };
  payload: Record<string, string | number>;
  canonical_payload: string;
  payload_hash: string;
};
const labels: Record<string, string> = {
  device_id: "设备编号",
  device_model: "本人设备",
  issued_on: "领用日",
  scope: "区域",
  category: "分类",
  priority: "优先级",
  title: "标题",
  description: "情况说明",
  service_observed: "服务观察时间",
  guide_version: "指引版本",
  generation: "索引代次",
  next_status: "提交后状态",
  model: "申请机型",
  inventory_version: "库存版本",
  reason: "申请理由",
  rule_version: "规则",
  policy_version_id: "制度版本",
  clause: "条款",
  months: "年限（月）",
  due: "满期日",
  quantity: "数量",
  sku: "SKU",
};
const display: Record<string, string> = {
  north: "北区",
  south: "南区",
  normal: "普通",
  network: "内网",
  pending: "待审批",
  open: "待接单",
};

async function bound(c: Card, id: string, run: string, owner: string) {
  if (
    c.id !== id ||
    c.run_id !== run ||
    c.actor_id !== owner ||
    c.schema_version !== 1
  )
    return false;
  if (c.status !== "pending") return true;
  const fields =
    c.action === "create_ticket"
      ? "category description device_id device_model generation guide_version issued_on next_status priority scope service_observed title"
      : "clause device_id device_model due generation inventory_version issued_on model months next_status policy_version_id quantity reason rule_version scope sku";
  if (
    !["create_ticket", "create_application"].includes(c.action) ||
    Object.keys(c.payload).sort().join(" ") !== fields ||
    !Number.isFinite(Date.parse(c.expires_at))
  )
    return false;
  if (
    Object.values(c.payload).some(
      (v) => !(typeof v === "string" && v.trim()) && !Number.isSafeInteger(v),
    )
  )
    return false;
  const signed = JSON.parse(c.canonical_payload);
  const keys = [
    "id",
    "actor_id",
    "run_id",
    "source_run_id",
    "action",
    "expires_at",
    "schema_version",
    "payload",
  ] as const;
  if (
    Object.keys(signed).length !== keys.length ||
    keys.some((k) => JSON.stringify(signed[k]) !== JSON.stringify(c[k]))
  )
    return false;
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(c.canonical_payload),
  );
  return (
    Array.from(new Uint8Array(bytes), (v) =>
      v.toString(16).padStart(2, "0"),
    ).join("") === c.payload_hash
  );
}

export function DecisionCard({
  id,
  run,
  user,
  refresh,
}: {
  id: string;
  run: string;
  user: Employee;
  refresh: () => void;
}) {
  const [card, set] = useState<Card>();
  const [notice, warn] = useState("");
  const [busy, lock] = useState(false);
  const [expired, timeout] = useState(false);
  const ctrl = useRef<AbortController | null>(null);
  const keys = useRef<Record<string, string>>({});
  const path = "/confirmations/" + id;
  async function load() {
    ctrl.current?.abort();
    const current = new AbortController();
    ctrl.current = current;
    set(undefined);
    warn("");
    lock(true);
    try {
      const c = await request<Card>(path, current.signal, {
        read: true,
        csrf: user.csrf_token,
      });
      const ok = await bound(c, id, run, user.user_ref);
      if (current.signal.aborted) return;
      if (!ok) {
        warn("确认内容校验失败，已停止");
        return;
      }
      timeout(false);
      set(c);
    } catch (e) {
      if (!current.signal.aborted) warn(errorText(e));
    } finally {
      if (!current.signal.aborted) lock(false);
    }
  }
  useEffect(() => {
    void load();
    return () => ctrl.current?.abort();
  }, [id, run, user.csrf_token]);
  useEffect(() => {
    if (card?.status !== "pending") return;
    const timer = setTimeout(
      () => timeout(true),
      Math.max(0, Date.parse(card.expires_at) - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [card]);
  const sending = useRef(false);
  async function decide(decision: "confirm" | "cancel") {
    if (
      !card ||
      busy ||
      sending.current ||
      card.status !== "pending" ||
      Date.now() >= Date.parse(card.expires_at)
    )
      return;
    sending.current = true;
    lock(true);
    const signal = ctrl.current!.signal;
    try {
      await request(path + "/decision", signal, {
        key: (keys.current[decision] ||= crypto.randomUUID()),
        csrf: user.csrf_token,
        body: { decision, payload_hash: card.payload_hash },
      });
    } catch {
      // A response may be lost after commit. Read before offering any further action.
    }
    if (!signal.aborted) {
      await load();
      refresh();
    }
    sending.current = false;
  }
  return (
    <article className="human-action" aria-label="本人确认记录">
      <div className="by">
        <Brand />
        本人确认 ·{" "}
        {card?.action === "create_ticket"
          ? "内网报障"
          : card
            ? "换机申请"
            : "核对记录"}
      </div>
      {notice && <p role="alert">{notice}，请先核对原记录。</p>}
      {card?.status === "pending" && !expired && (
        <>
          <p>
            申请人 {user.name}（{card.actor_id}） · 有效至{" "}
            {new Date(card.expires_at).toLocaleString("zh-CN")}
          </p>
          <dl>
            {Object.entries(card.payload).map(([key, value]) => (
              <div key={key}>
                <dt>{labels[key]}</dt>
                <dd>
                  {["scope", "category", "priority", "next_status"].includes(
                    key,
                  )
                    ? (display[value] ?? value)
                    : value}
                </dd>
              </div>
            ))}
          </dl>
          <small>
            核对码 {card.payload_hash.slice(0, 12)} ·{" "}
            {card.action === "create_ticket"
              ? "确认后创建一张工单"
              : "仅提交待审，批准时才预留一台"}
          </small>
          <button disabled={busy} onClick={() => void decide("confirm")}>
            {card.action === "create_ticket" ? "确认建单" : "确认提交换机申请"}
          </button>
          <button disabled={busy} onClick={() => void decide("cancel")}>
            取消本次提交
          </button>
        </>
      )}
      {card?.status === "committed" && card.result_ref && (
        <p role="status">
          已提交 · <strong>{card.result_ref.number}</strong> · 提交时
          {display[card.result_ref.status]}。可用编号查询最新状态。
        </p>
      )}
      {(expired || card?.status === "expired") && (
        <p>确认已过期，请重新查询。</p>
      )}
      {card?.status === "cancelled" && <p>已取消，未提交。</p>}
      {card?.status === "stale" && <p>依据已变化，未提交，请重新查询。</p>}
      <button disabled={busy} onClick={() => void load()}>
        {busy ? "正在核对…" : "核对原记录"}
      </button>
    </article>
  );
}
