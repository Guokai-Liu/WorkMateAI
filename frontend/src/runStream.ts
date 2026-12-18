import { ApiError, request, active, type Snapshot } from "./api";

export type Frame = {
  run_id: string;
  seq: number;
  kind: string;
  payload: {
    step?: number;
    text?: string;
    error?: unknown;
    output_message_id?: unknown;
  };
};
export function advance(s: Snapshot, event: Frame): Snapshot {
  if (event.run_id !== s.id) throw Error("wrong run");
  if (!active(s.status) || event.seq <= s.last_seq) return s;
  if (event.seq !== s.last_seq + 1) throw Error("gap");
  const next = { ...s, last_seq: event.seq };
  switch (event.kind) {
    case "run.queued":
      return { ...next, status: "queued" };
    case "run.started":
      return { ...next, status: "running" };
    case "tool.started":
    case "tool.finished":
      return {
        ...next,
        channel: "agent",
        progress: `第 ${event.payload.step} 步 · ${event.kind === "tool.started" ? "本地查询中" : "查询完成"}`,
      };
    case "agent.proposing":
    case "agent.observed":
      return { ...next, channel: "agent" };
    case "knowledge.checking":
      return { ...next, channel: "knowledge" };
    case "message.delta":
      if (s.channel === "knowledge" || s.channel === "agent")
        throw Error("unexpected knowledge delta");
      return {
        ...next,
        partial_text: s.partial_text + (event.payload.text ?? ""),
      };
    case "confirmation.required":
      return { ...next, status: "waiting_confirmation" };
    case "run.waiting_input":
    case "run.completed":
    case "run.failed":
    case "run.cancelled":
    case "run.interrupted": {
      const completed =
        event.kind === "run.completed" || event.kind === "run.waiting_input";
      const { error, output_message_id } = event.payload ?? {};
      return {
        ...next,
        status: event.kind.slice(4),
        error: !completed && typeof error === "string" ? error : null,
        output_message_id:
          completed && typeof output_message_id === "string"
            ? output_message_id
            : null,
      };
    }
    default:
      return next;
  }
}

async function readStream(
  initial: Snapshot,
  reset: () => void,
  signal: AbortSignal,
  paint: (s: Snapshot) => void,
) {
  let s = initial;
  const res = await fetch(
    "/api/v1/runs/" + s.id + "/events?after=" + s.last_seq,
    { signal },
  );
  if (!res.ok || !res.body) throw new ApiError(res.status, "STREAM");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  const cancel = () => {
    void reader.cancel().catch(() => {});
  };
  signal.addEventListener("abort", cancel, { once: true });
  let buffer = "";
  try {
    for (;;) {
      if (signal.aborted) throw signal.reason;
      const { done, value } = await reader.read();
      if (signal.aborted) throw signal.reason;
      if (done) throw Error("unexpected EOF");
      reset();
      buffer += value;
      let end;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const line = buffer
          .slice(0, end)
          .split("\n")
          .find((v) => v.startsWith("data: "));
        buffer = buffer.slice(end + 2);
        if (!line) continue;
        s = advance(s, JSON.parse(line.slice(6)));
        if (!active(s.status)) return s;
        paint(s);
      }
    }
  } finally {
    signal.removeEventListener("abort", cancel);
    if (!signal.aborted) cancel();
    reader.releaseLock();
  }
}

// Two missed 15s heartbeats plus 5s scheduling slack. Each retry owns one timer.
const SILENCE_MS = 35000;
async function subscribe(
  id: string,
  parent: AbortSignal,
  paint: (s: Snapshot) => void,
  reconnecting: (v: boolean) => void,
) {
  const ctrl = new AbortController(),
    signal = ctrl.signal;
  let timer: number;
  const reset = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(
      () => ctrl.abort(new ApiError(408, "SILENT")),
      SILENCE_MS,
    );
  };
  const abort = () => ctrl.abort(parent.reason);
  parent.addEventListener("abort", abort, { once: true });
  reset();
  try {
    const s = await request<Snapshot>("/runs/" + id, signal);
    if (signal.aborted) throw signal.reason;
    if (!active(s.status)) return s;
    paint(s);
    reconnecting(false);
    reset();
    return await readStream(s, reset, signal, (v) => {
      if (!signal.aborted) paint(v);
    });
  } catch (e) {
    throw signal.aborted ? signal.reason : e;
  } finally {
    window.clearTimeout(timer!);
    parent.removeEventListener("abort", abort);
    ctrl.abort();
  }
}

function backoff(signal: AbortSignal, ms: number) {
  return new Promise<void>((resolve) => {
    function done() {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    const timer = window.setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
    if (signal.aborted) done();
  });
}

export async function follow(
  id: string,
  signal: AbortSignal,
  paint: (s: Snapshot) => void,
  reconnecting: (v: boolean) => void,
) {
  for (let attempt = 0; !signal.aborted; attempt++) {
    try {
      return await subscribe(id, signal, paint, reconnecting);
    } catch (e) {
      if (signal.aborted) return;
      if (
        attempt >= 3 ||
        (e instanceof ApiError && [401, 403, 404].includes(e.status))
      )
        throw e;
      reconnecting(true);
      await backoff(signal, 250 * (attempt + 1));
    }
  }
}
