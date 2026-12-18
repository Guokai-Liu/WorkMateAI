import { expect, test } from "@playwright/test";

test("制度分析助手 · 离线模拟工具循环与 DOCX 表格原文", async ({
  page: p,
  baseURL,
}) => {
  await p.route("**/*", (route) =>
    new URL(route.request().url()).origin === baseURL
      ? route.continue()
      : route.abort(),
  );
  await p.setViewportSize({ width: 1216, height: 1030 });
  await p.goto("/");
  await p.getByRole("button", { name: "新建对话", exact: true }).click();
  await expect(p.locator(".chosen")).toBeVisible();
  await p.getByRole("button", { name: /制度分析助手/ }).click();
  const dialog = p.getByRole("dialog", { name: "制度分析助手" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("离线模拟 · 只读候选");
  await expect(dialog).toContainText("真实模型与付费调用为 0");
  await dialog.getByRole("button", { name: "满三年自动批准？" }).click();
  await expect(dialog.getByRole("textbox", { name: "制度问题" })).toHaveValue(
    "电脑用满三年就自动批准吗",
  );
  await expect(dialog).toContainText("已通过原文核验（只读候选）", {
    timeout: 20000,
  });
  await expect(dialog.locator("article")).toHaveCount(7);
  await expect(dialog).toContainText("原文证据与核验");
  await expect(dialog).toContainText("工具 2 次");
  await expect(dialog).toContainText("模拟模型回包");
  await expect(dialog).toContainText("原文取证（工具）");
  await expect(dialog).toContainText("模拟百炼 Embedding 响应");
  await expect(dialog).toContainText("模拟用量");
  await expect(dialog).toContainText("Embedding 模拟用量");
  await expect(dialog).toContainText("混合检索命中（Top 3）");
  await expect(dialog).toContainText("第 3 块");
  await expect(dialog).toContainText(
    "模型先读取当前授权版本的原文块和字符偏移",
  );
  await p.screenshot({ path: "../.local/overview.png" });
  const age = dialog.locator("article").nth(1);
  await expect(age).toContainText("最低年限");
  await expect(age).toContainText("36 个日历月");
  const source = age.getByRole("button");
  await expect(source).toContainText("DOCX 表格 1 · 第 2 行第 2 列");
  await source.click();
  await expect(age.locator("mark")).toContainText("从领用日起满 36 个日历月");
  await expect(age.locator("blockquote")).toContainText("申请条件");
  await p.screenshot({ path: "../.local/v14-policy-agent.png" });
  await p.setViewportSize({ width: 390, height: 844 });
  await age.scrollIntoViewIfNeeded();
  expect(
    await p.evaluate(
      () =>
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth,
    ),
  ).toBeLessThanOrEqual(1);
});
