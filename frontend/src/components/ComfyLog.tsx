import { useEffect, useRef, useState } from "react";
import { logsApi } from "../api/endpoints";
import { useT } from "../i18n";
import { useComfyStatuses } from "../state/comfyStatus";
import type { ComfyLogLine, ComfyStatus } from "../types";
import { cx, formatDuration } from "../utils";

const DOT: Record<ComfyStatus["state"], string> = { working: "🟢", silent: "🟡", down: "🔴", idle: "⚪", unknown: "⚪" };

const gb = (bytes: number) => (bytes / 2 ** 30).toFixed(1);

/** "Is it alive or stuck" in one line, for the log page and a running cell. */
export function useComfyStateText() {
  const t = useT();
  return (s: ComfyStatus): string => {
    switch (s.state) {
      case "down":
        return t("comfyLog.down");
      case "idle":
        return t("comfyLog.idle");
      case "unknown":
        return t("comfyLog.unknown");
      case "silent":
        return t("comfyLog.silent", { duration: formatDuration(s.silent_s) });
      case "working":
        if (s.blocked) return t("comfyLog.blocked", { duration: formatDuration(s.silent_s) });
        if (!s.progress) return t("comfyLog.working");
        return [
          t("comfyLog.step", { step: s.progress.step, max: s.progress.max }),
          s.progress.remaining && t("comfyLog.remaining", { time: s.progress.remaining }),
        ]
          .filter(Boolean)
          .join(" · ");
    }
  };
}

/** Shown on a running grid cell: only when its ComfyUI looks wrong -- the
 * progress bar already covers the case where everything is fine. */
export function ComfyTrouble({ backendIds }: { backendIds: string[] }) {
  const { statuses } = useComfyStatuses(backendIds.length > 0);
  const text = useComfyStateText();
  const bad = statuses.filter((s) => backendIds.includes(s.id) && (s.state === "silent" || s.state === "down"));
  return (
    <>
      {bad.map((s) => (
        <div key={s.id} className="node-cell-hint" title={s.last_line ?? undefined}>
          {DOT[s.state]} {s.name}: {text(s)}
        </div>
      ))}
    </>
  );
}

export function ComfyLog() {
  const t = useT();
  const text = useComfyStateText();
  const { statuses, error } = useComfyStatuses();
  const [picked, setPicked] = useState<string | null>(null);
  const [lines, setLines] = useState<ComfyLogLine[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);

  // Until the person picks one, show the server that is doing something.
  const current =
    statuses.find((s) => s.id === picked) ??
    statuses.find((s) => s.state === "working" || s.state === "silent") ??
    statuses.find((s) => s.state === "idle") ??
    statuses[0];
  const id = current?.id;

  useEffect(() => {
    if (!id) return;
    let gone = false;
    setLines([]);
    pinned.current = true;
    const load = () =>
      logsApi.comfyLines(id).then(
        (r) => {
          if (gone) return;
          setLines(r.lines);
          setLoadError(null);
        },
        (e) => !gone && setLoadError(e instanceof Error ? e.message : String(e)),
      );
    load();
    const timer = setInterval(load, 3000);
    return () => {
      gone = true;
      clearInterval(timer);
    };
  }, [id]);

  useEffect(() => {
    const el = boxRef.current;
    if (el && pinned.current) el.scrollTop = el.scrollHeight;
  }, [lines]);

  if (!current) return <div className="node-cell-hint">{error ? t("logs.loadFailed") : t("comfyLog.none")}</div>;

  const vram =
    current.state !== "down" && current.vram_total > 0
      ? t("comfyLog.vram", { used: gb(current.vram_total - current.vram_free), total: gb(current.vram_total) })
      : null;

  return (
    <>
      <div className="comfy-log-servers">
        {statuses.map((s) => (
          <button key={s.id} className={cx(s.id === id && "active")} onClick={() => setPicked(s.id)}>
            {DOT[s.state]} {s.name}
          </button>
        ))}
      </div>
      <div className={cx("comfy-log-state", current.state)}>
        <strong>
          {DOT[current.state]} {text(current)}
        </strong>
        {current.state === "silent" && (
          <div>
            {t(current.blocked ? "comfyLog.blockedHint" : "comfyLog.silentHint")}
            {current.vram_moved_s != null && ` ${t("comfyLog.vramMoved", { duration: formatDuration(current.vram_moved_s) })}`}
          </div>
        )}
        <div className="node-cell-hint">
          {[vram, current.queue > 0 && t("comfyLog.queue", { n: current.queue }), current.progress?.rate].filter(Boolean).join(" · ")}
        </div>
        {current.progress && (
          <div className="progress-bar">
            <div className="progress-bar-fill" style={{ width: `${current.progress.percent}%` }} />
          </div>
        )}
      </div>
      {error && <div className="error-text">{t("logs.loadFailed")}</div>}
      {loadError && <div className="error-text">{loadError}</div>}
      {!current.log_available && <div className="error-text">{t("comfyLog.unavailable")}</div>}
      <div
        ref={boxRef}
        className="log-viewer"
        onScroll={(e) => {
          const el = e.currentTarget;
          pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
        }}
      >
        {lines.length === 0 && t("logs.empty")}
        {lines.map((line, i) => (
          <div key={i} className={cx("comfy-log-line", line.level)}>
            <span className="comfy-log-time">{line.t.slice(11, 19)}</span> {line.text}
          </div>
        ))}
      </div>
    </>
  );
}
