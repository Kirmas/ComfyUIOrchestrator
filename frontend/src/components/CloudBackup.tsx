import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { getApiBaseUrl } from "../api/client";
import { systemApi } from "../api/endpoints";
import { useT } from "../i18n";
import type { TKey } from "../locales/en";
import type {
  CloudBackupEntry,
  CloudBackupOperation,
  CloudBackupOverview,
  CloudProviderId,
  CloudProviderStatus,
} from "../types";
import { formatBytes } from "../utils";

const ACTIVE_STATUSES: CloudBackupOperation["status"][] = [
  "preparing",
  "archiving",
  "uploading",
  "pruning",
  "downloading",
  "verifying",
  "applying",
  "restarting",
];

const PROVIDER_ORDER: CloudProviderId[] = ["onedrive", "gdrive"];
const AUTH_COMMANDS: Record<CloudProviderId, string> = {
  onedrive: 'rclone authorize "onedrive"',
  gdrive: 'rclone authorize "drive"',
};

function formatEta(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "";
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function providerLabel(id: CloudProviderId | string, t: ReturnType<typeof useT>): string {
  if (id === "onedrive") return t("cloudBackup.provider.onedrive");
  if (id === "gdrive") return t("cloudBackup.provider.gdrive");
  return id;
}

function phaseText(op: CloudBackupOperation, t: ReturnType<typeof useT>): string {
  const key = `cloudBackup.phase.${op.status}` as TKey;
  return t(key, { provider: providerLabel(op.provider ?? "", t) });
}

function ProviderCard({
  provider,
  mediaBytes,
  busy,
  rcloneAvailable,
  onOverview,
  onRequestRestore,
}: {
  provider: CloudProviderStatus;
  mediaBytes: number;
  busy: boolean;
  rcloneAvailable: boolean;
  onOverview: (next: CloudBackupOverview) => void;
  onRequestRestore: (providerId: CloudProviderId, entry: CloudBackupEntry) => void;
}) {
  const t = useT();
  const [token, setToken] = useState("");
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [connecting, setConnecting] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const label = providerLabel(provider.id, t);
  const authCmd = AUTH_COMMANDS[provider.id];
  const quotaFree = provider.quota?.free;
  const quotaTotal = provider.quota?.total;
  const backups = provider.backups ?? [];
  const recommendedFree = mediaBytes > 0 ? mediaBytes * 2 : 0;
  const lowSpace = typeof quotaFree === "number" && recommendedFree > 0 && quotaFree < recommendedFree;

  const copyCmd = async () => {
    try {
      await navigator.clipboard.writeText(authCmd);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard may be unavailable on plain HTTP LAN; leave command selectable.
    }
  };

  const connect = async () => {
    if (!token.trim()) return;
    setConnecting(true);
    setError(null);
    try {
      const next = await systemApi.connectCloudProvider(provider.id, {
        token: token.trim(),
        client_id: clientId.trim() || undefined,
        client_secret: clientSecret.trim() || undefined,
      });
      setToken("");
      setClientId("");
      setClientSecret("");
      onOverview(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setConnecting(false);
    }
  };

  const disconnect = async () => {
    if (!window.confirm(t("cloudBackup.confirmDisconnect", { provider: label }))) return;
    setError(null);
    try {
      const next = await systemApi.disconnectCloudProvider(provider.id);
      onOverview(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div
      style={{
        border: "1px solid var(--border)",
        borderRadius: 6,
        padding: 12,
        display: "flex",
        flexDirection: "column",
        gap: 8,
        background: "rgba(255,255,255,0.02)",
      }}
    >
      <div className="node-cell-header" style={{ marginBottom: 0 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <strong>{label}</strong>
          <span className="status-pill" style={provider.connected ? { color: "#4ade80" } : undefined}>
            {t(provider.connected ? "cloudBackup.connected" : "cloudBackup.disconnected")}
          </span>
          {provider.connected && provider.account && (
            <span style={{ fontSize: 12, color: "var(--text-dim)" }}>{provider.account}</span>
          )}
        </div>
        {provider.connected && (
          <button disabled={busy} onClick={disconnect}>
            {t("cloudBackup.disconnect")}
          </button>
        )}
      </div>

      {provider.connected && typeof quotaFree === "number" && typeof quotaTotal === "number" && (
        <div style={{ fontSize: 12, color: lowSpace ? "#fbbf24" : "var(--text-dim)" }}>
          {t("cloudBackup.quota", { free: formatBytes(quotaFree), total: formatBytes(quotaTotal) })}
          {lowSpace && ` — ${t("cloudBackup.quotaLow", { need: formatBytes(recommendedFree) })}`}
        </div>
      )}

      {provider.error && <div className="error-text" style={{ fontSize: 12 }}>{provider.error}</div>}
      {error && <div className="error-text" style={{ fontSize: 12 }}>{error}</div>}

      {!provider.connected ? (
        <div style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 12 }}>
          <div style={{ color: "var(--text-dim)" }}>{t("cloudBackup.setupStep1")}</div>
          <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
            <code
              style={{
                flex: 1,
                minWidth: 200,
                padding: "4px 8px",
                background: "rgba(0,0,0,0.28)",
                border: "1px solid var(--border)",
                borderRadius: 4,
                userSelect: "all",
              }}
            >
              {authCmd}
            </code>
            <button type="button" onClick={copyCmd}>
              {t(copied ? "cloudBackup.copied" : "cloudBackup.copy")}
            </button>
          </div>
          <div style={{ color: "var(--text-dim)" }}>{t("cloudBackup.setupStep2")}</div>
          <textarea
            rows={3}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder={t("cloudBackup.tokenPlaceholder")}
            style={{ width: "100%", fontFamily: "monospace", fontSize: 11, resize: "vertical" }}
          />
          <details style={{ fontSize: 11, color: "var(--text-dim)" }}>
            <summary style={{ cursor: "pointer" }}>{t("cloudBackup.advanced")}</summary>
            <div className="power-grid" style={{ marginTop: 6 }}>
              <label>
                {t("cloudBackup.clientId")}
                <input type="text" value={clientId} onChange={(e) => setClientId(e.target.value)} />
              </label>
              <label>
                {t("cloudBackup.clientSecret")}
                <input type="password" value={clientSecret} onChange={(e) => setClientSecret(e.target.value)} />
              </label>
            </div>
          </details>
          <div className="node-actions">
            <button
              className="primary"
              disabled={!rcloneAvailable || connecting || !token.trim()}
              onClick={connect}
            >
              {t(connecting ? "cloudBackup.connecting" : "cloudBackup.connect")}
            </button>
          </div>
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          {backups.length === 0 ? (
            <div style={{ fontSize: 12, color: "var(--text-dim)" }}>{t("cloudBackup.noBackups")}</div>
          ) : (
            backups.map((entry) => (
              <div
                key={entry.filename}
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 8,
                  padding: "6px 8px",
                  border: "1px solid var(--border)",
                  borderRadius: 4,
                  flexWrap: "wrap",
                }}
              >
                <div style={{ fontSize: 12, minWidth: 0 }}>
                  <div style={{ fontWeight: 600 }}>
                    {entry.created_at ? new Date(entry.created_at).toLocaleString() : entry.id}
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-dim)" }}>
                    {formatBytes(entry.archive_bytes)} · {entry.compression} · AES-256
                    {typeof entry.media_bytes === "number" ? ` · ${t("cloudBackup.originalSize", { size: formatBytes(entry.media_bytes) })}` : ""}
                    {typeof entry.asset_count === "number" ? ` · ${t("cloudBackup.assetsCount", { n: entry.asset_count })}` : ""}
                  </div>
                </div>
                <button disabled={busy} onClick={() => onRequestRestore(provider.id, entry)}>
                  {t("cloudBackup.restore")}
                </button>
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}

export function CloudBackupSection() {
  const t = useT();
  const [overview, setOverview] = useState<CloudBackupOverview | null>(null);
  const [mediaBytes, setMediaBytes] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [savedMsg, setSavedMsg] = useState(false);
  const [restoredMsg, setRestoredMsg] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  // Form state
  const [password, setPassword] = useState("");
  const [folder, setFolder] = useState("ComfyOrchestratorBackups");
  const [keep, setKeep] = useState(2);
  const [enabled, setEnabled] = useState(false);
  const [scheduleDay, setScheduleDay] = useState(6);
  const [scheduleHour, setScheduleHour] = useState(3);
  const [formDirty, setFormDirty] = useState(false);

  // Restore confirmation modal state
  const [restoreTarget, setRestoreTarget] = useState<{ provider: CloudProviderId; entry: CloudBackupEntry } | null>(null);
  const [restorePassword, setRestorePassword] = useState("");
  const [restoreBusy, setRestoreBusy] = useState(false);

  const syncFormFromOverview = useCallback(
    (data: CloudBackupOverview, force = false) => {
      if (force || !formDirty) {
        setFolder(data.config.folder);
        setKeep(data.config.keep);
        setEnabled(data.config.enabled);
        setScheduleDay(data.config.schedule_day);
        setScheduleHour(data.config.schedule_hour);
      }
    },
    [formDirty],
  );

  const load = useCallback(
    async (forceForm = false) => {
      try {
        const data = await systemApi.cloudBackup();
        setOverview(data);
        syncFormFromOverview(data, forceForm);
        setError(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [syncFormFromOverview],
  );

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await systemApi.cloudBackup();
        if (cancelled) return;
        setOverview(data);
        syncFormFromOverview(data, true);
        setError(null);
        const needsRefresh =
          data.rclone_available &&
          !ACTIVE_STATUSES.includes(data.operation.status) &&
          PROVIDER_ORDER.some((p) => data.providers[p]?.connected && data.providers[p]?.refreshed_at == null);
        if (needsRefresh) {
          setRefreshing(true);
          try {
            const refreshed = await systemApi.refreshCloudBackup();
            if (!cancelled) setOverview(refreshed);
          } catch {
            // Non-fatal; user can click Refresh manually.
          } finally {
            if (!cancelled) setRefreshing(false);
          }
        }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      }
    })();
    systemApi
      .storage()
      .then((s) => {
        if (!cancelled) setMediaBytes(s.size_bytes);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  const op = overview?.operation;
  const active = Boolean(op && ACTIVE_STATUSES.includes(op.status));
  const restarting = op?.status === "restarting";

  // Poll while an operation is active; after "restarting", wait for /api/health to recover.
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(async () => {
      if (restarting) {
        try {
          const res = await fetch(`${getApiBaseUrl()}/api/health`);
          if (res.ok) {
            setRestoredMsg(true);
            await load(true);
          }
        } catch {
          // Server is restarting; keep polling.
        }
        return;
      }
      try {
        const next = await systemApi.cloudBackup();
        setOverview(next);
      } catch {
        // Transient network error while restarting/busy.
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [active, restarting, load]);

  const anyConnected = overview ? PROVIDER_ORDER.some((p) => overview.providers[p].connected) : false;

  const saveConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSavedMsg(false);
    try {
      const next = await systemApi.updateCloudBackupConfig({
        enabled,
        folder: folder.trim(),
        keep,
        schedule_day: scheduleDay,
        schedule_hour: scheduleHour,
        password: password || undefined,
      });
      setPassword("");
      setFormDirty(false);
      setOverview(next);
      syncFormFromOverview(next, true);
      setSavedMsg(true);
      window.setTimeout(() => setSavedMsg(false), 2500);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const refresh = async () => {
    setRefreshing(true);
    setError(null);
    try {
      const next = await systemApi.refreshCloudBackup();
      setOverview(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRefreshing(false);
    }
  };

  const runBackup = async () => {
    setError(null);
    setRestoredMsg(false);
    try {
      const next = await systemApi.runCloudBackup();
      setOverview(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const cancelOp = async () => {
    setError(null);
    try {
      await systemApi.cancelCloudBackup();
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const confirmRestore = async () => {
    if (!restoreTarget) return;
    setRestoreBusy(true);
    setError(null);
    setRestoredMsg(false);
    try {
      const next = await systemApi.restoreCloudBackup({
        provider: restoreTarget.provider,
        filename: restoreTarget.entry.filename,
        password: restorePassword || undefined,
      });
      setRestoreTarget(null);
      setRestorePassword("");
      setOverview(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRestoreBusy(false);
    }
  };

  const canBackup = Boolean(
    overview?.rclone_available && overview.config.has_password && anyConnected && !active,
  );

  return (
    <div className="settings-section">
      <div className="node-cell-header" style={{ flexWrap: "wrap", gap: 8 }}>
        <h2 style={{ margin: 0 }}>{t("cloudBackup.title")}</h2>
        <div className="node-actions" style={{ marginTop: 0 }}>
          <button
            className="primary"
            disabled={!canBackup}
            title={!overview?.config.has_password ? t("cloudBackup.passwordRequired") : undefined}
            onClick={runBackup}
          >
            {t("cloudBackup.backupNow")}
          </button>
          <button disabled={refreshing || active || !overview?.rclone_available} onClick={refresh}>
            {t(refreshing ? "cloudBackup.refreshing" : "cloudBackup.refresh")}
          </button>
        </div>
      </div>

      <p style={{ fontSize: 12, color: "var(--text-dim)", marginTop: 4 }}>{t("cloudBackup.hint")}</p>

      {overview && !overview.rclone_available && (
        <div className="error-text" style={{ fontSize: 12, marginBottom: 8 }}>
          {t("cloudBackup.rcloneMissing")}
        </div>
      )}
      {overview && overview.rclone_available && !overview.rclone_modern && (
        <div style={{ fontSize: 12, color: "#fbbf24", marginBottom: 8 }}>
          {t("cloudBackup.rcloneOld", { version: overview.rclone_version ?? "?" })}
        </div>
      )}
      {overview && !overview.zstd_available && (
        <div style={{ fontSize: 12, color: "#fbbf24", marginBottom: 8 }}>
          {t("cloudBackup.zstdMissing")}
        </div>
      )}

      {error && (
        <div className="error-text" style={{ fontSize: 12, marginBottom: 8 }}>
          {error}
        </div>
      )}

      {restarting && (
        <div style={{ fontSize: 12, color: "#fbbf24", marginBottom: 8 }}>
          {t("cloudBackup.restarting")}
        </div>
      )}

      {restoredMsg && !active && (
        <div style={{ fontSize: 12, color: "#4ade80", marginBottom: 8 }}>
          {t("cloudBackup.restoredDone")}
        </div>
      )}

      {/* Live operation progress */}
      {op && op.status !== "idle" && (active || op.status === "error" || op.status === "done") && (
        <div
          style={{
            border: "1px solid var(--border)",
            borderRadius: 6,
            padding: 10,
            marginBottom: 10,
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, fontSize: 12 }}>
            <span>
              <strong>{phaseText(op, t)}</strong>
              {active && op.bytes_total > 0 && ` · ${op.progress_pct.toFixed(0)}%`}
            </span>
            {active && op.cancellable && (
              <button onClick={cancelOp}>{t("cloudBackup.cancel")}</button>
            )}
          </div>

          {active && (
            <div style={{ height: 6, background: "rgba(255,255,255,0.1)", borderRadius: 3, overflow: "hidden" }}>
              <div
                style={{
                  width: `${Math.min(100, Math.max(2, op.progress_pct))}%`,
                  height: "100%",
                  background: "var(--accent, #3b82f6)",
                  transition: "width 0.3s ease",
                }}
              />
            </div>
          )}

          {active && (op.bytes_total > 0 || op.speed_bps > 0) && (
            <div style={{ fontSize: 11, color: "var(--text-dim)" }}>
              {formatBytes(op.bytes_done)}
              {op.bytes_total > 0 ? ` / ${formatBytes(op.bytes_total)}` : ""}
              {op.speed_bps > 0 ? ` · ${formatBytes(op.speed_bps)}/s` : ""}
              {op.eta_seconds != null ? ` · ${t("cloudBackup.eta", { eta: formatEta(op.eta_seconds) })}` : ""}
            </div>
          )}

          {op.error && (
            <div className="error-text" style={{ fontSize: 12 }}>
              {op.error}
            </div>
          )}

          {Object.keys(op.results).length > 0 && (
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", fontSize: 11 }}>
              {Object.entries(op.results).map(([pid, res]) => (
                <span key={pid} className="status-pill" style={{ color: res.ok ? "#4ade80" : "#f87171" }}>
                  {providerLabel(pid, t)}: {res.ok ? t("cloudBackup.resultOk") : res.error}
                  {res.ok && res.pruned && res.pruned.length > 0
                    ? ` (${t("cloudBackup.resultPruned", { n: res.pruned.length })})`
                    : ""}
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Status summary */}
      {overview && (
        <div style={{ display: "flex", flexDirection: "column", gap: 2, fontSize: 12, color: "var(--text-dim)", marginBottom: 10 }}>
          {overview.last_backup && (
            <div>
              {overview.last_backup.ok
                ? t("cloudBackup.lastBackup", {
                    at: new Date(overview.last_backup.at).toLocaleString(),
                    size: formatBytes(overview.last_backup.archive_bytes),
                  })
                : t("cloudBackup.lastBackupFailed", {
                    at: new Date(overview.last_backup.at).toLocaleString(),
                  })}
            </div>
          )}
          {overview.next_run_at && overview.config.enabled && (
            <div>{t("cloudBackup.nextRun", { at: new Date(overview.next_run_at).toLocaleString() })}</div>
          )}
          {overview.last_restore && (
            <div>
              {t("cloudBackup.lastRestore", {
                at: new Date(overview.last_restore.at).toLocaleString(),
                provider: providerLabel(overview.last_restore.provider, t),
              })}
            </div>
          )}
        </div>
      )}

      {/* Settings form */}
      <form onSubmit={saveConfig} style={{ marginBottom: 12 }}>
        <div className="power-grid">
          <label>
            {t("cloudBackup.password")}
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={
                overview?.config.has_password
                  ? t("cloudBackup.passwordSaved")
                  : t("cloudBackup.passwordPlaceholder")
              }
            />
          </label>
          <label>
            {t("cloudBackup.folder")}
            <input
              type="text"
              value={folder}
              onChange={(e) => {
                setFolder(e.target.value);
                setFormDirty(true);
              }}
            />
          </label>
          <label>
            {t("cloudBackup.keep")}
            <select
              value={keep}
              onChange={(e) => {
                setKeep(Number(e.target.value));
                setFormDirty(true);
              }}
            >
              <option value={1}>1</option>
              <option value={2}>2</option>
            </select>
          </label>
          <label className="power-checkbox">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => {
                setEnabled(e.target.checked);
                setFormDirty(true);
              }}
            />
            {t("cloudBackup.enableWeekly")}
          </label>
          {enabled && (
            <>
              <label>
                {t("cloudBackup.day")}
                <select
                  value={scheduleDay}
                  onChange={(e) => {
                    setScheduleDay(Number(e.target.value));
                    setFormDirty(true);
                  }}
                >
                  {[0, 1, 2, 3, 4, 5, 6].map((d) => (
                    <option key={d} value={d}>
                      {t(`cloudBackup.day.${d}` as TKey)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                {t("cloudBackup.hour")}
                <select
                  value={scheduleHour}
                  onChange={(e) => {
                    setScheduleHour(Number(e.target.value));
                    setFormDirty(true);
                  }}
                >
                  {Array.from({ length: 24 }, (_, h) => (
                    <option key={h} value={h}>
                      {String(h).padStart(2, "0")}:00
                    </option>
                  ))}
                </select>
              </label>
            </>
          )}
        </div>
        <div className="node-actions" style={{ marginTop: 8, alignItems: "center" }}>
          <button type="submit" disabled={active}>
            {t("cloudBackup.save")}
          </button>
          {savedMsg && <span style={{ fontSize: 12, color: "#4ade80" }}>{t("cloudBackup.saved")}</span>}
        </div>
      </form>

      {/* Provider cards: OneDrive + Google Drive */}
      {overview && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(280px, 1fr))", gap: 10 }}>
          {PROVIDER_ORDER.map((pid) => (
            <ProviderCard
              key={pid}
              provider={overview.providers[pid]}
              mediaBytes={mediaBytes}
              busy={active}
              rcloneAvailable={overview.rclone_available}
              onOverview={(next) => setOverview(next)}
              onRequestRestore={(providerId, entry) => {
                setRestoreTarget({ provider: providerId, entry });
                setRestorePassword("");
                setError(null);
              }}
            />
          ))}
        </div>
      )}

      {/* 1-Click Restore confirmation modal */}
      {restoreTarget &&
        createPortal(
          <div className="image-modal-backdrop" onClick={() => !restoreBusy && setRestoreTarget(null)}>
            <div className="power-modal" onClick={(e) => e.stopPropagation()} style={{ maxWidth: 460 }}>
              <div className="power-modal-header">
                <div className="power-modal-title">
                  {t("cloudBackup.restoreTitle", { provider: providerLabel(restoreTarget.provider, t) })}
                </div>
                <button disabled={restoreBusy} onClick={() => setRestoreTarget(null)}>
                  {t("common.close")}
                </button>
              </div>
              <div style={{ fontSize: 12, marginBottom: 8 }}>
                <strong>
                  {restoreTarget.entry.created_at
                    ? new Date(restoreTarget.entry.created_at).toLocaleString()
                    : restoreTarget.entry.id}
                </strong>{" "}
                · {formatBytes(restoreTarget.entry.archive_bytes)}
                {typeof restoreTarget.entry.asset_count === "number"
                  ? ` · ${t("cloudBackup.assetsCount", { n: restoreTarget.entry.asset_count })}`
                  : ""}
              </div>
              <p style={{ fontSize: 12, color: "#fbbf24", margin: "0 0 10px" }}>
                {t("cloudBackup.restoreWarning")}
              </p>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12, marginBottom: 12 }}>
                {t("cloudBackup.restorePassword")}
                <input
                  type="password"
                  value={restorePassword}
                  onChange={(e) => setRestorePassword(e.target.value)}
                  placeholder={
                    overview?.config.has_password
                      ? t("cloudBackup.passwordSaved")
                      : t("cloudBackup.passwordPlaceholder")
                  }
                />
              </label>
              <div className="power-modal-actions">
                <button disabled={restoreBusy} onClick={() => setRestoreTarget(null)}>
                  {t("common.cancel")}
                </button>
                <button
                  className="primary"
                  style={{ background: "#dc2626", borderColor: "#dc2626" }}
                  disabled={restoreBusy || (!overview?.config.has_password && !restorePassword)}
                  onClick={confirmRestore}
                >
                  {t("cloudBackup.restoreConfirm")}
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
