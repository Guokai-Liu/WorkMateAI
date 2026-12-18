import { useState, useEffect, useRef } from "react";
import {
  PanelLeft,
  SquarePen,
  Activity,
  ListFilter,
  ScanSearch,
  Route,
  Inbox,
  Search,
  ChevronDown,
  Check,
  UserRound,
  LogOut,
  X,
  MessagesSquare,
  LoaderCircle,
  Info,
} from "lucide-react";
import { Mode } from "./Mode";
import { Brand } from "./Brand";
import { Business } from "./Business";
import { Tickets } from "./Tickets";
import { Devices } from "./Devices";
import { Chat } from "./Chat";
import { Library } from "./Library";
import {
  request,
  workspaceKey,
  errorText,
  ApiError,
  type Employee,
  type Pending,
  type Conversation,
  type Page,
} from "./api";

// The historical A7 isolated build deliberately omits extensions.
const Policy = import.meta.glob<{
  default: React.ComponentType<{ user: Employee; cid: string }>;
}>("./Policy.tsx", { eager: true })["./Policy.tsx"]?.default;
const PolicyAgent = import.meta.glob<{
  default: React.ComponentType<{ user: Employee; cid: string }>;
}>("./PolicyAgent.tsx", { eager: true })["./PolicyAgent.tsx"]?.default;

const staff = [
  ["lin", "林知夏"],
  ["chen", "陈屿"],
];
const managers = [
  ["it_north", "北区 IT"],
  ["it_south", "南区 IT"],
];
const channel = new BroadcastChannel("wm-demo");
function clearPrivate(switching = false) {
  for (const k of Object.keys(sessionStorage)) {
    // Only scoped pending messages survive an explicit employee switch.
    // Logout and expiry still discard all workspace data.
    if (switching && /^wm:[^:]+:(mock|real):[^:]+:pending:[^:]+$/.test(k))
      continue;
    if (k.startsWith("wm:")) sessionStorage.removeItem(k);
  }
}
function validateScope(user: Employee, mode: string) {
  // A V0.1 demo may still serve its old Mock API during a UI refresh.
  if (!user.provider_scope && mode === "mock") return;
  if (user.provider_scope?.split(":")[0] !== mode)
    throw new ApiError(409, "MODE_CHANGED");
}
export function App() {
  const [user, setUser] = useState<Employee>();
  const [mode, setMode] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const busy = useRef(false);
  const session = useRef(new AbortController());
  async function identify(alias?: string) {
    if (busy.current) return;
    const { signal } = session.current;
    if (signal.aborted) return;
    busy.current = true;
    setLoading(true);
    setError("");
    try {
      const health = await request<{ provider_mode: string }>(
        "/health",
        signal,
      );
      if (signal.aborted) return;
      setMode(health.provider_mode);
      const result = await request<Employee>(
        alias ? "/demo/sessions" : "/demo/sessions/current",
        signal,
        {
          csrf: user?.csrf_token,
          body: alias ? { fixture_alias: alias } : undefined,
          logout: !alias,
        },
      );
      if (signal.aborted) return;
      if (result) validateScope(result, health.provider_mode);
      clearPrivate(!!user && !!result);
      channel.postMessage("changed");
      setUser(result);
    } catch (e) {
      if (!signal.aborted) setError(errorText(e));
    } finally {
      busy.current = false;
      if (!signal.aborted) setLoading(false);
    }
  }
  useEffect(() => {
    const { signal } = session.current;
    const expire = () => {
      session.current.abort();
      clearPrivate();
      setUser(undefined);
      setLoading(false);
      setError("身份已变更或过期，请刷新页面。");
    };
    channel.onmessage = expire;
    window.addEventListener("wm-expired", expire);
    async function init() {
      try {
        const health = await request<{ provider_mode: string }>(
          "/health",
          signal,
        );
        if (signal.aborted) return;
        const employee = await request<Employee>("/me", signal);
        if (signal.aborted) return;
        validateScope(employee, health.provider_mode);
        setMode(health.provider_mode);
        setUser(employee);
      } catch (e) {
        if (signal.aborted) return;
        if (
          e instanceof ApiError &&
          e.status === 401 &&
          !sessionStorage.getItem("wm:logout")
        )
          return identify("lin");
        if (!(e instanceof ApiError && e.status === 401))
          setError(errorText(e));
      } finally {
        if (!busy.current && !signal.aborted) setLoading(false);
      }
    }
    void init();
    return () => {
      session.current.abort();
      channel.onmessage = null;
      window.removeEventListener("wm-expired", expire);
    };
  }, []);
  if (loading)
    return (
      <main className="splash">
        <LoaderCircle className="spin" />
        正在连接企知助手
      </main>
    );
  if (error)
    return (
      <main className="splash">
        {error}
        <button onClick={() => location.reload()}>刷新页面</button>
      </main>
    );
  if (!user)
    return (
      <main className="splash">
        <Brand />
        选择演示身份
        {(mode === "mock" || mode === "disabled"
          ? [
              ...staff,
              ["zhou", "周遥"],
              ...managers,
              ...(mode === "mock" ? [["engineer", "AI 工程"]] : []),
            ]
          : staff
        ).map(([id, name]) => (
          <button key={id} onClick={() => identify(id)}>
            {name}
          </button>
        ))}
      </main>
    );
  if (user.role === "engineer")
    return <Engineering key={user.csrf_token} user={user} change={identify} />;
  if (user.role === "it")
    return (
      <Library
        key={workspaceKey(user, mode)}
        user={user}
        change={(alias) => void identify(alias)}
      />
    );
  return (
    <Workspace
      key={workspaceKey(user, mode)}
      user={user}
      mode={mode}
      change={async (alias) => {
        await identify(alias);
        if (!alias) sessionStorage.setItem("wm:logout", "1");
      }}
    />
  );
}

function group(date: string) {
  const now = new Date(),
    d = new Date(date);
  now.setHours(0, 0, 0, 0);
  if (d >= now) return "今天";
  now.setDate(now.getDate() - 1);
  return d >= now ? "昨天" : "更早";
}

function Workspace({
  user,
  mode,
  change,
}: {
  user: Employee;
  mode: string;
  change: (id?: string) => void;
}) {
  const [items, setItems] = useState<Conversation[]>([]);
  const scope = workspaceKey(user, mode);
  const saved = scope + "current";
  const [cid, select] = useState(sessionStorage.getItem(saved) || "");
  const [query, search] = useState("");
  const [menu, toggleMenu] = useState(false);
  const [collapsed, toggle] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [info, setInfo] = useState(false);
  const serial = useRef(0);
  const listing = useRef<AbortController | null>(null);
  // The one-shot user intent lives only across the current create -> open.
  // Persisted draft data can be restored, but cannot authorize a POST.
  const firstSend = useRef<{ id: string; message: Pending } | null>(null);
  function takeFirst(id: string) {
    if (firstSend.current?.id !== id) return;
    const message = firstSend.current.message;
    firstSend.current = null;
    return message;
  }
  const creatingRef = useRef<{
    task: Promise<string>;
    ctrl: AbortController;
    seed?: Pending;
  } | null>(null);
  const me = useRef<HTMLDivElement>(null);
  async function refresh() {
    const current = ++serial.current;
    listing.current?.abort();
    const ctrl = new AbortController();
    listing.current = ctrl;
    try {
      let path = "/conversations?limit=100";
      const rows: Conversation[] = [];
      while (path) {
        const p: Page<Conversation> = await request(path, ctrl.signal);
        if (current !== serial.current) return;
        rows.push(...p.items);
        path = p.next_cursor
          ? "/conversations?limit=100&cursor=" + p.next_cursor
          : "";
      }
      setItems(rows);
      setError("");
    } catch (e) {
      if (current === serial.current) setError(errorText(e));
    }
  }
  const background = items.some(
    (item) => item.id !== cid && !!item.active_run_id,
  );
  useEffect(() => {
    if (!background) return;
    let closed = false;
    const poll = async () => {
      await refresh();
      if (!closed) timer = window.setTimeout(poll, 3000);
    };
    let timer = window.setTimeout(poll, 3000);
    return () => {
      closed = true;
      window.clearTimeout(timer);
    };
  }, [background]);
  useEffect(() => {
    void refresh();
    function outside(e: PointerEvent) {
      if (!me.current?.contains(e.target as Node)) toggleMenu(false);
    }
    function key(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setInfo(false);
        toggleMenu(false);
        toggle(false);
      }
    }
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", key);
    return () => {
      ++serial.current;
      listing.current?.abort();
      creatingRef.current?.ctrl.abort();
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", key);
    };
  }, []);
  function open(id: string, seed?: Pending) {
    firstSend.current = seed ? { id, message: seed } : null;
    if (creatingRef.current) {
      creatingRef.current.ctrl.abort();
      creatingRef.current = null;
      setCreating(false);
      sessionStorage.removeItem(saved + ":create");
    }
    select(id);
    sessionStorage.setItem(saved, id);
    search("");
    toggleMenu(false);
    if (matchMedia("(max-width: 760px)").matches) toggle(false);
  }
  function create(seed?: Pending) {
    if (creatingRef.current) {
      if (seed) creatingRef.current.seed ??= seed;
      return creatingRef.current.task;
    }
    const ctrl = new AbortController();
    const key = saved + ":create";
    const nonce = sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key, nonce);
    setCreating(true);
    const task = request<Conversation>("/conversations", ctrl.signal, {
      csrf: user.csrf_token,
      body: {},
      key: nonce,
    })
      .then((c) => {
        if (ctrl.signal.aborted) throw ctrl.signal.reason;
        sessionStorage.removeItem(key);
        const submit = creatingRef.current?.seed;
        creatingRef.current = null;
        const home = scope + "draft:";
        const unsent = sessionStorage.getItem(home);
        if (!submit && !cid && unsent)
          sessionStorage.setItem(home + c.id, unsent);
        if (submit) {
          sessionStorage.setItem(
            scope + "pending:" + c.id,
            JSON.stringify({ ...submit, unsent: true }),
          );
          sessionStorage.setItem(home + c.id, submit.text);
        }
        if (!cid) {
          const intentKey = scope + "draft-mode:";
          const intent = sessionStorage.getItem(intentKey);
          if (
            !submit &&
            unsent &&
            mode === "mock" &&
            !user.rag &&
            (intent === "agent" || intent === "knowledge")
          )
            sessionStorage.setItem(intentKey + c.id, intent);
          sessionStorage.removeItem(intentKey);
          sessionStorage.removeItem(home);
        }
        open(c.id, submit);
        void refresh();
        return c.id;
      })
      .catch((e) => {
        if (!ctrl.signal.aborted) setError(errorText(e));
        throw e;
      })
      .finally(() => {
        if (!ctrl.signal.aborted) {
          creatingRef.current = null;
          setCreating(false);
        }
      });
    creatingRef.current = { task, seed, ctrl };
    return task;
  }
  const current = items.find((i) => i.id === cid);
  const [failedOnly, setFailedOnly] = useState(false);
  const visible = items.filter(
    (i) =>
      (!failedOnly || i.has_failure) &&
      i.title.toLowerCase().includes(query.trim().toLowerCase()),
  );
  return (
    <div className={"shell " + (collapsed ? "toggled" : "")}>
      {collapsed && (
        <button
          className="scrim"
          onClick={() => toggle(false)}
          aria-label="关闭侧栏"
        />
      )}
      <aside>
        <div className="wordmark">
          <Brand />
          WorkMate <b>AI</b>
          <button aria-label="收起侧栏" onClick={() => toggle(!collapsed)}>
            <PanelLeft />
          </button>
        </div>
        <button
          className="new"
          disabled={creating}
          onClick={() => void create().catch(() => {})}
        >
          <SquarePen />
          新建对话
        </button>
        <label className="search">
          <Search />
          <input
            type="search"
            aria-label="搜索对话"
            placeholder="搜索对话"
            value={query}
            onChange={(e) => search(e.target.value)}
          />
        </label>
        {mode === "mock" &&
          (failedOnly || items.some((i) => i.has_failure)) && (
            <button
              aria-pressed={failedOnly}
              onClick={() => setFailedOnly(!failedOnly)}
            >
              {failedOnly ? "显示全部对话" : "仅看失败或中断"}
            </button>
          )}
        <nav>
          {["今天", "昨天", "更早"].map((g) => {
            const rows = visible.filter((c) => group(c.updated_at) === g);
            return (
              rows.length > 0 && (
                <section key={g}>
                  <h3>{g}</h3>
                  {rows.map((c) => (
                    <button
                      key={c.id}
                      className={c.id === cid ? "chosen" : ""}
                      onClick={() => open(c.id)}
                    >
                      <MessagesSquare />
                      <span>{c.title}</span>
                      {c.active_run_id && <i />}
                    </button>
                  ))}
                </section>
              )
            );
          })}
          {!visible.length && (
            <div className="empty-list">
              {query
                ? "没有找到相关对话"
                : "发送第一条消息后，可在这里找回对话"}
            </div>
          )}
        </nav>
        <div className="account" ref={me}>
          {menu && (
            <div className="menu">
              <small>切换演示身份</small>
              {(mode === "mock" || mode === "disabled"
                ? [
                    ...staff,
                    ["zhou", "周遥"],
                    ...managers,
                    ...(mode === "mock" ? [["engineer", "AI 工程"]] : []),
                  ]
                : staff
              ).map(([id, name]) => (
                <button
                  key={id}
                  onClick={() =>
                    id === user.user_ref ? toggleMenu(false) : change(id)
                  }
                >
                  <UserRound />
                  {name}
                  {user.user_ref === id && <Check />}
                </button>
              ))}
              <button onClick={() => change()}>
                <LogOut />
                退出演示
              </button>
            </div>
          )}
          <button
            className="profile"
            aria-label="切换演示身份"
            aria-expanded={menu}
            onClick={() => toggleMenu(!menu)}
          >
            <span className="avatar">{user.name[0]}</span>
            <span>
              {user.name}
              <small>演示员工</small>
            </span>
            <ChevronDown />
          </button>
        </div>
      </aside>
      <main>
        <header>
          <button
            className="expand"
            aria-label="展开侧栏"
            onClick={() => toggle(!collapsed)}
          >
            <PanelLeft />
          </button>
          <strong title={current?.title}>
            {current?.title || "员工工作台"}
          </strong>
          {mode !== "real" && (
            <div className="personal-links">
              <Devices csrf={user.csrf_token} />
              {(mode === "mock" || mode === "disabled") &&
                user.rag?.mode !== "live" && (
                  <>
                    <Tickets key={user.csrf_token} user={user} />
                    <Business user={user} />
                  </>
                )}
            </div>
          )}
          {user.rag?.mode === "live" ? (
            <span className="mode">普通对话模拟 · 百炼需确认</span>
          ) : (
            <Mode value={mode} modelLabel={user.model_label} />
          )}
          <button
            title="关于企知助手"
            aria-label="关于企知助手"
            onClick={() => setInfo(!info)}
          >
            <Info />
          </button>
          {info && (
            <div className="about">
              <button aria-label="关闭说明" onClick={() => setInfo(false)}>
                <X />
              </button>
              <b>
                企知助手 ·{" "}
                {user.policy_agent
                  ? "V1.3 制度分析助手（离线模拟）"
                  : user.hybrid_search
                    ? "V1.2 混合检索"
                    : user.policy_extraction
                      ? "V1.1 制度抽取"
                      : "V1.0 离线版"}
              </b>
              <p>
                {mode === "mock"
                  ? user.rag?.mode === "live"
                    ? "普通对话为模拟，百炼知识问答单独确认后外发。"
                    : "当前使用离线脚本模拟多轮对话，不调用真实模型。"
                  : "使用后端指定的服务配置。"}
                仅限虚构演示数据。会话保存在本机，切换演示身份无需密码。
              </p>
            </div>
          )}
        </header>
        {error && (
          <button className="notice" onClick={refresh}>
            {error} · 重试
          </button>
        )}
        {Policy &&
          user.policy_extraction &&
          mode === "mock" &&
          !user.rag &&
          (cid ? (
            <Policy key={user.csrf_token + cid} user={user} cid={cid} />
          ) : (
            <button
              className="notice"
              disabled={creating}
              onClick={() => void create().catch(() => {})}
            >
              新建对话以提取换机制度条件
            </button>
          ))}
        {PolicyAgent &&
          user.policy_agent &&
          mode === "mock" &&
          !user.rag &&
          (cid ? (
            <PolicyAgent key={user.csrf_token + cid} user={user} cid={cid} />
          ) : (
            <button
              className="notice"
              disabled={creating}
              onClick={() => void create().catch(() => {})}
            >
              新建对话以使用制度分析助手
            </button>
          ))}
        <Chat
          key={cid}
          user={user}
          cid={cid}
          mode={mode}
          creating={creating}
          takeFirst={takeFirst}
          create={create}
          refresh={refresh}
        />
      </main>
    </div>
  );
}

type TokenStats = Record<
  "prompt_tokens" | "completion_tokens" | "total_tokens",
  number | null
>;
type RunItem = {
  run_ref: string;
  request_id: string;
  status: string;
  channel: string;
  created_at: number;
  duration_ms: number | null;
  attempts: number;
  model_calls: number | null;
  usage: TokenStats;
  error_code: string | null;
};
type RunList = { items: RunItem[]; next_cursor: string | null };
type RunTrace = RunItem & {
  spans: {
    stage: string;
    outcome: string;
    duration_ms: number | null;
    usage?: TokenStats | null;
  }[];
  tools: {
    step: number;
    name: string;
    status: string;
    duration_ms: number | null;
    error_code?: string;
  }[];
  links: { operation: string; ref: string }[];
  retrieval_refs: string[];
};
type Rankings = {
  latency_ms: number;
  rankings: {
    profile: string;
    reason: string | null;
    hits: { ref: string; score: number; neighbor: boolean }[];
  }[];
};
const labels: Record<string, string> = {
  chat: "普通聊天",
  knowledge: "知识问答",
  agent: "助手工具",
  confirmation: "人工确认",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
  running: "执行中",
  queued: "排队中",
  waiting_input: "等待补充",
  waiting_confirmation: "待确认",
  embedding_documents: "文档向量",
  embedding_question: "问题向量",
  preflight: "调用准备",
  generation: "生成",
  verification: "引用校验",
  retrieval: "知识检索",
  run: "运行",
  ok: "成功",
  stop: "完成",
  propose: "发卡",
  decision: "员工决定",
  approval: "审批",
  related: "关联运行",
};
const duration = (value: number | null) =>
  value === null ? "耗时未知" : value + " ms";
function Engineering({
  user,
  change,
}: {
  user: Employee;
  change: (alias?: string) => void;
}) {
  const [list, setList] = useState<RunList>();
  const [detail, setDetail] = useState<RunTrace>();
  const [preview, setPreview] = useState<Rankings>();
  const [tab, setTab] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState("policy");
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("failed");
  const [key, setKey] = useState("request_id");
  const [range, setRange] = useState(0);
  const [errorCode, setErrorCode] = useState("");
  const [last, setLast] = useState("");
  const current = useRef<AbortController | null>(null);
  async function load<T>(path: string, accept: (r: T) => void, body?: unknown) {
    current.current?.abort();
    const ctrl = (current.current = new AbortController());
    setError("");
    setBusy(true);
    setDetail(undefined);
    setPreview(undefined);
    try {
      const result = await request<T>("/engineering" + path, ctrl.signal, {
        read: !body,
        body,
        csrf: user.csrf_token,
      });
      if (!ctrl.signal.aborted) accept(result);
    } catch {
      if (!ctrl.signal.aborted) {
        setList(undefined);
        setError("暂时无法读取。请检查权限或重新查询。");
      }
    } finally {
      if (!ctrl.signal.aborted) setBusy(false);
    }
  }
  function search(path?: string) {
    setList(undefined);
    const params = new URLSearchParams();
    if (query.trim()) params.set(key, query.trim());
    if (range) {
      const now = Math.ceil(Date.now() / 1000);
      params.set("from", String(now - range));
      params.set("to", String(now));
    }
    if (errorCode) params.set("error_code", errorCode);
    if (status) params.set("status", status);
    const target = path ?? "/runs?" + params;
    setLast(target.split("&cursor=")[0]);
    void load<RunList>(target, setList);
  }
  function inspect(id: string) {
    void load<RunTrace>("/runs/" + id + "/trace", setDetail);
  }
  function rank(id: string) {
    setSelected(id);
    void load<Rankings>("/retrieval-preview", setPreview, {
      dev_case_id: id,
      profile_ids: ["top1", "top3"],
    });
  }
  useEffect(() => {
    search();
    return () => current.current?.abort();
  }, []);
  return (
    <main className="ops">
      <div className="work-rail">
        <div className="wordmark">
          <Brand />
          WorkMate <b>AI</b>
        </div>
        <small>AI 工程空间</small>
        <button
          aria-pressed={!tab}
          onClick={() => {
            setTab(false);
            search();
          }}
        >
          <Activity />
          运行列表
        </button>
        <button
          aria-pressed={tab}
          onClick={() => {
            setTab(true);
            setList(undefined);
            rank(selected);
          }}
        >
          <ScanSearch />
          检索预览
        </button>
        <div className="switcher">
          <small>切换演示身份</small>
          <button onClick={() => change("lin")}>切换至林知夏</button>
          <button onClick={() => change()}>退出演示</button>
        </div>
      </div>
      <div className="work-area">
        <div className="space-top">
          <strong>工程工作台</strong>
          <span>AI 工程 · 北区</span>
          <b>离线模拟</b>
        </div>
        <div className="ops-wrap">
          <div className="work-title">
            <h1>{tab ? "检索预览" : "运行诊断"}</h1>
            <p>
              {tab
                ? "在授权开发样例中对照命中次序和补邻。"
                : "默认查看失败运行。按请求号定位步骤，仅显示北区脱敏记录。"}
            </p>
          </div>
          {tab ? (
            <div className="ops-bar">
              <label>
                开发样例{" "}
                <select value={selected} onChange={(e) => rank(e.target.value)}>
                  <option value="policy">换机制度</option>
                  <option value="intranet">内网故障</option>
                </select>
              </label>
              <button onClick={() => rank(selected)}>重新比较</button>
            </div>
          ) : (
            <form
              className="ops-bar"
              onSubmit={(e) => {
                e.preventDefault();
                search();
              }}
            >
              <select
                aria-label="定位方式"
                value={key}
                onChange={(e) => setKey(e.target.value)}
              >
                <option value="request_id">请求号</option>
                <option value="run_ref">运行号</option>
              </select>
              <input
                aria-label={key === "request_id" ? "请求 ID" : "运行 ID"}
                pattern="[0-9a-f]{32}"
                placeholder={
                  key === "request_id"
                    ? "输入完整 X-Request-ID"
                    : "输入完整运行 ID"
                }
                value={query}
                onChange={(e) => setQuery(e.target.value.trim())}
              />
              <select
                aria-label="运行状态"
                value={status}
                onChange={(e) => setStatus(e.target.value)}
              >
                <option value="">所有状态</option>
                {[
                  "failed",
                  "completed",
                  "cancelled",
                  "interrupted",
                  "running",
                  "queued",
                  "waiting_input",
                  "waiting_confirmation",
                ].map((key) => (
                  <option key={key} value={key}>
                    {labels[key]}
                  </option>
                ))}
              </select>
              <select
                aria-label="时间范围"
                value={range}
                onChange={(e) => setRange(Number(e.target.value))}
              >
                <option value="0">全部时间</option>
                <option value="3600">最近一小时</option>
                <option value="86400">最近一天</option>
                <option value="604800">最近七天</option>
              </select>
              <select
                aria-label="错误类别"
                value={errorCode}
                onChange={(e) => setErrorCode(e.target.value)}
              >
                <option value="">全部类别</option>
                {[
                  "server",
                  "rate_limit",
                  "timeout",
                  "protocol",
                  "agent_expired",
                  "rag_rejected",
                  "other",
                ].map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
              <button className="ops-primary">
                <Search size={16} />
                查询
              </button>
            </form>
          )}
          {busy && <p role="status">正在读取…</p>}
          {error && (
            <p role="alert">
              {error}
              <button onClick={() => (tab ? rank(selected) : search())}>
                <Activity />
                重新读取
              </button>
            </p>
          )}
          {preview && (
            <>
              <p>
                对照耗时 {duration(preview.latency_ms)} ·
                分数仅供排序参考，补邻单独标记
              </p>
              <div className="ops-grid">
                {preview.rankings.map((r) => (
                  <article key={r.profile}>
                    <h3>{r.profile === "top1" ? "Top 1" : "Top 3"}</h3>
                    {!r.hits.length && <p>没有可用片段</p>}
                    {r.hits.map((h, i) => (
                      <div className="ops-line" key={i}>
                        <code>{h.ref}</code>
                        <span>{h.neighbor ? "补邻" : "命中"}</span>
                        <b>{h.score.toFixed(4)}</b>
                      </div>
                    ))}
                  </article>
                ))}
              </div>
            </>
          )}
          {list && (
            <div className="ops-grid">
              <article>
                <h3>
                  <ListFilter />
                  最近运行<small>本页 {list.items.length} 条</small>
                </h3>
                {!list.items.length && (
                  <div className="ops-empty">
                    <Inbox />
                    <p>没有匹配的运行记录</p>
                    <button
                      onClick={() => {
                        setQuery("");
                        setErrorCode("");
                        setStatus("");
                        setRange(0);
                        search("/runs?");
                      }}
                    >
                      查看全部状态
                    </button>
                  </div>
                )}
                {list.items.map((r) => (
                  <button
                    className="ops-row"
                    aria-pressed={detail?.run_ref === r.run_ref}
                    key={r.run_ref}
                    onClick={() => inspect(r.run_ref)}
                  >
                    <span>
                      {labels[r.channel]} ·{" "}
                      {new Date(1000 * r.created_at).toLocaleString("zh-CN")}
                    </span>
                    <b className={r.error_code ? "ops-bad" : ""}>
                      {labels[r.status] ?? r.status} {r.error_code}
                    </b>
                    <code>{r.request_id}</code>
                  </button>
                ))}
                {list.next_cursor && (
                  <button
                    onClick={() => search(last + "&cursor=" + list.next_cursor)}
                  >
                    下一页
                  </button>
                )}
              </article>
              <article>
                <h3>
                  <Route />
                  执行轨迹
                </h3>
                {!detail && !busy && (
                  <div className="ops-empty">
                    <Route />
                    <p>选择一条运行，查看步骤与用量</p>
                  </div>
                )}
                {detail && (
                  <>
                    <p>运行 ID</p>
                    <code>{detail.run_ref}</code>
                    <p>首次请求 ID</p>
                    <code>{detail.request_id}</code>
                    <div className="ops-line">
                      <b>{labels[detail.status] ?? detail.status}</b>
                      <span>{duration(detail.duration_ms)}</span>
                    </div>
                    <p>
                      {detail.model_calls === null
                        ? "模型调用记录不完整"
                        : "模型调用 " + detail.model_calls + " 次"}{" "}
                      · 无价格，费用不可估算
                    </p>
                    <p>
                      Token 输入 {detail.usage.prompt_tokens ?? "未知"} / 输出{" "}
                      {detail.usage.completion_tokens ?? "未知"} / 合计{" "}
                      {detail.usage.total_tokens ?? "未知"}
                    </p>
                    {detail.spans.map((s, i) => (
                      <div key={i} className="ops-line">
                        <b>
                          {i + 1} · {labels[s.stage]}
                        </b>
                        <span className={labels[s.outcome] ? "" : "ops-bad"}>
                          {labels[s.outcome] ?? s.outcome}
                        </span>
                        <span>{duration(s.duration_ms)}</span>
                        {s.usage?.total_tokens != null && (
                          <span>{s.usage.total_tokens} Token</span>
                        )}
                      </div>
                    ))}
                    {detail.tools.map((t, i) => (
                      <div key={i} className="ops-line">
                        <b>
                          {t.step} · {t.name}
                        </b>
                        <span>
                          {t.error_code ?? labels[t.status] ?? t.status}
                        </span>
                        <span>{duration(t.duration_ms)}</span>
                      </div>
                    ))}
                    {detail.retrieval_refs.map((r, i) => (
                      <div key={i} className="ops-line">
                        引用 {i + 1}
                        <code>{r}</code>
                      </div>
                    ))}
                    {detail.links.map((l, i) =>
                      l.operation === "related" ? (
                        <button key={i} onClick={() => inspect(l.ref)}>
                          查看关联运行 · {l.ref.slice(0, 8)}
                        </button>
                      ) : (
                        <div className="ops-line" key={i}>
                          {labels[l.operation]}
                          <code>{l.ref}</code>
                        </div>
                      ),
                    )}
                  </>
                )}
              </article>
            </div>
          )}
        </div>
      </div>
    </main>
  );
}
