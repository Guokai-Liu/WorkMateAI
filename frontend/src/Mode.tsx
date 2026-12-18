export function Mode({
  value,
  modelLabel,
}: {
  value: string;
  modelLabel?: string | null;
}) {
  const real =
    modelLabel === "DeepSeek V4.1 Flash" || modelLabel === "Gemini"
      ? modelLabel
      : "真实模型";
  return (
    <span className="mode">
      <i />
      {value === "mock"
        ? "模拟模型"
        : value === "real"
          ? real
          : "真实模型未配置"}
    </span>
  );
}
