import { useLayoutEffect, useRef } from "react";
import { ArrowUp, Square } from "lucide-react";
type Props = {
  agent?: boolean;
  toggleAgent?: () => void;
  ragLabel?: string;
  ragSelected?: boolean;
  toggleRag?: () => void;
  knowledge?: boolean;
  toggle?: () => void;
  hybrid?: boolean;
  toggleHybrid?: () => void;
  hybridLabel?: string;
  draft: string;
  setDraft: (value: string) => void;
  disabled: boolean;
  readOnly: boolean;
  live: boolean;
  stop: () => void;
  send: (text: string) => void;
};
export function MessageComposer({
  agent,
  toggleAgent,
  knowledge,
  hybrid,
  toggleHybrid,
  hybridLabel,
  ragLabel,
  ragSelected,
  toggleRag,
  toggle,
  draft,
  setDraft,
  disabled,
  readOnly,
  live,
  stop,
  send,
}: Props) {
  const field = useRef<HTMLTextAreaElement>(null);
  const composing = useRef(false);
  useLayoutEffect(() => {
    const el = field.current;
    if (el) {
      el.style.height = "0px";
      el.style.height = Math.min(156, el.scrollHeight) + "px";
    }
  }, [draft, disabled]);
  return (
    <div className="composer">
      <textarea
        ref={field}
        rows={1}
        aria-label="消息"
        placeholder={
          agent
            ? "我名下有哪些设备？"
            : knowledge || hybrid || ragSelected
              ? "例如，电脑用了三年就一定能换吗？"
              : "给企知助手发送消息…"
        }
        value={draft}
        maxLength={4000}
        readOnly={readOnly}
        onChange={(e) => setDraft(e.target.value)}
        onCompositionStart={() => (composing.current = true)}
        onCompositionEnd={() => (composing.current = false)}
        onKeyDown={(e) => {
          if (
            e.key === "Enter" &&
            !e.shiftKey &&
            !composing.current &&
            !e.nativeEvent.isComposing &&
            e.keyCode !== 229
          ) {
            e.preventDefault();
            send(draft);
          }
        }}
      />
      <div className="tools">
        {toggle && (
          <button
            type="button"
            className="ask-policy"
            aria-pressed={!!knowledge}
            disabled={disabled || readOnly || live}
            onClick={toggle}
          >
            查制度
          </button>
        )}
        {toggleHybrid && (
          <button
            type="button"
            className="ask-policy"
            aria-pressed={!!hybrid}
            disabled={disabled || readOnly || live}
            onClick={toggleHybrid}
            title={hybridLabel}
          >
            混合检索
          </button>
        )}
        {toggleAgent && (
          <button
            type="button"
            className="ask-policy"
            aria-pressed={!!agent}
            disabled={disabled || readOnly || live}
            onClick={toggleAgent}
          >
            Agent
          </button>
        )}
        {ragLabel && (
          <button
            type="button"
            className="ask-policy"
            aria-pressed={!!ragSelected}
            disabled={disabled || readOnly || live}
            onClick={toggleRag}
          >
            {ragLabel}
          </button>
        )}
        <span>
          {draft.length > 3500
            ? draft.length + " / 4000"
            : "Enter 发送 · Shift + Enter 换行"}
        </span>
        {live ? (
          <button className="send stop" aria-label="停止生成" onClick={stop}>
            <Square fill="currentColor" />
          </button>
        ) : (
          <button
            className="send"
            aria-label="发送"
            disabled={disabled || !draft.trim()}
            onClick={() => send(draft)}
          >
            <ArrowUp />
          </button>
        )}
      </div>
    </div>
  );
}
