import { useEffect, useRef, useState } from "react";
import {
  FileSearch,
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
type Result = {
  status: "completed" | "stopped" | "abandoned" | "paused" | "running";
  calls: number;
  facts?: Fact[];
  revision?: number;
  format?: string;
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
  evidence: "授权与原件核验",
  proposal: "模拟工具提议",
  normalize_asset: "归一设备名称",
  calendar_months: "解析日历月",
  draft: "提议条件",
  verify: "逐条核验",
  repair: "修正引用",
  review: "人工复核",
  accept: "采纳",
  stop: "停止",
};
const outcomes: Record<string, string> = {
  ok: "通过",
  invalid: "校验失败",
  rejected: "未采纳",
  confirmed: "已核对",
  abandoned: "已放弃",
  paused: "等待核对",
  missing: "缺少依据",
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
const states = {
  running: "核验中",
  completed: "已核验并采纳",
  paused: "待人工复核",
  stopped: "依据不完整或校验未通过，已停止",
  abandoned: "已放弃，未采纳",
};

export default function Policy(props: Props) {
  const [open, set] = useState(false);
  return (
    <div className="policy-entry">
      <button onClick={() => set(true)}>
        <FileSearch size={17} />
        制度条件抽取 <small>离线 · 换机</small>
      </button>
      {open && <Panel {...props} close={() => set(false)} />}
    </div>
  );
}

function Panel({ cid, user, close }: Props & { close: () => void }) {
  const base = "/conversations/" + cid + "/policy-runs";
  const storage = "wm:policy:" + user.user_ref + ":" + cid;
  const uncertainKey = storage + ":pending";
  const [pending, retain] = useState(() => {
    const saved = sessionStorage.getItem(uncertainKey) || "";
    return /^(review|standard):[0-9a-f-]{36}$/.test(saved) ? saved : "";
  });
  const dialog = useRef<HTMLDialogElement>(null);
  const busy = useRef(false);
  const ctrl = useRef(new AbortController());
  const [rid, setId] = useState(() => {
    const saved = sessionStorage.getItem(storage) || "";
    return /^[a-f0-9]{32}$/.test(saved) ? saved : "";
  });
  const [generation, refresh] = useState(0);
  const [steps, trace] = useState<Step[]>([]);
  const [result, show] = useState<Result>();
  const [location, locate] = useState<{ i: number; data: SourceView }>();
  const [waiting, wait] = useState(false);
  const [error, fail] = useState("");
  const [checked, check] = useState(false);
  const ticket = useRef(0);
  const path = base + "/" + rid;
  useEffect(() => {
    const box = dialog.current!;
    box.showModal();
    return () => {
      ctrl.current.abort();
      box.close();
    };
  }, []);
  function unavailable(e?: unknown) {
    if (ctrl.current.signal.aborted) return;
    show(undefined);
    locate(undefined);
    check(false);
    fail(
      e instanceof ApiError && [403, 404, 409].includes(e.status)
        ? "任务或授权已失效，或没有唯一生效的换机制度。请重新核对。"
        : "未能同步任务。请只读重查，系统不会自动重新提交。",
    );
  }
  useEffect(() => {
    if (!rid || waiting) return;
    let live = true;
    const stream = new EventSource("/api/v1" + path + "/events");
    const timer = window.setTimeout(() => {
      if (live) {
        stream.close();
        unavailable();
      }
    }, 12000);
    stream.onmessage = (e) => {
      if (!live) return;
      const step: Step = JSON.parse(e.data);
      trace((items) =>
        items.some((i) => i.seq === step.seq) ? items : [...items, step],
      );
    };
    stream.addEventListener("settled", () => {
      stream.close();
      window.clearTimeout(timer);
      void request<Result>(path, ctrl.current.signal)
        .then((r) => {
          if (live) {
            show(r);
            fail("");
          }
        })
        .catch((e) => {
          if (live) unavailable(e);
        });
    });
    stream.onerror = () => {
      stream.close();
      window.clearTimeout(timer);
      if (live) unavailable();
    };
    return () => {
      live = false;
      window.clearTimeout(timer);
      stream.close();
    };
  }, [rid, path, generation, waiting]);
  function reload() {
    ++ticket.current;
    show(undefined);
    check(false);
    locate(undefined);
    fail("");
    refresh((v) => v + 1);
  }
  async function submit(action: "standard" | "review" | "accept" | "abandon") {
    if (busy.current) return;
    busy.current = true;
    wait(true);
    fail("");
    check(false);
    locate(undefined);
    show(undefined);
    ++ticket.current;
    const start = action === "standard" || action === "review";
    const key = start && pending ? pending.split(":")[1] : crypto.randomUUID();
    if (start) {
      sessionStorage.setItem(uncertainKey, action + ":" + key);
      retain(action + ":" + key);
      trace([]);
      setId("");
      sessionStorage.removeItem(storage);
    }
    try {
      const r = await request<{ id: string }>(
        start ? base : path + "/resume",
        ctrl.current.signal,
        {
          csrf: user.csrf_token,
          key,
          body: start ? { mode: action } : { decision: action },
        },
      );
      if (!ctrl.current.signal.aborted) {
        sessionStorage.removeItem(uncertainKey);
        retain("");
        sessionStorage.setItem(storage, r.id);
        setId(r.id);
        refresh((v) => v + 1);
      }
    } catch (e) {
      if (
        start &&
        e instanceof ApiError &&
        e.status < 500 &&
        !ctrl.current.signal.aborted
      ) {
        sessionStorage.removeItem(uncertainKey);
        retain("");
      }
      unavailable(e);
    } finally {
      busy.current = false;
      wait(false);
    }
  }
  async function source(i: number) {
    const t = ++ticket.current;
    if (location?.i === i) {
      locate(undefined);
      return;
    }
    try {
      const data = await request<SourceView>(
        path + "/source/" + i,
        ctrl.current.signal,
      );
      if (t === ticket.current) locate({ i, data });
    } catch (e) {
      if (t === ticket.current) unavailable(e);
    }
  }
  const loading = waiting || (!!rid && !result && !error);
  return (
    <dialog
      className="policy-panel"
      ref={dialog}
      aria-label="制度条件抽取"
      onCancel={close}
    >
      <div className="policy-head">
        <div>
          <small>换机制度 · 离线模拟提议</small>
          <h2>制度条件抽取</h2>
        </div>
        <button aria-label="关闭抽取" onClick={close}>
          <X size={20} />
        </button>
      </div>
      <p>
        只读本会话可见的制度，不判断个人资格。任务保留 10 分钟，重启后失效。
      </p>
      <div className="policy-actions">
        {pending && !loading && (
          <button
            onClick={() =>
              submit(pending.startsWith("review:") ? "review" : "standard")
            }
          >
            用原标识重试
          </button>
        )}
        {!pending && result?.status !== "paused" && !loading && (
          <>
            <button className="go" onClick={() => submit("standard")}>
              开始抽取
            </button>
            <button onClick={() => submit("review")}>演示校验失败与复核</button>
          </>
        )}
        {rid && !loading && <button onClick={reload}>只读重查</button>}
      </div>
      {pending && !loading ? (
        <p role="alert">
          上次请求受理状态未知。手动重试会复用原标识，未受理时会首次执行。再次点开始将创建新任务。
        </p>
      ) : (
        error && <p role="alert">{error}</p>
      )}
      <div className="policy-grid">
        <section>
          <h3>
            <GitBranch size={16} />
            LangGraph 过程
          </h3>
          <p>LangChain 只读工具 · 最多 2 次</p>
          {!steps.length && !loading && (
            <p>
              选择上方流程。复核演示会模拟一次区间错误，校验失败后修正并暂停。
            </p>
          )}
          <ol>
            {steps.map((s) => (
              <li
                key={s.seq}
                className={s.outcome === "invalid" ? "invalid" : ""}
              >
                {s.outcome === "ok" ? (
                  <CircleCheck size={15} />
                ) : (
                  <CircleAlert size={15} />
                )}
                <div>
                  {labels[s.node]} · {outcomes[s.outcome]}
                  <small>
                    {s.node} · {s.elapsed_ms} ms
                  </small>
                </div>
              </li>
            ))}
          </ol>
        </section>
        <section>
          <h3>
            <BookOpen size={16} />
            条件与原文
          </h3>
          <p role="status">
            {loading
              ? "正在同步节点…"
              : result
                ? states[result.status]
                : "暂无已核验的条件"}
          </p>
          {result?.facts && (
            <>
              <p>
                第 {result.revision} 版 · 已调用 {result.calls} 次工具 · Token
                未提供
              </p>
              {result.facts.map((f, i) => {
                const place = where(f.location);
                const opened = location?.i === i ? location.data : undefined;
                const sourcePlace = where(opened?.location ?? f.location);
                const start = opened?.normalized?.start ?? f.start;
                const end = opened?.normalized?.end ?? f.end;
                return (
                  <article key={f.kind}>
                    <strong>
                      {titles[f.kind]}
                      {f.kind === "age" ? " · ≥ " + f.value + " 个日历月" : ""}
                    </strong>
                    <p>{f.quote}</p>
                    <button
                      onClick={() => source(i)}
                      aria-expanded={location?.i === i}
                    >
                      {place
                        ? `定位原文 · ${place}`
                        : `定位原文 · 片段 ${f.ordinal} [${f.start}, ${f.end})`}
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
          {result?.status === "paused" && (
            <div className="policy-review">
              <label>
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(e) => check(e.target.checked)}
                />{" "}
                我已核对以上条件及依据
              </label>
              <div className="policy-actions">
                <button
                  disabled={!checked}
                  className="go"
                  onClick={() => submit("accept")}
                >
                  确认并恢复
                </button>
                <button onClick={() => submit("abandon")}>放弃本次抽取</button>
              </div>
            </div>
          )}
        </section>
      </div>
    </dialog>
  );
}
