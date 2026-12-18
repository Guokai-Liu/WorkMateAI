import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ClipboardCheck,
  UserPlus,
  ArrowLeft,
  ChevronRight,
  Layers,
  RefreshCw,
  X,
} from "lucide-react";
import { request, type Employee, type Page, ApiError, errorText } from "./api";

const tabs = {
  devices: "设备履历",
  applications: "换机申请",
  services: "公共服务",
  inventory: "库存",
  onboarding: "入职看板",
};
const services = {
  intranet: "内网",
  vpn: "VPN",
  mail: "邮件",
  printing: "打印",
};
const states = {
  active: "在用",
  returned: "已归还",
  pending: "待审批",
  approved: "已批准",
  rejected: "已驳回",
  issued: "领用",
  transferred: "转入",
};
const reasons = {
  missing: "暂无快照",
  expired: "快照已过期",
  invalid: "时间无效",
  future: "时间异常",
  unconfirmed: "暂无可靠结论",
};
type Profile = {
  name: string;
  scope: "north" | "south";
  position: string;
  department: string;
};
type Asset = {
  asset_no: string;
  alias: string;
  category: string;
  status: "active" | "returned";
  issued_on: string;
};
type AssetDetail = Asset & {
  events: {
    kind: "issued" | "transferred" | "returned";
    occurred_on: string | null;
  }[];
};
type Stock = {
  sku: string;
  model: string;
  on_hand: number;
  reserved: number;
  available: number;
  version: number;
};
type Application = {
  number: string;
  sku: string;
  status: "pending" | "approved" | "rejected";
  updated_at: string;
  version: number;
};
type Detail = Application & {
  origin: "seed" | "confirmed";
  device_id: string;
  reason: string;
  rule_version: string;
  policy_version_id: string;
  created_at: string;
  decision: { reason: string; decided_at: string } | null;
};
type Service = {
  service: keyof typeof services;
  status: "healthy" | "outage" | "unknown";
  observed_at: string | null;
  checked_at: string;
  expires_at: string | null;
  reason: keyof typeof reasons | null;
  notice: string | null;
};
type View =
  | { tab: "onboarding"; data: Board }
  | { tab: "devices"; rows: Asset[] }
  | { tab: "applications"; rows: Application[] }
  | { tab: "inventory"; rows: Stock[] }
  | { tab: "services"; rows: Service[] }
  | { tab: "device"; row: AssetDetail }
  | { tab: "application"; row: Detail };
type Tab = keyof typeof tabs;
type Target = { tab: Tab; id?: string };
const date = (s: string) =>
  new Date(s).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });

export function Business({
  user,
  start = "devices",
  label,
}: {
  user: Employee;
  start?: Tab;
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [profile, setProfile] = useState<Profile>();
  const [target, setTarget] = useState<Target>({ tab: "devices" });
  const [view, setView] = useState<View>();
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const current = useRef<AbortController | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const tabsAllowed = (Object.keys(tabs) as Tab[]).filter(
    (k) => k !== "inventory" || user.role === "it",
  );
  const name = label ?? (user.role === "it" ? "区域台账" : "业务查询");
  function stop() {
    current.current?.abort();
    window.clearTimeout(timer.current);
  }
  function close() {
    stop();
    dialog.current?.close();
    setOpen(false);
    setProfile(undefined);
    setView(undefined);
  }
  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);
  useEffect(() => () => stop(), []);
  async function load(next: Target) {
    stop();
    const ctrl = new AbortController();
    current.current = ctrl;
    const { tab, id } = next;
    setTarget(next);
    setProfile(undefined);
    setView(undefined);
    setError("");
    dialog.current?.scrollTo(0, 0);
    const read = <T,>(path: string) =>
      request<T>(path, ctrl.signal, { csrf: user.csrf_token, read: true });
    try {
      const person = await read<Profile>("/me/profile");
      let data: View;
      if (tab === "services") {
        const start = performance.now();
        const rows = await Promise.all(
          Object.keys(services).map((s) => read<Service>("/services/" + s)),
        );
        if (ctrl.signal.aborted) return;
        // Deduct the entire network interval. Never extend a snapshot by trusting browser wall time.
        function project() {
          if (ctrl.signal.aborted) return;
          let delay = Infinity;
          const visible = rows.map((s): Service => {
            if (!s.expires_at) return s;
            const left =
              Date.parse(s.expires_at) -
              Date.parse(s.checked_at) -
              (performance.now() - start);
            if (!(left > 0))
              return {
                ...s,
                status: "unknown",
                reason: "expired",
                notice: null,
              };
            delay = Math.min(delay, left);
            return s;
          });
          setView({ tab: "services", rows: visible });
          if (Number.isFinite(delay))
            timer.current = window.setTimeout(project, Math.ceil(delay));
        }
        setProfile(person);
        project();
        return;
      }
      if (tab === "onboarding") {
        data = { tab, data: await read<Board>("/onboarding") };
      } else if (tab === "devices") {
        data = id
          ? {
              tab: "device",
              row: await read<AssetDetail>(
                "/devices/" + encodeURIComponent(id),
              ),
            }
          : { tab, rows: (await read<Page<Asset>>("/devices")).items };
      } else if (tab === "applications") {
        data = id
          ? {
              tab: "application",
              row: await read<Detail>(
                "/applications/" + encodeURIComponent(id),
              ),
            }
          : {
              tab,
              rows: (await read<Page<Application>>("/applications")).items,
            };
      } else {
        data = { tab, rows: (await read<Page<Stock>>("/inventory")).items };
      }
      if (!ctrl.signal.aborted) {
        setProfile(person);
        setView(data);
      }
    } catch (e) {
      if (!ctrl.signal.aborted)
        setError(
          e instanceof ApiError && [403, 404, 409].includes(e.status)
            ? "身份、权限或记录已变化，请刷新核对。"
            : errorText(e),
        );
    }
  }
  return (
    <>
      <button
        className="device-open"
        aria-label={name}
        title={name}
        onClick={() => {
          setOpen(true);
          void load({ tab: start });
        }}
      >
        {start === "applications" ? (
          <ClipboardCheck />
        ) : start === "onboarding" ? (
          <UserPlus />
        ) : (
          <Layers />
        )}
        <span>{name}</span>
      </button>
      {open &&
        createPortal(
          <dialog
            className="devices ledger"
            aria-label={name}
            ref={dialog}
            onCancel={close}
          >
            <div className="device-title">
              {target.id && (
                <button
                  aria-label="返回台账"
                  onClick={() => void load({ tab: target.tab })}
                >
                  <ArrowLeft />
                </button>
              )}
              <h2>{name}</h2>
              <button aria-label="刷新台账" onClick={() => void load(target)}>
                <RefreshCw />
              </button>
              <button aria-label="关闭台账" onClick={close}>
                <X />
              </button>
            </div>
            <p>
              虚构资料 ·{" "}
              {target.tab === "onboarding"
                ? "人工办理"
                : user.role === "it"
                  ? "区域业务"
                  : "只读"}{" "}
              {profile &&
                `｜` +
                  profile.name +
                  " · " +
                  (profile.scope === "north" ? "北区" : "南区") +
                  " · " +
                  profile.department +
                  " · " +
                  profile.position}
            </p>
            <div className="ledger-tabs">
              {tabsAllowed.map((tab) => (
                <button
                  key={tab}
                  aria-pressed={target.tab === tab}
                  onClick={() => void load({ tab })}
                >
                  {tabs[tab]}
                </button>
              ))}
            </div>
            {error ? (
              <p role="alert">{error}</p>
            ) : !view ? (
              <p role="status">读取台账中…</p>
            ) : view.tab === "onboarding" ? (
              <Onboarding
                user={user}
                data={view.data}
                refresh={() => void load(target)}
              />
            ) : (
              <>
                <Content view={view} show={(next) => void load(next)} />
                {view.tab === "application" &&
                  view.row.origin === "confirmed" &&
                  view.row.status === "pending" &&
                  user.role === "it" && (
                    <Approval
                      key={view.row.number}
                      user={user}
                      row={view.row}
                      refresh={() => void load(target)}
                    />
                  )}
              </>
            )}
          </dialog>,
          document.body,
        )}
    </>
  );
}

function Content({ view, show }: { view: View; show: (next: Target) => void }) {
  if ("rows" in view && !view.rows.length) return <p>当前范围暂无记录。</p>;
  switch (view.tab) {
    case "devices":
      return view.rows.map((d) => (
        <button
          key={d.asset_no}
          className="device-row ticket-row"
          onClick={() => show({ tab: "devices", id: d.asset_no })}
        >
          <div>
            <strong>
              {d.category} · {d.alias}
            </strong>
            <small>
              {d.asset_no} · {d.issued_on} 领用
            </small>
          </div>
          <span>{states[d.status]}</span>
          <ChevronRight />
        </button>
      ));
    case "device": {
      const d = view.row;
      return (
        <>
          <h3>
            {d.asset_no} · {d.alias} · {states[d.status]}
          </h3>
          <p>只展示当前归属期间的记录</p>
          {d.events.map((e, i) => (
            <div key={i} className="ledger-line">
              <strong>{states[e.kind]}</strong>
              <time>{e.occurred_on ?? "日期未记录"}</time>
            </div>
          ))}
        </>
      );
    }
    case "applications":
      return view.rows.map((a) => (
        <button
          key={a.number}
          className="device-row ticket-row"
          onClick={() => show({ tab: "applications", id: a.number })}
        >
          <div>
            <strong>
              {a.number} · {a.sku}
            </strong>
            <small>更新于 {date(a.updated_at)}</small>
          </div>
          <span>{states[a.status]}</span>
          <ChevronRight />
        </button>
      ));
    case "application": {
      const a = view.row;
      return (
        <>
          <h3>
            {a.number} · {states[a.status]}
          </h3>
          <p>
            {a.device_id} → {a.sku} · 版本 {a.version}
          </p>
          <section className="ticket-summary">
            <strong>申请说明</strong>
            <p>
              {a.reason} · {date(a.created_at)}
            </p>
            <strong>审批记录</strong>
            <p>
              {a.decision
                ? `${a.decision.reason} · ${date(a.decision.decided_at)}`
                : "尚无审批结果"}
            </p>
          </section>
          <small>
            历史规则 {a.rule_version} · {a.policy_version_id}
          </small>
          <p>
            {a.origin === "seed" ? "仅展示存量记录，" : ""}
            批准不表示设备已交付。
          </p>
        </>
      );
    }
    case "inventory":
      return (
        <table>
          <caption>可用量 = 在手 − 预留</caption>
          <thead>
            <tr>
              <th>SKU / 型号</th>
              <th>在手</th>
              <th>预留</th>
              <th>可用</th>
            </tr>
          </thead>
          <tbody>
            {view.rows.map((s) => (
              <tr key={s.sku}>
                <td>
                  {s.sku}
                  <small>
                    {s.model} · v{s.version}
                  </small>
                </td>
                <td>{s.on_hand}</td>
                <td>{s.reserved}</td>
                <td>
                  <strong>{s.available}</strong>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      );
    case "services":
      return (
        <>
          <p>本机模拟快照 · 15 分钟有效，过期后状态未知</p>
          {view.rows.map((s) => (
            <section key={s.service} className="service-row">
              <div className="ledger-line">
                <strong>{services[s.service]}</strong>
                <b data-state={s.status}>
                  {s.status === "healthy"
                    ? "正常"
                    : s.status === "outage"
                      ? "公共故障"
                      : "未知"}
                </b>
              </div>
              <p>
                {s.reason ? reasons[s.reason] : s.notice}{" "}
                {s.observed_at && " · " + date(s.observed_at)}
              </p>
            </section>
          ))}
        </>
      );
  }
}
function Approval({
  user,
  row,
  refresh,
}: {
  user: Employee;
  row: Detail;
  refresh: () => void;
}) {
  const [reason, edit] = useState("");
  const [choice, choose] = useState<"approve" | "reject">();
  const [busy, lock] = useState(false);
  const [notice, warn] = useState("");
  const ctrl = useRef<AbortController | null>(null);
  useEffect(() => () => ctrl.current?.abort(), []);
  async function decide() {
    if (!choice || ctrl.current || busy) return;
    const controller = new AbortController();
    ctrl.current = controller;
    lock(true);
    try {
      await request(
        "/applications/" + row.number + "/approval",
        controller.signal,
        {
          csrf: user.csrf_token,
          key: crypto.randomUUID(),
          body: {
            decision: choice,
            reason: reason.trim(),
            version: row.version,
          },
        },
      );
      if (!controller.signal.aborted) refresh();
    } catch (e) {
      if (!controller.signal.aborted)
        warn(
          (e instanceof ApiError && e.status < 500
            ? errorText(e)
            : "提交结果未知") + "，请读取申请最新状态。",
        );
    }
  }
  return (
    <section className="human-action" aria-label="一级审批">
      <h3>一级审批</h3>
      {notice ? (
        <>
          <p role="alert">{notice}</p>
          <button onClick={refresh}>核对审批结果</button>
        </>
      ) : choice ? (
        <>
          <p>
            {row.number} · 版本 {row.version} · {row.device_id} → {row.sku}
          </p>
          <p>
            {choice === "approve"
              ? "批准后预留 1 台，不办理交付。"
              : "驳回申请，不预留库存。"}
          </p>
          <p>说明：{reason.trim() || "无"}</p>
          <button disabled={busy} onClick={() => void decide()}>
            {choice === "approve" ? "确认批准并预留" : "确认驳回"}
          </button>
          <button disabled={busy} onClick={() => choose(undefined)}>
            返回修改
          </button>
        </>
      ) : (
        <>
          <label>
            审批说明（驳回必填）
            <textarea
              maxLength={500}
              value={reason}
              onChange={(e) => edit(e.target.value)}
            />
          </label>
          <button onClick={() => choose("approve")}>核对批准</button>
          <button disabled={!reason.trim()} onClick={() => choose("reject")}>
            核对驳回
          </button>
        </>
      )}
    </section>
  );
}
type Step = {
  node: string;
  title: string;
  role: "it" | "employee";
  status: "waiting" | "blocked" | "ready" | "done";
  version: number;
  can_review: boolean;
  requires: string[];
  receipt: { id: string; completed_at: string } | null;
};
type Board = { person: Profile | null; items: Step[] };
type Review = {
  review_id: string;
  payload_hash: string;
  payload: string;
  expires_at: number;
};
function Onboarding({
  user,
  data,
  refresh,
}: {
  user: Employee;
  data: Board;
  refresh: () => void;
}) {
  const [active, setActive] = useState<{ card: Review; step: Step }>();
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const ref = useRef<AbortController | null>(null);
  useEffect(() => () => ref.current?.abort(), []);
  if (!data.person) return <p>当前范围暂无入职任务。</p>;
  const done = data.items.filter((s) => s.status === "done").length;
  async function act(step: Step, confirmed?: boolean) {
    if (ref.current || err) return;
    const controller = new AbortController();
    ref.current = controller;
    setBusy(true);
    const path = "/onboarding/" + step.node;
    const opts = { csrf: user.csrf_token, key: crypto.randomUUID() };
    try {
      if (confirmed === undefined) {
        const card = await request<Review>(
          path + "/review",
          controller.signal,
          { ...opts, body: { version: step.version } },
        );
        const hash = new Uint8Array(
          await crypto.subtle.digest(
            "SHA-256",
            new TextEncoder().encode(card.payload),
          ),
        );
        if (
          Array.from(hash, (b) => b.toString(16).padStart(2, "0")).join("") !==
            card.payload_hash ||
          JSON.parse(card.payload)["节点"] !== step.title
        )
          throw new Error();
        if (!controller.signal.aborted) setActive({ step, card });
      } else if (active) {
        const { review_id, payload_hash } = active.card;
        await request(path + "/confirm", controller.signal, {
          ...opts,
          body: { confirmed, review_id, payload_hash },
        });
        if (!controller.signal.aborted) refresh();
      }
    } catch (e) {
      if (!controller.signal.aborted)
        setErr(
          e instanceof ApiError && e.status < 500
            ? "确认已失效或无权办理，请重新核对。"
            : "结果未知，请刷新看板核对回执。",
        );
    } finally {
      if (!controller.signal.aborted) {
        setBusy(false);
        ref.current = null;
      }
    }
  }
  return (
    <section aria-label="入职进度" className="onboard">
      <div className="onboard-head">
        <div>
          <strong>
            {data.person.name} · {data.person.position}
          </strong>
          <small>{data.person.department} · 北区 · 虚构入职任务</small>
        </div>
        <b>
          {done} / {data.items.length} 已完成
        </b>
      </div>
      <progress value={done} max={data.items.length} aria-label="已完成任务" />
      {err ? (
        <div role="alert">
          {err} <button onClick={refresh}>刷新看板</button>
        </div>
      ) : active ? (
        <div className="human-action">
          <h3>请核对 · {active.step.title}</h3>
          <ReviewFields payload={active.card.payload} />
          <button disabled={busy} onClick={() => void act(active.step, false)}>
            取消本次办理
          </button>
          <button
            className="primary"
            disabled={busy}
            onClick={() => void act(active.step, true)}
          >
            确认{active.step.title}
          </button>
        </div>
      ) : (
        data.items.map((s, i) => (
          <article key={s.node} data-state={s.status}>
            <b aria-hidden="true">{s.receipt ? "✓" : i + 1}</b>
            <div>
              <strong>{s.title}</strong>
              <small>
                {s.role === "it" ? "北区 IT" : "员工本人"} ·{" "}
                {s.status === "waiting"
                  ? "等待" + s.requires.join("、")
                  : s.status === "blocked"
                    ? "条件异常，请核对审批、库存或绑定"
                    : s.receipt
                      ? "已完成 · " + date(s.receipt.completed_at)
                      : "待办理"}
              </small>
              {s.receipt && <small>回执 {s.receipt.id}</small>}
            </div>
            {s.can_review && (
              <button
                disabled={busy}
                aria-label={"办理" + s.title}
                onClick={() => void act(s)}
              >
                办理
              </button>
            )}
          </article>
        ))
      )}
      {!active && !err && (
        <p>
          备货和资格核对可并行。本人领取后才扣减库存，软件授权仅在本机模拟。
        </p>
      )}
    </section>
  );
}

function ReviewFields({ payload }: { payload: string }) {
  const fields = Object.entries(JSON.parse(payload));
  const meta = [
    "节点",
    "节点版本",
    "工号",
    "区域",
    "岗位",
    "操作账号",
    "前置回执",
    "审批人",
    "批准时间",
    "申请版本",
    "库存版本",
    "SKU",
  ];
  function render(extra: boolean) {
    return (
      <dl>
        {fields
          .filter(([k]) => meta.includes(k) === extra)
          .map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>
                {k === "到期时间"
                  ? date(new Date(Number(v) * 1000).toISOString())
                  : Array.isArray(v)
                    ? v.join("、") || "无"
                    : String(v)}
              </dd>
            </div>
          ))}
      </dl>
    );
  }
  return (
    <>
      {render(false)}
      <details>
        <summary>查看版本与前置依据</summary>
        {render(true)}
      </details>
    </>
  );
}
