import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { bridgeApi, systemApi } from "../api/endpoints";
import { useT } from "../i18n";
import type { PowerOverview, PowerStatus, PowerTestResult } from "../types";

type Listener = (overview: PowerOverview | null) => void;

let currentOverview: PowerOverview | null = null;
const listeners = new Set<Listener>();
let pollTimer: number | null = null;
let pollInFlight = false;

function clearPollTimer(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function scheduleNextPoll(state: PowerStatus["state"] | undefined): void {
  clearPollTimer();
  if (listeners.size === 0) return;
  const active = state === "waiting_idle" || state === "countdown" || state === "shutting_down";
  pollTimer = window.setTimeout(runPoll, active ? 1000 : 5000);
}

function runPoll(): void {
  if (listeners.size === 0 || pollInFlight) return;
  pollInFlight = true;
  systemApi
    .power()
    .then((data) => {
      currentOverview = data;
      for (const listener of listeners) listener(data);
      scheduleNextPoll(data.status.state);
    })
    .catch(() => {
      scheduleNextPoll(currentOverview?.status.state);
    })
    .finally(() => {
      pollInFlight = false;
    });
}

function setSharedOverview(overview: PowerOverview): void {
  currentOverview = overview;
  for (const listener of listeners) listener(overview);
  scheduleNextPoll(overview.status.state);
}

function usePowerOverview(): PowerOverview | null {
  const [overview, setOverview] = useState<PowerOverview | null>(currentOverview);

  useEffect(() => {
    listeners.add(setOverview);
    if (currentOverview) {
      setOverview(currentOverview);
    }
    if (listeners.size === 1) {
      runPoll();
    } else if (pollTimer === null && !pollInFlight) {
      scheduleNextPoll(currentOverview?.status.state);
    }
    return () => {
      listeners.delete(setOverview);
      if (listeners.size === 0) {
        clearPollTimer();
      }
    };
  }, []);

  return overview;
}

function formatBlockers(blockers: string[], t: ReturnType<typeof useT>): string {
  return blockers
    .map((b) => {
      if (b.startsWith("chats:")) return t("power.blockerChats", { n: b.slice(6) });
      if (b.startsWith("jobs:")) return t("power.blockerJobs", { n: b.slice(5) });
      if (b === "storage_migration") return t("power.blockerMigration");
      if (b === "cloud_backup") return t("power.blockerCloudBackup");
      return b;
    })
    .join(", ");
}

function describeStatus(status: PowerStatus, t: ReturnType<typeof useT>): string {
  if (status.state === "waiting_idle") {
    const blockers = formatBlockers(status.active_blockers, t);
    return blockers ? t("power.statusWaiting", { blockers }) : t("power.statusWaitingSimple");
  }
  if (status.state === "countdown") {
    return t("power.statusCountdown", { seconds: status.remaining_seconds ?? 0 });
  }
  if (status.state === "shutting_down") {
    return t("power.statusShuttingDown");
  }
  if (status.state === "error") {
    return t("power.statusError", { error: status.error ?? "" });
  }
  return "";
}

/** Global bar rendered directly beneath the topbar whenever a host shutdown is
 * scheduled, counting down, in flight, or failed. */
export function PowerBanner() {
  const t = useT();
  const overview = usePowerOverview();
  const [busy, setBusy] = useState(false);

  const status = overview?.status;
  if (!status || status.state === "idle") return null;

  const cancel = async () => {
    setBusy(true);
    try {
      const next = await systemApi.cancelShutdown();
      setSharedOverview(next);
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const isDanger = status.state === "countdown" || status.state === "shutting_down" || status.state === "error";

  return (
    <div className={`power-banner ${isDanger ? "power-banner-danger" : "power-banner-waiting"}`} role="status">
      <div className="power-banner-text">
        <strong>{describeStatus(status, t)}</strong>
        {status.reason && <span className="power-banner-reason">— {status.reason}</span>}
        {status.requested_by === "agent" && <span className="power-banner-tag">({t("power.byAgent")})</span>}
      </div>
      {status.state !== "shutting_down" && (
        <button className="power-banner-cancel" disabled={busy} onClick={cancel}>
          {t(status.state === "error" ? "power.dismiss" : "power.cancel")}
        </button>
      )}
    </div>
  );
}

/** Topbar button (placed next to ConnectionBar) that opens a compact modal to
 * schedule/cancel Proxmox host shutdown from anywhere in the app. */
export function PowerButton({ onOpen }: { onOpen?: () => void } = {}) {
  const t = useT();
  const overview = usePowerOverview();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const pcs = overview?.pcs ?? [];
  if (!overview || (!overview.config.configured && !pcs.length)) return null;

  const { config, status } = overview;
  const scheduled = status.state === "waiting_idle" || status.state === "countdown";

  let label = t("power.button");
  let btnClass = "power-topbar-btn";
  if (status.state === "countdown") {
    label = `⏻ ${status.remaining_seconds ?? 0}s`;
    btnClass = "power-topbar-btn power-topbar-danger";
  } else if (status.state === "waiting_idle") {
    label = "⏻ …";
    btnClass = "power-topbar-btn power-topbar-waiting";
  } else if (status.state === "shutting_down" || status.state === "error") {
    btnClass = "power-topbar-btn power-topbar-danger";
  }

  const openModal = () => {
    setError(null);
    runPoll();
    setOpen(true);
    onOpen?.();
  };

  const scheduleIdle = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await systemApi.scheduleShutdown({ immediate: false });
      setSharedOverview(next);
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const shutdownNow = async () => {
    const targetNode = config.node || "Proxmox";
    if (!window.confirm(t("power.confirmImmediate", { node: targetNode }))) return;
    setBusy(true);
    setError(null);
    try {
      const next = await systemApi.scheduleShutdown({ immediate: true, reason: "Manual immediate shutdown" });
      setSharedOverview(next);
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const shutdownPc = async (pc: (typeof pcs)[number]) => {
    if (!window.confirm(t("power.confirmPc", { name: pc.name }))) return;
    setBusy(true);
    setError(null);
    try {
      await bridgeApi.pcControl(pc, "shutdown");
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      runPoll();
      setBusy(false);
    }
  };

  const cancel = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await systemApi.cancelShutdown();
      setSharedOverview(next);
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <button className={btnClass} onClick={openModal} title={config.configured ? config.node || t("power.title") : t("power.pcTitle")}>
        {label}
      </button>
      {open &&
        createPortal(
          <div className="image-modal-backdrop" onClick={() => setOpen(false)}>
            <div className="power-modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
              <div className="power-modal-header">
                <div className="power-modal-title">
                  <strong>{t(config.configured ? "power.title" : "power.pcTitle")}</strong>
                  {config.configured && config.node && <span className="power-modal-node">{config.node}</span>}
                </div>
                <button type="button" aria-label={t("power.close")} onClick={() => setOpen(false)}>
                  ✕
                </button>
              </div>

              {config.configured && status.state !== "idle" && (
                <div className="power-modal-status">
                  <div>{describeStatus(status, t)}</div>
                  {status.reason && <div style={{ color: "var(--text-dim)", fontSize: 12 }}>{status.reason}</div>}
                </div>
              )}

              {config.configured && status.state === "idle" && status.last_cancelled_reason && (
                <div style={{ fontSize: 12, color: "var(--text-dim)" }}>
                  {t("power.lastCancelled", { reason: status.last_cancelled_reason })}
                </div>
              )}

              {config.configured && <div className="power-modal-actions">
                {!scheduled && status.state !== "shutting_down" && (
                  <>
                    <button className="primary" disabled={busy} onClick={scheduleIdle}>
                      {t("power.shutdownWhenIdle")}
                    </button>
                    <button disabled={busy} style={{ color: "var(--danger)" }} onClick={shutdownNow}>
                      {t("power.shutdownNow")}
                    </button>
                  </>
                )}
                {scheduled && (
                  <button disabled={busy} style={{ color: "var(--danger)" }} onClick={cancel}>
                    {t("power.cancel")}
                  </button>
                )}
              </div>}

              {pcs.length > 0 && (
                <div className="power-modal-actions">
                  {config.configured && <strong className="power-pc-title">{t("power.pcTitle")}</strong>}
                  {pcs.map((pc) => (
                    <button type="button" key={pc.id} disabled={busy} style={{ color: "var(--danger)" }} onClick={() => shutdownPc(pc)}>
                      ⏻ {t("power.shutdownPc", { name: pc.name })}
                    </button>
                  ))}
                </div>
              )}

              {error && <div className="error-text">{error}</div>}
            </div>
          </div>,
          document.body,
        )}
    </>
  );
}

/** Settings section for configuring Proxmox VE API access (stored in
 * backend/.env; secret is never echoed back) and testing the connection. */
export function PowerSection() {
  const t = useT();
  const overview = usePowerOverview();
  const [url, setUrl] = useState("");
  const [node, setNode] = useState("");
  const [tokenId, setTokenId] = useState("");
  const [tokenSecret, setTokenSecret] = useState("");
  const [delaySeconds, setDelaySeconds] = useState("60");
  const [verifySsl, setVerifySsl] = useState(false);
  const [formLoaded, setFormLoaded] = useState(false);

  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [savedMsg, setSavedMsg] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<PowerTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const syncFormFrom = (data: PowerOverview) => {
    setUrl(data.config.url);
    setNode(data.config.node);
    setTokenId(data.config.token_id);
    setVerifySsl(data.config.verify_ssl);
    setDelaySeconds(String(data.config.delay_seconds));
    setFormLoaded(true);
  };

  useEffect(() => {
    if (overview && !formLoaded) {
      syncFormFrom(overview);
    }
  }, [overview, formLoaded]);

  useEffect(() => {
    systemApi
      .power()
      .then((data) => {
        setSharedOverview(data);
        if (!formLoaded) syncFormFrom(data);
      })
      .catch((err) => setError(err instanceof Error ? err.message : String(err)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const save = async () => {
    setBusy(true);
    setError(null);
    setSavedMsg(null);
    setTestResult(null);
    try {
      const parsedDelay = Number.parseInt(delaySeconds, 10);
      const next = await systemApi.updatePowerConfig({
        url,
        node,
        token_id: tokenId,
        token_secret: tokenSecret.trim() ? tokenSecret : undefined,
        verify_ssl: verifySsl,
        delay_seconds: Number.isFinite(parsedDelay) ? parsedDelay : undefined,
      });
      setTokenSecret("");
      setSharedOverview(next);
      syncFormFrom(next);
      setSavedMsg(t("power.saved"));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const test = async () => {
    setTesting(true);
    setError(null);
    setTestResult(null);
    try {
      const res = await systemApi.testPower();
      setTestResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const cfg = overview?.config;
  const status = overview?.status;

  return (
    <div className="settings-section">
      <h2>{t("power.title")}</h2>
      <p style={{ fontSize: 12, color: "var(--text-dim)", margin: "0 0 10px" }}>{t("power.hint")}</p>

      <div className="power-grid">
        <label>
          <span>{t("power.url")}</span>
          <input
            type="url"
            placeholder="https://192.168.0.2:8006"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
          />
        </label>
        <label>
          <span>{t("power.node")}</span>
          <input type="text" placeholder="pve" value={node} onChange={(e) => setNode(e.target.value)} />
        </label>
        <label>
          <span>{t("power.tokenId")}</span>
          <input
            type="text"
            placeholder="orchestrator@pve!power"
            value={tokenId}
            onChange={(e) => setTokenId(e.target.value)}
          />
        </label>
        <label>
          <span>{t("power.tokenSecret")}</span>
          <input
            type="password"
            autoComplete="off"
            placeholder={cfg?.has_token_secret ? t("power.secretSaved") : t("power.secretPlaceholder")}
            value={tokenSecret}
            onChange={(e) => setTokenSecret(e.target.value)}
          />
        </label>
        <label>
          <span>{t("power.delaySeconds")}</span>
          <input
            type="number"
            min={10}
            max={600}
            value={delaySeconds}
            onChange={(e) => setDelaySeconds(e.target.value)}
          />
        </label>
        <label className="power-checkbox">
          <input type="checkbox" checked={verifySsl} onChange={(e) => setVerifySsl(e.target.checked)} />
          <span>{t("power.verifySsl")}</span>
        </label>
      </div>

      <div className="inline-form" style={{ marginTop: 10 }}>
        <button className="primary" disabled={busy} onClick={save}>
          {t("power.save")}
        </button>
        <button disabled={busy || testing || !cfg?.configured} onClick={test}>
          {t(testing ? "power.testing" : "power.test")}
        </button>
        {savedMsg && <span style={{ fontSize: 12, color: "var(--success)" }}>{savedMsg}</span>}
      </div>

      {testResult && (
        <div
          style={{
            marginTop: 8,
            fontSize: 12,
            color: testResult.ok ? "var(--success)" : "var(--danger)",
          }}
        >
          {testResult.detail}
        </div>
      )}

      {status?.state === "idle" && status.last_cancelled_reason && (
        <div style={{ marginTop: 8, fontSize: 12, color: "var(--text-dim)" }}>
          {t("power.lastCancelled", { reason: status.last_cancelled_reason })}
        </div>
      )}

      {error && (
        <div className="error-text" style={{ marginTop: 8 }}>
          {error}
        </div>
      )}
    </div>
  );
}
