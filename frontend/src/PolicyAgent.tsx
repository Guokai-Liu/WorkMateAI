import { useEffect, useRef, useState } from "react";
import {
  Bot,
  X,
  CircleCheck,
  CircleAlert,
  GitBranch,
  BookOpen,
} from "lucide-react";
import { request, ApiError, type Employee } from "./api";
import "./policy.css";

type Step = {
  seq: number;
  node: string;
  outcome: string;
  calls: number;
  elapsed_ms: number;
};
type Place = {
  format?: string;
  page?: number;
  page_end?: number;
  paragraph?: number;
  table?: number;
  row?: number;
  column?: number;
};
type Fact = {
  kind: string;
  value: string | number;
  quote: string;
  ordinal: number;
  start: number;
  end: number;
  location?: Place | null;
};
type Usage = {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
};
type Result = {
  status: "running" | "completed" | "stopped";
  calls: number;
  model_calls: number;
  usage: Usage | null;
  usage_note: string;
  embedding_usage?: {
    requests: number;
    prompt_tokens: number | null;
    total_tokens: number | null;
    usage_known?: boolean;
  } | null;
  embedding_usage_note?: string;
  retrieval?: {
    status?: string;
    candidates?: {
      ordinal: number;
      score: number;
      text: string;
      headings?: string[];
    }[];
    ranked_ordinals?: number[];
  } | null;
  model: string;
  embedding: {
    label: string;
    dimension: number;
    collection: string;
    strategy: string;
  };
  facts?: Fact[];
  revision?: number;
  format?: string;
  reason?: string;
  elapsed_ms: number;
};
type SourceView = {
  before: string;
  quote: string;
  after: string;
  format?: string;
  normalized?: { start: number; end: number };
  location?: Place | null;
};
type Props = { cid: string; user: Employee };

function where(place?: Place | null): string {
  if (!place) return "";
  if (place.format === "pdf" && place.page) {
    return place.page_end && place.page_end !== place.page
      ? `PDF 第 ${place.page}–${place.page_end} 页`
      : `PDF 第 ${place.page} 页`;
  }
  if (place.format === "docx") {
    if (place.table) {
      return `DOCX 表格 ${place.table} · 第 ${place.row} 行第 ${place.column} 列`;
    }
    if (place.paragraph) return `DOCX 第 ${place.paragraph} 段`;
  }
  if (place.format === "md" || place.format === "txt") return "原文";
  return "";
}

const labels: Record<string, string> = {
  permission: "授权与发布版本",
  model: "模拟模型回包",
  hybrid_search: "混合检索（工具）",
  read_policy_evidence: "原文取证（工具）",
  normalize_asset: "设备名规范化（工具）",
  calendar_months: "日历月解析（工具）",
  candidate: "结构化候选",
  verify: "原文核验",
  stop: "停止",
  tool_validation: "服务端工具校验",
};
const outcomes: Record<string, string> = {
  ok: "通过",
  tool_calls: "工具调用",
  candidate: "候选",
  invalid: "校验失败",
  rejected: "已拒绝",
  low_relevance: "缺少依据",
  query_mismatch: "查询与问题不一致",
  search_required: "尚未成功检索",
  evidence_required: "尚未读取原文证据",
  unfinished_model_reply: "回包未正常结束",
  model_refused: "模型明确拒绝",
  invalid_candidate: "候选或引用未通过核验",
  permission_changed: "授权已变更",
  stale: "版本已变更",
};
const titles: Record<string, string> = {
  scope: "适用范围",
  age: "最低年限",
  impact: "性能说明",
  duplicate: "重复申请限制",
  loan: "借用例外",
  approval: "审批与交付",
  calendar: "满期日",
};
const reasons: Record<string, string> = {
  low_relevance: "没有足够的授权依据，已拒绝。",
  query_mismatch: "模型试图替换检索问题，已拒绝。",
  search_required: "没有先成功检索，或版本/代次不一致，已拒绝。",
  unfinished_model_reply: "模型回包被截断或未正常结束，已拒绝。",
  model_refused: "模型明确拒绝，未采纳。",
  invalid_candidate: "结构化候选未通过原文核验，已拒绝。",
  permission_changed: "当前读权已变更，已拒绝。",
  stale: "当前发布版本已变更，已拒绝。",
  no_evidence: "没有当前授权制度的依据，已拒绝。",
  conflict: "存在冲突的已发布制度，已拒绝。",
  tool_error: "工具调用未通过，已拒绝。",
  invalid_tool: "工具名、参数或次数未通过服务端白名单，已拒绝。",
};
const successOutcomes = new Set(["ok", "tool_calls", "candidate"]);

export default function PolicyAgent(props: Props) {
  const [open, set] = useState(false);
  return (
    <div className="policy-entry">
      <button onClick={() => set(true)}>
        <Bot size={17} />
        制度分析助手 <small>离线 · 模拟 · 只读</small>
      </button>
      {open && <Panel {...props} close={() => set(false)} />}
    </div>
  );
}

function Panel({ cid, user, close }: Props & { close: () => void }) {
  const base = "/conversations/" + cid + "/policy-agent-runs";
  const storage = "wm:policy-agent:" + user.user_ref + ":" + cid;
  const dialog = useRef<HTMLDialogElement>(null);
  const ticket = useRef(0);
  const ctrl = useRef(new AbortController());
  const [rid, setId] = useState(() => {
    const saved = sessionStorage.getItem(storage) || "";
    return /^[a-f0-9]{32}$/.test(saved) ? saved : "";
  });
  const [question, ask] = useState("");
  const [steps, trace] = useState<Step[]>([]);
  const [result, show] = useState<Result>();
  const [location, locate] = useState<{ i: number; data: SourceView }>();
  const [loading, wait] = useState(false);
  const [error, fail] = useState("");
  const path = base + "/" + rid;

  useEffect(() => {
    const box = dialog.current!;
    box.showModal();
    return () => {
      ctrl.current.abort();
      box.close();
    };
  }, []);

  useEffect(() => {
    if (!rid) return;
    let live = true;
    const stream = new EventSource("/api/v1" + base + "/" + rid + "/events");
    stream.onmessage = (event) => {
      if (!live) return;
      const step: Step = JSON.parse(event.data);
      trace((items) =>
        items.some((item) => item.seq === step.seq) ? items : [...items, step],
      );
    };
    stream.addEventListener("settled", () => {
      stream.close();
      if (!live) return;
      void request<Result>(base + "/" + rid, ctrl.current.signal)
        .then((next) => {
          if (live) {
            show(next);
            wait(false);
            fail("");
          }
        })
        .catch((e) => {
          if (live) {
            show(undefined);
            wait(false);
            fail(
              e instanceof ApiError && e.status === 404
                ? "任务已失效，或当前没有唯一生效的授权制度。"
                : "未能读取分析结果，请重新开始。",
            );
          }
        });
    });
    stream.onerror = () => {
      stream.close();
      if (live) {
        wait(false);
        fail("分析流已中断。请重新开始只读分析。");
      }
    };
    return () => {
      live = false;
      stream.close();
    };
  }, [rid, base]);

  async function submit(preset?: string) {
    const text = (preset ?? question).trim();
    if (loading || !text) return;
    if (preset !== undefined) ask(text);
    wait(true);
    fail("");
    show(undefined);
    locate(undefined);
    trace([]);
    ++ticket.current;
    try {
      const next = await request<{ id: string }>(base, ctrl.current.signal, {
        csrf: user.csrf_token,
        key: crypto.randomUUID(),
        body: { question: text },
      });
      sessionStorage.setItem(storage, next.id);
      setId(next.id);
    } catch (e) {
      wait(false);
      fail(
        e instanceof ApiError && (e.status === 404 || e.status === 403)
          ? "当前没有唯一生效且已授权的制度，或会话已失效。"
          : "未能开始分析，请稍后重试。",
      );
    }
  }

  async function source(i: number) {
    const current = ++ticket.current;
    if (location?.i === i) {
      locate(undefined);
      return;
    }
    try {
      const data = await request<SourceView>(
        path + "/source/" + i,
        ctrl.current.signal,
      );
      if (current === ticket.current) locate({ i, data });
    } catch {
      if (current === ticket.current) {
        locate(undefined);
        fail("当前版本已不可读取，无法定位原文。");
      }
    }
  }

  const busy = loading || (!!rid && !result && !error);
  return (
    <dialog
      className="policy-panel"
      ref={dialog}
      aria-label="制度分析助手"
      onCancel={close}
    >
      <div className="policy-head">
        <div>
          <small>离线模拟 · 只读候选</small>
          <h2>制度分析助手</h2>
        </div>
        <button aria-label="关闭制度分析助手" onClick={close}>
          <X size={20} />
        </button>
      </div>
      <p>
        只读当前已授权并发布的制度。候选不判断个人资格，不写业务数据；任务保留
        10 分钟。
      </p>
      <p className="policy-agent-boundary">
        <b>边界：</b>模型回包来自内存 MockTransport 的离线模拟，不是真实模型；
        文档与问题向量来自模拟百炼 Embedding 响应（qwen3.7-text-embedding，1024
        维），不是真实 Embedding。实际执行的是 LangGraph
        工具循环和服务端白名单只读工具；
        模型先读取当前授权版本的原文块和字符偏移，再提出七项结构化候选，服务端按字段语义、
        原文和区间独立核验。真实模型与付费调用为 0。
      </p>
      <label className="policy-agent-question">
        问题
        <textarea
          aria-label="制度问题"
          value={question}
          onChange={(event) => ask(event.target.value)}
          placeholder="例如：电脑用满三年就自动批准吗？"
          maxLength={4000}
          rows={2}
          disabled={busy}
        />
      </label>
      <div className="policy-agent-quick">
        <span>一键体验：</span>
        <button
          disabled={busy}
          onClick={() => void submit("电脑用满三年就自动批准吗")}
        >
          满三年自动批准？
        </button>
        <button
          disabled={busy}
          onClick={() =>
            void submit(
              "领用日对应月份没有这一天，换机满期日怎么算，还要审核吗？",
            )
          }
        >
          月末满期日怎么算？
        </button>
        <button
          disabled={busy}
          onClick={() => void submit("差旅制度适用范围是什么？")}
        >
          无依据问法
        </button>
      </div>
      <div className="policy-actions">
        <button
          className="go"
          onClick={() => void submit()}
          disabled={busy || !question.trim()}
        >
          开始分析
        </button>
        {rid && result && (
          <button
            onClick={() => {
              show(undefined);
              wait(false);
              setId("");
              sessionStorage.removeItem(storage);
              trace([]);
              locate(undefined);
            }}
          >
            清除本次结果
          </button>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      <div className="policy-grid">
        <section>
          <h3>
            <GitBranch size={16} />
            LangGraph 过程
          </h3>
          <p>模拟模型回包 · 服务端只读白名单 · 最多 4 次工具</p>
          {!steps.length && !busy && <p>输入问题后开始分析。</p>}
          <ol>
            {steps.map((step) => (
              <li
                key={step.seq}
                className={successOutcomes.has(step.outcome) ? "" : "invalid"}
              >
                {successOutcomes.has(step.outcome) ? (
                  <CircleCheck size={15} />
                ) : (
                  <CircleAlert size={15} />
                )}
                <div>
                  {labels[step.node] ?? step.node} ·{" "}
                  {outcomes[step.outcome] ?? step.outcome}
                  <small>
                    {step.node} · {step.elapsed_ms} ms
                  </small>
                </div>
              </li>
            ))}
          </ol>
          {result?.retrieval?.candidates?.length ? (
            <div className="policy-agent-hits">
              <h4>混合检索命中（Top 3）</h4>
              <ol>
                {result.retrieval.candidates.map((hit) => (
                  <li key={hit.ordinal}>
                    <b>
                      第 {hit.ordinal} 块 · {hit.score.toFixed(4)}
                    </b>
                    <span>
                      {hit.text.length > 120
                        ? hit.text.slice(0, 120) + "…"
                        : hit.text}
                    </span>
                  </li>
                ))}
              </ol>
            </div>
          ) : null}
        </section>
        <section>
          <h3>
            <BookOpen size={16} />
            原文证据与核验
          </h3>
          <p role="status">
            {busy
              ? "正在等待分析结束…"
              : result
                ? result.status === "completed"
                  ? "已通过原文核验（只读候选）"
                  : result.status === "stopped"
                    ? "已拒绝，未生成候选"
                    : "分析中"
                : "暂无候选"}
          </p>
          {result?.status === "stopped" && (
            <p role="alert">
              {reasons[result.reason || ""] ?? "未通过核验，已拒绝。"}
            </p>
          )}
          {result?.facts && (
            <>
              <p>
                第 {result.revision} 版 · 工具 {result.calls} 次 · 模型回包{" "}
                {result.model_calls} 次 · {result.elapsed_ms.toFixed(1)} ms
              </p>
              <p>
                {result.usage
                  ? `模型回包模拟用量 ${result.usage.total_tokens} token（${result.usage.prompt_tokens} + ${result.usage.completion_tokens}）；不是真实计费`
                  : result.usage_note}
              </p>
              <p>
                {result.embedding_usage
                  ? `Embedding 模拟用量：${result.embedding_usage.requests} 次请求 · ${result.embedding_usage.total_tokens} token；不是真实计费`
                  : (result.embedding_usage_note ??
                    "未提供 Embedding 用量（不填零）")}
              </p>
              <p>
                {result.model} · {result.embedding.label} ·{" "}
                {result.embedding.dimension} 维
              </p>
              {result.facts.map((fact, i) => {
                const place = where(fact.location);
                const opened = location?.i === i ? location.data : undefined;
                const sourcePlace = where(opened?.location ?? fact.location);
                const start = opened?.normalized?.start ?? fact.start;
                const end = opened?.normalized?.end ?? fact.end;
                return (
                  <article key={fact.kind}>
                    <strong>
                      {titles[fact.kind]}
                      {fact.kind === "age"
                        ? " · ≥ " + fact.value + " 个日历月"
                        : ""}
                    </strong>
                    <p>{fact.quote}</p>
                    <button
                      onClick={() => void source(i)}
                      aria-expanded={location?.i === i}
                    >
                      {place
                        ? `定位原文 · ${place}`
                        : `定位原文 · 片段 ${fact.ordinal} [${fact.start}, ${fact.end})`}
                    </button>
                    {opened && (
                      <>
                        <small className="policy-source-location">
                          {sourcePlace ? `${sourcePlace} · ` : ""}规范化文本 [
                          {start}, {end})
                        </small>
                        <blockquote>
                          {opened.before}
                          <mark>{opened.quote}</mark>
                          {opened.after}
                        </blockquote>
                      </>
                    )}
                  </article>
                );
              })}
            </>
          )}
        </section>
      </div>
    </dialog>
  );
}
