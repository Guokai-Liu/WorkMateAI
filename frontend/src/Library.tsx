import { useEffect, useRef, useState } from "react";
import { BookOpen, ChevronRight, RefreshCw, ShieldCheck } from "lucide-react";
import { request, type Employee, type Page } from "./api";
import { Brand } from "./Brand";
import { Business } from "./Business";
import { Tickets } from "./Tickets";
import "./library.css";

type Doc = { id: string; title: string; scope: string; version: number };
type Revision = {
  id: string;
  revision: number;
  status: string;
  filename: string | null;
  index: { status: string; generation: number } | null;
  raw_sha256: string;
  effective_from: string | null;
  effective_to: string | null;
};
type Review = {
  expected_version: number;
  review_sha256: string;
  generation: number;
  replaces?: string;
};
type Impact = {
  expected_version: number;
  active_version_id: string | null;
  review_sha256: string;
  revisions: number[];
  answers: number;
  chunks: number;
  generations: number;
};
type Life = {
  impact: Impact;
  batches: { batch: number; done: number; failed: number; total: number }[];
};
type Preview = Page<{ id: string; ordinal: number; text: string }> & {
  version: { version: number; raw_sha256: string };
  review: Review | null;
  replacement: Review | null;
};
type Detail = { doc: Doc; revisions: Revision[]; life: Life };
type Action = { label: string; path: string; body: object; ifMatch?: number };
const stages: Record<string, string> = {
  active: "使用中",
  retired: "已退役",
  expired: "已到期",
  withdrawn: "已撤回",
  draft: "草稿",
};

async function pages<T>(path: string, signal: AbortSignal) {
  const items: T[] = [];
  let cursor = "";
  do {
    const page: Page<T> = await request(path + "?limit=100" + cursor, signal);
    items.push(...page.items);
    cursor = page.next_cursor
      ? "&cursor=" + encodeURIComponent(page.next_cursor)
      : "";
  } while (cursor);
  return items;
}

export function Library({
  user,
  change,
}: {
  user: Employee;
  change: (alias: string) => void;
}) {
  const [docs, setDocs] = useState<Doc[]>([]);
  const [detail, setDetail] = useState<Detail>();
  const [view, setView] = useState<{ rev: Revision; preview: Preview }>();
  const [withdraw, setWithdraw] = useState(false);
  const [confirmed, confirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const current = useRef<AbortController | null>(null);
  const doc = detail?.doc;
  const impact = detail?.life.impact;
  const target = view?.preview.replacement ?? view?.preview.review;
  const active = detail?.revisions.find(
    (v) => v.id === impact?.active_version_id,
  );

  async function perform(work: (signal: AbortSignal) => Promise<void>) {
    current.current?.abort();
    const ctrl = new AbortController();
    current.current = ctrl;
    setBusy(true);
    setNote("");
    setView(undefined);
    setWithdraw(false);
    confirm(false);
    try {
      await work(ctrl.signal);
    } catch {
      if (!ctrl.signal.aborted) {
        setDocs([]);
        setDetail(undefined);
        setNote(
          "操作结果未核实。请刷新核对当前权限、版本和清理状态，再决定是否操作。",
        );
      }
    } finally {
      if (!ctrl.signal.aborted) setBusy(false);
    }
  }

  async function load(signal: AbortSignal, id?: string) {
    const list = await pages<Doc>("/documents", signal);
    const selected = id ? list.find((d) => d.id === id) : list[0];
    if (id && !selected) throw Error();
    let next: Detail | undefined;
    if (selected) {
      const base = "/documents/" + selected.id;
      const [revisions, life] = await Promise.all([
        pages<Revision>(base + "/versions", signal),
        request<Life>(base + "/lifecycle", signal),
      ]);
      if (life.impact.expected_version !== selected.version) throw Error();
      next = { doc: selected, revisions, life };
    }
    if (!signal.aborted) {
      setDocs(list);
      setDetail(next);
    }
  }
  useEffect(() => {
    void perform((signal) => load(signal));
    return () => current.current?.abort();
  }, []);
  function refresh(id = doc?.id) {
    setDetail(undefined);
    void perform((signal) => load(signal, id));
  }
  function preview(rev: Revision) {
    void perform(async (signal) => {
      const base = "/document-versions/" + rev.id + "/chunks?limit=100";
      const p = await request<Preview>(base, signal);
      if (
        p.version.version !== doc?.version ||
        p.version.raw_sha256 !== rev.raw_sha256
      )
        throw Error();
      let cursor = p.next_cursor;
      while (cursor) {
        const next = await request<Preview>(
          base + "&cursor=" + encodeURIComponent(cursor),
          signal,
        );
        if (
          next.version.version !== doc.version ||
          next.version.raw_sha256 !== rev.raw_sha256 ||
          next.replacement?.review_sha256 !== p.replacement?.review_sha256 ||
          next.review?.review_sha256 !== p.review?.review_sha256
        )
          throw Error();
        p.items.push(...next.items);
        cursor = next.next_cursor;
      }
      if (!signal.aborted) setView({ rev, preview: p });
    });
  }
  function submit(action: Action) {
    if (busy || !doc) return;
    void perform(async (signal) => {
      await request(action.path, signal, {
        body: action.body,
        csrf: user.csrf_token,
        key: crypto.randomUUID(),
        ifMatch: action.ifMatch,
      });
      await load(signal, doc.id);
      if (!signal.aborted) setNote(action.label + "已受理，请以当前状态为准。");
    });
  }
  return (
    <div className="library">
      <div className="work-rail">
        <div className="wordmark">
          <Brand />
          WorkMate <b>AI</b>
        </div>
        <small>IT 工作空间</small>
        <strong className="current-space">
          <BookOpen />
          制度管理
        </strong>
        {(user.provider_scope?.startsWith("mock:") ||
          user.provider_scope?.startsWith("disabled:")) &&
          user.rag?.mode !== "live" && (
            <>
              <Tickets key={user.csrf_token} user={user} />
              <Business user={user} />
              <Business user={user} start="applications" label="处理换机申请" />
              <Business user={user} start="onboarding" label="入职备货" />
            </>
          )}
        <div className="switcher">
          <small>切换演示身份</small>
          <button onClick={() => change("lin")}>切换至林知夏</button>
          <button onClick={() => change("chen")}>切换至陈屿</button>
        </div>
      </div>
      <div className="work-area">
        <div className="space-top">
          <strong>IT 工作台</strong>
          <span>{user.name}</span>
          <b>本机演示</b>
        </div>
        <div className="work-title">
          <h1>制度管理</h1>
          <p>查看本区文档，核对生效版本与原文片段。</p>
        </div>
        <div className="lib-grid">
          <div className="lib-list">
            <h2>
              文档 <small>{docs.length}</small>
            </h2>
            {docs.map((d) => (
              <button
                disabled={busy}
                key={d.id}
                aria-pressed={d.id === doc?.id}
                onClick={() => refresh(d.id)}
              >
                {d.title}
                <ChevronRight />
              </button>
            ))}
          </div>
          <section className="lib-body" aria-busy={busy}>
            <div className="lib-row">
              <h2>{doc?.title || "制度管理"}</h2>
              <button onClick={() => refresh()} disabled={busy}>
                <RefreshCw />
                刷新状态
              </button>
            </div>
            <span role="status">
              {busy ? "正在核对…" : note || (!doc ? "当前范围暂无文档。" : "")}
            </span>
            {detail && doc && impact && (
              <>
                <p>
                  {doc.scope === "north" ? "北区" : "南区"} · 文档版本{" "}
                  {doc.version} ·{" "}
                  {active
                    ? `第 ${active.revision} 版（${stages[active.status]}）`
                    : "暂无发布版本"}
                </p>
                <h3 className="rev-title">版本与原文</h3>
                <div className="lib-revisions">
                  {detail.revisions.map((r) => (
                    <button
                      key={r.id}
                      disabled={busy || r.status === "withdrawn"}
                      onClick={() => preview(r)}
                      aria-pressed={view?.rev.id === r.id}
                    >
                      第 {r.revision} 版 · {stages[r.status]}
                      {r.index?.status === "ready" && r.status === "draft"
                        ? " · 就绪"
                        : ""}
                    </button>
                  ))}
                </div>
                {!view && active && !busy && (
                  <div className="summary-sheet">
                    <BookOpen />
                    <div>
                      <b>{active.filename}</b>
                      <p>当前使用第 {active.revision} 版</p>
                    </div>
                    <button
                      className="lib-primary"
                      onClick={() => preview(active)}
                    >
                      查看原文片段
                    </button>
                  </div>
                )}
                {view && (
                  <div className="lib-review">
                    <h3>
                      {view.rev.filename} · 第 {view.rev.revision} 版
                    </h3>
                    <p>
                      生效 {view.rev.effective_from || "不限"} 至{" "}
                      {view.rev.effective_to || "不限"}（不含终点）
                    </p>
                    <small>SHA-256 · {view.rev.raw_sha256}</small>
                    <div className="lib-text">
                      {view.preview.items.map((chunk) => (
                        <section key={chunk.id}>
                          <small>片段 {chunk.ordinal}</small>
                          <p>{chunk.text}</p>
                        </section>
                      ))}
                    </div>
                    {target ? (
                      <>
                        <p>
                          索引第 {target.generation} 代 ·{" "}
                          {target.replaces
                            ? `替换第 ${active?.revision} 版，旧回答和旧引用将失效。`
                            : "发布后授权员工可查阅。"}
                        </p>
                        <label>
                          <input
                            type="checkbox"
                            checked={confirmed}
                            onChange={(e) => confirm(e.target.checked)}
                          />
                          我已核对原文、版本和生效时间
                        </label>
                        <button
                          className="lib-primary"
                          disabled={!confirmed || busy}
                          onClick={() =>
                            submit({
                              label: "发布",
                              path:
                                "/document-versions/" +
                                view.rev.id +
                                "/publish",
                              body: { ...target, confirm: true },
                            })
                          }
                        >
                          {target.replaces ? "确认换版" : "确认发布"}
                        </button>
                      </>
                    ) : view.rev.status === "draft" &&
                      view.rev.index?.status !== "ready" ? (
                      <button
                        disabled={busy || view.rev.index?.status === "indexing"}
                        onClick={() =>
                          submit({
                            label: "构建",
                            path:
                              "/document-versions/" + view.rev.id + "/reindex",
                            body: { expected_version: doc.version },
                          })
                        }
                      >
                        构建索引
                      </button>
                    ) : (
                      <p>当前修订仅供核对。</p>
                    )}
                  </div>
                )}
                {impact.revisions.length > 0 && !withdraw && (
                  <button
                    className="lib-danger"
                    disabled={busy}
                    onClick={() =>
                      void perform(async (signal) => {
                        await load(signal, doc.id);
                        if (!signal.aborted) setWithdraw(true);
                      })
                    }
                  >
                    核对撤回影响
                  </button>
                )}
                {withdraw && impact.revisions.length > 0 && (
                  <section className="lib-withdraw">
                    <h3>撤回整份文档</h3>
                    <p>
                      包括草稿、当前和已退役修订。涉及第{" "}
                      {impact.revisions.join("、")} 版，{impact.chunks} 个片段、
                      {impact.generations} 个索引代次、{impact.answers} 条回答。
                    </p>
                    <p>
                      提交后立即禁止重读，随后清理原件和关联正文。此操作不可撤销。
                    </p>
                    <label>
                      <input
                        type="checkbox"
                        checked={confirmed}
                        onChange={(e) => confirm(e.target.checked)}
                      />
                      我已了解撤回范围及影响
                    </label>
                    <button
                      className="lib-danger"
                      disabled={!confirmed || busy}
                      onClick={() =>
                        submit({
                          label: "撤回",
                          path: "/documents/" + doc.id,
                          ifMatch: doc.version,
                          body: {
                            expected_version: doc.version,
                            review_sha256: impact.review_sha256,
                            confirm: true,
                          },
                        })
                      }
                    >
                      确认撤回整份文档
                    </button>
                    <button onClick={() => refresh()} disabled={busy}>
                      取消
                    </button>
                  </section>
                )}
                {detail.life.batches.map((b) => (
                  <section className="lib-job" key={b.batch}>
                    <h3>
                      <ShieldCheck />
                      撤回批次 {b.batch} ·{" "}
                      {b.failed
                        ? "清理失败"
                        : b.done === b.total
                          ? "清理完成"
                          : "等待清理"}
                    </h3>
                    <p>
                      已完成 {b.done} / {b.total} 个目标 · 已撤回内容禁止重读
                    </p>
                    {b.failed > 0 && (
                      <button
                        className="lib-primary"
                        disabled={busy}
                        onClick={() =>
                          submit({
                            label: "重试",
                            path: `/documents/${doc.id}/cleanup/${b.batch}/retry`,
                            body: {
                              expected_version: doc.version,
                              confirm: true,
                            },
                          })
                        }
                      >
                        重试清理
                      </button>
                    )}
                  </section>
                ))}
              </>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
