import { useEffect, useRef, useState } from "react";
import { Monitor, Laptop, RefreshCw, X } from "lucide-react";
import { request, errorText } from "./api";

type Device = {
  asset_no: string;
  category: string;
  model: string;
  issued_on: string;
};

export function Devices({ csrf }: { csrf: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);
  const current = useRef<AbortController | undefined>(undefined);
  const [items, setItems] = useState<Device[]>();
  const [error, setError] = useState("");
  useEffect(() => () => current.current?.abort(), []);
  function dismiss() {
    current.current?.abort();
    dialog.current?.close();
    setOpen(false);
    setItems(undefined);
  }
  async function load() {
    current.current?.abort();
    const ctrl = new AbortController();
    current.current = ctrl;
    setItems(undefined);
    setError("");
    try {
      const data = await request<{ items: Device[] }>(
        "/me/devices",
        ctrl.signal,
        { csrf, read: true },
      );
      if (!ctrl.signal.aborted) setItems(data.items);
    } catch (e) {
      if (!ctrl.signal.aborted) setError(errorText(e));
    }
  }
  return (
    <>
      <button
        className="device-open"
        aria-label="我的设备"
        title="我的设备"
        onClick={() => {
          setOpen(true);
          void load();
        }}
      >
        <Laptop />
        <span>我的设备</span>
      </button>
      {open && (
        <dialog
          className="devices"
          aria-label="我的设备"
          ref={dialog}
          onCancel={dismiss}
        >
          <div className="device-title">
            <h2>我的设备</h2>
            <button aria-label="刷新设备" onClick={() => void load()}>
              <RefreshCw />
            </button>
            <button aria-label="关闭设备" onClick={dismiss}>
              <X />
            </button>
          </div>
          <p>仅显示本人在用设备 · 本地虚构台账</p>
          {error ? (
            <p role="alert">{error}</p>
          ) : !items ? (
            <p role="status">正在读取设备…</p>
          ) : !items.length ? (
            <p>你名下目前没有在用设备。</p>
          ) : (
            items.map((d) => (
              <div className="device-row" key={d.asset_no}>
                {d.category === "显示器" ? <Monitor /> : <Laptop />}
                <div>
                  <strong>
                    {d.category} · {d.model}
                  </strong>
                  <small>
                    {d.asset_no}　·　{d.issued_on} 领用
                  </small>
                </div>
                <span>在用</span>
              </div>
            ))
          )}
        </dialog>
      )}
    </>
  );
}
