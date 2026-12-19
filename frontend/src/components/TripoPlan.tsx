import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useT } from "../i18n";

type Account = { configured: boolean; plan?: string; monthly?: number; reset_day?: number;
  balance?: number; unknown?: number; alerts: string[]; check_failed?: boolean };

export const TRIPO_PLANS = ["Basic", "Starter", "Pro", "Advanced", "Max"];
let cachedPlan: string | null = null;
let cachedBalance: number | null | undefined = undefined;
let inflightBalance: Promise<number | null> | null = null;
const balanceListeners = new Set<(b: number | null) => void>();

function notifyBalance(next: number | null) {
  cachedBalance = next;
  for (const fn of balanceListeners) fn(next);
}

export function refreshTripoBalance(): Promise<number | null> {
  if (!inflightBalance) {
    inflightBalance = api.get<Account>("/api/tripo/account")
      .then(a => { cachedPlan = a.configured ? a.plan ?? null : null; return a; })
      .then(a => (a.configured && typeof a.balance === "number" ? a.balance : null))
      .catch(() => null)
      .finally(() => { inflightBalance = null; });
    inflightBalance.then(notifyBalance);
  }
  return inflightBalance;
}

export function useTripoBalance(enabled: boolean): number | null {
  const [balance, setBalance] = useState<number | null>(cachedBalance ?? null);
  useEffect(() => {
    if (!enabled) return;
    balanceListeners.add(setBalance);
    if (cachedBalance === undefined) refreshTripoBalance();
    else setBalance(cachedBalance);
    return () => { balanceListeners.delete(setBalance); };
  }, [enabled]);
  return enabled ? balance : null;
}

/** Configured Studio plan (null = unknown -> nothing is restricted). */
export function useTripoPlan(enabled: boolean): string | null {
  useTripoBalance(enabled);
  return enabled ? cachedPlan : null;
}

export function TripoPlan() {
  const t = useT();
  const [account, setAccount] = useState<Account | null>(null);
  const [plan, setPlan] = useState("Basic");
  const [monthly, setMonthly] = useState("");
  const [day, setDay] = useState("1");
  const [balance, setBalance] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    api.get<Account>("/api/tripo/account").then(a => {
      setAccount(a);
      if (a.configured) {
        setPlan(a.plan!);
        setMonthly(String(a.monthly));
        setDay(String(a.reset_day));
      }
    }).catch(e => setError(String(e)));
  }, []);
  return <form onSubmit={async e => {
    e.preventDefault();
    try {
      const updated = await api.put<Account>("/api/tripo/account", {plan, monthly:Number(monthly), reset_day:Number(day),
        balance:balance === "" ? null : Number(balance)});
      setAccount(updated);
      notifyBalance(updated.configured && typeof updated.balance === "number" ? updated.balance : null);
      setBalance("");
      setError("");
    } catch (err) { setError(String(err)); }
  }}>
    {account?.configured && <p>{t("tripo.estimated")} <strong>{account.balance}</strong>
      {!!account.unknown && <> · {t("tripo.unpriced")} {account.unknown}</>}</p>}
    <div className="inline-form">
      <label>{t("tripo.plan")} <select value={plan} onChange={e => setPlan(e.target.value)}>
        {["Basic","Starter","Pro","Advanced","Max"].map(x => <option key={x}>{x}</option>)}</select></label>
      <label>{t("tripo.monthly")} <input type="number" min="0" required value={monthly} onChange={e=>setMonthly(e.target.value)}/></label>
      <label>{t("tripo.reset")} <input type="number" min="1" max="31" required value={day} onChange={e=>setDay(e.target.value)}/></label>
      <label>{t("tripo.correct")} <input type="number" min="0" value={balance} onChange={e=>setBalance(e.target.value)}/></label>
      <button disabled={!account}>{t("tripo.savePlan")}</button>
    </div>
    {account?.alerts.map(a => <p role="alert" key={a}>{a === "prices" ? t("tripo.pricesChanged") : a === "catalog" ? t("tripo.catalogChanged") : t("tripo.versionChanged")}</p>)}
    {account?.check_failed && <p>{t("tripo.checkFailed")}</p>}
    {error && <p role="alert">{error}</p>}
  </form>;
}
