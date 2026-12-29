import { useEffect, useMemo, useRef, useState, type ComponentType } from "react";
import { ComfyTrouble } from "./ComfyLog";
import { createPortal } from "react-dom";
import { api, assetDownloadUrl, isAbortError, resolveAssetPreviewUrl, resolveAssetUrl } from "../api/client";
import { agentChatsApi, assetsApi, dashboardsApi, nodesApi, nodeTemplatesApi } from "../api/endpoints";
import { detectCropGroups, resolveCropImageField } from "../cropUtils";
import { isFileDrag, UPLOAD_ACCEPT } from "../dragUtils";
import { detectLayerMaskGroups, detectMaskGroups, resolveMaskImageField } from "../maskUtils";
import { evaluateMathExpression } from "../mathExpr";
import { assetClipboard, subgraphClipboard, useClipboardSlot } from "../clipboard";
import { assetFace, getDashboardFaceCached, invalidateDashboardFace, setDashboardFaceCached } from "../assetNodes";
import { isMeshCaptureBusy } from "../meshStills";
import { resolveSlotAsset } from "../slotResolution";
import { useProjectStore } from "../state/projectStore";
import { defaultInputsForSchema, groupTemplatesByCategory, slotFields } from "../templateUtils";
import { openAgentChat } from "../agentNav";
import type { AgentProviderInfo, Asset, AssetKind, Backend, Capability, Dashboard, InputRef, Job, NodeItem, NodeStatus, NodeTemplate, ParamField } from "../types";
import { useT, type TFunc } from "../i18n";
import { backendColors, cx, formatDuration } from "../utils";
import { capabilityUsesMultiAngleLora } from "../multiAngleLora";
import { capabilityUsesIdeogram4 } from "../ideogram4";
import { CaptionBoxEditor, type CaptionBgOption } from "./CaptionBoxEditor";
import { CopyLinkButton } from "./CopyLinkButton";
import { MeshProjectionEditor, BakeInputs, mapLabel, type Projection, type MapSettings } from "./MeshProjectionEditor";
import { CropPreview, type CropBox } from "./CropPreview";
import { MaskPreview } from "./MaskPreview";
import { TransplantPreview } from "./TransplantPreview";
import { VideoTrimPreview } from "./VideoTrimPreview";
import { VideoExtractFramePreview } from "./VideoExtractFramePreview";
import { IdeaTextPicker, MacroPreview } from "./IdeaTextPicker";
import { MultiAngleBuilder } from "./MultiAngleBuilder";
import { MeshThumb, MeshViewer, meshViewUrl, useMeshStill } from "./Mesh3D";
import { AssetNameDialog } from "./AssetNameDialog";
import { BridgeSendButton } from "./BridgeSend";
import { TripoReadyFile } from "./TripoReadyFile";
import { TRIPO_PLANS, refreshTripoBalance, useTripoBalance, useTripoPlan } from "./TripoPlan";
import { refreshGoogleAccount, useGoogleAccount, usd } from "./GoogleAccount";
import { ReferencePicker } from "./ReferencePicker";
import { ZoomableImage } from "./ZoomableImage";
import { ImageMarkup } from "./ImageMarkup";
import { captureVideoFrame, describeImageCapture, describeVideoCapture, withMarkedRegion } from "../previewCapture";
import { attachPreviewCaptureToAgent, getActiveProjectId } from "../state/agentDock";

function MeshRefThumb({ asset }: { asset: Asset }) {
  const url = useMeshStill(asset);
  if (url) {
    return <img src={url} alt="" style={{ width: 18, height: 18, objectFit: "cover", borderRadius: 2 }} />;
  }
  return <span>🧊</span>;
}

const STATUS_LABEL_KEY: Record<NodeStatus, `status.${NodeStatus}`> = {
  draft: "status.draft",
  queued: "status.queued",
  running: "status.running",
  done: "status.done",
  error: "status.error",
  discarded: "status.discarded",
};

function statusLabel(t: TFunc, status: NodeStatus): string {
  return t(STATUS_LABEL_KEY[status]);
}

// An int/float param field's input: typed text is kept as-is while the user
// is mid-edit (so "9/" isn't rejected the moment it's typed) and only
// evaluated as an arithmetic expression on commit (blur or Enter), e.g.
// "9/3" -> 3. Committing round()s to a whole number for "int" fields, then
// clamps to field.min/max same as the plain number input used to. An
// expression that doesn't fully parse (or divides by zero) is rejected --
// the typed text stays put with an error outline instead of silently
// becoming 0 or the previous value, so the user can see what to fix.
function NumericExprInput({
  t,
  value,
  min,
  max,
  round,
  onCommit,
}: {
  t: TFunc;
  value: number;
  min?: number;
  max?: number;
  round: boolean;
  onCommit: (value: number) => void;
}) {
  const [text, setText] = useState(String(value));
  const [invalid, setInvalid] = useState(false);

  // Follow external changes (reroll, another tab) while not being edited --
  // but a mid-edit invalid state is the user's own unfinished input, not
  // something to stomp on from underneath them.
  useEffect(() => {
    setText(String(value));
    setInvalid(false);
  }, [value]);

  const commit = () => {
    const evaluated = evaluateMathExpression(text);
    if (evaluated === null) {
      setInvalid(true);
      return;
    }
    let next = round ? Math.round(evaluated) : evaluated;
    if (min !== undefined) next = Math.max(min, next);
    if (max !== undefined) next = Math.min(max, next);
    setInvalid(false);
    setText(String(next));
    if (next !== value) onCommit(next);
  };

  return (
    <input
      type="text"
      inputMode="decimal"
      className={cx("numeric-expr-input", invalid && "numeric-expr-input-error")}
      value={text}
      title={invalid ? t("cell.numericExprError") : undefined}
      onChange={(e) => {
        setText(e.target.value);
        if (invalid) setInvalid(false);
      }}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          (e.target as HTMLInputElement).blur();
        }
      }}
    />
  );
}

/** The *original's* dimensions for the size tag.
 *
 * Prefers what the server read off the asset file's own prefix block: the old
 * fallback -- a loaded <img>'s naturalWidth -- now measures the 384x384
 * preview, not the picture. That fallback still earns its place for anything
 * the backend can't measure (a mesh), where the <img> is showing the original
 * anyway and so is still telling the truth. */
function assetDims(asset: Asset, loaded: { w: number; h: number } | undefined) {
  if (asset.width && asset.height) return { w: asset.width, h: asset.height };
  return loaded;
}

// Shared by CandidatesGrid and SingleOutput -- resolution (from the asset's
// prefix block, or the loaded <img> as a fallback) plus, when known, which
// backend produced this asset, in one overlay instead of two competing for the
// same bottom-of-thumbnail spot.
function AssetMetaTag({
  dims,
  backendName,
  channel,
  kind,
  seed,
}: {
  dims: { w: number; h: number } | undefined;
  channel?: string;
  backendName: string | undefined;
  kind?: AssetKind;
  seed?: number;
}) {
  // "image" is the overwhelming default (every ordinary generated picture),
  // so it's left unbadged -- anything else (mask, mesh, other, and whatever
  // AssetKind grows next) is worth flagging, generically, without a new
  // branch here every time a kind is added. Mesh doesn't actually reach this
  // component today (it renders via MeshThumb instead, which carries its own
  // vertex/triangle line), but the check isn't hand-tied to "mask" either way.
  const showKind = Boolean(kind) && kind !== "image";
  if (!dims && !channel && !backendName && !showKind && seed === undefined) return null;
  const parts = [channel, dims ? `${dims.w}×${dims.h}` : null, backendName ?? null].filter((p): p is string => p !== null);
  return (
    <span
      className="asset-meta-tag"
      title={[showKind ? kind : null, parts.join(" · "), seed !== undefined ? `seed ${seed}` : null].filter(Boolean).join(" · ")}
    >
      {/* Own line, smaller: sharing one row with dims/backend name pushed the
          backend name off the edge into an ellipsis (2026-08-13, reported
          against a real "MASK 2048×2048 · as..." cell). */}
      {showKind && <span className="asset-kind-tag">{kind!.toUpperCase()}</span>}
      {parts.length > 0 && <span className="asset-meta-line">{parts.join(" · ")}</span>}
      {seed !== undefined && <span className="asset-meta-line">🎲 {seed}</span>}
    </span>
  );
}

export interface Props {
  node: NodeItem;
  templates: NodeTemplate[];
  backends: Backend[];
  capabilities: Capability[];
  outputs: Asset[];
  compareActive: boolean;
  isComparingSource: boolean;
  // True for an asset node sitting inside a spanning workflow node's row
  // range that ISN'T that workflow's actual materialized output (Grid.tsx's
  // isWorkflowOutput) -- e.g. one manually loaded via Change 3's "+ asset" in
  // an otherwise-empty spanned row. Drives the "not this workflow's output"
  // badge in BaseAssetNodeView.
  isManualPlacement: boolean;
  // Armed via this node's own "+ ref elsewhere" button -- Grid.tsx is waiting
  // for a click on an empty cell to complete the RefAsset placement.
  isRefSource: boolean;
  // Armed via this workflow node's own "⧉" button -- Grid.tsx is waiting for a
  // click on an empty workflow cell to place a real copy of this node there
  // (nodesApi.duplicate). Same click-to-complete shape as isRefSource above,
  // deliberately a different gesture and a different result: a second
  // independent node carrying all of this one's local settings, not a pointer.
  isCopySource: boolean;
  registerRef: (nodeId: string, el: HTMLDivElement | null) => void;
  onCellClicked: (node: NodeItem) => void;
  onStartCompare: (node: NodeItem, asset: Asset) => void;
  onStartRef: (node: NodeItem) => void;
  onStartCopy: (node: NodeItem) => void;
  // Manual, one-shot recompute of a workflow node's own row-span, removing
  // any trailing EMPTY rows it doesn't actually need down to the minimum
  // (its input slot count, or further if one of its own outputs still
  // reaches lower) -- see Grid.tsx's shrinkWorkflowToFit for why this is a
  // deliberate button press rather than an automatic effect.
  onShrinkToFit: (node: NodeItem) => void;
  // Set for a workflow node that's the *creator* half of a collapsed chain
  // (see Grid.tsx's collapseInfoByNode and db/models.py's
  // Node.collapse_target_id docstring) -- assetId is the pass-through
  // asset's own id (what the expand action targets), consumerId is the
  // second workflow node's id (neither of these renders its own cell --
  // see Grid.tsx's hiddenChainNodeIds -- so this is the only place their
  // ids are reachable for the "view chain" popup), combinedLabel joins
  // both workflow names (e.g. "Crop+Upscale"). Undefined for a node that
  // isn't a collapsed chain's creator.
  collapseInfo?: { assetId: string; consumerId: string; combinedLabel: string };
}

// An asset.select node (see assetNodes.ts) forces a decision on *each*
// candidate: select it (it stays right here; the rest move out to a new picker
// row) or reject it outright -- rather than a checkbox that quietly leaves the
// rest sitting here forever. A settled node (asset.single) just renders its
// image, no decision needed.
function CandidatesGrid({
  outputs,
  onSelect,
  onDiscard,
  onImageOpen,
  onCompare,
}: {
  outputs: Asset[];
  onSelect: (asset: Asset) => void;
  onDiscard: (asset: Asset) => void;
  onImageOpen: (url: string, asset?: Asset) => void;
  onCompare: (asset: Asset) => void;
}) {
  const t = useT();
  const [dimsById, setDimsById] = useState<Record<string, { w: number; h: number }>>({});
  return (
    // No stopPropagation here (unlike the buttons below) -- the thumbnail is
    // most of a cell's tappable area, especially on a phone, so it has to let
    // a plain click through to the outer cell's onClick for "pick cell..." to
    // ever be reachable by tapping the picture itself.
    <div className="output-grid">
      {outputs.map((asset) => (
        <div key={asset.id} className="output-item">
          {asset.kind === "mesh" ? (
            <MeshThumb
              asset={asset}
              onOpen={() => onImageOpen(resolveAssetUrl(asset.url), asset)}
              onCompare={() => onCompare(asset)}
            />
          ) : asset.kind === "audio" ? (
            <div
              className="output-thumb audio-thumb"
              style={{
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                justifyContent: "center",
                padding: 6,
                minHeight: 118,
                background: "var(--bg-secondary)",
              }}
            >
              <span style={{ fontSize: 24, marginBottom: 4 }}>🎵</span>
              <audio src={resolveAssetUrl(asset.url)} controls style={{ width: "100%", height: 30 }} onClick={(e) => e.stopPropagation()} />
              <AssetMetaTag channel={mapLabel(asset)}
                dims={undefined}
                backendName={typeof asset.meta.backend_name === "string" ? asset.meta.backend_name : undefined}
                seed={typeof asset.meta.seed === "number" ? asset.meta.seed : undefined}
                kind={asset.kind}
              />
            </div>
          ) : (
            <div className="output-thumb">
              <img
                src={resolveAssetPreviewUrl(asset)}
                alt="output"
                // A 384x384 thumbnail out of the asset's own file, not the
                // original: the grid renders every cell at once (no
                // virtualization) and an original here is 40+ MB and 33
                // megapixels for a box drawn at 118 CSS px. Still lazy so
                // off-screen cells don't fetch, still async-decoded.
                // Full size stays one click away (the 🔍 button, below).
                loading="lazy"
                decoding="async"
                onDoubleClick={() => onImageOpen(resolveAssetUrl(asset.url), asset)}
                onLoad={(e) => {
                  const img = e.currentTarget;
                  if (!img) return;
                  setDimsById((d) => ({ ...d, [asset.id]: { w: img.naturalWidth, h: img.naturalHeight } }));
                }}
                title={t("cell.doubleClickFullSize")}
                style={{ cursor: "zoom-in" }}
              />
              {asset.kind === "video" && (
                <span
                  style={{
                    position: "absolute",
                    top: 6,
                    left: 6,
                    background: "rgba(0,0,0,0.65)",
                    color: "#fff",
                    fontSize: 10,
                    fontWeight: "bold",
                    padding: "1px 5px",
                    borderRadius: 3,
                    pointerEvents: "none",
                  }}
                >
                  ▶ VIDEO
                </span>
              )}
              {/* Double-click alone is unreliable on a phone (same reason the
                  params modal grew a button) -- a tappable icon is a sure thing. */}
              <button
                type="button"
                className="zoom-button"
                onClick={(e) => {
                  e.stopPropagation();
                  onImageOpen(resolveAssetUrl(asset.url), asset);
                }}
                title={t("cell.openFullSize")}
              >
                🔍
              </button>
              <button
                type="button"
                className="zoom-button compare-button"
                onClick={(e) => {
                  e.stopPropagation();
                  onCompare(asset);
                }}
                title={t("cell.compareWith")}
              >
                ⇄
              </button>
              <a
                className="zoom-button download-button"
                href={assetDownloadUrl(asset)}
                download
                onClick={(e) => e.stopPropagation()}
                title={t("cell.download")}
              >
                ⬇
              </a>
              <CopyLinkButton url={resolveAssetUrl(asset.url)} variant="overlay" />
              <AssetMetaTag channel={mapLabel(asset)}
                dims={assetDims(asset, dimsById[asset.id])}
                backendName={typeof asset.meta.backend_name === "string" ? asset.meta.backend_name : undefined}
                seed={typeof asset.meta.seed === "number" ? asset.meta.seed : undefined}
                kind={asset.kind}
              />
            </div>
          )}
          <div style={{ display: "flex", gap: 4, marginTop: 2 }}>
            <button
              style={{ fontSize: 10, padding: "1px 4px" }}
              onClick={(e) => {
                e.stopPropagation();
                onSelect(asset);
              }}
              title={t("cell.selectTitle")}
            >
              {t("cell.select")}
            </button>
            <button
              style={{ fontSize: 10, padding: "1px 4px" }}
              onClick={(e) => {
                e.stopPropagation();
                onDiscard(asset);
              }}
              title={t("cell.discardCandidateTitle")}
            >
              {t("cell.discardCandidate")}
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}

/** The single picture an asset cell shows -- its *face*, in assetNodes.ts's
 * terms -- with the two affordances every asset kind is entitled to: zoom and
 * compare.
 *
 * Shared by all three asset views. The pointer kinds (RefAsset, Subgraph) used
 * to hand-roll a cut-down copy of this: a bare <img> with double-click zoom and
 * neither button, so a referenced or subgraph picture couldn't be opened from
 * the 🔍 nor started as a compare, purely because nobody had copied those lines
 * across a third and fourth time.
 *
 * `borrowed` dims the thumbnail slightly -- the RefAsset card has always done
 * that to signal the picture belongs to another cell. */
function AssetFaceView({
  asset,
  borrowed = false,
  onImageOpen,
  onCompare,
}: {
  asset: Asset;
  borrowed?: boolean;
  onImageOpen: (url: string, asset?: Asset) => void;
  onCompare: (asset: Asset) => void;
}) {
  const t = useT();
  const [dims, setDims] = useState<{ w: number; h: number } | undefined>(undefined);
  // Two different URLs on purpose: the cell shows the thumbnail, every
  // full-size affordance (zoom here, and compare downstream) keeps the original.
  const url = resolveAssetUrl(asset.url);
  const previewUrl = resolveAssetPreviewUrl(asset);
  return (
    <div className="output-grid">
      <div className="output-item">
        {asset.kind === "mesh" ? (
          <MeshThumb
            asset={asset}
            onOpen={() => onImageOpen(url, asset)}
            onCompare={() => onCompare(asset)}
          />
        ) : asset.kind === "audio" ? (
          <div
            className="output-thumb audio-thumb"
            style={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              padding: 6,
              minHeight: 118,
              background: "var(--bg-secondary)",
            }}
          >
            <span style={{ fontSize: 24, marginBottom: 4 }}>🎵</span>
            <audio src={url} controls style={{ width: "100%", height: 30 }} onClick={(e) => e.stopPropagation()} />
            <a
              className="zoom-button download-button"
              href={assetDownloadUrl(asset)}
              download
              onClick={(e) => e.stopPropagation()}
              title={t("cell.download")}
            >
              ⬇
            </a>
            <CopyLinkButton url={url} variant="overlay" />
            <AssetMetaTag channel={mapLabel(asset)}
              dims={undefined}
              backendName={typeof asset.meta.backend_name === "string" ? asset.meta.backend_name : undefined}
                seed={typeof asset.meta.seed === "number" ? asset.meta.seed : undefined}
              kind={asset.kind}
            />
          </div>
        ) : (
          <div className="output-thumb">
            <img
              src={previewUrl}
              alt="output"
              loading="lazy"
              decoding="async"
              draggable={false}
              onDoubleClick={() => onImageOpen(url, asset)}
              onLoad={(e) => {
                const img = e.currentTarget;
                if (!img) return;
                setDims({ w: img.naturalWidth, h: img.naturalHeight });
              }}
              title={t("cell.doubleClickFullSize")}
              style={{ cursor: "zoom-in", opacity: borrowed ? 0.85 : undefined }}
            />
            {asset.kind === "video" && (
              <span
                style={{
                  position: "absolute",
                  top: 6,
                  left: 6,
                  background: "rgba(0,0,0,0.65)",
                  color: "#fff",
                  fontSize: 10,
                  fontWeight: "bold",
                  padding: "1px 5px",
                  borderRadius: 3,
                  pointerEvents: "none",
                }}
              >
                ▶ VIDEO
              </span>
            )}
            <button
              type="button"
              className="zoom-button"
              onClick={(e) => {
                e.stopPropagation();
                onImageOpen(url, asset);
              }}
              title={t("cell.openFullSize")}
            >
              🔍
            </button>
            <button
              type="button"
              className="zoom-button compare-button"
              onClick={(e) => {
                e.stopPropagation();
                onCompare(asset);
              }}
              title={t("cell.compareWith")}
            >
              ⇄
            </button>
            <a
              className="zoom-button download-button"
              href={assetDownloadUrl(asset)}
              download
              onClick={(e) => e.stopPropagation()}
              title={t("cell.download")}
            >
              ⬇
            </a>
            <CopyLinkButton url={url} variant="overlay" />
            <AssetMetaTag channel={mapLabel(asset)}
              dims={assetDims(asset, dims)}
              backendName={typeof asset.meta.backend_name === "string" ? asset.meta.backend_name : undefined}
                seed={typeof asset.meta.seed === "number" ? asset.meta.seed : undefined}
              kind={asset.kind}
            />
          </div>
        )}
      </div>
    </div>
  );
}

/** The full-size overlay every asset view opens on zoom.
 *
 * Portalled to document.body, which is load-bearing twice over and was
 * previously re-derived in each of the three views: a cell sits inside Grid's
 * pan/zoom CSS transform (so an inline position:fixed backdrop is no longer
 * viewport-relative), and its wrapper is HTML5 draggable={true} (so a pan
 * gesture started inside a non-portalled modal gets hijacked into a native
 * image-drag). See CLAUDE.md's two 2026-07-21 incidents.
 *
 * onSelect/onDiscard: only supplied when `url` is one candidate of an
 * asset.select picker (BaseAssetNodeView derives that itself, since this
 * component only ever sees a bare url) -- same "keep this one"/"reject this
 * one" actions CandidatesGrid offers inline and CompareModal offers for its
 * left side, mirrored here so a candidate can be settled right from the zoom
 * view too instead of having to close it and find the same candidate again
 * in the grid. */
export function FullSizeModal({
  url,
  asset,
  mediaKind,
  onAttachToChat,
  onClose,
  onSelect,
  onDiscard,
}: {
  url: string;
  // The asset being shown when the caller has it. Only its kind matters here:
  // a mesh gets the 3D viewer, anything else the zoomable picture.
  asset?: Asset;
  /** Used when the caller only has a URL (e.g. a video shown in a chat message). */
  mediaKind?: "image" | "video" | "audio" | "mesh";
  /** Attaches the annotated snapshot directly to the open chat instead of the dock store. */
  onAttachToChat?: (file: File, note: string) => void | Promise<void>;
  onClose: () => void;
  onSelect?: () => void;
  onDiscard?: () => void;
}) {
  const t = useT();
  const backdropRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const meshCaptureRef = useRef<(() => { url: string; note: string } | null) | null>(null);
  const [meshReady, setMeshReady] = useState(false);
  const [capturing, setCapturing] = useState(false);
  const [markupShot, setMarkupShot] = useState<{ url: string; name: string; note: string; revoke?: () => void } | null>(null);
  const markupShotRef = useRef(markupShot);
  markupShotRef.current = markupShot;
  const downOnEmptyRef = useRef(false);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const effectiveKind = asset?.kind ?? mediaKind ?? "image";
  const canSendToAgent = effectiveKind !== "audio" && Boolean(onAttachToChat || getActiveProjectId());
  const sendLabel =
    effectiveKind === "video"
      ? t("preview.sendFrameToAgent")
      : effectiveKind === "mesh"
        ? t("preview.sendAngleToAgent")
        : t("preview.sendToAgent");

  useEffect(() => () => markupShotRef.current?.revoke?.(), []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !markupShotRef.current) onCloseRef.current();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const openMarkup = async () => {
    if (capturing) return;
    if (effectiveKind === "image") {
      const markupUrl = asset?.fit_url ? resolveAssetUrl(asset.fit_url) : url;
      setMarkupShot({ url: markupUrl, name: asset?.name || "image", note: describeImageCapture(asset) });
      return;
    }
    setCapturing(true);
    try {
      if (effectiveKind === "video") {
        const video = videoRef.current;
        if (!video) throw new Error("Missing video element");
        const shot = await captureVideoFrame(video);
        setMarkupShot({
          url: shot.url,
          name: asset?.name || "video-frame",
          note: describeVideoCapture(shot.time, asset),
          revoke: shot.revoke,
        });
      } else if (effectiveKind === "mesh") {
        const shot = meshCaptureRef.current?.();
        if (!shot) throw new Error("3D view is not ready");
        setMarkupShot({ url: shot.url, name: asset?.name || "3d-view", note: shot.note });
      }
    } catch {
      alert(t("preview.captureFailed"));
    } finally {
      setCapturing(false);
    }
  };

  return createPortal(
    <div
      ref={backdropRef}
      className="image-modal-backdrop"
      onPointerDown={(e) => {
        downOnEmptyRef.current = e.target === backdropRef.current || e.target === contentRef.current;
      }}
      onClick={(e) => {
        e.stopPropagation();
        if (downOnEmptyRef.current && (e.target === backdropRef.current || e.target === contentRef.current)) {
          onClose();
        }
        downOnEmptyRef.current = false;
      }}
    >
      <div ref={contentRef} className="image-modal-content image-modal-fullscreen">
        <div className="image-modal-top-left" onClick={(e) => e.stopPropagation()}>
          <CopyLinkButton url={url} variant="modal" />
          {canSendToAgent && (
            <button
              type="button"
              className="image-modal-send-agent"
              disabled={capturing || (effectiveKind === "mesh" && !meshReady)}
              onClick={() => void openMarkup()}
              title={sendLabel}
            >
              ✏️ {sendLabel}
            </button>
          )}
        </div>
        <button type="button" className="image-modal-close" onClick={onClose} title={t("cell.closeFullSize")}>
          ×
        </button>
        {asset && <BridgeSendButton asset={asset} />}
        {effectiveKind === "mesh" && asset ? (
          <MeshViewer url={meshViewUrl(asset)} asset={asset} captureRef={meshCaptureRef} onReadyChange={setMeshReady} />
        ) : effectiveKind === "video" ? (
          <video
            ref={videoRef}
            src={url}
            crossOrigin="anonymous"
            controls
            autoPlay
            playsInline
            loop
            className="fullsize-video"
          />
        ) : effectiveKind === "audio" ? (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 16,
              padding: 32,
              background: "var(--bg-secondary)",
              borderRadius: 8,
            }}
          >
            <span style={{ fontSize: 56 }}>🎵</span>
            <audio src={url} controls autoPlay />
          </div>
        ) : (
          <ZoomableImage src={url} onBackdropClick={onClose} />
        )}
        {(onSelect || onDiscard) && (
          <div className="candidate-actions">
            {onSelect && (
              <button type="button" className="candidate-select" onClick={onSelect} title={t("cell.selectTitle")}>
                {t("cell.select")}
              </button>
            )}
            {onDiscard && (
              <button type="button" className="candidate-discard" onClick={onDiscard} title={t("cell.discardCandidateTitle")}>
                {t("cell.discardCandidate")}
              </button>
            )}
          </div>
        )}
      </div>
      {markupShot && (
        <ImageMarkup
          url={markupShot.url}
          name={markupShot.name}
          allowPlain
          onDone={async (file, meta) => {
            const finalNote = withMarkedRegion(markupShot.note, meta?.markedRegion, Boolean(asset && effectiveKind === "image"));
            if (onAttachToChat) {
              await onAttachToChat(file, finalNote);
            } else if (!attachPreviewCaptureToAgent(file, finalNote)) {
              alert(t("agentDock.noActiveProject"));
              return;
            }
            markupShot.revoke?.();
            setMarkupShot(null);
            onClose();
          }}
          onClose={() => {
            markupShot.revoke?.();
            setMarkupShot(null);
          }}
        />
      )}
    </div>,
    document.body,
  );
}

/** What the zoom modal currently shows, and how to open/close it. Every asset
 * view holds one of these; the url is kept beside the asset so a caller that
 * only has a url (a collage thumbnail) can still open the picture. */
function useFullSizeState() {
  const [fullSize, setFullSize] = useState<{ url: string; asset?: Asset } | null>(null);
  return {
    fullSize,
    openFullSize: (url: string, asset?: Asset) => setFullSize({ url, asset }),
    closeFullSize: () => setFullSize(null),
  };
}

/** This cell's face, resolved by its own asset kind (assetNodes.ts): its own
 * selected/latest output for the kinds that own Asset rows, the pointed-at
 * asset for the two that don't. */
function useAssetFace(node: NodeItem): Asset | null {
  const outputsByNode = useProjectStore((s) => s.outputsByNode);
  const [face, setFace] = useState<Asset | null>(null);
  useEffect(() => {
    let cancelled = false;
    assetFace(node).then((asset) => {
      if (!cancelled) setFace(asset);
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [node.id, node.node_type, node.inputs, node.subgraph_dashboard_id, outputsByNode]);
  return face;
}

function AgentBadge({ node }: { node: NodeItem }) {
  const t = useT();
  const setNode = useProjectStore((s) => s.setNode);
  if (!node.is_agent_created) return null;
  return (
    <button
      type="button"
      className="agent-pill"
      onClick={async (e) => {
        e.stopPropagation();
        const updated = await nodesApi.update(node.id, { is_agent_created: false });
        setNode(updated);
      }}
      title={t("cell.agentCreatedTitle")}
    >
      🤖 {t("cell.agentCreated")} ×
    </button>
  );
}

function BaseAssetNodeView({
  node,
  outputs,
  compareActive,
  isComparingSource,
  isManualPlacement,
  isRefSource,
  registerRef,
  onCellClicked,
  onStartCompare,
  onStartRef,
}: Props) {
  const t = useT();
  const setNode = useProjectStore((s) => s.setNode);
  const refreshOutputs = useProjectStore((s) => s.refreshNodeOutputs);
  const removeNode = useProjectStore((s) => s.removeNode);
  const dashboardId = useProjectStore((s) => s.dashboardId);
  const dashboardName = useProjectStore((s) => s.navStack[s.navStack.length - 1]?.name);
  const insideSubgraph = dashboardId !== null;
  // If this cell's own output is the sub-dashboard's chosen result, download
  // it under the dashboard's own name instead of its opaque storage filename.
  const [isDashboardResult, setIsDashboardResult] = useState(false);
  const [copying, setCopying] = useState(false);
  useEffect(() => {
    if (dashboardId && outputs[0]) {
      const outputId = outputs[0].id;
      getDashboardFaceCached(dashboardId).then((d) => setIsDashboardResult(d?.result_asset_id === outputId));
    }
  }, [dashboardId, outputs[0]?.id]);
  const copiedSubgraph = useClipboardSlot(subgraphClipboard);
  const tracks = useProjectStore((s) => s.tracks);
  const loadProject = useProjectStore((s) => s.loadProject);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const isCandidatesGrid = node.node_type === "asset.select";
  // The header names the file the way a download will (assets.py::
  // resolve_download_name): the dashboard's name when this output is its
  // marked result -- renamed through the dashboard, not here -- else the
  // asset's own name. The server enforces the same rule on rename.
  const single = outputs.length === 1 && !isCandidatesGrid ? outputs[0] : null;
  const assetTitle = single ? (isDashboardResult ? dashboardName : single.name) : null;
  const canRename = !!single && !isDashboardResult;
  const [renaming, setRenaming] = useState(false);
  const renameAsset = () => {
    if (canRename) setRenaming(true);
  };

  const { fullSize, openFullSize: openImage, closeFullSize: closeImage } = useFullSizeState();
  // Only an asset.select picker's own candidates get select/discard actions
  // here -- the picker is the one place where the opened asset is a decision
  // still to be made, so FullSizeModal needn't know about candidates itself.
  const fullSizeCandidate = isCandidatesGrid && fullSize?.asset ? fullSize.asset : null;

  // Starting a compare here just arms Grid-level state (compareFor) -- the
  // second asset comes from clicking a *different* asset node cell anywhere
  // in the project, same click-to-complete gesture the ref gesture uses.
  const startCompare = (asset: Asset) => onStartCompare(node, asset);

  // Deletes only this one node -- never anything else in the track (see
  // nodes.py's delete_node: an asset never cascades to whatever's next
  // positionally). May still promote a sibling spawned-track into the
  // freed-up slot if this asset was itself a verified workflow output with
  // a leftover-picker sibling, which can touch a track beyond this one
  // cell, so a full reload is simpler and safer than trying to hand-patch
  // the store to match.
  const deleteCell = async () => {
    if (!confirm(t("cell.confirmDelete"))) return;
    await nodesApi.remove(node.id);
    const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
    if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
  };

  // "The source doesn't matter anymore, I just want to keep this result and
  // get rid of the workflow that made it" -- clears created_by_node_id
  // FIRST so delete_node's own_output_nodes sweep (nodes.py) no longer
  // counts this asset as one of that workflow's outputs, then deletes the
  // workflow node itself (which still cascades to any OTHER still-pending
  // result of the same generation the user didn't explicitly keep). Once
  // unbound, this asset is also free to move anywhere -- isPositionAllowedFor/
  // _ensure_output_binding only constrain nodes that still have a creator.
  // Turns this free asset cell into a smart pointer on a brand-new, empty
  // subgraph, and makes it that subgraph's main pointer. The node keeps its
  // identity and position -- only node_type and subgraph_dashboard_id change --
  // so nothing referencing this cell has to be rewired.
  /** Marks this asset as the face of the subgraph we're currently inside.
   *
   * Only offered while standing in a sub-dashboard: the result belongs to the
   * subgraph, and the backend refuses an asset that lives in a different grid.
   * Stored on the dashboard rather than on any one pointer, so every pointer
   * into this subgraph shows the same picture.
   */
  const markAsResult = async () => {
    const dashboardId = useProjectStore.getState().dashboardId;
    if (!dashboardId) return;
    const asset = outputs.find((o) => o.selected) ?? outputs[0];
    if (!asset) return;
    try {
      await dashboardsApi.setResult(dashboardId, asset.id);
      // The only thing that ever changes a dashboard's result_asset_id --
      // every asset.subgraph pointer's cached face (assetNodes.ts) is now
      // stale and must re-fetch, or every pointer into this dashboard keeps
      // showing the old picture until a full page reload.
      invalidateDashboardFace(dashboardId);
      alert(t("subgraph.resultSet"));
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.resultSetFailed"));
    }
  };

  const makeSubgraph = async () => {
    const name = prompt(t("subgraph.createPrompt"), "");
    if (name === null) return;
    try {
      await dashboardsApi.create(node.id, name);
      const updated = await nodesApi.get(node.id);
      setNode(updated);
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.deleteFailed"));
    }
  };

  /** Turns this cell into an *additional* pointer at an already-existing
   * dashboard -- the same gesture as "make a subgraph" next to it, except the
   * dashboard is one carried here on the clipboard instead of a new one.
   *
   * A dashboard is reached by diving into a pointer, and there is deliberately
   * no menu listing every dashboard (CLAUDE.md), so the target can only be one
   * the user has actually been at and copied -- which is also what lets this
   * cross a grid boundary at all, exactly like pasting an asset reference. */
  const pasteSubgraphPointer = async () => {
    const entry = subgraphClipboard.read();
    if (!entry) return;
    try {
      await dashboardsApi.addPointer(entry.dashboardId, node.id);
      setNode(await nodesApi.get(node.id));
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.pointerFailed"));
    }
  };

  /** The other thing the same clipboard entry can do here: make this cell the
   * owner of a *copy* of that subgraph rather than a second pointer at it.
   *
   * The two sit side by side because the choice is the whole point -- one
   * subgraph seen from two places, or a second subgraph that starts out looking
   * like the first. What "a copy" reproduces is decided per node kind on the
   * backend (core/subgraph_copy.py): no picture is ever duplicated, and the
   * workflows come across configured but unrun, with their output cells left
   * empty to generate into. */
  const pasteSubgraphCopy = async () => {
    const entry = subgraphClipboard.read();
    if (!entry) return;
    const name = prompt(t("subgraph.copyPrompt"), t("subgraph.copyDefaultName", { name: entry.name }));
    if (name === null) return;
    // Copying a whole grid is one request that creates a lot of rows, so the
    // button holds until it's back rather than letting a second click start a
    // second copy.
    setCopying(true);
    try {
      await dashboardsApi.copy(entry.dashboardId, node.id, name);
      setNode(await nodesApi.get(node.id));
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.copyFailed"));
    } finally {
      setCopying(false);
    }
  };

  /** Converts this still-empty cell into a refasset in place, instead of the
   * old flow of picking "з референсів"/"вставити реф" *before* the cell
   * existed at all (Grid.tsx's now-removed refPlacementButtons at the empty-
   * track bootstrap row) -- collapses what used to be 4-5 separate buttons
   * crowding that row into "+ ассет" (creates a plain empty cell) followed by
   * whichever of these the user actually wants, the same way "+ субграф"/
   * "вказівник" already worked on a freshly created empty cell. The backend
   * (update_node) rejects this once the cell has owned assets, so it's only
   * ever offered here while outputs.length === 0. */
  const convertToRef = async (assetId: string) => {
    try {
      await nodesApi.update(node.id, { node_type: "asset.refasset", inputs: [{ type: "explicit", output_id: assetId }] });
      setNode(await nodesApi.get(node.id));
    } catch (err) {
      alert(err instanceof Error ? err.message : t("grid.pasteRefFailed"));
    }
  };

  const clipboardAsset = useClipboardSlot(assetClipboard);
  const [pickingRef, setPickingRef] = useState(false);
  const pasteRefFromClipboard = async () => {
    const entry = assetClipboard.read();
    if (entry) await convertToRef(entry.assetId);
  };

  const detachFromWorkflow = async () => {
    const creatorId = node.created_by_node_id;
    if (!creatorId) return;
    if (!confirm(t("cell.confirmDetach"))) return;
    await nodesApi.update(node.id, { created_by_node_id: null });
    await nodesApi.remove(creatorId);
    const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
    if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
  };

  // Only offered when this asset is unambiguously a workflow's own output
  // (created_by_node_id set) and not already collapsed -- the backend
  // (collapse_node, nodes.py) does the real eligibility check (sole output,
  // sole consumer right after it, not referenced elsewhere) and 409s with a
  // specific reason if it doesn't hold; that's surfaced here rather than
  // trying to duplicate the same graph check client-side just to grey the
  // button out preemptively.
  // Collapsing hides this cell's own wrapper entirely once Grid.tsx's
  // hiddenChainNodeIds picks up the fresh collapse_target_id from this
  // setNode -- the corresponding "expand" trigger lives on the creator
  // workflow node's own card instead (BaseWorkflowNodeView's expandChain),
  // since that's the only cell left once this one disappears.
  const collapseChain = async () => {
    try {
      const updated = await nodesApi.collapse(node.id);
      setNode(updated);
    } catch (err) {
      alert(err instanceof Error ? err.message : t("cell.collapseFailed"));
    }
  };

  const uploadFiles = async (files: File[], pasted = false) => {
    for (const file of files) {
      await nodesApi.uploadAsset(node.id, file, pasted);
    }
    await refreshOutputs(node.id);
    const updated = await nodesApi.get(node.id);
    setNode(updated);
  };

  // Drop straight from the OS file manager -- the pointer equivalent of
  // handlePaste below, gated on the same "this cell is still empty" condition
  // (isFileDrag lives in dragUtils.ts, shared with Grid.tsx's own file-drop
  // targets for empty cells). stopPropagation matters here: the cell's wrapper
  // div in Grid.tsx has its own onDragOver/onDrop for the internal
  // asset-move drag, and without this the two gestures see each other's events.
  const acceptsFileDrop = outputs.length === 0 && !isCandidatesGrid;
  const [fileDragOver, setFileDragOver] = useState(false);
  const handleFileDragOver = (e: React.DragEvent<HTMLDivElement>) => {
    if (!acceptsFileDrop || !isFileDrag(e.dataTransfer)) return;
    e.preventDefault();
    e.stopPropagation();
    setFileDragOver(true);
  };
  const handleFileDrop = (e: React.DragEvent<HTMLDivElement>) => {
    if (!acceptsFileDrop || !isFileDrag(e.dataTransfer)) return;
    e.preventDefault();
    e.stopPropagation();
    setFileDragOver(false);
    const files = Array.from(e.dataTransfer.files);
    if (files.length > 0) uploadFiles(files);
  };

  // Lets an empty asset cell accept Ctrl+V straight from the OS clipboard --
  // no "Upload..." dialog needed for the common case of a screenshot or a
  // copied image sitting in the clipboard already. Only wired up while the
  // cell has no output yet, mirroring when the "Upload..." button itself
  // shows (outputs.length === 0 && !isCandidatesGrid).
  const handlePaste = (e: React.ClipboardEvent<HTMLDivElement>) => {
    if (outputs.length > 0 || isCandidatesGrid) return;
    const files = Array.from(e.clipboardData.items)
      .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
      .map((item) => item.getAsFile())
      .filter((f): f is File => f !== null);
    if (files.length === 0) return;
    e.preventDefault();
    uploadFiles(files, true);
  };

  // Keep this candidate; the backend forks the rest onto their own line
  // (pick-candidate does all the placement -- settle in place, relocate the
  // leftover picker, spawn the next step). The frontend just names the kept
  // asset and re-fetches the authoritative layout.
  const selectCandidate = async (asset: Asset) => {
    try {
      await nodesApi.pickCandidate(node.id, asset.id);
      const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
      if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
      // Settled -- if this candidate was open in the zoom view, close it too
      // (a no-op if it wasn't).
      closeImage();
    } catch (e) {
      alert(e instanceof Error ? e.message : t("cell.keepCandidateFailed"));
    }
  };

  // Discarding down to zero (never selecting anything) empties the picker
  // out entirely -- it disappears on its own instead of leaving an empty
  // cell behind. Only safe to remove automatically when it's still the last
  // cell in its track (see NodeCell's isLastInTrack invariant for manual
  // deletes).
  const discardCandidate = async (asset: Asset) => {
    if (!confirm(t("cell.confirmDiscardImage"))) return;
    await assetsApi.remove(asset.id);
    await refreshOutputs(node.id);
    const remaining = await nodesApi.outputs(node.id).catch(() => outputs);
    // An emptied-out picker is meaningless -- remove it, wherever it sits. The
    // old `&& isLastInTrack` guard existed only because deleting a non-last
    // node used to cascade forward through the track; delete_node no longer
    // does that for an asset (nodes.py), so it's safe at any position now.
    if (remaining.length === 0) {
      await nodesApi.remove(node.id);
      removeNode(node.id);
    }
    // Discarded -- if this candidate was open in the zoom view, close it too
    // (a no-op if it wasn't). Only reached once the confirm above was accepted.
    closeImage();
  };

  const discardAll = async () => {
    if (!confirm(t("cell.confirmDiscardAll", { n: outputs.length }))) return;
    for (const asset of outputs) {
      await assetsApi.remove(asset.id);
    }
    await refreshOutputs(node.id);
    // Emptied out -> remove the picker regardless of position (see discardCandidate).
    await nodesApi.remove(node.id);
    removeNode(node.id);
  };

  // Cascade every candidate into its own line -- one backend call now
  // (pick-all-candidates loops the same fork server-side).
  const selectAll = async () => {
    try {
      await nodesApi.pickAllCandidates(node.id);
      const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
      if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
    } catch (e) {
      alert(e instanceof Error ? e.message : t("cell.settleFailed"));
    }
  };

  // A collapsed asset (node.collapse_target_id set) never reaches this
  // component at all -- Grid.tsx's hiddenChainNodeIds skips its wrapper div
  // entirely, letting its creator workflow node's own cell span the 3
  // columns the whole chain used to occupy as one card instead. expandChain
  // above still exists for the "not yet collapsed, offer the button" case.

  const cls = cx(
    "node-cell",
    "node-cell-asset",
    `status-${node.status}`,
    compareActive && "picking-target",
    isComparingSource && "picking-source",
    fileDragOver && "file-drag-over",
  );

  return (
    <div
      ref={(el) => registerRef(node.id, el)}
      className={cls}
      tabIndex={outputs.length === 0 && !isCandidatesGrid ? 0 : undefined}
      onPaste={handlePaste}
      onDragOver={handleFileDragOver}
      // Same containment check Grid.tsx's own canvas-level dragleave uses:
      // dragleave also fires for every inner element boundary the pointer
      // crosses, which would flicker the highlight off and on across the cell's
      // own contents.
      onDragLeave={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setFileDragOver(false);
      }}
      onDrop={handleFileDrop}
      onClick={() => compareActive && onCellClicked(node)}
    >
      <div className="node-cell-header">
        <span
          onDoubleClick={canRename ? renameAsset : undefined}
          title={canRename ? t("cell.renameAssetTitle") : undefined}
          style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", minWidth: 0 }}
        >
          {assetTitle || (isCandidatesGrid ? t("cell.assetSelect") : t("cell.asset"))}
        </span>
        {canRename && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              renameAsset();
            }}
            title={t("cell.renameAssetTitle")}
            style={{ fontSize: 10, padding: "0 4px", lineHeight: 1.4 }}
          >
            ✎
          </button>
        )}
        {isManualPlacement && (
          <span title={t("cell.manualPinTitle")} style={{ fontSize: 11, opacity: 0.7 }}>
            📌
          </span>
        )}
        <AgentBadge node={node} />
        <span className="status-pill">{statusLabel(t, node.status)}</span>
      </div>
      {renaming && single && (
        <AssetNameDialog asset={single} onClose={() => setRenaming(false)} onSaved={() => void refreshOutputs(node.id)} />
      )}

      <input
        ref={fileInputRef}
        type="file"
        accept={UPLOAD_ACCEPT}
        multiple
        style={{ display: "none" }}
        onChange={(e) => {
          if (e.target.files?.length) uploadFiles(Array.from(e.target.files));
          e.target.value = "";
        }}
      />
      <div className="node-actions" onClick={(e) => e.stopPropagation()}>
        {outputs.length === 1 && !isCandidatesGrid && (
          <>
            <a
              className="primary"
              style={{ textDecoration: "none", padding: "4px 8px" }}
              href={assetDownloadUrl(outputs[0])}
              download
            >
              {t("cell.download")}
            </a>
            <CopyLinkButton url={resolveAssetUrl(outputs[0].url)} />
          </>
        )}
        {outputs.length === 0 && !isCandidatesGrid && (
          <button className="primary" onClick={() => fileInputRef.current?.click()} title={t("cell.uploadTitle")}>
            {t("cell.upload")}
          </button>
        )}
        {/* Reference/pointer options for a still-empty cell -- see
            convertToRef's comment above for why these live here now instead
            of on the pre-creation bootstrap row. */}
        {outputs.length === 0 && !isCandidatesGrid && !node.created_by_node_id && !node.subgraph_dashboard_id && (
          <>
            <button onClick={() => setPickingRef(true)} title={t("grid.fromReferencesTitle")}>
              {t("grid.fromReferences")}
            </button>
            {clipboardAsset && (
              <button onClick={() => void pasteRefFromClipboard()} title={t("grid.pasteRefTitle", { label: clipboardAsset.label })}>
                {t("grid.pasteRef")}
              </button>
            )}
          </>
        )}
        {isCandidatesGrid && (
          <>
            <button className="primary" onClick={selectAll} title={t("cell.selectAllTitle")}>
              {t("cell.selectAll")}
            </button>
            <button onClick={discardAll} title={t("cell.discardAllTitle")}>
              {t("cell.discardAll")}
            </button>
          </>
        )}
        {!isCandidatesGrid && outputs.length >= 1 && (
          <button onClick={() => onStartRef(node)} title={t("cell.refElsewhereTitle")}>
            {t("cell.refElsewhere")}
          </button>
        )}
        {/* "+ ref elsewhere" is a click-to-complete gesture within one rendered
            grid, so it can't reach into another dashboard -- the target cell
            isn't on screen at the same time. Copying puts the asset id where
            the other grid can pick it up. */}
        {!isCandidatesGrid && outputs.length >= 1 && (
          <button
            onClick={() => {
              const asset = outputs.find((o) => o.selected) ?? outputs[0];
              assetClipboard.copy({ assetId: asset.id, nodeId: node.id, label: node.node_type ?? t("cell.asset"), url: asset.url });
            }}
            title={t("cell.copyRefTitle")}
          >
            {t("cell.copyRef")}
          </button>
        )}
        {/* Only on a free cell: a workflow's own materialized output is bound to
            its creator's position, so it can't also be the way into a subgraph
            (the backend rejects it too). */}
        {!isCandidatesGrid && !node.created_by_node_id && !node.subgraph_dashboard_id && (
          <>
            <button onClick={makeSubgraph} title={t("subgraph.createTitle")}>
              {t("subgraph.create")}
            </button>
            {copiedSubgraph && (
              <>
                <button onClick={pasteSubgraphPointer} title={t("subgraph.pastePointerTitle", { name: copiedSubgraph.name })}>
                  {t("subgraph.pastePointer")}
                </button>
                <button
                  onClick={pasteSubgraphCopy}
                  disabled={copying}
                  title={t("subgraph.pasteCopyTitle", { name: copiedSubgraph.name })}
                >
                  {t("subgraph.pasteCopy")}
                </button>
              </>
            )}
          </>
        )}
        {!isCandidatesGrid && outputs.length >= 1 && <ExcludeFromCollageButton node={node} />}
        {/* Only inside a subgraph -- that's the only place the question "what
            does this subgraph look like from outside" even applies. */}
        {!isCandidatesGrid && outputs.length >= 1 && insideSubgraph && (
          <button onClick={markAsResult} title={t("subgraph.markResultTitle")}>
            {t("subgraph.markResult")}
          </button>
        )}
        {!isCandidatesGrid && node.created_by_node_id && (
          <button
            onClick={detachFromWorkflow}
            title={t("cell.detachTitle")}
          >
            {t("cell.detach")}
          </button>
        )}
        {!isCandidatesGrid && node.created_by_node_id && (
          <button
            onClick={collapseChain}
            title={t("cell.collapseChainTitle")}
          >
            {t("cell.collapseChain")}
          </button>
        )}
        {!isCandidatesGrid && (
          <button onClick={deleteCell} title={t("cell.deleteOnlyTitle")}>
            {t("common.delete")}
          </button>
        )}
      </div>

      {node.error && <div className="error-text">{node.error}</div>}

      {outputs.length === 0 && !isCandidatesGrid && (
        <div style={{ fontSize: 10, color: "var(--text-dim)" }}>{t("cell.dropOrPaste")}</div>
      )}

      {isCandidatesGrid ? (
        <CandidatesGrid outputs={outputs} onSelect={selectCandidate} onDiscard={discardCandidate} onImageOpen={openImage} onCompare={startCompare} />
      ) : outputs.length === 1 ? (
        <AssetFaceView asset={outputs[0]} onImageOpen={openImage} onCompare={startCompare} />
      ) : null}

      {isComparingSource && (
        <div style={{ fontSize: 10, color: "var(--accent)" }}>{t("cell.clickToCompare")}</div>
      )}

      {isRefSource && (
        <div style={{ fontSize: 10, color: "var(--warning)" }}>{t("cell.clickToPlaceRef")}</div>
      )}

      {fullSize && (
        <FullSizeModal
          url={fullSize.url}
          asset={fullSize.asset}
          onClose={closeImage}
          onSelect={fullSizeCandidate ? () => selectCandidate(fullSizeCandidate) : undefined}
          onDiscard={fullSizeCandidate ? () => discardCandidate(fullSizeCandidate) : undefined}
        />
      )}
      {pickingRef && (
        <ReferencePicker
          projectId={tracks.find((tr) => tr.id === node.track_id)?.project_id ?? ""}
          onPick={async (asset) => {
            setPickingRef(false);
            await convertToRef(asset.id);
          }}
          onClose={() => setPickingRef(false)}
        />
      )}
    </div>
  );
}

function BaseWorkflowNodeView({ node, templates, backends, capabilities, registerRef, onShrinkToFit, onStartCopy, isCopySource, collapseInfo }: Props) {
  const t = useT();
  const setNode = useProjectStore((s) => s.setNode);
  const replaceNode = useProjectStore((s) => s.replaceNode);
  const tracks = useProjectStore((s) => s.tracks);
  const nodesById = useProjectStore((s) => s.nodesById);
  const outputsByNode = useProjectStore((s) => s.outputsByNode);
  const loadProject = useProjectStore((s) => s.loadProject);
  const reloadTracks = useProjectStore((s) => s.reloadTracks);
  const template = templates.find((t) => t.node_type === node.node_type) ?? null;
  // Native execution always runs in-process (no backend to pick between) and
  // is deterministic (no seed field -- enqueue_node_job forces variants to 1
  // server-side regardless of what's requested), so neither control means
  // anything here.
  const isNative = node.node_type?.startsWith("native.") ?? false;
  // A comfyui_workflow template whose own graph exposes no seed field is
  // just as deterministic as native (mirrors EffectiveTemplate.is_deterministic,
  // backend/app/core/node_types.py) -- e.g. a SAM3 mask-extraction graph with
  // no sampler in it at all. Only the variants question is decided by this;
  // native's other differences (no backend, no API toggle) stay keyed on
  // isNative alone, since a deterministic template still runs on a real
  // ComfyUI backend and still needs one picked.
  const isDeterministic = isNative || !(template?.param_schema.fields ?? []).some((f) => f.type === "seed");
  const [jobs, setJobs] = useState<Job[]>([]);
  const jobColors = useMemo(() => backendColors(backends), [backends]);
  // The face only shows what's needed to glance at status and hit Generate --
  // template name, plan, and other node's worth of pixels (see NodeCell for
  // BaseAssetNodeView's compact size). Everything else (slot sources, param
  // fields, variants, backend) lives behind this modal so the node stays the
  // same footprint whether it has 2 fields or 20.
  const picker = useRef<HTMLDialogElement>(null);
  const [paramsOpen, setParamsOpen] = useState(false);
  // Which text field currently has the "from ideas" picker open, if any.
  const [ideaPickerField, setIdeaPickerField] = useState<string | null>(null);
  // A node's project is reached through its track, the same way every other
  // handler in this file does it -- the cell isn't handed one directly.
  const projectId = tracks.find((t) => t.id === node.track_id)?.project_id ?? null;
  // Read-only peek at the 3 hidden cells of a collapsed chain (this node,
  // the pass-through asset, the consumer workflow -- see collapseInfo's
  // docstring) -- no editing, no slot resolution, just "what was this".
  const [viewChainOpen, setViewChainOpen] = useState(false);

  const cropGroups = useMemo(() => (template ? detectCropGroups(template.param_schema.fields ?? []) : []), [template]);
  const [cropImages, setCropImages] = useState<Record<string, string | null>>({});

  // A node type whose ComfyUI workflow loads the Multiple-Angles LoRA gets the
  // angle prompt builder under each of its editable text fields (same detection
  // as the Settings prompt editor). Any capability for this slug can carry the
  // workflow, so check them all.
  const isMultiAngle = useMemo(
    () => Boolean(template && capabilities.some((c) => c.node_type_slug === template.node_type_slug && capabilityUsesMultiAngleLora(c))),
    [template, capabilities],
  );

  // An Ideogram 4 node's prompt isn't prose, it's a structured JSON caption
  // (see ideogramCaption.ts), so its text fields get the box editor instead of
  // being edited as raw JSON in a 2-row textarea. Same detection shape as the
  // angle builder above.
  const isIdeogram4 = useMemo(
    () => Boolean(template && capabilities.some((c) => c.node_type_slug === template.node_type_slug && capabilityUsesIdeogram4(c))),
    [template, capabilities],
  );
  const [captionField, setCaptionField] = useState<string | null>(null);

  interface ResolvedRefSlot {
    slotIndex: number;
    fieldName: string;
    fieldLabel: string;
    kind: AssetKind;
    tag: string;
    altTag: string;
    asset: Asset;
  }
  const [resolvedSlotRefs, setResolvedSlotRefs] = useState<ResolvedRefSlot[]>([]);

  useEffect(() => {
    if (!paramsOpen || !template) {
      setResolvedSlotRefs([]);
      return;
    }
    let cancelled = false;
    (async () => {
      const slots = slotFields(template.param_schema);
      const refs: ResolvedRefSlot[] = [];
      let pictureCount = 0;
      let videoCount = 0;
      let audioCount = 0;
      let meshCount = 0;
      for (let i = 0; i < slots.length; i++) {
        const field = slots[i];
        const asset = await resolveSlotAsset(node, i, tracks, nodesById);
        if (!asset) continue;
        const kind = asset.kind;
        let tag = "";
        let altTag = "";
        if (kind === "video") {
          videoCount++;
          tag = `<Video ${videoCount}>`;
          altTag = `<video${videoCount}>`;
        } else if (kind === "audio") {
          audioCount++;
          tag = `<Audio ${audioCount}>`;
          altTag = `<audio${audioCount}>`;
        } else if (kind === "mesh") {
          meshCount++;
          tag = `<Mesh ${meshCount}>`;
          altTag = `<mesh${meshCount}>`;
        } else {
          pictureCount++;
          tag = `<Picture ${pictureCount}>`;
          altTag = `<image${pictureCount}>`;
        }
        refs.push({
          slotIndex: i,
          fieldName: field.name,
          fieldLabel: field.label ?? field.name,
          kind,
          tag,
          altTag,
          asset,
        });
      }
      if (!cancelled) setResolvedSlotRefs(refs);
    })();
    return () => {
      cancelled = true;
    };
  }, [paramsOpen, template, node.inputs, tracks, nodesById]);

  const [agentProviders, setAgentProviders] = useState<AgentProviderInfo[] | null>(null);
  useEffect(() => {
    if (!paramsOpen || node.node_type !== "native.agent_task") return;
    let cancelled = false;
    agentChatsApi
      .providers()
      .then((res) => {
        if (!cancelled) setAgentProviders(res.providers ?? []);
      })
      .catch(() => {
        // Fallback to plain text input if runner/providers list is unavailable.
      });
    return () => {
      cancelled = true;
    };
  }, [paramsOpen, node.node_type]);

  // Backgrounds to draw the layout over: this node's own generated images and
  // nothing else. A text-to-image node has no input slots, and its outputs
  // don't live on the node itself -- they're a separate asset node bound back
  // to it by created_by_node_id (the same link Grid.tsx's isWorkflowOutput
  // reads), which may hold several undecided candidates.
  const captionBgOptions = useMemo<CaptionBgOption[]>(() => {
    const options: CaptionBgOption[] = [];
    for (const candidate of Object.values(nodesById)) {
      if (candidate.created_by_node_id !== node.id) continue;
      for (const asset of outputsByNode[candidate.id] ?? []) {
        if (asset.kind !== "image" || !asset.url) continue;
        options.push({
          id: asset.id,
          url: resolveAssetUrl(asset.url),
          label: asset.selected ? t("ideogram.bgSelected") : `#${options.length + 1}`,
        });
      }
    }
    // Newest first, so the default background is the most recent generation.
    return options.reverse();
  }, [nodesById, outputsByNode, node.id, t]);

  // Seeds of this node's own generated outputs (stamped into Asset.meta.seed by
  // the worker), newest first -- offered as one-click "pin this seed" chips.
  const outputSeeds = useMemo(() => {
    const seen: number[] = [];
    for (const candidate of Object.values(nodesById)) {
      if (candidate.created_by_node_id !== node.id) continue;
      for (const asset of outputsByNode[candidate.id] ?? []) {
        const seed = asset.meta?.seed;
        if (typeof seed === "number" && !seen.includes(seed)) seen.push(seed);
      }
    }
    return seen.reverse().slice(0, 6);
  }, [nodesById, outputsByNode, node.id]);

  /** The picture currently feeding one of this node type's image/file fields,
   * as a URL -- what every in-modal editor (crop box, mask brush, transplant
   * layers) needs before it can draw anything. Named field -> its position
   * among the slots -> whatever asset that grid position resolves to. */
  const slotImageUrl = async (fieldName: string | null): Promise<string | null> => {
    if (!template || !fieldName) return null;
    const slotIndex = slotFields(template.param_schema).findIndex((f) => f.name === fieldName);
    if (slotIndex < 0) return null;
    const asset = await resolveSlotAsset(node, slotIndex, tracks, nodesById);
    return asset ? resolveAssetUrl(asset.url) : null;
  };

  useEffect(() => {
    if (!paramsOpen || !template || cropGroups.length === 0) {
      setCropImages({});
      return;
    }
    let cancelled = false;
    (async () => {
      const capability = capabilities.find((c) => c.node_type_slug === template.node_type_slug);
      const next: Record<string, string | null> = {};
      for (const group of cropGroups) {
        next[group.prefix] = await slotImageUrl(resolveCropImageField(capability, group, template.param_schema.fields ?? []));
      }
      if (!cancelled) setCropImages(next);
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paramsOpen, template, node.inputs, cropGroups, capabilities]);

  const maskGroups = useMemo(() => (template ? detectMaskGroups(template.param_schema.fields ?? []) : []), [template]);
  const [maskImages, setMaskImages] = useState<Record<string, string | null>>({});

  useEffect(() => {
    if (!paramsOpen || !template || maskGroups.length === 0) {
      setMaskImages({});
      return;
    }
    let cancelled = false;
    (async () => {
      const next: Record<string, string | null> = {};
      for (const group of maskGroups) {
        next[group.maskField] = await slotImageUrl(resolveMaskImageField(template.param_schema.fields ?? []));
      }
      if (!cancelled) setMaskImages(next);
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paramsOpen, template, node.inputs, maskGroups]);

  const layerGroups = useMemo(() => (template ? detectLayerMaskGroups(template.param_schema.fields ?? []) : []), [template]);
  // Both layers of each transplant group, keyed by its mask field. Only a pair
  // is usable -- with one side missing there's nothing to transplant between.
  const [layerImages, setLayerImages] = useState<Record<string, { target: string | null; source: string | null }>>({});

  useEffect(() => {
    if (!paramsOpen || !template || layerGroups.length === 0) {
      setLayerImages({});
      return;
    }
    let cancelled = false;
    (async () => {
      const next: Record<string, { target: string | null; source: string | null }> = {};
      for (const group of layerGroups) {
        next[group.maskField] = {
          target: await slotImageUrl(group.targetField),
          source: await slotImageUrl(group.sourceField),
        };
      }
      if (!cancelled) setLayerImages(next);
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paramsOpen, template, node.inputs, layerGroups]);

  const isVideoTrim = template?.node_type_slug === "video_trim" || template?.node_type === "native.video_trim";
  const isVideoExtractFrame = template?.node_type_slug === "video_extract_frame" || template?.node_type === "native.video_extract_frame";
  const isVideoNode = isVideoTrim || isVideoExtractFrame;
  const [slotVideoUrl, setSlotVideoUrl] = useState<string | null>(null);
  const [slotVideoAsset, setSlotVideoAsset] = useState<Asset | null>(null);

  useEffect(() => {
    if (!paramsOpen || !isVideoNode) {
      setSlotVideoUrl(null);
      setSlotVideoAsset(null);
      return;
    }
    let cancelled = false;
    (async () => {
      if (!template) return;
      const slotIndex = slotFields(template.param_schema).findIndex((f) => f.name === "video");
      if (slotIndex < 0) return;
      const asset = await resolveSlotAsset(node, slotIndex, tracks, nodesById);
      if (!cancelled) {
        setSlotVideoAsset(asset ?? null);
        setSlotVideoUrl(asset ? resolveAssetUrl(asset.url) : null);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paramsOpen, isVideoNode, node.inputs]);

  const metaFps = (slotVideoAsset?.meta?.metadata as { fps?: number } | undefined)?.fps ?? (slotVideoAsset?.meta?.fps as number | undefined);
  const slotVideoFps = slotVideoAsset?.fps ?? metaFps ?? null;

  // Always available, not just for the last cell in a track -- unlike an
  // asset cell, a workflow node's own output(s) aren't guaranteed to still
  // be sitting right after it in the same track (_claim_new_output_cell,
  // worker/tasks.py, can grow one into a different track entirely when the
  // home cell was already taken), so "is this the last node in its own
  // track" stopped meaning "does this have nothing depending on it" a while
  // ago. The backend sweeps every one of this node's own outputs
  // (created_by_node_id) wherever they are, not just whatever's positionally
  // after it (see nodes.py's delete_node) -- that can touch tracks well
  // beyond this one cell, so a full reload is simpler and safer than trying
  // to hand-patch the store to match (same reason BaseAssetNodeView's own
  // deleteCell already reloads instead of just removing one id).
  const deleteCell = async () => {
    if (!confirm(t("cell.confirmDeleteWorkflow"))) return;
    await nodesApi.remove(node.id);
    const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
    if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
  };

  // collapseInfo.assetId is the pass-through asset's own id -- the same one
  // BaseAssetNodeView's own expand button targets (see Grid.tsx's
  // collapseInfoByNode). Offered here too since that asset cell is now a
  // minimized placeholder, not the natural place to look for this action.
  const expandChain = async () => {
    if (!collapseInfo) return;
    try {
      await nodesApi.expand(collapseInfo.assetId);
      const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
      if (projectId) await loadProject(projectId, useProjectStore.getState().dashboardId);
    } catch (err) {
      alert(err instanceof Error ? err.message : t("cell.expandFailed"));
    }
  };

  useEffect(() => {
    const live = node.status === "running" || node.status === "queued";
    // An agent task's job outlives the run: it is where the chat link and the
    // agent's own failure reason live, and both must survive a page reload.
    // Read once for a finished one -- nothing is left to poll.
    const finishedAgentTask = node.node_type === "native.agent_task" && (node.status === "done" || node.status === "error");
    if (!live && !finishedAgentTask) return;
    let cancelled = false;
    const tick = async () => {
      const list = await nodesApi.jobs(node.id).catch(() => []);
      if (!cancelled) setJobs(list);
    };
    tick();
    if (!live) return () => { cancelled = true; };
    const id = setInterval(tick, 2500);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [node.id, node.status, node.node_type]);

  const chooseTemplate = async (templateId: string) => {
    const chosen = templates.find((t) => t.id === templateId);
    const inputs = await defaultInputsForSchema(chosen?.param_schema, node.inputs, { node, tracks, nodesById });
    // templates (the list) no longer carries `defaults` -- see
    // GET /api/node-templates' own docstring -- so the chosen type's own
    // baked defaults (seed, prompt, any non-fixed scalar) are fetched fresh
    // here instead, right when a node actually needs them seeded.
    const defaults = chosen ? await nodeTemplatesApi.getDefaults(chosen.node_type_slug).then((r) => r.defaults).catch(() => ({})) : {};
    const params = { ...defaults, ...node.params };
    const updated = await nodesApi.update(node.id, { node_type: chosen?.node_type, inputs, params });
    setNode(updated);
    // Assigning a template can make the backend materialize this workflow's
    // input-slot rows (ensure_span_rows) -- re-fetch the track list so those
    // new empty rows actually appear.
    const projectId = tracks.find((t) => t.id === node.track_id)?.project_id;
    if (projectId) await reloadTracks(projectId);
  };

  // Every keystroke in a text field lands here. Two things used to lose text:
  // building the next params from a render's (possibly stale) `node`, and a
  // slower earlier PATCH response overwriting what was typed after it. So the
  // latest params live in a ref, and only the newest request's response is
  // applied to the store.
  const latestParams = useRef<Record<string, unknown>>(node.params);
  const paramSeq = useRef(0);
  useEffect(() => {
    if (paramSeq.current === 0) latestParams.current = node.params;
  }, [node.params]);
  const updateParams = async (patch: Record<string, unknown>) => {
    const params = { ...latestParams.current, ...patch };
    latestParams.current = params;
    const seq = ++paramSeq.current;
    setNode({ ...node, params });
    const updated = await nodesApi.update(node.id, { params });
    if (seq === paramSeq.current) {
      paramSeq.current = 0;
      setNode(updated);
    }
  };
  const updateParam = (name: string, value: unknown) => {
    const patch: Record<string, unknown> = { [name]: value };
    const nextParams = { ...latestParams.current, ...patch };
    const allFields = template?.param_schema.fields ?? [];
    for (const field of allFields) {
      if (field.slider && (field.slider.toggle === name || field.slider.field === name)) {
        const nextMin = sliderMin(field, allFields, nextParams);
        const nextMax = sliderMax(field, allFields, nextParams);
        const count = Number(nextParams[field.name] ?? field.default);
        if (count < nextMin) patch[field.name] = nextMin;
        else if (count > nextMax) patch[field.name] = nextMax;
      }
    }
    return updateParams(patch);
  };

  const setSlotSource = async (slotIndex: number, ref: InputRef) => {
    const inputs = [...node.inputs];
    inputs[slotIndex] = ref;
    const updated = await nodesApi.update(node.id, { inputs });
    setNode(updated);
  };

  const studioOp = node.node_type?.startsWith("native.tripo_") ? node.node_type.slice("native.tripo_".length) : null;
  const studioBalance = useTripoBalance(Boolean(studioOp));
  const studioPlan = useTripoPlan(Boolean(studioOp));
  const [studioPrice, setStudioPrice] = useState<number | null>(null);
  const [studioError, setStudioError] = useState("");
  useEffect(() => {
    let active = true;
    setStudioPrice(null);
    setStudioError("");
    if (studioOp) api.post<{credits:number}>("/api/tripo/estimate", {operation:studioOp, params:node.params ?? {}})
      .then(result => { if (active) setStudioPrice(result.credits); })
      .catch(e => { if (active) setStudioError(String(e)); });
    return () => { active = false; };
  }, [studioOp, node.params]);

  const googleOp = node.node_type?.startsWith("native.google_") ? node.node_type.slice("native.google_".length) : null;
  const googleAccount = useGoogleAccount(Boolean(googleOp));
  const googleBalance = googleAccount?.configured ? googleAccount.balance ?? null : null;
  const [googlePrice, setGooglePrice] = useState<number | null>(null);
  useEffect(() => {
    let active = true;
    setGooglePrice(null);
    if (googleOp) api.post<{usd:number}>("/api/google/estimate", {operation:googleOp, params:node.params ?? {}})
      .then(result => { if (active) setGooglePrice(result.usd); }).catch(() => {});
    return () => { active = false; };
  }, [googleOp, node.params]);
  useEffect(() => { if (googleOp && node.status === "done") void refreshGoogleAccount(); }, [googleOp, node.status]);
  const paidLabel = studioOp ? ` · ≈ ${studioPrice ?? "…"} Tripo` : googleOp ? ` · ≈ ${googlePrice === null ? "…" : usd(googlePrice)}` : "";

  const generate = async () => {
    if (studioOp) {
      if (studioPrice === null) return;
      try {
        setStudioError("");
        await api.post("/api/tripo/workflows/" + node.id + "/run", {credits:studioPrice, intent:crypto.randomUUID?.() ?? String(Date.now()) + "-" + node.id});
        setNode(await nodesApi.get(node.id));
        void refreshTripoBalance();
      } catch (e) { setStudioError(String(e)); }
      return;
    }
    const updated = await nodesApi.generate(node.id);
    setNode(updated);
  };

  const discard = async () => {
    const updated = await nodesApi.discard(node.id);
    setNode(updated);
  };

  const reroll = async () => {
    const updated = await nodesApi.reroll(node.id);
    replaceNode(node.id, updated);
    const list = await nodesApi.jobs(updated.id).catch(() => []);
    setJobs(list);
  };

  // Layer 4 of the "money" protection stack (see BackendsSection in
  // Settings.tsx for layers 1/3, Node.use_api for layer 2): even with the
  // node's own "Use API" flag on, the last click before a paid call actually
  // fires still has to go through an explicit confirmation.
  const apiCapability = template
    ? capabilities.find((c) => c.node_type_slug === template.node_type_slug && c.execution_type === "api_call" && c.enabled)
    : undefined;
  // Provider/key live on the Backend row now (see db/models.py's
  // Backend.provider/api_key docstring), not on the capability's own config.
  const apiBackend = apiCapability ? backends.find((b) => b.id === apiCapability.backend_id) : undefined;
  const [payConfirmAction, setPayConfirmAction] = useState<null | "generate" | "reroll">(null);

  const requestGenerate = () => {
    if (studioOp || googleOp || (node.use_api && apiCapability)) setPayConfirmAction("generate");
    else generate();
  };
  const requestReroll = () => {
    if (googleOp || (node.use_api && apiCapability)) setPayConfirmAction("reroll");
    else reroll();
  };
  const confirmPaidAction = async () => {
    const action = payConfirmAction;
    setPayConfirmAction(null);
    if (action === "generate") await generate();
    else if (action === "reroll") await reroll();
  };

  // Only touches Job rows (pending/running/waiting_for_backend -> cancelled)
  // -- never deletes or discards any already-produced Asset, so a variant
  // that already finished stays exactly as it is when you cancel the rest.
  const cancel = async () => {
    await nodesApi.cancel(node.id);
    const [updatedNode, list] = await Promise.all([nodesApi.get(node.id), nodesApi.jobs(node.id).catch(() => [])]);
    setNode(updatedNode);
    setJobs(list);
  };

  // picking-source is reused as-is (a solid accent outline) -- an armed copy is
  // the same "this cell is the source, now click a target" state a compare or a
  // ref is in, and it reads better as one visual language than a third one.
  // native.agent_task: its job's external id is the agent's chat id (backend core/agent_task.py).
  const isAgentTask = node.node_type === "native.agent_task";
  const agentChatId = isAgentTask ? (jobs.find((j) => j.external_job_id)?.external_job_id ?? null) : null;
  const agentJobError = isAgentTask && node.status === "error" ? (jobs.find((j) => j.error)?.error ?? null) : null;
  const cls = cx("node-cell", `status-${node.status}`, isNative && "node-cell-native", isCopySource && "picking-source");

  // Row-span paradigm: a slot's source is purely positional now (which row,
  // within this node's own span, feeds it -- see cell_index in types/index.ts
  // and Grid.tsx's rowSpanByNode/effectiveRow). The old ref-kind dropdown
  // doesn't apply anymore (its four other ref types are gone entirely now) --
  // where the input comes from is decided by dragging the source asset (or a
  // RefAsset stand-in) to align with this row, not by choosing a ref kind
  // here. This is just the number that says *which* row.
  const slotSourceSelects = template &&
    slotFields(template.param_schema).map((field, slotIndex) => {
      const ref = node.inputs[slotIndex];
      const index = ref?.type === "cell_index" ? ref.index : slotIndex;
      const isVideo = field.expects_kind === "video" || field.name.toLowerCase().includes("video");
      const audioParamKey = `${field.name}_audio`;
      const withAudio = (node.params[audioParamKey] as boolean | undefined) ?? true;
      return (
        <div key={field.name} className="slot-row" style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span>{t("cell.slotCell", { label: field.label ?? field.name })}</span>
          <input
            type="number"
            min={0}
            value={index}
            title={t("cell.slotRowTitle")}
            style={{ width: 44 }}
            onChange={(e) => setSlotSource(slotIndex, { type: "cell_index", index: Math.max(0, Number(e.target.value)) })}
          />
          {!isNative && isVideo && (
            <label style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 11, cursor: "pointer", marginLeft: "auto" }}>
              <input
                type="checkbox"
                checked={withAudio}
                onChange={(e) => updateParam(audioParamKey, e.target.checked)}
              />
              <span>audio</span>
            </label>
          )}
        </div>
      );
    });

  const cropFieldNames = useMemo(
    () => new Set(cropGroups.flatMap((g) => [g.xField, g.yField, g.widthField, g.heightField])),
    [cropGroups],
  );
  const maskFieldNames = useMemo(() => new Set(maskGroups.map((g) => g.maskField)), [maskGroups]);
  const layerMaskFieldNames = useMemo(() => new Set(layerGroups.map((g) => g.maskField)), [layerGroups]);

  const paramFieldInputs = template &&
    (template.param_schema.fields ?? [])
      // "seed" fields are randomized fresh per variant by the backend
      // (resolve_node_inputs in worker/tasks.py) -- nothing for the user to set.
      // Crop-group fields render as one draggable box instead (see cropGroups
      // below) -- 4 raw x/y/width/height numbers are one entity, not 4 params.
      // Mask fields render as a paint canvas instead (see maskGroups below),
      // layer-mask fields as the two-layer transplant editor (layerGroups).
      .filter(
        (f) =>
          f.type !== "image" &&
          f.type !== "file" &&
          f.type !== "video" &&
          f.type !== "audio" &&
          f.type !== "seed" && f.type !== "mesh_view" && f.type !== "mesh_maps" &&
          !cropFieldNames.has(f.name) &&
          !maskFieldNames.has(f.name) &&
          !layerMaskFieldNames.has(f.name) &&
          isFieldVisible(f, template.param_schema.fields, node.params),
      )
      .map((field) => (
        <div key={field.name} className="field-row">
          <label>{field.label ?? field.name}</label>
          {field.type === "enum" ? (
            <select
              value={(node.params[field.name] as string) ?? (field.default as string) ?? ""}
              onChange={(e) => {
                const next = e.target.value;
                if (node.node_type === "native.agent_task" && field.name === "provider") {
                  const nextInfo = agentProviders?.find((p) => p.id === next);
                  const curModel = (node.params.model as string) ?? "";
                  if (curModel && nextInfo && !nextInfo.models.some((m) => m.id === curModel)) {
                    updateParams({ [field.name]: next, model: "" });
                    return;
                  }
                }
                updateParam(field.name, next);
              }}
            >
              {(field.options ?? []).map((opt) => {
                const need = field.option_min_plan?.[opt];
                const locked = Boolean(need && studioPlan && TRIPO_PLANS.indexOf(studioPlan) < TRIPO_PLANS.indexOf(need));
                return (
                  <option key={opt} value={opt} disabled={locked && opt !== node.params[field.name]}>
                    {locked ? `🔒 ${opt} (${need}+)` : opt}
                  </option>
                );
              })}
            </select>
          ) : field.type === "text" && field.multiline === false ? (
            (() => {
              const curVal = (node.params[field.name] as string) ?? "";
              if (node.node_type === "native.agent_task" && field.name === "model") {
                const providerId = (node.params.provider as string) ?? "claude";
                const providerInfo = agentProviders?.find((p) => p.id === providerId);
                if (providerInfo && providerInfo.models.length > 0) {
                  const known = providerInfo.models.some((m) => m.id === curVal);
                  return (
                    <select value={curVal} onChange={(e) => updateParam(field.name, e.target.value)}>
                      <option value="">
                        {providerInfo.default ? `Default (${providerInfo.default})` : "Default"}
                      </option>
                      {curVal && !known && <option value={curVal}>{curVal}</option>}
                      {providerInfo.models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.label}{m.resolved ? ` (${m.resolved})` : ""}
                        </option>
                      ))}
                    </select>
                  );
                }
              }
              return (
                <input
                  type="text"
                  value={curVal}
                  onChange={(e) => updateParam(field.name, e.target.value)}
                />
              );
            })()
          ) : field.type === "text" ? (
            <>
              {resolvedSlotRefs.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 6, marginBottom: 6 }}>
                  <span style={{ fontSize: 11, color: "var(--muted)" }}>Refs:</span>
                  {resolvedSlotRefs.map((r) => (
                    <span
                      key={r.slotIndex}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 4,
                        padding: "2px 6px",
                        fontSize: 11,
                        borderRadius: 4,
                        background: "var(--bg-secondary)",
                        border: "1px solid var(--border)",
                      }}
                    >
                      {r.kind === "audio" ? (
                        <span>🎵</span>
                      ) : r.kind === "mesh" ? (
                        <MeshRefThumb asset={r.asset} />
                      ) : (
                        <img
                          src={resolveAssetPreviewUrl(r.asset)}
                          alt=""
                          style={{ width: 18, height: 18, objectFit: "cover", borderRadius: 2 }}
                        />
                      )}
                      <button
                        type="button"
                        style={{
                          padding: "1px 4px",
                          fontSize: 11,
                          cursor: "pointer",
                          background: "none",
                          border: "none",
                          color: "var(--accent)",
                          fontWeight: 500,
                        }}
                        onClick={() => {
                          const cur = (node.params[field.name] as string) ?? "";
                          updateParam(field.name, cur ? `${cur} ${r.tag}` : r.tag);
                        }}
                        title={`${r.fieldLabel} (${r.kind}) -> ${r.tag}`}
                      >
                        {r.tag}
                      </button>
                      {r.altTag !== r.tag && (
                        <button
                          type="button"
                          style={{
                            padding: "1px 3px",
                            fontSize: 10,
                            cursor: "pointer",
                            background: "none",
                            border: "none",
                            color: "var(--muted)",
                          }}
                          onClick={() => {
                            const cur = (node.params[field.name] as string) ?? "";
                            updateParam(field.name, cur ? `${cur} ${r.altTag}` : r.altTag);
                          }}
                          title={`${r.fieldLabel} -> ${r.altTag}`}
                        >
                          {r.altTag}
                        </button>
                      )}
                    </span>
                  ))}
                </div>
              )}
              <textarea
                rows={2}
                value={(node.params[field.name] as string) ?? ""}
                onChange={(e) => updateParam(field.name, e.target.value)}
              />
              {/* Bridge 2 of the idea board: prompt text can come from a
                  sticker, by value (frozen) or by {tag} (resolved at run
                  time, with the preview below showing what that expands to).
                  Scoped to this node instance's own params -- never to the
                  capability's baked workflow_json, which is global and would
                  leak one project's description into every other project. */}
              {projectId && (
                <div className="idea-picker-anchor">
                  <button
                    type="button"
                    className="idea-picker-open"
                    onClick={() => setIdeaPickerField((f) => (f === field.name ? null : field.name))}
                    title={t("cell.fromIdeasTitle")}
                  >
                    {t("cell.fromIdeas")}
                  </button>
                  {ideaPickerField === field.name && (
                    <IdeaTextPicker
                      projectId={projectId}
                      value={(node.params[field.name] as string) ?? ""}
                      onInsert={(next) => updateParam(field.name, next)}
                      onClose={() => setIdeaPickerField(null)}
                    />
                  )}
                  <MacroPreview projectId={projectId} text={(node.params[field.name] as string) ?? ""} />
                </div>
              )}
              {isMultiAngle && (
                <MultiAngleBuilder
                  value={(node.params[field.name] as string) ?? ""}
                  onChange={(v) => updateParam(field.name, v)}
                />
              )}
              {isIdeogram4 && (
                <button type="button" className="caption-open" onClick={() => setCaptionField(field.name)}>
                  {t("ideogram.openEditor")}
                </button>
              )}
            </>
          ) : field.slider ? (
            <PolygonSlider label={field.label ?? field.name} value={Number(node.params[field.name] ?? field.default)}
              min={sliderMin(field, template.param_schema.fields, node.params)}
              max={sliderMax(field, template.param_schema.fields, node.params)}
              onCommit={value => updateParam(field.name, value)} />
          ) : field.type === "bool" ? (
            <input
              type="checkbox"
              checked={Boolean((node.params[field.name] as boolean | undefined) ?? field.default ?? false)}
              onChange={(e) => updateParam(field.name, e.target.checked)}
            />
          ) : (
            <NumericExprInput
              t={t}
              value={(node.params[field.name] as number) ?? field.default ?? 0}
              min={field.min}
              max={field.max}
              round={field.type === "int"}
              onCommit={(next) => updateParam(field.name, next)}
            />
          )}
        </div>
      ));

  // Optional per-node display label (params.__label) -- a cosmetic reserved
  // key the backend ignores (not in param_schema/param_mapping), used purely to
  // tell two same-type nodes apart on the grid. Replaces the shown name when set.
  const customLabel = ((node.params.__label as string | undefined) ?? "").trim();
  const displayName = customLabel || collapseInfo?.combinedLabel || template?.name || t("cell.chooseTemplate");
  // Locked/history (see collapseInfo) means there's no regeneration left to tune
  // params for, so the modal/gear/hint are suppressed there. Otherwise any
  // workflow node with a template can open the modal -- if only to set a label.
  const canEditParams = !collapseInfo && Boolean(template);

  return (
    <div
      ref={(el) => registerRef(node.id, el)}
      className={cls}
      onDoubleClick={() => canEditParams && setParamsOpen(true)}
      title={canEditParams ? t("cell.editParamsHint") : undefined}
    >
      <div className="node-cell-header">
        <span title={customLabel ? template?.name : undefined}>{studioOp && <img className="tripo-mark" src="/tripo-studio.png" alt="Tripo" />}{googleOp && <img className="tripo-mark" src="/google-g.svg" alt="Google" />}{studioOp && !customLabel && !collapseInfo ? displayName.replace(/^Tripo · /, "") : displayName}</span>
        {isNative && !collapseInfo && (
          <span className="native-pill" title={studioOp ? "Tripo Studio MCP" : t("cell.nativeTitle")}>
            {studioOp ? "API" : t("cell.native")}
          </span>
        )}
        {collapseInfo && (
          // Replaces the native pill rather than sitting alongside it -- two
          // badges plus the status pill and 3 icon buttons was overflowing
          // the header row (2026-07-21, reported from a real collapsed cell
          // on prod).
          <span
            className="native-pill"
            title={t("cell.collapsedTitle")}
          >
            {t("cell.collapsed")}
          </span>
        )}
        <AgentBadge node={node} />
        <span className="status-pill">{statusLabel(t, node.status)}</span>
        {canEditParams && (
          // Double-click still works (desktop), but it's an unreliable gesture
          // on a phone once the face is full of tappable fields -- a plain
          // button is a sure thing on both.
          <button
            onClick={(e) => {
              e.stopPropagation();
              setParamsOpen(true);
            }}
            title={t("cell.editParams")}
          >
            ⚙
          </button>
        )}
        {collapseInfo && (
          <button
            onClick={(e) => {
              e.stopPropagation();
              setViewChainOpen(true);
            }}
            title={t("cell.viewChainTitle")}
          >
            👁
          </button>
        )}
        {!collapseInfo && template && (
          // A real copy, not a reference: the asset world's "+ ref elsewhere"
          // has no workflow equivalent, since two cells can share one picture
          // but not one set of parameters. Needs a template to be worth
          // offering -- there's nothing to carry over from a cell that hasn't
          // picked one yet. Suppressed for a collapsed chain too: this card
          // stands for 3 cells there, and copying just the one workflow node
          // out of it isn't what "copy this card" would mean.
          <button
            onClick={(e) => {
              e.stopPropagation();
              onStartCopy(node);
            }}
            title={t("cell.copyNodeTitle")}
          >
            ⧉
          </button>
        )}
        <button
          onClick={(e) => {
            e.stopPropagation();
            onShrinkToFit(node);
          }}
          title={t("cell.shrinkTitle")}
        >
          ⤢
        </button>
        <button
          onClick={(e) => {
            e.stopPropagation();
            deleteCell();
          }}
          title={t("cell.removeWorkflowTitle")}
        >
          ×
        </button>
      </div>

      {!template && (
        <>
          <button aria-haspopup="dialog" onClick={event => {
            event.stopPropagation();
            const dialog = picker.current;
            if (!dialog) return;
            dialog.showModal();
            const anchor = event.currentTarget.getBoundingClientRect();
            dialog.style.left = Math.max(4, Math.min(anchor.left, window.innerWidth - dialog.offsetWidth - 4)) + "px";
            dialog.style.top = Math.max(4, Math.min(anchor.bottom, window.innerHeight - dialog.offsetHeight - 4)) + "px";
          }}>{t("cell.selectNodeType")} ▾</button>
          {createPortal(<dialog ref={picker} className="workflow-type-picker" aria-label={t("cell.selectNodeType")}
            onDoubleClick={e => e.stopPropagation()}
            onClick={e => {
              e.stopPropagation();
              if (e.target === e.currentTarget) e.currentTarget.close();
            }}
            onKeyDown={e => {
              if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
              const buttons = Array.from(e.currentTarget.querySelectorAll("button"));
              const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
              buttons[(index + (e.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length]?.focus();
              e.preventDefault();
            }}>
            {[
              [t("cell.groupNative"), templates.filter(i => i.node_type.startsWith("native.") && !i.node_type.startsWith("native.tripo_") && !i.node_type.startsWith("native.google_"))],
              [t("cell.groupExternalApi"), templates.filter(i => i.node_type.startsWith("native.tripo_") || i.node_type.startsWith("native.google_"))],
              ...groupTemplatesByCategory(templates).map(([category, items, only]) =>
                [only ? t("cell.groupTemplates") : t("cell.groupTemplates") + " · " + (category || t("cell.categoryOther")), items] as const),
            ].map(entry => {
              const [label, items] = entry as readonly [string, typeof templates];
              return items.length > 0 && <section key={label} aria-label={label}>
                <strong>{label}</strong>
                {items.map(item => <button key={item.id} onClick={() => {
                  picker.current?.close();
                  void chooseTemplate(item.id);
                }}>{item.node_type.startsWith("native.tripo_") ? <><img className="tripo-mark" src="/tripo-studio.png" alt="Tripo" />{item.name.replace(/^Tripo · /, "")}</>
                  : item.node_type.startsWith("native.google_") ? <><img className="tripo-mark" src="/google-g.svg" alt="Google" />{item.name.replace(/^Google · /, "")}</>
                  : (item.node_type.startsWith("native.") ? "⚡ " : "") + item.name}</button>)}
              </section>;
            })}
          </dialog>, document.body)}
        </>
      )}

      {template && (
        <div onClick={(e) => e.stopPropagation()} onDoubleClick={(e) => e.stopPropagation()}>
          {slotSourceSelects}

          {!isDeterministic && (
            <div className="field-row">
              <label>{t("cell.variants")}</label>
              <input
                type="number"
                min={1}
                value={node.requested_variants}
                onChange={async (e) => {
                  const updated = await nodesApi.update(node.id, { requested_variants: Number(e.target.value) });
                  setNode(updated);
                }}
              />
            </div>
          )}

          {!isDeterministic && (
            <div className="field-row" style={{ flexWrap: "wrap" }}>
              <label>{t("cell.seed")}</label>
              <input
                type="number"
                min={0}
                placeholder={t("cell.seedRandom")}
                value={typeof node.params.fixed_seed === "number" ? node.params.fixed_seed : ""}
                onChange={(e) => updateParam("fixed_seed", e.target.value === "" ? null : Math.max(0, Math.floor(Number(e.target.value))))}
              />
              {typeof node.params.fixed_seed === "number" && (
                <button type="button" onClick={() => updateParam("fixed_seed", null)} title={t("cell.seedRandom")}>
                  🎲
                </button>
              )}
              {outputSeeds.map((seed) => (
                <button key={seed} type="button" className="seed-chip" title={t("cell.seedPin")} onClick={() => updateParam("fixed_seed", seed)}>
                  🔒 {seed}
                </button>
              ))}
            </div>
          )}

          {!isNative && (
            <div className="field-row">
              <label>{t("cell.backend")}</label>
              <select
                value={node.backend_mode}
                onChange={async (e) => {
                  const updated = await nodesApi.update(node.id, { backend_mode: e.target.value as NodeItem["backend_mode"] });
                  setNode(updated);
                }}
              >
                <option value="auto">{t("cell.backendAuto")}</option>
                <option value="comfyui_only">{t("cell.backendComfyOnly")}</option>
                {/* Picking this without "Use API" checked would just never
                    dispatch anywhere -- dispatcher.eligible_capabilities hard-
                    gates every api_call capability on Node.use_api regardless
                    of backend_mode, so there's nothing this option could do
                    yet. Only offered once it could actually work. */}
                <option value="manual">{t("cell.backendManual")}</option>
              </select>
              {node.backend_mode === "manual" && (
                <select
                  value={node.manual_backend_id ?? ""}
                  onChange={async (e) => {
                    const updated = await nodesApi.update(node.id, { manual_backend_id: e.target.value || null });
                    setNode(updated);
                  }}
                >
                  <option value="">{t("cell.chooseBackend")}</option>
                  {backends
                    .filter((b) => b.kind !== "api_provider")
                    .map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name}
                      </option>
                    ))}
                </select>
              )}
            </div>
          )}

        </div>
      )}

      {!collapseInfo &&
        ((paramFieldInputs && paramFieldInputs.length > 0) || cropGroups.length > 0 || maskGroups.length > 0 || layerGroups.length > 0) && (
          <div className="node-cell-hint">{t("cell.moreParams")}</div>
        )}

      {jobs.length > 0 && node.status !== "done" && node.status !== "discarded" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 3 }} onClick={(e) => e.stopPropagation()}>
          {jobs.map((job) => {
            // Elapsed is recomputed on each render rather than ticked by a timer
            // of its own: the jobs list is already re-polled every 2.5s while
            // the node runs (see the effect above), which is exactly when these
            // bars are on screen, so the number is never more than that stale.
            const started = job.started_at ? Date.parse(job.started_at) : null;
            const finished = job.finished_at ? Date.parse(job.finished_at) : null;
            const elapsed = started === null ? null : ((finished ?? Date.now()) - started) / 1000;
            const timing =
              elapsed === null ? null : finished === null ? formatDuration(elapsed) : t("cell.jobTook", { duration: formatDuration(elapsed) });
            // Same rate-estimate a tqdm-style bar uses: elapsed-so-far divided
            // by steps-so-far, projected onto the steps still left. Only while
            // still running and only once at least one step has actually
            // completed -- extrapolating from 0 steps is a division by zero,
            // and a finished job has nothing left to wait for anyway.
            const step = job.progress_step;
            const max = job.progress_max;
            const stepLabel = step != null && max != null ? t("cell.jobStep", { step, max }) : null;
            const eta =
              finished === null && elapsed != null && step != null && max != null && step > 0
                ? t("cell.jobEta", { duration: formatDuration((elapsed / step) * (max - step)) })
                : null;
            const backendName = job.backend_id ? backends.find((b) => b.id === job.backend_id)?.name : null;
            return (
              <div
                key={job.id}
                className="progress-bar"
                title={[backendName, `${job.status} ${job.progress}%`, stepLabel, timing, eta].filter(Boolean).join(" · ")}
              >
                <div
                  className="progress-bar-fill"
                  style={{
                    width: `${job.status === "error" ? 100 : job.progress}%`,
                    // Error wins over the per-agent colour -- red always means failed.
                    background: job.status === "error" ? "var(--danger)" : job.backend_id ? jobColors[job.backend_id] : undefined,
                  }}
                />
              </div>
            );
          })}
          <ComfyTrouble backendIds={jobs.filter((j) => j.status === "running" && j.backend_id).map((j) => j.backend_id!)} />
        </div>
      )}

      {node.error && <div className="error-text">{node.error}</div>}
      {studioOp && node.status === "error" && <TripoReadyFile nodeId={node.id} />}
      {/* An agent task fails for a reason only the job carries (the agent's own
          words: "the mesh has no head"); the node's own message is the generic
          "all variants failed". */}
      {studioError && <div role="alert">{studioError}</div>}
      {agentJobError && agentJobError !== node.error && <div className="error-text">{agentJobError}</div>}
      {agentChatId && (
        <div onClick={(e) => e.stopPropagation()}>
          <button onClick={() => openAgentChat(agentChatId)} title={t("cell.agentChatTitle")}>
            💬 {t("cell.agentChat")}
          </button>
        </div>
      )}

      {isCopySource && <div style={{ fontSize: 10, color: "var(--accent)" }}>{t("cell.clickToPlaceCopy")}</div>}

      {template && collapseInfo && (
        <div className="node-actions" onClick={(e) => e.stopPropagation()} onDoubleClick={(e) => e.stopPropagation()}>
          <button onClick={expandChain} title={t("cell.expandTitle")}>
            {t("cell.expand")}
          </button>
        </div>
      )}

      {template && !collapseInfo && (
        <div className="node-actions" onClick={(e) => e.stopPropagation()} onDoubleClick={(e) => e.stopPropagation()}>
          <button className="primary" onClick={requestGenerate} disabled={(!!studioOp && studioPrice === null) || node.status === "queued" || node.status === "running"}>
            {t("cell.generate")}{paidLabel}
          </button>
          {(node.status === "queued" || node.status === "running") && (
            <button onClick={cancel} title={t("cell.cancelRunTitle")}>
              {t("common.cancel")}
            </button>
          )}
          {!studioOp && (node.status === "done" || node.status === "error") && (
            <button onClick={requestReroll} title={t("cell.rerollTitle")}>
              {t("cell.reroll")}
            </button>
          )}
          <button onClick={discard} disabled={node.status === "discarded"}>
            {t("cell.discard")}
          </button>
          {googleOp && googleBalance !== null && (
            <span style={{ fontSize: 11, color: googlePrice !== null && googlePrice > googleBalance ? "var(--danger)" : "var(--muted)", alignSelf: "center" }}>
              {t("google.balanceShort", { balance: usd(googleBalance) })}
            </span>
          )}
          {studioOp && studioBalance !== null && (
            <span style={{ fontSize: 11, color: "var(--muted)", alignSelf: "center" }}>
              {t("tripo.balanceShort", { balance: studioBalance.toLocaleString() })}
            </span>
          )}
        </div>
      )}

      {payConfirmAction &&
        createPortal(
          <div className="image-modal-backdrop" onClick={() => setPayConfirmAction(null)}>
            <div className="params-modal-content confirm-modal" onClick={(e) => e.stopPropagation()}>
              <div className="node-cell-header">
                <span>{t("cell.paidTitle")}</span>
              </div>
              <p style={{ fontSize: 13 }}>
                {t("cell.paidBodyPrefix")}
                <strong>{studioOp ? `Tripo Studio · ≈ ${studioPrice ?? "…"}` : googleOp ? `Google · ${String(node.params?.model ?? "")} · ≈ ${googlePrice === null ? "…" : usd(googlePrice)}` : apiBackend?.name ?? apiBackend?.provider ?? t("cell.paidApiFallback")}</strong>
                {apiCapability?.config.model_id ? ` (${apiCapability.config.model_id as string})` : ""}
                {t("cell.paidBodySuffix")}
              </p>
              {googleOp && (
                <p style={{ fontSize: 12, color: "var(--muted)", marginTop: -4 }}>
                  {googleBalance !== null ? t("google.balanceShort", { balance: usd(googleBalance) }) : t("google.notSet")}
                  {" · "}<a href={googleAccount?.billing_url ?? "https://aistudio.google.com/billing"} target="_blank" rel="noopener noreferrer">{t("google.openBilling")} ↗</a>
                </p>
              )}
              {studioOp && studioBalance !== null && (
                <p style={{ fontSize: 12, color: "var(--muted)", marginTop: -4 }}>
                  {t("tripo.balanceShort", { balance: studioBalance.toLocaleString() })}
                </p>
              )}
              <div className="node-actions">
                <button className="primary" onClick={confirmPaidAction}>
                  {t("cell.confirmPaid")}
                </button>
                <button onClick={() => setPayConfirmAction(null)}>{t("common.cancel")}</button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {paramsOpen &&
        template &&
        createPortal(
          // Portal to document.body -- this cell sits inside Grid's pan/zoom
          // transform (Grid.tsx), which establishes a new containing block for
          // any `position: fixed` descendant per the CSS transform spec.
          // Rendered in place (as this used to be), the backdrop's "fixed"
          // stops being viewport-relative and the modal opens hundreds of
          // pixels off-screen -- surfaced by MaskPreview's paint canvas, which
          // is tall enough to actually need the params-modal-content scroll
          // area, but it silently applied to CropPreview too. The other three
          // image-modal-backdrop usages in this file already portal for the
          // same reason.
          <div className="image-modal-backdrop" onClick={(e) => { e.stopPropagation(); setParamsOpen(false); }}>
            <div className="params-modal-content" onClick={(e) => e.stopPropagation()}>
              <button type="button" className="image-modal-close" onClick={() => setParamsOpen(false)} title={t("common.close")}>
                ×
              </button>
              <div className="node-cell-header">
                <span>{template.name}</span>
                <span className="status-pill">{statusLabel(t, node.status)}</span>
              </div>

              <div className="field-row">
                <label>
                  {t("cell.label")} <span style={{ color: "var(--text-dim)" }}>{t("cell.labelHint")}</span>
                </label>
                <input
                  type="text"
                  value={(node.params.__label as string | undefined) ?? ""}
                  placeholder={template.name}
                  onChange={(e) => updateParam("__label", e.target.value)}
                />
              </div>

              {cropGroups.map((group) => {
                const box: CropBox = {
                  x: Number(node.params[group.xField] ?? 0),
                  y: Number(node.params[group.yField] ?? 0),
                  width: Number(node.params[group.widthField] ?? 0),
                  height: Number(node.params[group.heightField] ?? 0),
                };
                const imageUrl = cropImages[group.prefix];
                return (
                  <div key={group.prefix} className="field-row">
                    <label>{group.prefix.charAt(0).toUpperCase() + group.prefix.slice(1)}</label>
                    {imageUrl ? (
                      <CropPreview
                        imageUrl={imageUrl}
                        box={box}
                        onCommit={async (next) => {
                          const updated = await nodesApi.update(node.id, {
                            params: {
                              ...node.params,
                              [group.xField]: Math.round(next.x),
                              [group.yField]: Math.round(next.y),
                              [group.widthField]: Math.round(next.width),
                              [group.heightField]: Math.round(next.height),
                            },
                          });
                          setNode(updated);
                        }}
                      />
                    ) : (
                      <div style={{ fontSize: 11, color: "var(--text-dim)" }}>
                        {t("cell.noCropSource", { x: box.x, y: box.y, w: box.width, h: box.height })}
                      </div>
                    )}
                  </div>
                );
              })}

              {maskGroups.map((group) => {
                const imageUrl = maskImages[group.maskField];
                return (
                  <div key={group.maskField} className="field-row">
                    <label>{group.label}</label>
                    {imageUrl ? (
                      <MaskPreview
                        imageUrl={imageUrl}
                        maskPng={(node.params[group.maskField] as string) ?? null}
                        onCommit={(maskPng) => updateParam(group.maskField, maskPng)}
                      />
                    ) : (
                      <div style={{ fontSize: 11, color: "var(--text-dim)" }}>{t("cell.noMaskSource")}</div>
                    )}
                  </div>
                );
              })}

              {layerGroups.map((group) => {
                const layers = layerImages[group.maskField];
                return (
                  <div key={group.maskField} className="field-row">
                    <label>{group.label}</label>
                    {layers?.target && layers?.source ? (
                      <TransplantPreview
                        targetUrl={layers.target}
                        sourceUrl={layers.source}
                        maskPng={(node.params[group.maskField] as string) ?? null}
                        feather={group.featherField ? Number(node.params[group.featherField] ?? group.featherDefault) : 0}
                        onCommit={(maskPng) => updateParam(group.maskField, maskPng)}
                      />
                    ) : (
                      <div style={{ fontSize: 11, color: "var(--text-dim)" }}>{t("cell.noTransplantSource")}</div>
                    )}
                  </div>
                );
              })}

              {isVideoTrim && (
                <div className="field-row">
                  <VideoTrimPreview
                    videoUrl={slotVideoUrl}
                    fps={slotVideoFps ?? undefined}
                    startFrame={Number(node.params.start_frame ?? 0)}
                    endFrame={Number(node.params.end_frame ?? 0)}
                    onCommit={(start, end) => {
                      updateParams({
                        start_frame: start,
                        end_frame: end,
                      });
                    }}
                  />
                </div>
              )}

              {isVideoExtractFrame && (
                <div className="field-row">
                  <VideoExtractFramePreview
                    videoUrl={slotVideoUrl}
                    fps={slotVideoFps ?? undefined}
                    frameIndex={Number(node.params.frame_index ?? 0)}
                    onCommit={(frameIndex) => updateParam("frame_index", frameIndex)}
                  />
                </div>
              )}

              {node.node_type === "native.render_mesh_maps" && (resolvedSlotRefs[0]?.asset.kind === "mesh" ?
                <MeshProjectionEditor key={resolvedSlotRefs[0].asset.id} asset={resolvedSlotRefs[0].asset}
                  value={(node.params.projection as Projection) ?? {}} width={Number(node.params.width ?? 1024)}
                  height={Number(node.params.height ?? 1024)} change={v=>void updateParam("projection",v)}/> :
                <p>{t("projection.connect")}</p>)}
              {node.node_type === "native.bake_mesh_maps" && <BakeInputs slots={resolvedSlotRefs}
                value={(node.params.map_settings as MapSettings) ?? {}} change={v=>void updateParam("map_settings",v)}/>}
              {paramFieldInputs}
            </div>
          </div>,
          document.body,
        )}

      {/* Portals itself, so it renders as a sibling of the params modal rather
          than inside it -- the layout editor is full-screen and shouldn't be
          clipped by the modal's own scroll area. */}
      {captionField && (
        <CaptionBoxEditor
          value={(node.params[captionField] as string) ?? ""}
          aspectHint={node.params["aspect_ratio"]}
          bgOptions={captionBgOptions}
          onCommit={(next) => updateParam(captionField, next)}
          onClose={() => setCaptionField(null)}
        />
      )}

      {viewChainOpen &&
        collapseInfo &&
        createPortal(
          <div className="image-modal-backdrop" onClick={() => setViewChainOpen(false)}>
            <div className="params-modal-content" onClick={(e) => e.stopPropagation()}>
              <button type="button" className="image-modal-close" onClick={() => setViewChainOpen(false)} title={t("common.close")}>
                ×
              </button>
              <div className="node-cell-header">
                <span>{collapseInfo.combinedLabel}</span>
              </div>
              {[node, nodesById[collapseInfo.assetId], nodesById[collapseInfo.consumerId]].map((n, i) =>
                n ? <ChainMemberView key={n.id} node={n} templates={templates} outputs={outputsByNode[n.id] ?? []} /> : <div key={i} />,
              )}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}

// Read-only summary of one node inside a collapsed chain's "view chain"
// popup (BaseWorkflowNodeView above) -- no slot resolution, no editing, no
// generate/reroll -- just enough to see what this cell used to be.
function ChainMemberView({ node, templates, outputs }: { node: NodeItem; templates: NodeTemplate[]; outputs: Asset[] }) {
  const t = useT();
  // `tpl`, not `t`: the translate function owns that name in this scope now.
  const template = templates.find((tpl) => tpl.node_type === node.node_type);
  return (
    <div className="field-row" style={{ flexDirection: "column", alignItems: "flex-start", gap: 4 }}>
      <label>
        {node.kind === "asset" ? t("cell.asset") : (template?.name ?? node.node_type ?? "?")} <span className="status-pill">{statusLabel(t, node.status)}</span>
      </label>
      {node.kind === "asset" ? (
        outputs[0] ? (
          <img
            src={resolveAssetUrl(outputs[0].url)}
            alt=""
            loading="lazy"
            decoding="async"
            style={{ maxWidth: 200, borderRadius: 4 }}
          />
        ) : (
          <span style={{ fontSize: 11, color: "var(--text-dim)" }}>{t("cell.chainNoOutput")}</span>
        )
      ) : Object.keys(node.params).length > 0 ? (
        <pre style={{ fontSize: 11, whiteSpace: "pre-wrap", margin: 0 }}>{JSON.stringify(node.params, null, 2)}</pre>
      ) : (
        <span style={{ fontSize: 11, color: "var(--text-dim)" }}>{t("cell.chainNoParams")}</span>
      )}
    </div>
  );
}

// A RefAsset is a lightweight pointer, not a real asset: kind="asset",
// node_type="asset.refasset", inputs=[{type:"explicit", node_id, output_id}]
// pointing at the real node/output it stands in for (see Grid.tsx's
// createRefAssetAt). It owns no Asset row itself -- it borrows the real one
// for display, which is RefAssetNode.face's job in assetNodes.ts, same as for
// every other asset kind. This is the ONE case position-based layout can't
// express (the real asset is already spoken for elsewhere), so it's also the
// only node left that gets a drawn arrow (Grid.tsx's edges memo, kind "ref").
function RefAssetNodeView({ node, registerRef, compareActive, onCellClicked, onStartCompare, onStartRef, isRefSource }: Props) {
  const t = useT();
  const removeNode = useProjectStore((s) => s.removeNode);
  const resolved = useAssetFace(node);
  const { fullSize, openFullSize, closeFullSize } = useFullSizeState();

  const deleteCell = async () => {
    if (!confirm(t("cell.confirmRemoveRef"))) return;
    await nodesApi.remove(node.id);
    removeNode(node.id);
  };

  return (
    <div
      ref={(el) => registerRef(node.id, el)}
      className={cx("node-cell", "node-cell-asset", "node-cell-ref", `status-${node.status}`, compareActive && "picking-target")}
      onClick={() => compareActive && onCellClicked(node)}
    >
      <div className="node-cell-header">
        <span>{t("cell.reference")}</span>
        <AgentBadge node={node} />
        <span className="status-pill">{t("cell.refPill")}</span>
      </div>

      {resolved && (
        <AssetFaceView asset={resolved} borrowed onImageOpen={openFullSize} onCompare={(asset) => onStartCompare(node, asset)} />
      )}

      <div className="node-actions">
        {/* Referencing a reference points at the ORIGINAL asset, not at this
            cell -- createRefAssetAt resolves whatever it's handed through
            assetFace, and this kind's face IS the original. So no pointer
            chain forms, and when the original lives in another sub-dashboard
            (the case this exists for) there's no need to go find it. */}
        {resolved && (
          <button onClick={() => onStartRef(node)} title={t("cell.refElsewhereTitle")}>
            {t("cell.refElsewhere")}
          </button>
        )}
        <button onClick={deleteCell} title={t("cell.removeRefTitle")}>
          {t("common.delete")}
        </button>
      </div>

      {isRefSource && <div style={{ fontSize: 10, color: "var(--warning)" }}>{t("cell.clickToPlaceRef")}</div>}

      {fullSize && <FullSizeModal url={fullSize.url} asset={fullSize.asset} onClose={closeFullSize} />}
    </div>
  );
}

/** A smart pointer: an asset cell that also opens a sub-dashboard.
 *
 * Its face is whichever asset the sub-dashboard was given as its result
 * (Dashboard.result_asset_id) -- resolved through the same useAssetFace hook
 * every other asset kind uses, so it renders as a normal asset (zoom, compare,
 * drag) with one extra affordance: dive in. It used to render a hand-rolled
 * <img> off `result_asset_url` and be excluded from Grid's isPickable, so it
 * showed a picture that nothing else in the app would accept as one.
 *
 * Deletion is guarded server-side, not here: the main pointer of a subgraph
 * that still holds work is refused (409), and the alert surfaces that reason.
 * That rule is what keeps a whole chart from being one click from gone.
 */
// Stable reference so useRandomSample's effect doesn't see a "new" pool (and
// re-arm its interval) on every render while `info` is still null/has none.
const EMPTY_PREVIEW_POOL: Asset[] = [];

function shuffledSlice<T>(pool: T[], size: number): T[] {
  const copy = [...pool];
  for (let i = copy.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy.slice(0, size);
}

/** The container-dashboard collage's slideshow: `size` random items out of
 * `pool`, freshly re-picked every `intervalMs` -- so a district with many more
 * houses than fit the collage still cycles through all of them over time
 * rather than freezing on whichever 4 happened to load first. No rotation
 * (and no timer) once the whole pool already fits in one frame. */
function useRandomSample<T>(pool: T[], size: number, intervalMs: number, shouldRotate?: () => boolean): T[] {
  const [sample, setSample] = useState<T[]>(() => shuffledSlice(pool, size));
  const shouldRotateRef = useRef(shouldRotate);
  shouldRotateRef.current = shouldRotate;

  useEffect(() => {
    setSample(shuffledSlice(pool, size));
    if (pool.length <= size) return;
    const id = window.setInterval(() => {
      if (shouldRotateRef.current && !shouldRotateRef.current()) return;
      setSample(shuffledSlice(pool, size));
    }, intervalMs);
    return () => window.clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pool, size, intervalMs]);

  return sample;
}

// Half of one crossfade leg (fade-out, then swap+fade-in) -- fast enough that
// four of these finishing back to back still lands well inside the 2s
// interval between picks, slow enough not to read as a flash cut.
const COLLAGE_FADE_MS = 250;

/** One collage slot: fades to the new `url` instead of snapping to it --
 * SubgraphNodeView's slideshow re-picks a random sample every couple seconds,
 * and an instant pixel swap across several images at once read as an
 * uncomfortable flash cut. Keyed by slot position (not url) by the caller, so
 * this stays mounted across picks and its own effect sees the prop change
 * rather than a remount skipping the fade. */
function CrossfadeImage({ url, onDoubleClick }: { url: string; onDoubleClick: () => void }) {
  const [shown, setShown] = useState(url);
  const [fading, setFading] = useState(false);

  useEffect(() => {
    if (url === shown) return;
    setFading(true);
    const id = window.setTimeout(() => {
      setShown(url);
      setFading(false);
    }, COLLAGE_FADE_MS);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [url]);

  return (
    <img
      src={shown}
      alt=""
      loading="lazy"
      draggable={false}
      onDoubleClick={onDoubleClick}
      style={{ opacity: fading ? 0 : 1, transition: `opacity ${COLLAGE_FADE_MS}ms ease` }}
    />
  );
}

/** Opts a cell out of its parent container dashboard's collage preview
 * (routes/dashboards.py's _walk_container) -- for "service" content (a
 * landmark's own prop sub-dashboards, a reference upload) that's a real picture
 * but shouldn't stand in for the gallery it sits in. Shared by plain asset
 * cells and subgraph pointers. Hidden on the main grid (no parent to bubble
 * into) and whenever the parent couldn't show a collage anyway (not
 * asset_only_view, or it already has its own single result) -- the same gate
 * _collect_preview_assets uses, so the control only appears when toggling it
 * would be visible. */
function ExcludeFromCollageButton({ node }: { node: NodeItem }) {
  const t = useT();
  const setNode = useProjectStore((s) => s.setNode);
  // The scope THIS node lives in -- i.e. the parent container whose collage
  // the exclude toggle below would affect. Null means the main project grid,
  // which has no parent to bubble a preview into at all.
  const parentDashboardId = useProjectStore((s) => s.dashboardId);
  const [parentDashboard, setParentDashboard] = useState<Dashboard | null>(null);
  useEffect(() => {
    if (!parentDashboardId) {
      setParentDashboard(null);
      return;
    }
    let cancelled = false;
    getDashboardFaceCached(parentDashboardId)
      .then((d) => !cancelled && setParentDashboard(d))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [parentDashboardId]);
  // Same two conditions _walk_container itself gates on (asset_only_view +
  // no result) -- showing the toggle when the parent couldn't show a collage
  // regardless (not a gallery scope, or already has a single chosen result)
  // would be a control for a setting with no visible effect.
  const previewMeaningful = parentDashboardId !== null && !!parentDashboard?.asset_only_view && parentDashboard?.result_asset_id == null;

  if (!previewMeaningful) return null;
  return (
    <button
      className={cx(node.exclude_from_dashboard_preview && "active")}
      onClick={async () =>
        setNode(await nodesApi.update(node.id, { exclude_from_dashboard_preview: !node.exclude_from_dashboard_preview }))
      }
      title={node.exclude_from_dashboard_preview ? t("subgraph.includeInPreviewTitle") : t("subgraph.excludeFromPreviewTitle")}
    >
      {node.exclude_from_dashboard_preview ? t("subgraph.excludedFromPreview") : t("subgraph.excludeFromPreview")}
    </button>
  );
}

function SubgraphNodeView({ node, registerRef, compareActive, onCellClicked, onStartCompare, onStartRef, isRefSource }: Props) {
  const t = useT();
  const removeNode = useProjectStore((s) => s.removeNode);
  const enterDashboard = useProjectStore((s) => s.enterDashboard);
  const navigatingTo = useProjectStore((s) => s.navigatingTo);
  const opening = Boolean(node.subgraph_dashboard_id && navigatingTo === node.subgraph_dashboard_id);
  // The dashboard itself, for the name/counts/ownership row below only -- the
  // picture comes from the kind's own face resolution, not from this payload.
  const [info, setInfo] = useState<Dashboard | null>(null);
  const { fullSize, openFullSize, closeFullSize } = useFullSizeState();
  const [busy, setBusy] = useState(false);
  // Copying only writes to localStorage, and what it enables shows up in some
  // other cell -- often in another grid entirely. Without this the button
  // reads as dead: you press it and nothing anywhere visibly changes.
  const [pointerCopied, setPointerCopied] = useState(false);
  const face = useAssetFace(node);
  const collageSample = useRandomSample(
    info?.preview_assets ?? EMPTY_PREVIEW_POOL,
    4,
    2000,
    () => !info?.preview_assets?.some((a) => a.kind === "mesh") || !isMeshCaptureBusy(),
  );

  useEffect(() => {
    if (!node.subgraph_dashboard_id) return;
    let cancelled = false;
    getDashboardFaceCached(node.subgraph_dashboard_id)
      .then((d) => !cancelled && d && setInfo(d))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [node.subgraph_dashboard_id]);

  const open = () => {
    if (!node.subgraph_dashboard_id) return;
    void enterDashboard(node.subgraph_dashboard_id, info?.name || t("subgraph.untitled")).catch((err) => {
      if (!isAbortError(err)) console.error("Failed to open subgraph:", err);
    });
  };

  const takeOwnership = async () => {
    if (!node.subgraph_dashboard_id || busy) return;
    setBusy(true);
    try {
      const updated = await dashboardsApi.transferOwnership(node.subgraph_dashboard_id, node.id);
      setDashboardFaceCached(updated);
      setInfo(updated);
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.takeOwnershipFailed"));
    } finally {
      setBusy(false);
    }
  };

  const rename = async () => {
    if (!node.subgraph_dashboard_id) return;
    const name = prompt(t("subgraph.renamePrompt"), info?.name ?? "");
    if (name === null) return;
    const updated = await dashboardsApi.rename(node.subgraph_dashboard_id, name);
    setDashboardFaceCached(updated);
    setInfo(updated);
  };

  const deleteCell = async () => {
    if (busy) return;
    if (!confirm(t("cell.confirmRemoveSubgraph"))) return;
    setBusy(true);
    try {
      await nodesApi.remove(node.id);
      removeNode(node.id);
    } catch (err) {
      alert(err instanceof Error ? err.message : t("subgraph.deleteFailed"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      ref={(el) => registerRef(node.id, el)}
      className={cx("node-cell", "node-cell-asset", "node-cell-subgraph", `status-${node.status}`, compareActive && "picking-target")}
      onClick={() => compareActive && onCellClicked(node)}
    >
      <div className="node-cell-header">
        <span onDoubleClick={rename} title={t("subgraph.renameTitle")}>
          {info?.name || t("subgraph.untitled")}
        </span>
        <AgentBadge node={node} />
        <span className="status-pill">{t("subgraph.pill")}</span>
      </div>

      {face ? (
        <AssetFaceView
          asset={face}
          onImageOpen={openFullSize}
          onCompare={(asset) => onStartCompare(node, asset)}
        />
      ) : collageSample.length > 0 ? (
        // A container dashboard (asset_only_view + no chosen result -- e.g. a
        // district's houses/landmarks). Not a face: not pickable, not
        // comparable, not ref-able (see useAssetFace/face() above, which
        // stays null here on purpose) -- purely a preview, and a rotating one
        // (useRandomSample re-picks from the full pool every 2s).
        <div className="subgraph-collage">
          {collageSample.map((asset, i) =>
            asset.kind === "mesh" ? (
              // Keyed by asset too: a mesh tile can't crossfade, and a remount
              // is what lets MeshThumb start over on its own still.
              <MeshThumb key={`${i}-${asset.id}`} asset={asset} bare onOpen={() => openFullSize(resolveAssetUrl(asset.url), asset)} />
            ) : (
              <CrossfadeImage
                key={i}
                url={resolveAssetPreviewUrl(asset)}
                onDoubleClick={() => openFullSize(resolveAssetUrl(asset.url), asset)}
              />
            ),
          )}
        </div>
      ) : (
        <div className="subgraph-empty">{t("subgraph.noFace")}</div>
      )}

      {info && (
        <div className="subgraph-meta">
          {t("subgraph.contents", { nodes: info.node_count })}
          {info.pointer_count > 1 && ` · ${t("subgraph.pointers", { count: info.pointer_count })}`}
        </div>
      )}

      <div className="node-actions">
        <button className="primary" onClick={open} disabled={opening} title={t("subgraph.openTitle")}>
          {opening ? "…" : t("subgraph.open")}
        </button>
        {/* Only meaningful on an extra pointer: the owner is what guarantees the
            subgraph stays reachable, so moving that role here is how you make
            *this* the way in. Refused server-side if this pointer is only
            reachable through the very dashboard it would then own. */}
        {info && info.owner_node_id !== node.id && (
          <button onClick={takeOwnership} disabled={busy} title={t("subgraph.takeOwnershipTitle")}>
            {t("subgraph.takeOwnership")}
          </button>
        )}
        {/* References this pointer's face -- the asset the sub-dashboard was
            given as its result -- so the picture can be used out here without
            diving in to find whichever cell produced it. Disabled rather than
            hidden while no result is chosen: there IS no picture to point at
            yet, and saying so is more use than an absent button. Note this
            takes the result as it stands now; a pointer that keeps following
            the dashboard's result is a second asset.subgraph node, not a ref. */}
        <button onClick={() => onStartRef(node)} disabled={!face || busy} title={face ? t("cell.refElsewhereTitle") : t("subgraph.refNeedsResult")}>
          {t("cell.refElsewhere")}
        </button>
        {/* Carries this dashboard to an asset cell in some other grid, which
            can then become a second pointer at it -- the "⧉ copy ref" of
            subgraphs. Both ends of that have to exist at once, and they're
            never on screen together, hence a clipboard rather than a
            click-to-complete gesture (see clipboard.ts). */}
        {node.subgraph_dashboard_id && (
          <button
            onClick={() => {
              subgraphClipboard.copy({
                dashboardId: node.subgraph_dashboard_id as string,
                name: info?.name || t("subgraph.untitled"),
              });
              setPointerCopied(true);
              window.setTimeout(() => setPointerCopied(false), 4000);
            }}
            title={t("subgraph.copyPointerTitle")}
          >
            {pointerCopied ? t("subgraph.pointerCopied") : t("subgraph.copyPointer")}
          </button>
        )}
        <ExcludeFromCollageButton node={node} />
        <button onClick={deleteCell} disabled={busy} title={t("subgraph.deleteTitle")}>
          {t("common.delete")}
        </button>
      </div>

      {isRefSource && <div style={{ fontSize: 10, color: "var(--warning)" }}>{t("cell.clickToPlaceRef")}</div>}
      {pointerCopied && <div style={{ fontSize: 10, color: "var(--warning)" }}>{t("subgraph.pointerCopiedHint")}</div>}

      {fullSize && <FullSizeModal url={fullSize.url} asset={fullSize.asset} onClose={closeFullSize} />}
    </div>
  );
}

export type NodeViewComponent = ComponentType<Props>;

// Per-node_type override, checked before falling back to the base view for
// this node's `kind`. A future node type that needs genuinely different
// rendering gets ONE entry here pointing at its own component, instead of
// threading another `if` through BaseWorkflowNodeView/BaseAssetNodeView --
// which are shared by every other node type and shouldn't have to change (or
// risk regressing) to accommodate one outlier.
export const NODE_VIEWS: Record<string, NodeViewComponent> = {
  "asset.refasset": RefAssetNodeView,
  "asset.subgraph": SubgraphNodeView,
};

export function NodeCell(props: Props) {
  const override = props.node.node_type ? NODE_VIEWS[props.node.node_type] : undefined;
  if (override) {
    const View = override;
    return <View {...props} />;
  }
  return props.node.kind === "asset" ? <BaseAssetNodeView {...props} /> : <BaseWorkflowNodeView {...props} />;
}

function isFieldVisible(field: ParamField, fields: ParamField[], params: Record<string, unknown>): boolean {
  if (!field.when) return true;
  const controller = fields.find((f) => f.name === field.when!.field);
  const val = String(params[field.when.field] ?? controller?.default ?? "");
  return field.when.values.includes(val);
}

function sliderLimits(field: ParamField, fields: ParamField[], params: Record<string, unknown>) {
  const s = field.slider!;
  const controller = s.field ? fields.find((f) => f.name === s.field) : undefined;
  const key = s.field ? String(params[s.field] ?? controller?.default ?? "") : "";
  return key ? s.by?.[key] : undefined;
}

function sliderMin(field: ParamField, fields: ParamField[], params: Record<string, unknown>): number {
  return sliderLimits(field, fields, params)?.min ?? field.min!;
}

function sliderMax(field: ParamField, fields: ParamField[], params: Record<string, unknown>): number {
  const s = field.slider!;
  const limits = sliderLimits(field, fields, params);
  const toggled = (params[s.toggle] ?? s.default) === s.when;
  if (limits) return toggled ? (limits.toggleMax ?? limits.max) : limits.max;
  return toggled ? s.max : field.max!;
}

function PolygonSlider({ label, value, min, max, onCommit }: {
  label: string; value: number; min: number; max: number; onCommit: (value: number) => void;
}) {
  const [draft, setDraft] = useState<number | null>(null);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const el = input.current;
    if (!el) return;
    const commit = () => {
      setDraft(null);
      if (el.valueAsNumber !== value) onCommit(el.valueAsNumber);
    };
    el.addEventListener("change", commit);
    return () => el.removeEventListener("change", commit);
  }, [value, onCommit]);
  const current = Math.min(max, Math.max(min, draft ?? value));
  return <div>
    <output>{current.toLocaleString()}</output>
    <input ref={input} type="range" aria-label={label} min={min} max={max} step={1} value={current}
      onInput={event => setDraft(event.currentTarget.valueAsNumber)} style={{width:"100%"}} />
    <div style={{display:"flex", justifyContent:"space-between", color:"var(--muted)"}}>
      <span>{min.toLocaleString()}</span><span>{max.toLocaleString()}</span>
    </div>
  </div>;
}
