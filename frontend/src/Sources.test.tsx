import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { test, expect, vi, afterEach } from "vitest";
import { Sources } from "./Sources";
import { advance } from "./runStream";
const items = [1, 2].map((n) => ({
  id: "id" + n,
  title: "虚构制度",
  filename: "测试.md",
  revision: 1,
  first_paragraph: 2,
  last_paragraph: 4,
  heading: "换机条件",
  claim_no: n,
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("plain text source offsets count code points and are fetched again on reopen", async () => {
  const deny = vi.fn();
  const mock = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json({
        ...items[0],
        text: "💻示例<script>fake</script>",
        start: 1,
        end: 3,
      }),
    )
    .mockResolvedValueOnce(
      Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 }),
    );
  vi.stubGlobal("fetch", mock);
  render(<Sources items={items} deny={deny} />);
  const open = screen.getAllByRole("button")[0];
  await act(async () => fireEvent.click(open));
  expect(document.querySelector("mark")?.textContent).toBe("示例");
  expect(document.querySelector(".source-detail script")).toBeNull();
  fireEvent.click(open);
  await act(async () => fireEvent.click(open));
  expect(deny).toHaveBeenCalledOnce();
  expect(document.querySelector("mark")).toBeNull();
  expect(mock.mock.calls.map(([, v]) => v.method)).toEqual(["GET", "GET"]);
});
test("late citation responses are cancelled across switches and unmount", () => {
  const fetcher = vi.fn(() => new Promise(() => {}));
  vi.stubGlobal("fetch", fetcher);
  const { unmount } = render(<Sources items={items} deny={vi.fn()} />);
  const [a, b] = screen.getAllByRole("button");
  fireEvent.click(a);
  fireEvent.click(b);
  unmount();
  expect(fetcher.mock.calls).toHaveLength(2);
  for (const call of vi.mocked(fetch).mock.calls)
    expect(call[1]?.signal?.aborted).toBe(true);
});
test("knowledge progress never accepts a message delta", () => {
  const initial = {
    id: "r",
    last_seq: 1,
    status: "running",
    partial_text: "",
    error: null,
    output_message_id: null,
    usage: null,
  };
  const event = {
    seq: 2,
    run_id: "r",
    kind: "knowledge.checking",
    payload: {},
  };
  const s = advance(initial, event);
  expect(s.channel).toBe("knowledge");
  expect(() =>
    advance(s, {
      ...event,
      seq: 3,
      kind: "message.delta",
      payload: { text: "unverified" },
    }),
  ).toThrow();
  expect(s.partial_text).toBe("");
});
