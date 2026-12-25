import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { nodesApi } from "../api/endpoints";
import { useT } from "../i18n";
import { UPLOAD_ACCEPT } from "../dragUtils";

type Link = { name: string; url: string };

/** A failed Tripo cell whose file is finished in Studio: download it, upload it as the result, or let the server try again. */
export function TripoReadyFile({ nodeId }: { nodeId: string }) {
  const t = useT();
  // The result cell waiting for the file; null when there is nothing to take.
  const [target, setTarget] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [links, setLinks] = useState<Link[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const base = `/api/tripo/workflows/${nodeId}/file`;

  useEffect(() => {
    let live = true;
    api.get<{ node_id: string | null }>(base).then(r => { if (live) setTarget(r.node_id); }).catch(() => {});
    return () => { live = false; };
  }, [base]);

  if (!target) return null;

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await action();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return <div onClick={e => e.stopPropagation()}>
    <p>{t("tripo.fileReady")}</p>
    {/* Real links, not window.open: phones block a window opened after a request. */}
    {links.length
      ? links.map(link => <p key={link.url}><a href={link.url} target="_blank" rel="noopener noreferrer">⬇ {link.name}</a></p>)
      : <button disabled={busy} onClick={() => run(async () => setLinks(await api.post<Link[]>(`${base}/links`)))}>
          {t("tripo.fileLink")}</button>}
    <button disabled={busy} onClick={() => fileInput.current?.click()}>{t(busy ? "tripo.fileBusy" : "tripo.fileUpload")}</button>
    <input ref={fileInput} type="file" accept={UPLOAD_ACCEPT} multiple style={{ display: "none" }} onChange={e => {
      const files = Array.from(e.target.files ?? []);
      e.target.value = "";
      if (files.length) void run(async () => {
        for (const file of files) await nodesApi.uploadAsset(target, file);
        setTarget(null);
      });
    }} />
    <button disabled={busy} onClick={() => run(async () => { await api.post(`${base}/retry`); setTarget(null); })}>
      {t("tripo.fileRetry")}</button>
    {error && <div role="alert" className="error-text">{error}</div>}
  </div>;
}
