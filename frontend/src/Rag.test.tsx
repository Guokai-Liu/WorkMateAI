import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Chat } from "./Chat";

const user = {
  user_ref: "lin",
  name: "演示员工",
  csrf_token: "fake",
  provider_scope: "mock:script-v1",
};
const props = {
  mode: "mock",
  cid: "one",
  create: async () => "new",
  refresh: async () => {},
};
const rag = { mode: "live" as const, scope: "a".repeat(32) };
const question = "借用的电脑能申请换机吗？";
const key = "wm:lin:mock:script-v1:pending:one";
afterEach(() => {
  cleanup();
  sessionStorage.clear();
  vi.unstubAllGlobals();
});
function transport() {
  const posts: RequestInit[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method === "POST") {
        posts.push(init);
        throw Error("no receipt");
      }
      return Response.json({ items: [], next_cursor: null });
    }),
  );
  return posts;
}
test("default offers only existing sources", async () => {
  const posts = transport();
  const ui = render(<Chat {...props} user={user} />);
  await ui.findByRole("heading");
  expect(ui.queryByText(/百炼/)).toBeNull();
  expect(ui.getByText("查制度")).toBeTruthy();
  expect(posts).toHaveLength(0);
});
test("live confirmation, lost receipt and retry preserve exact mode, scope and both identifiers", async () => {
  const posts = transport();
  const approve = vi
    .fn()
    .mockReturnValueOnce(false)
    .mockReturnValueOnce(true)
    .mockReturnValueOnce(false)
    .mockReturnValueOnce(true);
  vi.stubGlobal("confirm", approve);
  const ui = render(<Chat {...props} user={{ ...user, rag }} />);
  await ui.findByRole("heading");
  fireEvent.click(ui.getByText("百炼知识问答 · 真实"));
  const input = ui.getByRole("textbox");
  fireEvent.change(input, { target: { value: question } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(posts).toHaveLength(0);
  fireEvent.keyDown(input, { key: "Enter" });
  await ui.findByText("重试原请求");
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0].body as string)).toMatchObject({
    mode: "bailian",
    rag_scope: rag.scope,
    text: question,
  });
  fireEvent.click(ui.getByText("核对原消息"));
  await waitFor(() =>
    expect((ui.getByText("重试原请求") as HTMLButtonElement).disabled).toBe(
      false,
    ),
  );
  fireEvent.click(ui.getByText("重试原请求"));
  expect(posts).toHaveLength(1);
  fireEvent.click(ui.getByText("重试原请求"));
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[1].body).toBe(posts[0].body);
  expect((posts[1].headers as Headers).get("Idempotency-Key")).toBe(
    (posts[0].headers as Headers).get("Idempotency-Key"),
  );
  expect(approve).toHaveBeenCalledTimes(4);
});
test("stale simulated pending cannot become paid or ordinary chat after reconfiguration", async () => {
  const posts = transport();
  sessionStorage.setItem(
    key,
    JSON.stringify({
      text: question,
      rag: { ...rag, mode: "simulation" },
      key: "test",
      client_message_id: "test",
    }),
  );
  const ui = render(<Chat {...props} user={{ ...user, rag }} />);
  fireEvent.click(await ui.findByText("重试原请求"));
  expect((await ui.findByRole("alert")).textContent).toContain("配置已变化");
  expect(posts).toHaveLength(0);
  expect(sessionStorage.getItem(key)).toContain("simulation");
});
