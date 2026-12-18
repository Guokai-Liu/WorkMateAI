import { test, expect } from "vitest";
import { render } from "@testing-library/react";
import { Mode } from "./Mode";
test("never labels mock as real", () => {
  expect(render(<Mode value="mock" />).getByText("模拟模型")).toBeTruthy();
});

test("uses only recognized labels from the current backend session", () => {
  const ui = render(<Mode value="real" modelLabel="DeepSeek V4.1 Flash" />);
  expect(ui.container.textContent).toBe("DeepSeek V4.1 Flash");
  ui.rerender(<Mode value="real" modelLabel="Gemini" />);
  expect(ui.container.textContent).toBe("Gemini");
  ui.rerender(<Mode value="real" modelLabel="internal-config" />);
  expect(ui.container.textContent).toBe("真实模型");
  ui.rerender(<Mode value="disabled" modelLabel="Gemini" />);
  expect(ui.container.textContent).toBe("真实模型未配置");
  ui.rerender(<Mode value="mock" modelLabel="DeepSeek V4.1 Flash" />);
  expect(ui.container.textContent).toBe("模拟模型");
});
