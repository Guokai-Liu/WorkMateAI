import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Ticket, ArrowLeft, ChevronRight, RefreshCw, X } from "lucide-react";
import { request, ApiError, errorText, type Employee, type Page } from "./api";

const labels = {
  open: "待接单",
  in_progress: "处理中",
  waiting_user: "待补充",
  resolved: "待确认解决",
  closed: "已关闭",
  cancelled: "已撤销",
};
type Status = keyof typeof labels;
type Summary = {
  number: string;
  title: string;
  status: Status;
  version: number;
  updated_at: string;
};
type Action = { to: Status; label: string; required: boolean };
type Detail = Summary & {
  summary: string;
  actions: Action[];
  events: {
    seq: number;
    role: "employee" | "it";
    to_status: Status;
    note: string;
    created_at: string;
    origin: "seed" | "manual";
  }[];
};
type Review = {
  key: string;
  number: string;
  body: { to: Status; version: number; note: string };
};
const time = (s: string) =>
  new Date(s).toLocaleString("zh-CN", { hour12: false });

export function Tickets({ user }: { user: Employee }) {
  const it = user.role === "it";
  const title = it ? "工单管理" : "我的工单";
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const current = useRef<AbortController | null>(null);
  const writing = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [list, setList] = useState<Summary[]>();
  const [number, setNumber] = useState("");
  const [detail, setDetail] = useState<Detail>();
  const [note, setNote] = useState("");
  const [index, setIndex] = useState(0);
  const [review, setReview] = useState<Review>();
  const [unknown, setUnknown] = useState(false);
  const action = detail?.actions[index];
  const csrf = user.csrf_token;
  useEffect(() => () => current.current?.abort(), []);
  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);

  async function load(id = "", message = "", backlog = false) {
    if (writing.current) return;
    current.current?.abort();
    const ctrl = new AbortController();
    current.current = ctrl;
    setError("");
    setNotice(message);
    setNumber(id);
    setDetail(undefined);
    setList(undefined);
    setReview(undefined);
    setUnknown(false);
    setNote("");
    setIndex(0);
    setBusy(true);
    dialog.current?.scrollTo(0, 0);
    const options = { read: true, csrf };
    try {
      if (id) {
        const data = await request<Detail>(
          "/tickets/" + encodeURIComponent(id),
          ctrl.signal,
          options,
        );
        if (!ctrl.signal.aborted) setDetail(data);
      } else {
        const data = await request<Page<Summary>>(
          backlog ? "/it/backlog" : "/tickets",
          ctrl.signal,
          options,
        );
        if (!ctrl.signal.aborted) {
          setList(data.items);
          if (backlog)
            setNotice("本区积压 " + data.items.length + " 单 · 最早更新在前");
        }
      }
    } catch (e) {
      if (!ctrl.signal.aborted)
        setError(
          e instanceof ApiError && e.status === 404
            ? "工单不可见，请刷新列表。"
            : errorText(e),
        );
    } finally {
      if (!ctrl.signal.aborted) setBusy(false);
    }
  }
  function dismiss() {
    if (writing.current) return;
    current.current?.abort();
    dialog.current?.close();
    setOpen(false);
    setList(undefined);
    setDetail(undefined);
    setReview(undefined);
    setNote("");
  }
  async function commit() {
    if (!review || writing.current) return;
    writing.current = true;
    window.dispatchEvent(new Event("wm-ticket-submitting"));
    const ctrl = new AbortController();
    current.current = ctrl;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const receipt = await request<{ version: number }>(
        "/tickets/" + encodeURIComponent(review.number) + "/transitions",
        ctrl.signal,
        { csrf, key: review.key, body: review.body },
      );
      if (ctrl.signal.aborted) return;
      writing.current = false;
      void load(review.number, `已提交 · 回执版本 ` + receipt.version);
    } catch (e) {
      if (ctrl.signal.aborted) return;
      writing.current = false;
      setBusy(false);
      if (e instanceof ApiError && e.status < 500) {
        if (e.status === 422) {
          setReview(undefined);
          setError("请检查说明，去掉不可见字符后重新核对。");
          return;
        }
        void load(
          "",
          e.status === 409
            ? "状态或版本已变化，请重新查看工单。"
            : "当前身份无法提交，请核对权限。",
        );
      } else {
        setUnknown(true);
        setError("提交结果未知。可按原请求重试，或只读刷新核对时间线。");
      }
    }
  }
  return (
    <>
      <button
        className="device-open"
        aria-label={title}
        title={title}
        onClick={() => {
          setOpen(true);
          void load();
        }}
      >
        <Ticket />
        <span>{title}</span>
      </button>
      {open &&
        createPortal(
          <dialog
            className="devices tickets"
            ref={dialog}
            aria-label={title}
            onCancel={(e) => {
              e.preventDefault();
              dismiss();
            }}
          >
            <div className="device-title">
              {number && (
                <button
                  aria-label="返回列表"
                  disabled={busy}
                  onClick={() => void load()}
                >
                  <ArrowLeft />
                </button>
              )}
              <h2>{title}</h2>
              {it && !number && (
                <button disabled={busy} onClick={() => void load("", "", true)}>
                  积压工单
                </button>
              )}
              <button
                aria-label="刷新工单"
                disabled={busy}
                onClick={() => void load(number)}
              >
                <RefreshCw />
              </button>
              <button
                aria-label="关闭工单窗口"
                disabled={writing.current}
                onClick={dismiss}
              >
                <X />
              </button>
            </div>
            <p>
              {user.name} · {it ? "管理范围内" : "本人"}的虚构工单
            </p>
            {(notice || busy) && (
              <p role="status">
                {notice}{" "}
                {busy && (writing.current ? "正在提交…" : "正在读取工单…")}
              </p>
            )}
            {error && <p role="alert">{error}</p>}
            {list && !list.length && <p>目前没有工单。</p>}
            {list?.map((t) => (
              <button
                key={t.number}
                className="device-row ticket-row"
                onClick={() => void load(t.number)}
              >
                <div>
                  <strong>{t.title ?? "待跟进"}</strong>
                  <small>
                    {t.number} · {time(t.updated_at)}
                  </small>
                </div>
                <span>{labels[t.status]}</span>
                <ChevronRight />
              </button>
            ))}
            {detail && (
              <>
                <section className="ticket-summary">
                  <strong>
                    {number} · {detail.title}
                  </strong>
                  <div>
                    {labels[detail.status]} · 版本 {detail.version}
                  </div>
                  <p>{detail.summary}</p>
                </section>
                {action && (
                  <section className="ticket-action">
                    {review ? (
                      <>
                        <strong>核对操作 · {action.label}</strong>
                        <div>
                          {review.number} · 版本 {review.body.version} ·{" "}
                          {labels[detail.status]} → {labels[review.body.to]}
                        </div>
                        <p>{review.body.note || "未填写说明"}</p>
                        {!unknown && (
                          <button
                            disabled={busy}
                            onClick={() => setReview(undefined)}
                          >
                            返回编辑
                          </button>
                        )}
                        <button
                          disabled={busy}
                          className="ticket-primary"
                          onClick={() => void commit()}
                        >
                          {unknown ? "重试原提交" : "确认提交"}
                        </button>
                      </>
                    ) : (
                      <>
                        <label>
                          操作
                          <select
                            value={index}
                            onChange={(e) => setIndex(Number(e.target.value))}
                          >
                            {detail.actions.map((a, i) => (
                              <option key={a.to} value={i}>
                                {a.label}
                              </option>
                            ))}
                          </select>
                        </label>
                        <textarea
                          aria-label="工单说明"
                          rows={2}
                          placeholder={
                            action.required
                              ? "请填写处理说明（必填）"
                              : "说明（选填）"
                          }
                          value={note}
                          maxLength={500}
                          onChange={(e) => setNote(e.target.value)}
                        />
                        <button
                          className="ticket-primary"
                          disabled={busy || (action.required && !note.trim())}
                          onClick={() => {
                            setError("");
                            setNotice("");
                            setReview({
                              number,
                              key: crypto.randomUUID(),
                              body: {
                                to: action.to,
                                note: note.trim(),
                                version: detail.version,
                              },
                            });
                          }}
                        >
                          核对操作
                        </button>
                      </>
                    )}
                  </section>
                )}
                <h3>处理时间线</h3>
                <ol reversed>
                  {detail.events
                    .slice()
                    .reverse()
                    .map((e) => (
                      <li key={e.seq}>
                        <strong>
                          {e.origin === "seed"
                            ? "存量导入"
                            : e.role === "it"
                              ? "IT 经办"
                              : "员工"}{" "}
                          · {labels[e.to_status]}
                        </strong>
                        <small>
                          v{e.seq} · {time(e.created_at)}
                        </small>
                        <p>{e.note}</p>
                      </li>
                    ))}
                </ol>
              </>
            )}
          </dialog>,
          document.body,
        )}
    </>
  );
}
