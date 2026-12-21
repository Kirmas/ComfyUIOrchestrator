import { useEffect, useRef, useState } from "react";
import { useT } from "../i18n";
import { copyTextToClipboard, cx, toAbsoluteUrl } from "../utils";

type Variant = "button" | "overlay" | "modal";

/** Copies an asset's direct absolute URL to the OS clipboard with brief
 * "copied" feedback. Shared across grid cells, thumbnail overlays, and
 * FullSizeModal. */
export function CopyLinkButton({
  url,
  variant = "button",
  className,
}: {
  url: string;
  variant?: Variant;
  className?: string;
}) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);

  if (!url) return null;

  const onCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await copyTextToClipboard(toAbsoluteUrl(url));
      setCopied(true);
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => setCopied(false), 2000);
    } catch {
      window.alert(t("logs.copyFailed"));
    }
  };

  const cls = cx(
    variant === "overlay" && "zoom-button copy-link-button",
    variant === "modal" && "image-modal-copy-link",
    className,
  );

  return (
    <button
      type="button"
      className={cls || undefined}
      onClick={onCopy}
      title={t("agent.copyLinkTitle")}
    >
      {variant === "overlay"
        ? copied ? "✓" : "🔗"
        : copied ? `✓ ${t("agent.copied")}` : `🔗 ${t("agent.copyLink")}`}
    </button>
  );
}
