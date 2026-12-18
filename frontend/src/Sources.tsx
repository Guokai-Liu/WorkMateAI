import { useEffect, useRef, useState } from "react";
import { BookOpen, ChevronDown } from "lucide-react";
import { ApiError, request, type Citation } from "./api";

type Location =
  | { format: "pdf"; page: number; page_end?: number }
  | {
      format: "docx";
      paragraph?: number;
      table?: number;
      row?: number;
      column?: number;
    };

type Source = Citation & {
  text: string;
  start: number;
  end: number;
  chunk_start: number;
  format?: string;
  location?: Location | null;
};

function locate(source: Source) {
  const location = source.location;
  if (location?.format === "pdf") {
    return location.page_end && location.page_end !== location.page
      ? `PDF 第 ${location.page}–${location.page_end} 页`
      : `PDF 第 ${location.page} 页`;
  }
  if (location?.format === "docx") {
    if (location.table != null)
      return `DOCX 表格 ${location.table} · 第 ${location.row} 行第 ${location.column} 列`;
    if (location.paragraph != null) return `DOCX 第 ${location.paragraph} 段`;
  }
  return `第 ${source.first_paragraph}–${source.last_paragraph} 段`;
}

export function Sources({
  items,
  deny,
}: {
  items: Citation[];
  deny: () => void;
}) {
  const [current, setCurrent] = useState("");
  const [source, setSource] = useState<Source>();
  const [error, setError] = useState(false);
  const highlight = useRef<HTMLElement>(null);
  useEffect(() => {
    if (source) highlight.current?.scrollIntoView?.({ block: "center" });
  }, [source]);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  async function open(id: string) {
    pending.current?.abort();
    setSource(undefined);
    setError(false);
    if (current === id) {
      setCurrent("");
      return;
    }
    setCurrent(id);
    const ctrl = new AbortController();
    pending.current = ctrl;
    try {
      const result = await request<Source>(
        "/citations/" + encodeURIComponent(id),
        ctrl.signal,
      );
      if (ctrl.signal.aborted) return;
      if (
        result.id !== id ||
        result.start < 0 ||
        result.end <= result.start ||
        result.end > Array.from(result.text).length
      )
        throw Error();
      setSource(result);
    } catch (e) {
      if (ctrl.signal.aborted) return;
      if (e instanceof ApiError && [401, 403, 404, 410].includes(e.status)) {
        deny();
        return;
      }
      setError(true);
    }
  }
  const chars = Array.from(source?.text ?? "");
  return (
    <section className="sources" aria-label="回答依据">
      <strong>
        <BookOpen size={15} /> 核对原文
      </strong>
      {items.map((item) => (
        <div key={item.id}>
          <button
            aria-expanded={current === item.id}
            onClick={() => void open(item.id)}
          >
            <span>
              {item.claim_no} ·{" "}
              {item.preview ? item.preview + "…" : item.heading}
            </span>
            <small>
              {item.format ? item.format.toUpperCase() + " · " : ""}
              {item.title} · 第 {item.revision} 版 · {item.heading}
            </small>
            <ChevronDown size={14} />
          </button>
          {current === item.id &&
            (source ? (
              <div className="source-detail">
                <small>
                  {source.filename} · 当前有效 · {locate(source)}
                </small>
                <p>
                  {chars.slice(0, source.start).join("")}
                  <mark ref={highlight}>
                    {chars.slice(source.start, source.end).join("")}
                  </mark>
                  {chars.slice(source.end).join("")}
                </p>
              </div>
            ) : (
              <p role="status">
                {error
                  ? "暂时无法读取，收起后可重新核对。"
                  : "正在核对访问权限…"}
              </p>
            ))}
        </div>
      ))}
    </section>
  );
}
