import { useEffect, useRef, useState, useLayoutEffect } from "react";
import Markdown from "react-markdown";
import {
  RefreshCw,
  ArrowDown,
  CalendarDays,
  Code2,
  BookOpen,
  Wifi,
  Laptop,
  ArrowRight,
  Mail,
  NotebookPen,
  ArrowUpRight,
  LoaderCircle,
} from "lucide-react";
import { Brand, Desk } from "./Brand";
import {
  request,
  workspaceKey,
  active,
  errorText,
  incompleteText,
  ApiError,
  type Page,
  type Message,
  type Pending,
  type Employee,
  type Snapshot,
} from "./api";

import { MessageComposer } from "./MessageComposer";
import { Answer, DecisionCard } from "./AssistantAnswer";
import { follow } from "./runStream";
const uncertain = "已放弃重试，原请求可能已成功。建议先核对，再决定是否另发。";
const shortcuts = [
  ["核对换机制度", "电脑用了三年就一定能换吗？", BookOpen],
  ["排查内网故障", "内网连不上", Wifi],
  ["查询换机条件", "D-1004 可以换机吗", Laptop],
] as const;
const examples = [
  ["整理会议纪要", "帮我写一份项目周会纪要示例", NotebookPen],
  ["制定周计划", "帮我制定一份本周工作计划", CalendarDays],
  ["起草邮件", "起草一封周会邀请邮件", Mail],
  ["编写代码", "演示如何用 Python 整理会议要点", Code2],
] as const;
function greeting() {
  const h = new Date().getHours();
  return h < 6
    ? "夜深了"
    : h < 12
      ? "上午好"
      : h < 14
        ? "中午好"
        : h < 18
          ? "下午好"
          : "晚上好";
}

type Props = {
  user: Employee;
  cid: string;
  mode: string;
  creating?: boolean;
  create: (seed?: Pending) => Promise<string>;
  takeFirst?: (id: string) => Pending | undefined;
  refresh: () => Promise<void>;
};
export function Chat({
  user,
  cid,
  mode,
  create,
  refresh,
  creating,
  takeFirst,
}: Props) {
  const scope = workspaceKey(user, mode);
  const keyFor = (id: string) => scope + "pending:" + id;
  const draftKey = scope + "draft:" + cid;
  const key = keyFor(cid),
    path = "/conversations/" + cid + "/messages";
  const local = mode === "mock" && !user.rag;
  const intentKey = scope + "draft-mode:" + cid;
  const savedMode = () =>
    local && sessionStorage.getItem(draftKey)
      ? sessionStorage.getItem(intentKey)
      : null;
  const [knowledge, setKnowledge] = useState(() => savedMode() === "knowledge");
  const [hybrid, setHybrid] = useState(() => savedMode() === "hybrid");
  const [agent, setAgent] = useState(() => savedMode() === "agent");
  const [rag, setRag] = useState(false);
  const option = mode === "mock" ? user.rag : undefined;
  const label =
    option?.mode === "simulation"
      ? "百炼知识问答 · 模拟"
      : "百炼知识问答 · 真实";
  const [messages, setMessages] = useState<Message[]>([]);
  useEffect(() => {
    // A lost receipt can still mean a committed write. Retire local snapshots on submit.
    const retire = () =>
      setMessages((old) =>
        old.map((m) =>
          m.tool && m.tool.name !== "list_my_devices"
            ? {
                ...m,
                tool: undefined,
                text: "工单正在更新，请重新查询最新状态。",
              }
            : m,
        ),
      );
    window.addEventListener("wm-ticket-submitting", retire);
    return () => window.removeEventListener("wm-ticket-submitting", retire);
  }, []);
  const [more, setMore] = useState<string | number | null>(null);
  function readPending(): Pending | undefined {
    const raw = sessionStorage.getItem(key);
    if (!raw) return;
    const p: Pending = JSON.parse(raw);
    // V0.1.6 could keep :start even after a successful retry.
    return {
      ...p,
      paused: !p.acceptedRunId && p.paused === true,
      unsent: !p.acceptedRunId && !p.paused && p.unsent === true,
    };
  }
  const [pending, setPending] = useState<Pending | undefined>(readPending);
  const [live, paint] = useState<Snapshot>();
  const generating = !!live && active(live.status);
  const [draft, edit] = useState(
    () =>
      sessionStorage.getItem(draftKey) ?? (pending?.paused ? pending.text : ""),
  );
  // Preserve editing intent only. A draft can never authorize a submission.
  useLayoutEffect(() => {
    if (!local) return;
    if (
      draft &&
      (agent || knowledge || hybrid) &&
      sessionStorage.getItem(draftKey) === draft
    )
      sessionStorage.setItem(
        intentKey,
        agent ? "agent" : hybrid ? "hybrid" : "knowledge",
      );
    else sessionStorage.removeItem(intentKey);
  }, [draft, draftKey, intentKey, local, agent, knowledge, hybrid]);
  function setDraft(value: string) {
    if (value) sessionStorage.setItem(draftKey, value);
    else sessionStorage.removeItem(draftKey);
    edit(value);
  }
  const [busy, setBusy] = useState(Boolean(cid));
  const [warning, warn] = useState("");
  const [lost, setLost] = useState(false);
  const [down, setDown] = useState(false);
  const [paging, setPaging] = useState(false);
  const list = useRef<HTMLDivElement>(null);
  const life = useRef(new AbortController());
  const watching = useRef<AbortController | null>(null);
  const locked = useRef(Boolean(cid)),
    stick = useRef(true);
  const anchor = useRef<number | null>(null);
  const signal = life.current.signal;
  useEffect(() => {
    const dates = messages.flatMap((m) =>
      m.valid_until ? [m.valid_until] : [],
    );
    if (!dates.length) return;
    const id = setTimeout(
      () =>
        setMessages((old) =>
          old.map((m) =>
            m.valid_until && m.valid_until <= Date.now() / 1000
              ? {
                  ...m,
                  text: "观察已过期，请重新查询。",
                  valid_until: undefined,
                  choices: undefined,
                  proposal: undefined,
                }
              : m,
          ),
        ),
      Math.max(1, Math.min(...dates) * 1000 - Date.now() + 10),
    );
    return () => clearTimeout(id);
  }, [messages]);

  useLayoutEffect(() => {
    const el = list.current;
    if (!el) return;
    if (anchor.current !== null) {
      el.scrollTop = el.scrollHeight - anchor.current;
      anchor.current = null;
    } else if (stick.current) el.scrollTop = el.scrollHeight;
  }, [messages, live, pending]);
  useEffect(() => {
    if (cid) {
      const initial = takeFirst?.(cid);
      if (initial) {
        setAgent(!!initial.agent);
        setRag(!!initial.rag);
        setHybrid(!!initial.hybrid);
        void firstSend(initial);
      } else void sync();
    }
    return () => {
      life.current.abort();
      watching.current?.abort();
    };
  }, []);
  function lock(v: boolean) {
    locked.current = v;
    setBusy(v);
  }
  function remember(p: Pending) {
    sessionStorage.removeItem(key + ":start");
    sessionStorage.setItem(key, JSON.stringify(p));
  }
  function clear() {
    sessionStorage.removeItem(key);
    sessionStorage.removeItem(key + ":start");
    setPending(undefined);
  }
  // Only the original, in-memory action can reach this initial send.
  async function firstSend(message: Pending) {
    try {
      const history = await request<Page<Message>>(path, signal);
      if (signal.aborted) return;
      const saved = readPending();
      if (
        history.items.length ||
        !saved?.unsent ||
        saved.client_message_id !== message.client_message_id ||
        saved.key !== message.key
      ) {
        await sync();
        return;
      }
    } catch (e) {
      if (!signal.aborted) {
        warn(errorText(e) + "。消息尚未发送。");
        lock(false);
      }
      return;
    }
    await submit(message);
  }

  // All entry points here (including reload, status check and reconnect) are read-only.
  async function sync(ended = !!live && !active(live.status)) {
    if (signal.aborted) return;
    watching.current?.abort();
    const ctrl = new AbortController();
    watching.current = ctrl;
    lock(true);
    warn("");
    setLost(false);
    try {
      const page = await request<Page<Message>>(path, ctrl.signal);
      if (ctrl.signal.aborted) return;
      setMessages(page.items);
      setMore(page.next_cursor);
      const p = readPending();
      if (p) {
        const matches = (m: Message) =>
          m.role === "user" &&
          m.client_message_id === p.client_message_id &&
          (!p.acceptedRunId || m.run_id === p.acceptedRunId);
        const visible = page.items.some(matches);
        const found =
          visible ||
          (
            await request<Page<Message>>(
              path +
                "?client_message_id=" +
                encodeURIComponent(p.client_message_id),
              ctrl.signal,
            )
          ).items.some(matches);
        if (ctrl.signal.aborted) return;
        if (found) {
          if (sessionStorage.getItem(draftKey) === p.text) setDraft("");
          clear();
          if (!visible) return void sync();
        } else if (p.acceptedRunId) {
          warn("消息已受理，等待历史同步。");
          lock(false);
          return;
        } else {
          setPending(p);
          if (!p.paused || !sessionStorage.getItem(draftKey)) setDraft(p.text);
          warn(
            p.unsent
              ? "消息尚未发送，请确认后发送。"
              : p.paused
                ? uncertain
                : "受理结果未知，暂未查到记录，可重试原请求。",
          );
          lock(false);
          return;
        }
      }
      const run = page.items.find((m) => active(m.status));
      if (!run) {
        void refresh();
        paint(undefined);
        lock(false);
        return;
      }
      paint({
        id: run.run_id,
        status: run.status,
        channel: run.channel,
        rag_mode: run.rag_mode,
        partial_text: run.partial_text,
        output_message_id: null,
        usage: null,
        error: null,
        last_seq: 0,
      });
      const terminal = await follow(run.run_id, ctrl.signal, paint, setLost);
      if (ctrl.signal.aborted || !terminal) return;
      ended = true;
      paint(terminal);
      setLost(false);
      void refresh();
      const final = await request<Page<Message>>(path, ctrl.signal);
      if (ctrl.signal.aborted) return;
      setMessages(final.items);
      setMore(final.next_cursor);
      paint(undefined);
      setLost(false);
      lock(false);
      void refresh();
    } catch (e) {
      if (!ctrl.signal.aborted) {
        const saved = readPending();
        const hint = ended
          ? "运行已结束，历史同步失败。"
          : saved?.acceptedRunId
            ? "消息已受理，历史同步失败。"
            : saved?.unsent
              ? "消息尚未发送。"
              : saved
                ? "受理结果未知，请先核对原消息。"
                : "";
        warn(hint + errorText(e));
        setLost(false);
        lock(false);
      }
    }
  }
  async function submit(p: Pending, retrying = false) {
    if (signal.aborted || mode === "disabled" || (retrying && locked.current))
      return;
    if (
      p.rag &&
      (!option || p.rag.mode !== option.mode || p.rag.scope !== option.scope)
    ) {
      warn("百炼知识问答配置已变化，原请求不会自动发送。请先核对原消息。");
      lock(false);
      return;
    }
    lock(true);
    warn("");
    stick.current = true;
    try {
      if (!cid) {
        await create(p);
        return;
      }
      remember(p);
      setPending(p);
      setDraft("");
      const receipt = await request<{ run_id: string }>(path, signal, {
        csrf: user.csrf_token,
        key: p.key,
        scope: user.provider_scope,
        body: {
          text: p.text,
          client_message_id: p.client_message_id,
          ...(p.agent
            ? { mode: "agent", reply_to_run_id: p.reply_to_run_id }
            : p.rag
              ? { mode: "bailian", rag_scope: p.rag.scope }
              : p.hybrid
                ? { mode: "hybrid" }
                : p.knowledge
                  ? { mode: "knowledge" }
                  : {}),
        },
      });
      if (signal.aborted) return;
      const accepted = { ...p, acceptedRunId: receipt.run_id };
      remember(accepted);
      setPending(accepted);
      void refresh();
      await sync();
    } catch (e) {
      if (signal.aborted) return;
      if (
        !retrying &&
        e instanceof ApiError &&
        e.status < 500 &&
        e.status !== 408
      ) {
        clear();
        setAgent(!!p.agent);
        setRag(!!p.rag);
        setDraft(p.text);
        warn(errorText(e));
        lock(false);
        return;
      }
      if (cid) {
        await sync();
      } else {
        lock(false);
        setDraft(p.text);
        warn(errorText(e));
      }
    }
  }
  function send(
    text: string,
    useEvidence = knowledge,
    useRag = rag,
    useAgent = agent,
    useHybrid = hybrid,
  ) {
    if (
      locked.current ||
      (creating && !!cid) ||
      !text.trim() ||
      (pending && !pending.paused) ||
      live ||
      mode === "disabled"
    )
      return;
    if (
      pending?.paused &&
      !confirm(
        "原请求可能已成功。再次发送会创建新的运行，可能产生重复回答。继续吗？",
      )
    )
      return;
    if (
      useRag &&
      (!option ||
        (option.mode === "live" &&
          !confirm(
            "将向百炼发送虚构制度和本次问题，最多 3 次请求，可能产生费用。确认发送？",
          )))
    )
      return;
    void submit({
      ...(useAgent
        ? { agent: true }
        : useRag
          ? { rag: option }
          : useHybrid
            ? { hybrid: true }
            : useEvidence
              ? { knowledge: true }
              : {}),
      text: text.trim(),
      client_message_id: crypto.randomUUID(),
      key: crypto.randomUUID(),
    });
  }
  function again(text: string, channel?: string, useHybrid = false) {
    if (locked.current || pending || live || mode === "disabled") return;
    if (confirm("重新生成将再次发送这条消息并创建新的运行。继续吗？"))
      send(
        text,
        channel === "knowledge" && !useHybrid,
        false,
        channel === "agent",
        useHybrid,
      );
  }
  async function propose(m: Message, reason: string, key: string) {
    if (locked.current || pending || live || signal.aborted) return;
    lock(true);
    let notice = "";
    try {
      await request("/runs/" + m.run_id + "/proposals", signal, {
        csrf: user.csrf_token,
        key,
        body: { action: m.proposal, ...(reason ? { reason } : {}) },
      });
    } catch (e) {
      notice = errorText(e);
    }
    if (!signal.aborted) {
      await sync();
      if (notice && !signal.aborted) warn(notice);
    }
  }

  async function resume(m: Message, text?: string) {
    if (locked.current || pending || live || signal.aborted) return;
    if (text) {
      if (draft.trim()) {
        warn("请先保存或清空输入框中的草稿。");
        return;
      }
      setAgent(true);
      setRag(false);
      await submit({
        text,
        agent: true,
        reply_to_run_id: m.run_id,
        client_message_id: crypto.randomUUID(),
        key: crypto.randomUUID(),
      });
      return;
    }
    lock(true);
    try {
      await request("/runs/" + m.run_id + "/cancel", signal, {
        csrf: user.csrf_token,
        key: crypto.randomUUID(),
      });
    } catch (e) {
      if (!signal.aborted) warn(errorText(e));
    }
    if (!signal.aborted) await sync();
  }
  async function stop() {
    if (!live || !active(live.status)) return;
    watching.current?.abort();
    let cancelled = false;
    try {
      const result = await request<{ status: string }>(
        "/runs/" + live.id + "/cancel",
        signal,
        {
          csrf: user.csrf_token,
          key: crypto.randomUUID(),
        },
      );
      cancelled = result.status === "cancelled";
    } catch (e) {
      if (!signal.aborted && !(e instanceof ApiError && e.status === 409))
        warn(errorText(e));
    }
    if (!signal.aborted) {
      if (cancelled)
        paint((prev) =>
          prev?.id === live.id
            ? { ...prev, status: "cancelled", error: "cancelled" }
            : prev,
        );
      void sync(cancelled);
      void refresh();
    }
  }
  async function older() {
    setPaging(true);
    try {
      const p = await request<Page<Message>>(path + "?cursor=" + more, signal);
      if (signal.aborted) return;
      const el = list.current;
      if (el) anchor.current = el.scrollHeight - el.scrollTop;
      setMessages((old) => [...p.items, ...old]);
      setMore(p.next_cursor);
    } catch (e) {
      if (!signal.aborted) warn(errorText(e));
    } finally {
      if (!signal.aborted) setPaging(false);
    }
  }

  const welcome = !messages.length && !pending && !busy && !warning;
  const disabled =
    busy ||
    (!!creating && !!cid) ||
    !!live ||
    (!!pending && !pending.paused) ||
    mode === "disabled";
  return (
    <>
      <div
        className="scroll"
        ref={list}
        onScroll={(e) => {
          const el = e.currentTarget;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 75;
          setDown(!stick.current);
        }}
      >
        {welcome ? (
          <div className={local ? "welcome start" : "welcome"}>
            {local ? (
              <div className="greeting">
                <div>
                  <h1>
                    {greeting()}，
                    {user.name.length > 2 ? user.name.slice(1) : user.name}
                  </h1>
                  <p>我是企知助手。查制度、排查故障，或跟进你的申请。</p>
                </div>
                <Desk />
              </div>
            ) : (
              <>
                <div className="mark">
                  <Brand large />
                </div>
                <h1>
                  {greeting()}，
                  {user.name.length > 2 ? user.name.slice(1) : user.name}
                </h1>
                <p>
                  {agent
                    ? "试试问「内网连不上」「我的换机申请有哪些？」或「我的电脑可以换吗？」。模拟提议，只读查询。"
                    : rag
                      ? "只核对已发布的虚构换机制度。试试问「电脑用了三年就一定能换吗？」"
                      : mode === "mock"
                        ? "我是企知助手，试试用模拟对话完成一项日常工作。"
                        : "我是企知助手，今天有什么可以帮你？"}
                </p>
              </>
            )}
            {local && (
              <>
                <div className="quick-title">
                  <strong>常用任务</strong>
                  <small>
                    {draft ? "请先处理当前草稿" : "选择问题后，可编辑再发送"}
                  </small>
                </div>
                <div className="quick">
                  {shortcuts.map(([name, text, Icon], i) => {
                    const sample =
                      i === 2 && user.user_ref !== "lin"
                        ? "我名下有哪些设备？"
                        : text;
                    return (
                      <button
                        key={name}
                        disabled={disabled || !!draft}
                        onClick={() => {
                          setKnowledge(i === 0);
                          setAgent(i !== 0);
                          setRag(false);
                          setHybrid(false);
                          setDraft(sample);
                          document
                            .querySelector<HTMLTextAreaElement>(
                              ".composer textarea",
                            )
                            ?.focus();
                        }}
                      >
                        <span className="tile">
                          <Icon />
                        </span>
                        <b>{sample === text ? name : "查询本人设备"}</b>
                        <small>{sample}</small>
                        <ArrowRight />
                      </button>
                    );
                  })}
                </div>
              </>
            )}
            {!rag && !agent && !knowledge && !hybrid && (
              <div className="examples">
                {local && <small>快速发送</small>}
                {examples.map(([label, text, Icon]) => (
                  <button
                    disabled={disabled || !!draft}
                    key={label}
                    onClick={() => {
                      if (!draft) send(text);
                    }}
                  >
                    <span className="tile">
                      <Icon />
                    </span>
                    {label}
                    <ArrowUpRight />
                  </button>
                ))}
              </div>
            )}
          </div>
        ) : (
          <div className="thread">
            {more && (
              <button className="earlier" disabled={paging} onClick={older}>
                查看更早消息
              </button>
            )}
            {messages.map((m, i) => {
              if (m.role === "assistant") {
                if (m.confirmation_id)
                  return (
                    <DecisionCard
                      key={m.id}
                      id={m.confirmation_id}
                      run={m.run_id}
                      user={user}
                      refresh={() => {
                        if (!signal.aborted && !locked.current) void sync();
                      }}
                    />
                  );
                const q = messages[i - 1];
                return (
                  <Answer
                    key={m.id}
                    text={m.text}
                    tool={m.tool}
                    propose={(reason, key) => void propose(m, reason, key)}
                    task={m.steps ? m : undefined}
                    disabled={
                      busy || !!live || !!pending || mode === "disabled"
                    }
                    resume={(text) => void resume(m, text)}
                    mode={m.provider_mode}
                    channel={m.channel}
                    hybrid={m.hybrid}
                    retrievalStrategy={m.retrieval_strategy}
                    ragMode={m.rag_mode}
                    citations={m.citations}
                    deny={() =>
                      setMessages((old) =>
                        old.map((x) =>
                          x.id === m.id
                            ? {
                                ...x,
                                citations: [],
                                text: "这条回答的依据当前不可用。请重新核对权限和有效制度。",
                              }
                            : x,
                        ),
                      )
                    }
                    again={async () => {
                      if (q) {
                        again(q.text, m.channel, !!m.hybrid);
                        return;
                      }
                      if (more) {
                        try {
                          const previous = await request<Page<Message>>(
                            path + "?limit=1&cursor=" + more,
                            signal,
                          );
                          if (previous.items[0]?.run_id === m.run_id)
                            again(
                              previous.items[0].text,
                              m.channel,
                              !!m.hybrid,
                            );
                        } catch (e) {
                          warn(errorText(e));
                        }
                      }
                    }}
                  />
                );
              }
              return (
                <div key={m.id}>
                  {m.channel === "agent" && (
                    <small className="rag-tag">Agent · 本人查询</small>
                  )}
                  {m.rag_mode && (
                    <small className="rag-tag">
                      百炼知识问答 ·{" "}
                      {m.rag_mode === "simulation" ? "模拟" : "真实服务"}
                    </small>
                  )}
                  <div className="question">{m.text}</div>
                  {!m.confirmation_id &&
                    !active(m.status) &&
                    m.status !== "waiting_input" &&
                    m.status !== "completed" && (
                      <article>
                        <div className="by">
                          <Brand />
                          企知助手
                        </div>
                        <div className="prose">
                          <Markdown
                            skipHtml
                            disallowedElements={["img", "a"]}
                            unwrapDisallowed
                          >
                            {m.partial_text}
                          </Markdown>
                        </div>
                        <div className="failed">
                          {incompleteText(m)}
                          {m.request_id && (
                            <small className="failure-id">
                              请求 ID · {m.request_id}
                            </small>
                          )}
                          {!m.rag_mode && (
                            <button
                              disabled={disabled}
                              onClick={() =>
                                again(m.text, m.channel, !!m.hybrid)
                              }
                            >
                              <RefreshCw />
                              重新生成
                            </button>
                          )}
                        </div>
                      </article>
                    )}
                </div>
              );
            })}
            {pending &&
              !messages.some(
                (m) => m.client_message_id === pending.client_message_id,
              ) && <div className="question">{pending.text}</div>}
            {live ? (
              <article>
                <div className="by">
                  <Brand />
                  企知助手{" "}
                  <small>
                    {!generating
                      ? live.status === "completed"
                        ? "已完成，等待同步"
                        : "运行已结束，等待同步"
                      : lost
                        ? "正在重新连接"
                        : live.channel === "agent"
                          ? (live.progress ?? "正在核对本人记录")
                          : live.channel === "knowledge"
                            ? "正在核对制度依据"
                            : "正在生成"}
                  </small>
                </div>
                <div
                  className={generating ? "prose generating" : "prose"}
                  data-testid="stream"
                >
                  <Markdown
                    skipHtml
                    disallowedElements={["img", "a"]}
                    unwrapDisallowed
                  >
                    {live.partial_text}
                  </Markdown>
                </div>
                {!generating &&
                  live.status !== "waiting_input" &&
                  live.status !== "completed" && (
                    <div className="failed">{incompleteText(live)}</div>
                  )}
              </article>
            ) : (
              busy && <LoaderCircle className="spin" />
            )}
          </div>
        )}
      </div>
      <div className="bottom">
        {down && (
          <button
            aria-label="返回最新消息"
            className="latest"
            onClick={() => {
              const el = list.current;
              if (el) el.scrollTop = el.scrollHeight;
            }}
          >
            <ArrowDown />
          </button>
        )}
        {warning && (
          <div className="notice" role="alert">
            {warning}
            {cid && (
              <button disabled={busy} onClick={() => void sync()}>
                {pending ? "核对原消息" : "重新连接"}
              </button>
            )}
            {pending && !pending.acceptedRunId && (
              <>
                <button
                  disabled={busy || mode === "disabled"}
                  onClick={() => {
                    if (locked.current) return;
                    if (
                      pending.rag?.mode === "live" &&
                      !confirm(
                        "仅重试原标识。若原请求未受理，将向百炼发送虚构制度和问题，可能产生费用。确认发送？",
                      )
                    )
                      return;
                    void submit(
                      { ...pending, paused: false, unsent: false },
                      !pending.unsent,
                    );
                  }}
                >
                  {pending.unsent ? "发送原消息" : "重试原请求"}
                </button>
                {!pending.paused && (
                  <button
                    disabled={busy}
                    onClick={() => {
                      if (pending.unsent) {
                        clear();
                        setAgent(!!pending.agent);
                        setKnowledge(!!pending.knowledge);
                        setHybrid(!!pending.hybrid);
                        setRag(!!pending.rag && !!option);
                        setDraft(pending.text);
                        warn("");
                        return;
                      }
                      const paused = { ...pending, paused: true };
                      remember(paused);
                      setPending(paused);
                      setDraft(pending.text);
                      warn(uncertain);
                    }}
                  >
                    {pending.unsent ? "返回编辑" : "放弃重试"}
                  </button>
                )}
              </>
            )}
          </div>
        )}
        {mode === "disabled" && (
          <div className="notice">模型未配置，请检查后端设置。</div>
        )}
        <MessageComposer
          agent={agent}
          toggleAgent={
            mode === "mock"
              ? () => {
                  setKnowledge(false);
                  setRag(false);
                  setHybrid(false);
                  setAgent((v) => !v);
                }
              : undefined
          }
          knowledge={knowledge}
          toggle={
            mode === "mock"
              ? () => {
                  setAgent(false);
                  setRag(false);
                  setHybrid(false);
                  setKnowledge((v) => !v);
                }
              : undefined
          }
          hybrid={hybrid}
          toggleHybrid={
            user.hybrid_search
              ? () => {
                  setAgent(false);
                  setRag(false);
                  setKnowledge(false);
                  setHybrid((v) => !v);
                }
              : undefined
          }
          hybridLabel={user.hybrid_search?.strategy}
          ragLabel={option ? label : undefined}
          ragSelected={rag}
          toggleRag={() => {
            setAgent(false);
            setKnowledge(false);
            setHybrid(false);
            setRag((v) => !v);
          }}
          draft={draft}
          setDraft={setDraft}
          disabled={disabled}
          readOnly={(!!pending && !pending.paused) || (!cid && busy)}
          live={generating}
          stop={stop}
          send={send}
        />
        <footer>
          {agent
            ? "Agent · 模拟工具提议 · 本地只读查询"
            : hybrid
              ? `${user.hybrid_search?.label ?? "离线混合检索"} · ${user.hybrid_search?.strategy ?? "离线"}`
              : option?.mode === "live" && !rag
                ? "普通对话模拟 · 百炼知识问答需另行确认"
                : rag && option
                  ? option.mode === "simulation"
                    ? "仅查虚构换机制度 · 模拟传输，不外发"
                    : "将向百炼发送虚构换机制度和问题 · 可能计费"
                  : mode === "mock"
                    ? "当前为离线模拟，回答仅供演示。"
                    : "请核对重要信息，仅使用虚构数据。"}
        </footer>
      </div>
    </>
  );
}
