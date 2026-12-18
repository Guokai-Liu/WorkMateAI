import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Library } from "./Library";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
function setup() {
  const docs = [
    { id: "one", title: "虚构制度", version: 3 },
    { id: "two", title: "备用", version: 1 },
  ];
  const writes: RequestInit[] = [];
  const impact = {
    expected_version: 3,
    revisions: [1, 2],
    chunks: 8,
    generations: 2,
    answers: 2,
    review_sha256: "a".repeat(64),
  };
  const response = (data: unknown) => new Response(JSON.stringify(data));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (init.method !== "GET") {
        writes.push(init);
        throw Error("lost response");
      }
      if (url.endsWith("/lifecycle")) return response({ impact, batches: [] });
      if (url.includes("/versions?"))
        return response({ items: [], next_cursor: null });
      return response({ items: docs, next_cursor: null });
    }),
  );
  render(
    <Library
      user={{ name: "经办", user_ref: "it_north", csrf_token: "fixture" }}
      change={() => {}}
    />,
  );
  return { writes, docs };
}
test("withdraw requires explicit consent and refresh never resubmits after a lost reply", async () => {
  const { writes } = setup();
  fireEvent.click(await screen.findByText("核对撤回影响"));
  const action = await screen.findByText("确认撤回整份文档");
  expect(action.hasAttribute("disabled")).toBe(true);
  expect(writes).toHaveLength(0);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(action);
  await screen.findByText(/操作结果未核实/);
  expect(writes).toHaveLength(1);
  expect(writes[0].method).toBe("DELETE");
  const headers = new Headers(writes[0].headers);
  expect(headers.get("If-Match")).toBe('"3"');
  expect(headers.get("Idempotency-Key")).toBeTruthy();
  expect(headers.get("X-CSRF-Token")).toBe("fixture");
  expect(JSON.parse(String(writes[0].body))).toEqual({
    expected_version: 3,
    review_sha256: "a".repeat(64),
    confirm: true,
  });
  fireEvent.click(screen.getByText("刷新状态"));
  await screen.findByText("核对撤回影响");
  expect(writes).toHaveLength(1);
  expect(screen.queryByRole("checkbox")).toBeNull();
});
test("lost management grant does not redirect withdrawal to the next document", async () => {
  const { writes, docs } = setup();
  const button = await screen.findByText("核对撤回影响");
  docs.shift();
  fireEvent.click(button);
  await screen.findByText(/操作结果未核实/);
  expect(screen.queryByText("确认撤回整份文档")).toBeNull();
  expect(writes).toHaveLength(0);
});
