import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { Chat } from "./Chat";
import { request, type Message } from "./api";
import { App } from "./App";

const user = {
  user_ref: "lin",
  name: "林知夏",
  csrf_token: "mock",
  provider_scope: "mock:script-v1",
};
const props = {
  user,
  cid: "one",
  mode: "mock",
  create: async () => "new",
  refresh: async () => {},
};
const key = "wm:lin:mock:script-v1:pending:one";
const empty = () => Response.json({ items: [], next_cursor: null });
const pending = {
  text: "待核对原文",
  key: "original",
  client_message_id: "message",
};
const wait = () => new Promise<Response>(() => {});
const tick = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms));
beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  sessionStorage.clear();
});

test("delayed JSON body times out even after headers, abort is cleaned up", async () => {
  const mock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: wait });
  vi.stubGlobal("fetch", mock);
  const result = vi.fn();
  const error = vi.fn();
  void request("/conversations").then(result, error);
  await tick(12001);
  expect(mock.mock.calls[0][1].signal.aborted).toBe(true);
  expect(error.mock.calls[0][0].message).toContain("请求超时");
  expect(result).not.toHaveBeenCalled();
  expect(vi.getTimerCount()).toBe(0);
});

test("checking an unknown request times out without dispatching its old start marker", async () => {
  sessionStorage.setItem(key, JSON.stringify(pending));
  sessionStorage.setItem(key + ":start", "1");
  const mock = vi
    .fn()
    .mockImplementationOnce(empty)
    .mockImplementationOnce(wait)
    .mockImplementationOnce(empty)
    .mockImplementationOnce(empty);
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick(12001);
  expect(ui.getByRole("alert").textContent).toContain("超时");
  expect(ui.getByRole("alert").textContent).toContain("受理结果未知");
  expect(ui.queryByText("返回编辑")).toBeNull();
  fireEvent.click(ui.getByText("核对原消息"));
  await tick();
  expect(mock.mock.calls.map(([, init]) => init.method)).toEqual([
    "GET",
    "GET",
    "GET",
    "GET",
  ]);
  expect(ui.getByText("重试原请求")).toBeTruthy();
  expect(ui.queryByText("发送原消息")).toBeNull();
  expect(ui.queryByText("返回编辑")).toBeNull();
  expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual(pending);
  expect((ui.getByRole("textbox") as HTMLTextAreaElement).value).toBe(
    pending.text,
  );
  expect(vi.getTimerCount()).toBe(0);
});

test("initial history timeout offers read-only reconnect and clears timers", async () => {
  const mock = vi
    .fn()
    .mockImplementationOnce(wait)
    .mockImplementationOnce(empty);
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick(12001);
  expect(ui.getByRole("alert").textContent).toContain("请求超时");
  fireEvent.click(ui.getByText("重新连接"));
  await tick();
  expect(ui.getByRole("heading")).toBeTruthy();
  expect(mock.mock.calls.map(([, init]) => init.method)).toEqual([
    "GET",
    "GET",
  ]);
  expect(vi.getTimerCount()).toBe(0);
});

test("switch and unmount discard stalled histories including a late 401", async () => {
  let finish!: (res: Response) => void;
  const mock = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockImplementationOnce(wait);
  vi.stubGlobal("fetch", mock);
  const expired = vi.fn();
  window.addEventListener("wm-expired", expired);
  try {
    const ui = render(<Chat key="a" {...props} />);
    await tick();
    ui.rerender(
      <Chat
        key="b"
        {...props}
        user={{ ...user, user_ref: "chen" }}
        cid="other"
      />,
    );
    finish(Response.json({}, { status: 401 }));
    await tick();
    expect(mock.mock.calls[0][1].signal.aborted).toBe(true);
    expect(expired).not.toHaveBeenCalled();
    expect(ui.queryByRole("alert")).toBeNull();
    ui.unmount();
    await tick();
    expect(mock.mock.calls[1][1].signal.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    window.removeEventListener("wm-expired", expired);
  }
});

test("background list timeout recovers on next poll and stops once idle", async () => {
  const mock = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ provider_mode: "mock" }))
    .mockResolvedValueOnce(Response.json(user))
    .mockResolvedValueOnce(
      Response.json({
        items: [
          {
            id: "other",
            title: "后台会话",
            updated_at: "2026-12-15",
            active_run_id: "r",
          },
        ],
        next_cursor: null,
      }),
    )
    .mockImplementationOnce(wait)
    .mockImplementationOnce(empty);
  vi.stubGlobal("fetch", mock);
  const ui = render(<App />);
  await tick();
  expect(ui.getByText("后台会话")).toBeTruthy();
  await tick(3000);
  expect(mock).toHaveBeenCalledTimes(4);
  await tick(12001);
  expect(ui.getByText(/请求超时/)).toBeTruthy();
  expect(mock.mock.calls[3][1].signal.aborted).toBe(true);
  await tick(3000);
  expect(ui.queryByText("后台会话")).toBeNull();
  await tick(30000);
  expect(mock).toHaveBeenCalledTimes(5);
  expect(ui.queryByText(/请求超时/)).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
});

test("terminal snapshot is kept across final history timeout, retry and employee switch", async () => {
  let finish!: (res: Response) => void;
  const mock = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json({
        items: [
          {
            id: "1",
            role: "user",
            run_id: "r",
            text: "原问题",
            status: "running",
            partial_text: "前段",
          },
        ],
        next_cursor: null,
      }),
    )
    .mockResolvedValueOnce(
      Response.json({
        id: "r",
        status: "completed",
        partial_text: "完整回答",
        last_seq: 6,
      }),
    )
    .mockImplementationOnce(wait)
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockImplementationOnce(empty);
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat key="a" {...props} />);
  await tick();
  expect(ui.queryByLabelText("停止生成")).toBeNull();
  expect(ui.getByTestId("stream").textContent).toContain("完整回答");
  await tick(12001);
  expect(ui.getByRole("alert").textContent).toContain("历史同步失败");
  fireEvent.click(ui.getByText("重新连接"));
  await tick();
  ui.rerender(
    <Chat
      key="b"
      {...props}
      user={{ ...user, user_ref: "chen", name: "陈屿" }}
      cid="other"
    />,
  );
  finish(
    Response.json({
      items: [{ id: "late", role: "assistant", text: "此前的回答" }],
    }),
  );
  await tick();
  expect(ui.queryByText("此前的回答")).toBeNull();
  expect(ui.getByRole("heading").textContent).toContain("陈屿");
  expect(mock.mock.calls.every(([, init]) => init.method === "GET")).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
});

const original: Message = {
  id: "m",
  role: "user",
  text: pending.text,
  client_message_id: pending.client_message_id,
  run_id: "r",
  status: "running",
  partial_text: "前段",
  error: null,
  provider_mode: "mock",
};
const historyPage = (item: Message) =>
  Response.json({ items: [item], next_cursor: null });

test("only explicit unsent drafts allow returning to edit without dispatch", async () => {
  sessionStorage.setItem(key, JSON.stringify({ ...pending, unsent: true }));
  const mock = vi.fn().mockRejectedValue(new Error("offline"));
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick();
  expect(ui.getByText("发送原消息")).toBeTruthy();
  fireEvent.click(ui.getByText("返回编辑"));
  const field = ui.getByRole("textbox") as HTMLTextAreaElement;
  expect(field.value).toBe(pending.text);
  expect(field.readOnly).toBe(false);
  expect(sessionStorage.getItem(key)).toBeNull();
  expect(mock.mock.calls.map(([, init]) => init.method)).toEqual(["GET"]);
});

test("a legacy retry keeps both IDs and a received 202 stays accepted across failed reads and reload", async () => {
  sessionStorage.setItem(key, JSON.stringify(pending));
  sessionStorage.setItem(key + ":start", "1");
  const offline = () => Promise.reject(new Error("offline"));
  const mock = vi
    .fn()
    .mockImplementationOnce(offline)
    .mockResolvedValueOnce(Response.json({ run_id: "r" }, { status: 202 }))
    .mockImplementationOnce(offline)
    .mockImplementationOnce(offline)
    .mockResolvedValueOnce(
      historyPage({ ...original, status: "failed", error: "length" }),
    );
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick();
  fireEvent.click(ui.getByText("重试原请求"));
  await tick();
  const init = mock.mock.calls[1][1];
  expect(init.headers.get("Idempotency-Key")).toBe(pending.key);
  expect(JSON.parse(init.body)).toEqual({
    text: pending.text,
    client_message_id: pending.client_message_id,
  });
  expect(ui.getByRole("alert").textContent).toContain("已受理");
  ui.rerender(<Chat key="reload" {...props} />);
  await tick();
  expect(ui.getByRole("alert").textContent).toContain("已受理");
  expect(ui.queryByText("重试原请求")).toBeNull();
  expect(ui.queryByText("放弃重试")).toBeNull();
  expect(JSON.parse(sessionStorage.getItem(key)!)).toMatchObject({
    ...pending,
    acceptedRunId: "r",
  });
  fireEvent.click(ui.getByText("核对原消息"));
  await tick();
  expect(ui.getByText(/回答达到长度上限/)).toBeTruthy();
  expect(ui.getAllByText(pending.text)).toHaveLength(1);
  expect(sessionStorage.getItem(key)).toBeNull();
  expect(sessionStorage.getItem(key + ":start")).toBeNull();
  expect(mock.mock.calls.map(([, init]) => init.method)).toEqual([
    "GET",
    "POST",
    "GET",
    "GET",
    "GET",
  ]);
});

test("another message never resolves an unknown legacy request or permits unconfirmed Enter", async () => {
  sessionStorage.setItem(key, JSON.stringify({ ...pending, unsent: "true" }));
  const mock = vi
    .fn()
    .mockImplementationOnce(empty)
    .mockResolvedValueOnce(
      historyPage({ ...original, client_message_id: "other" }),
    );
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick();
  expect(ui.getByText("重试原请求")).toBeTruthy();
  expect(ui.queryByText("返回编辑")).toBeNull();
  fireEvent.keyDown(ui.getByRole("textbox"), { key: "Enter" });
  await tick();
  expect(mock.mock.calls.map(([, init]) => init.method)).toEqual([
    "GET",
    "GET",
  ]);
  expect(JSON.parse(sessionStorage.getItem(key)!)).toMatchObject(pending);
});

test.each([
  ["failed", "length", "回答达到长度上限"],
  ["failed", "server", "模型服务暂时不可用"],
  ["failed", null, "生成失败"],
  ["failed", "__proto__", "生成失败"],
  ["cancelled", "cancelled", "已停止生成"],
  ["interrupted", "restart", "服务重启，生成已中断"],
  ["interrupted", null, "生成已中断"],
] as const)(
  "SSE %s/%s survives final history timeout and yields to a single database result",
  async (status, error, label) => {
    const delta = { seq: 2, kind: "message.delta", payload: { text: "后段" } };
    const end = {
      seq: 3,
      kind: "run." + status,
      payload: { error, output_message_id: null },
    };
    const body = [delta, delta, end, end]
      .map((e) => "data: " + JSON.stringify({ ...e, run_id: "r" }) + "\n\n")
      .join("");
    const mock = vi
      .fn()
      .mockResolvedValueOnce(historyPage(original))
      .mockResolvedValueOnce(
        Response.json({ ...original, id: "r", last_seq: 1 }),
      )
      .mockResolvedValueOnce(new Response(body))
      .mockImplementationOnce(wait)
      .mockResolvedValueOnce(
        historyPage({
          ...original,
          status,
          error,
          partial_text: "数据库中的残片",
        }),
      );
    vi.stubGlobal("fetch", mock);
    const ui = render(<Chat {...props} />);
    await tick();
    expect(ui.getByTestId("stream").textContent).toBe("前段后段");
    expect(ui.queryByLabelText("停止生成")).toBeNull();
    expect(ui.getByText(/未纳入上下文/).textContent).toContain(label);
    await tick(12001);
    expect(ui.getByRole("alert").textContent).toContain("历史同步失败");
    expect(ui.getByText(/回答未完成/).textContent).toContain(label);
    expect(ui.queryByTestId("answer")).toBeNull();
    expect(ui.queryByText(/__proto__/)).toBeNull();
    fireEvent.click(ui.getByText("重新连接"));
    await tick();
    expect(ui.getByText("数据库中的残片")).toBeTruthy();
    expect(ui.queryByText("前段后段")).toBeNull();
    expect(ui.queryByTestId("stream")).toBeNull();
    expect(ui.queryByRole("alert")).toBeNull();
    expect(ui.getByText(/未纳入上下文/).textContent).toContain(label);
    expect(mock.mock.calls.map(([, init]) => init.method ?? "GET")).toEqual(
      Array(5).fill("GET"),
    );
    expect(vi.getTimerCount()).toBe(0);
  },
);

test("confirmed stop retains the displayed fragment when the cancellation history is unavailable", async () => {
  const mock = vi
    .fn()
    .mockResolvedValueOnce(historyPage(original))
    .mockResolvedValueOnce(Response.json({ ...original, id: "r", last_seq: 1 }))
    .mockResolvedValueOnce(new Response(new ReadableStream()))
    .mockResolvedValueOnce(Response.json({ id: "r", status: "cancelled" }))
    .mockImplementationOnce(wait)
    .mockResolvedValueOnce(
      historyPage({ ...original, status: "cancelled", error: "cancelled" }),
    );
  vi.stubGlobal("fetch", mock);
  const ui = render(<Chat {...props} />);
  await tick();
  fireEvent.click(ui.getByLabelText("停止生成"));
  await tick(12001);
  expect(ui.queryByLabelText("停止生成")).toBeNull();
  expect(ui.getByText(/已停止生成/).textContent).toContain("未纳入上下文");
  expect(ui.getByTestId("stream").textContent).toBe("前段");
  expect(ui.getByRole("alert").textContent).toContain("历史同步失败");
  fireEvent.click(ui.getByText("重新连接"));
  await tick();
  expect(ui.queryByTestId("stream")).toBeNull();
  expect(ui.getAllByText(/已停止生成/)).toHaveLength(1);
  expect(
    mock.mock.calls
      .filter(([, init]) => init.method === "POST")
      .map(([url]) => url),
  ).toEqual(["/api/v1/runs/r/cancel"]);
  expect(vi.getTimerCount()).toBe(0);
});
test.each([
  ["cancelled", "cancelled", "已取消，未提交。"],
  ["expired", "failed", "确认已过期，请重新查询。"],
  ["stale", "failed", "依据已变化，未提交，请重新查询。"],
])(
  "confirmation history %s never offers regeneration",
  async (status, phase, message) => {
    const item = {
      run_id: "rid",
      status: phase,
      confirmation_id: "card",
      channel: "agent",
    };
    const mock = vi.fn().mockImplementation((url: string) =>
      Response.json(
        url.endsWith("/confirmations/card")
          ? {
              id: "card",
              actor_id: "lin",
              run_id: "rid",
              schema_version: 1,
              status,
              action: "create_application",
            }
          : {
              items: [
                { ...item, id: "u", role: "user", text: "核对换机申请" },
                { ...item, id: "a", role: "assistant", text: "本人确认记录" },
              ],
              next_cursor: null,
            },
      ),
    );
    vi.stubGlobal("fetch", mock);
    const ui = render(<Chat {...props} />);
    await tick();
    expect(ui.getByText(message)).toBeTruthy();
    expect(ui.container.querySelector(".failed")).toBeNull();
    expect(ui.queryByText("重新生成")).toBeNull();
    expect(mock.mock.calls.map(([, init]) => init.method)).toEqual([
      "GET",
      "GET",
    ]);
  },
);

test("ordinary failed run still offers regeneration", async () => {
  vi.stubGlobal("fetch", () =>
    Response.json({
      items: [
        {
          run_id: "rid",
          id: "u",
          role: "user",
          text: "普通对话",
          status: "failed",
          partial_text: "已收到前段",
        },
      ],
      next_cursor: null,
    }),
  );
  const ui = render(<Chat {...props} />);
  await tick();
  expect(ui.getByText("已收到前段")).toBeTruthy();
  expect(ui.getByText("重新生成")).toBeTruthy();
  expect(ui.container.querySelector(".failed")?.textContent).toContain(
    "未纳入上下文",
  );
});
