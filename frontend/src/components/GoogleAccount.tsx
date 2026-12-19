import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useT } from "../i18n";

export type GoogleAccount = {
  configured: boolean; balance?: number; set_at?: number; monthly_credit: number; reset_day: number;
  spent_24h: number; spent_30d: number; billing_url: string;
  recent: { t: number; op: string; model: string; usd: number }[];
};

export const usd = (v: number) => "$" + (v < 0.01 && v > 0 ? v.toFixed(4) : v.toFixed(2));

let cached: GoogleAccount | null | undefined;
let inflight: Promise<GoogleAccount | null> | null = null;
const listeners = new Set<(a: GoogleAccount | null) => void>();

function publish(a: GoogleAccount | null) {
  cached = a;
  for (const fn of listeners) fn(a);
}

export function refreshGoogleAccount(): Promise<GoogleAccount | null> {
  if (!inflight) {
    inflight = api.get<GoogleAccount>("/api/google/account").catch(() => null).finally(() => { inflight = null; });
    inflight.then(publish);
  }
  return inflight;
}

export function useGoogleAccount(enabled: boolean): GoogleAccount | null {
  const [account, setAccount] = useState<GoogleAccount | null>(cached ?? null);
  useEffect(() => {
    if (!enabled) return;
    listeners.add(setAccount);
    if (cached === undefined) refreshGoogleAccount();
    else setAccount(cached);
    return () => { listeners.delete(setAccount); };
  }, [enabled]);
  return enabled ? account : null;
}

export function GoogleAccountSection() {
  const t = useT();
  const account = useGoogleAccount(true);
  const [balance, setBalance] = useState("");
  const [monthly, setMonthly] = useState("");
  const [day, setDay] = useState("");
  const [error, setError] = useState("");
  useEffect(() => { refreshGoogleAccount(); }, []);
  return <div className="settings-section">
    <h2>Google Gemini API</h2>
    {account?.configured && account.balance !== undefined
      ? <p>{t("google.estimated")} <strong>{usd(account.balance)}</strong></p>
      : <p>{t("google.notSet")}</p>}
    {account && <p style={{ fontSize: 12, color: "var(--text-dim)" }}>
      {t("google.spent", { day: usd(account.spent_24h), month: usd(account.spent_30d) })}
    </p>}
    <p><a href={account?.billing_url ?? "https://aistudio.google.com/billing"} target="_blank" rel="noopener noreferrer">
      {t("google.openBilling")} ↗</a></p>
    <form className="inline-form" onSubmit={async e => {
      e.preventDefault();
      try {
        const updated = await api.put<GoogleAccount>("/api/google/account", {
          balance: balance === "" ? null : Number(balance),
          monthly_credit: monthly === "" ? account?.monthly_credit ?? 10 : Number(monthly),
          reset_day: day === "" ? account?.reset_day ?? 1 : Number(day),
        });
        publish(updated);
        setBalance(""); setMonthly(""); setDay(""); setError("");
      } catch (err) { setError(String(err)); }
    }}>
      <label>{t("google.correct")} <input type="number" step="0.01" min="0" value={balance} placeholder="$"
        onChange={e => setBalance(e.target.value)} style={{ width: 80 }} /></label>
      <label>{t("google.monthly")} <input type="number" step="0.01" min="0" value={monthly}
        placeholder={String(account?.monthly_credit ?? 10)} onChange={e => setMonthly(e.target.value)} style={{ width: 60 }} /></label>
      <label>{t("google.resetDay")} <input type="number" min="1" max="31" value={day}
        placeholder={String(account?.reset_day ?? 1)} onChange={e => setDay(e.target.value)} style={{ width: 50 }} /></label>
      <button>{t("tripo.savePlan")}</button>
    </form>
    <p style={{ fontSize: 12, color: "var(--text-dim)" }}>{t("google.hint")}</p>
    {account && account.recent.length > 0 && <details>
      <summary>{t("google.recent")}</summary>
      <ul style={{ fontSize: 12 }}>{account.recent.map(r =>
        <li key={r.t}>{new Date(r.t * 1000).toLocaleString()} · {r.op} · {r.model} · {usd(r.usd)}</li>)}</ul>
    </details>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
