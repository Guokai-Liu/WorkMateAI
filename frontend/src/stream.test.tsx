import { test, expect, vi, afterEach } from "vitest";
import { cleanup, render, fireEvent, act } from "@testing-library/react";
import { Chat } from "./Chat";
import { type Snapshot } from "./api";
import { advance, follow } from "./runStream";
const s: Snapshot = {
  id: "r",
  status: "running",
  last_seq: 1,
  partial_text: "你",
  output_message_id: null,
  error: null,
  usage: null,
};
const d = {
  run_id: "r",
  kind: "message.delta",
  seq: 2,
  payload: { text: "好" },
};
afterEach(() => {
  vi.unstubAllGlobals();
  cleanup();
});
test("dedup, gap, identity mismatch", () => {
  const second = advance(s, d);
  expect(advance(second, d).partial_text).toBe("你好");
  expect(() => advance(s, { ...d, seq: 3 })).toThrow("gap");
  expect(() => advance(s, { ...d, run_id: "old" })).toThrow("wrong run");
});
test("terminal events keep only applicable metadata and reject late text", () => {
  const completed = advance(s, {
    ...d,
    kind: "run.completed",
    payload: { output_message_id: "answer", error: "server" },
  });
  expect(completed).toMatchObject({
    status: "completed",
    error: null,
    output_message_id: "answer",
    partial_text: "你",
  });
  expect(advance(completed, { ...d, seq: 3 })).toBe(completed);
  const failed = advance(s, {
    ...d,
    kind: "run.failed",
    payload: { error: "length", output_message_id: "wrong" },
  });
  expect(failed).toMatchObject({
    status: "failed",
    error: "length",
    output_message_id: null,
  });
  expect(
    advance(failed, { ...d, kind: "run.failed", payload: { error: "server" } }),
  ).toBe(failed);
  expect(
    advance(s, {
      ...d,
      kind: "run.interrupted",
      payload: { error: { detail: "internal" } },
    }).error,
  ).toBeNull();
});
test.each(["expired", "gap", "eof"])(
  "replace snapshot after %s",
  async (fault) => {
    const chunks = [d, d, { ...d, seq: 4 }]
      .map((x) => "data: " + JSON.stringify(x) + "\n\n")
      .join("");
    const mock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(s))
      .mockResolvedValueOnce(
        new Response(fault === "gap" ? chunks : "", {
          status: fault === "expired" ? 410 : 200,
        }),
      )
      .mockResolvedValueOnce(
        Response.json({ ...s, last_seq: 4, partial_text: "你好，世" }),
      )
      .mockResolvedValueOnce(
        new Response(
          [
            { ...d, seq: 5, payload: { text: "界" } },
            { ...d, seq: 6, kind: "run.completed" },
          ]
            .map((x) => "data: " + JSON.stringify(x) + "\n\n")
            .join(""),
        ),
      );
    vi.stubGlobal("fetch", mock);
    let text = "";
    await follow(
      "r",
      new AbortController().signal,
      (v) => (text = v.partial_text),
      () => {},
    );
    expect(text).toBe("你好，世界");
    expect(mock.mock.calls[3][0]).toContain("after=4");
    expect(mock).toHaveBeenCalledTimes(4);
  },
);
test("composition and shift-enter do not submit, double enter does not duplicate", () => {
  const create = vi.fn().mockReturnValue(new Promise(() => {}));
  const ui = render(
    <Chat
      user={{ user_ref: "lin", name: "林知夏", csrf_token: "fake" }}
      cid=""
      mode="mock"
      create={create}
      refresh={async () => {}}
    />,
  );
  const input = ui.getByLabelText("消息");
  fireEvent.keyDown(input, { key: "Enter" });
  fireEvent.change(input, { target: { value: "输入" } });
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: "Enter" });
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
  expect(create).not.toHaveBeenCalled();
  fireEvent.keyDown(input, { key: "Enter" });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(create).toHaveBeenCalledTimes(1);
});

function connection() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const cancel = vi.fn();
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
    cancel,
  });
  return {
    response: new Response(body),
    cancel,
    push: (text: string) => controller.enqueue(new TextEncoder().encode(text)),
  };
}

afterEach(() => {
  vi.useRealTimers();
  sessionStorage.clear();
});

test("pulse renews a silent stream, timeout aborts and resumes only by GET", async () => {
  vi.useFakeTimers();
  const pipe = connection();
  const mock = vi
    .fn()
    .mockResolvedValueOnce(Response.json(s))
    .mockResolvedValueOnce(pipe.response)
    .mockResolvedValueOnce(Response.json({ ...s, status: "completed" }));
  vi.stubGlobal("fetch", mock);
  const paint = vi.fn();
  const result = follow("r", new AbortController().signal, paint, vi.fn());
  for (let i = 0; i < 4; i++) {
    await vi.advanceTimersByTimeAsync(15000);
    pipe.push(": pulse\n\n");
    await vi.advanceTimersByTimeAsync(0);
    expect(mock).toHaveBeenCalledTimes(2);
  }
  await vi.advanceTimersByTimeAsync(34999);
  expect(pipe.cancel).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(251);
  expect(mock).toHaveBeenCalledTimes(3);
  await result;
  expect(mock.mock.calls[1][1].signal.aborted).toBe(true);
  expect(pipe.cancel).toHaveBeenCalledOnce();
  expect(
    mock.mock.calls.every(([, init]) => !init.method || init.method === "GET"),
  ).toBe(true);
  expect(paint).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

test("fully silent streams exhaust three reconnects and release every reader", async () => {
  vi.useFakeTimers();
  const pipes = Array.from({ length: 4 }, connection);
  const mock = vi.fn();
  for (const pipe of pipes)
    mock
      .mockResolvedValueOnce(Response.json(s))
      .mockResolvedValueOnce(pipe.response);
  vi.stubGlobal("fetch", mock);
  const failure = expect(
    follow("r", new AbortController().signal, vi.fn(), vi.fn()),
  ).rejects.toThrow(/静默/);
  await vi.advanceTimersByTimeAsync(150000);
  expect(mock).toHaveBeenCalledTimes(8);
  await failure;
  expect(pipes.every((p) => p.cancel.mock.calls.length === 1)).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
});

test.each([1000, 35100])(
  "abort at %i during silent subscription or backoff",
  async (time) => {
    vi.useFakeTimers();
    const ctrl = new AbortController(),
      pipe = connection();
    const mock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(s))
      .mockResolvedValueOnce(pipe.response);
    vi.stubGlobal("fetch", mock);
    const result = follow("r", ctrl.signal, vi.fn(), vi.fn());
    await vi.advanceTimersByTimeAsync(time);
    ctrl.abort();
    await vi.advanceTimersByTimeAsync(0);
    expect(pipe.cancel).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
    await result;
    expect(mock).toHaveBeenCalledTimes(2);
  },
);

test("unmount aborts the pending run and leaves no reconnect timer", async () => {
  vi.useFakeTimers();
  const pipe = connection();
  const history = {
    items: [{ ...s, role: "user", text: "old", run_id: "r" }],
    next_cursor: null,
  };
  const mock = vi
    .fn()
    .mockResolvedValueOnce(Response.json(history))
    .mockResolvedValueOnce(Response.json(s))
    .mockResolvedValueOnce(pipe.response);
  vi.stubGlobal("fetch", mock);
  const ui = render(
    <Chat
      user={{ user_ref: "lin", name: "林", csrf_token: "fake" }}
      cid="c"
      mode="mock"
      refresh={async () => {}}
      create={vi.fn()}
    />,
  );
  await vi.advanceTimersByTimeAsync(1000);
  expect(mock).toHaveBeenCalledTimes(3);
  ui.unmount();
  await vi.advanceTimersByTimeAsync(0);
  expect(pipe.cancel).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

const chatProps = {
  user: { user_ref: "lin", name: "林", csrf_token: "fake" },
  cid: "c",
  mode: "mock",
  refresh: async () => {},
  create: async () => "new",
};
function historyResponse(status: string) {
  const error = status === "cancelled" ? "cancelled" : null;
  return Response.json({
    items: [{ ...s, role: "user", text: "原问题", run_id: "r", status, error }],
    next_cursor: null,
  });
}

test("stop cancels a silent stream and reads the committed cancellation", async () => {
  vi.useFakeTimers();
  const pipe = connection();
  const mock = vi
    .fn()
    .mockResolvedValueOnce(historyResponse("running"))
    .mockResolvedValueOnce(Response.json(s))
    .mockResolvedValueOnce(pipe.response)
    .mockResolvedValueOnce(Response.json({ status: "cancelled" }))
    .mockResolvedValueOnce(historyResponse("cancelled"));
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...chatProps} />);
  await act(() => vi.advanceTimersByTimeAsync(1000));
  fireEvent.click(ui.getByLabelText("停止生成"));
  await act(() => vi.advanceTimersByTimeAsync(40000));
  expect(ui.getByText(/已停止生成/)).toBeTruthy();
  expect(pipe.cancel).toHaveBeenCalledOnce();
  expect(
    mock.mock.calls
      .filter(([, init]) => init.method === "POST")
      .map(([path]) => path),
  ).toEqual(["/api/v1/runs/r/cancel"]);
  expect(vi.getTimerCount()).toBe(0);
});

test("manual recovery after exhausted quiet subscriptions never resubmits", async () => {
  vi.useFakeTimers();
  const mock = vi.fn().mockResolvedValueOnce(historyResponse("running"));
  for (let i = 0; i < 4; i++)
    mock
      .mockResolvedValueOnce(Response.json(s))
      .mockResolvedValueOnce(connection().response);
  mock.mockResolvedValueOnce(historyResponse("failed"));
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...chatProps} />);
  await act(() => vi.advanceTimersByTimeAsync(150000));
  expect(ui.getByRole("alert").textContent).toContain("静默");
  fireEvent.click(ui.getByRole("button", { name: "重新连接" }));
  await act(() => vi.advanceTimersByTimeAsync(0));
  expect(ui.getByText(/未纳入上下文/)).toBeTruthy();
  expect(mock.mock.calls.every(([, init]) => init.method !== "POST")).toBe(
    true,
  );
  expect(vi.getTimerCount()).toBe(0);
});

test("switch during reconnect backoff never paints the previous employee's run", async () => {
  vi.useFakeTimers();
  const pipe = connection();
  const mock = vi
    .fn()
    .mockResolvedValueOnce(historyResponse("running"))
    .mockResolvedValueOnce(Response.json(s))
    .mockResolvedValueOnce(pipe.response)
    .mockResolvedValueOnce(Response.json({ items: [], next_cursor: null }));
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat key="first" {...chatProps} />);
  await act(() => vi.advanceTimersByTimeAsync(35100));
  expect(ui.getByText(/正在重新连接/)).toBeTruthy();
  ui.rerender(
    <Chat
      key="other"
      {...chatProps}
      cid="other"
      user={{ user_ref: "chen", name: "陈屿", csrf_token: "new" }}
    />,
  );
  await act(() => vi.advanceTimersByTimeAsync(40000));
  expect(ui.queryByText("原问题")).toBeNull();
  expect(ui.getByRole("heading").textContent).toContain("陈屿");
  expect(mock).toHaveBeenCalledTimes(4);
  expect(vi.getTimerCount()).toBe(0);
});
test("task steps, wait boundary and replay never publish model text", () => {
  const event = {
    ...d,
    kind: "tool.started",
    payload: { step: 2, text: "untrusted" },
  };
  const step = advance({ ...s, channel: "agent", partial_text: "" }, event);
  expect(step.progress).toContain("第 2 步");
  expect(step.partial_text).toBe("");
  expect(advance(step, event)).toBe(step);
  expect(() => advance(step, { ...d, seq: 3 })).toThrow();
  const wait = advance(step, {
    ...d,
    seq: 3,
    kind: "run.waiting_input",
    payload: { output_message_id: "m" },
  });
  expect(wait).toMatchObject({
    status: "waiting_input",
    output_message_id: "m",
    error: null,
    partial_text: "",
  });
  expect(advance(wait, { ...d, seq: 4 })).toBe(wait);
});
