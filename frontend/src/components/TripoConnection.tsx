import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useT } from "../i18n";

import { TripoPlan } from "./TripoPlan";

type Status = { connected: boolean; pending: boolean };

export function TripoConnection() {
  const t = useT();
  const [status, setStatus] = useState<Status | null>(null);
  const [login, setLogin] = useState("");
  const [callback, setCallback] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = () => api.get<Status>("/api/tripo/status").then(setStatus);
  useEffect(() => { refresh().catch(e => setError(String(e))); }, []);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await action();
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return <div className="settings-section">
    <h2>Tripo Studio</h2>
    {status?.connected && <p>{t("tripo.connected")}</p>}
    <div className="inline-form">
      <button disabled={busy} onClick={() => run(async () => {
        const result = await api.post<{ url: string }>("/api/tripo/start");
        setLogin(result.url);
        setCallback("");
      })}>{t("tripo.start")}</button>
      {login && <a href={login} target="_blank" rel="noopener noreferrer">{t("tripo.signIn")}</a>}
      {status?.connected && <button disabled={busy} onClick={() => run(async () => {
        await api.delete("/api/tripo");
        setCallback("");
        setLogin("");
      })}>{t("tripo.disconnect")}</button>}
    </div>
    {status?.pending && <>
      <p>{t("tripo.instructions")}</p>
      <div className="inline-form">
        <input type="password" autoComplete="off" aria-label={t("tripo.address")} placeholder={t("tripo.address")}
          value={callback} onChange={e => setCallback(e.target.value)} />
        <button disabled={busy || !callback.trim()} onClick={() => run(async () => {
          await api.post("/api/tripo/finish", { url: callback });
          setCallback("");
          setLogin("");
        })}>{t("tripo.finish")}</button>
      </div>
    </>}
    <TripoPlan />
    {error && <p role="alert">{error}</p>}
  </div>;
}
