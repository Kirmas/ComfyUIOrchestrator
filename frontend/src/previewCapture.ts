import type { Asset } from "./types";
import type { ModelViewerElement } from "./components/Mesh3D";

/** Helpers for capturing a preview (image, video frame, 3D angle, split compare)
 * straight into an inline image for ImageMarkup + the active project agent chat,
 * without creating a new Asset in storage. */

export const PREVIEW_NOTE_PREFIX = "[Preview snapshot] ";

export function formatVideoTime(sec: number): string {
  const safe = Number.isFinite(sec) && sec > 0 ? sec : 0;
  const mins = Math.floor(safe / 60);
  const rem = safe - mins * 60;
  const remStr = rem.toFixed(1).padStart(4, "0");
  return `${mins}:${remStr}`;
}

export async function captureVideoFrame(video: HTMLVideoElement): Promise<{ url: string; time: number; revoke: () => void }> {
  video.pause();
  if (video.readyState < 2 || video.videoWidth <= 0 || video.videoHeight <= 0) {
    throw new Error("Video frame is not ready yet.");
  }
  const canvas = document.createElement("canvas");
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("Could not initialize canvas.");
  ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise<Blob | null>((ok) => canvas.toBlob(ok, "image/png"));
  if (!blob) throw new Error("Could not encode video frame.");
  const url = URL.createObjectURL(blob);
  return { url, time: video.currentTime, revoke: () => URL.revokeObjectURL(url) };
}

export function captureModelViewer(viewer: ModelViewerElement, uvCanvas?: HTMLCanvasElement | null): string {
  if (uvCanvas) return uvCanvas.toDataURL("image/png");
  viewer.jumpCameraToGoal();
  return viewer.toDataURL("image/png");
}

async function loadBitmap(url: string): Promise<ImageBitmap> {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return createImageBitmap(await resp.blob());
}

export async function captureSplitComparison(
  leftUrl: string,
  rightUrl: string,
  split: number,
): Promise<{ url: string; revoke: () => void }> {
  const [leftBmp, rightBmp] = await Promise.all([loadBitmap(leftUrl), loadBitmap(rightUrl)]);
  try {
    const scale = Math.min(1, 1920 / Math.max(leftBmp.width, 1));
    const width = Math.max(1, Math.round(leftBmp.width * scale));
    const height = Math.max(1, Math.round(leftBmp.height * scale));
    const clamped = Math.min(1, Math.max(0, split));
    const dividerX = Math.round(width * clamped);

    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Could not initialize canvas.");

    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, dividerX, height);
    ctx.clip();
    ctx.drawImage(leftBmp, 0, 0, width, height);
    ctx.restore();

    ctx.save();
    ctx.beginPath();
    ctx.rect(dividerX, 0, width - dividerX, height);
    ctx.clip();
    ctx.drawImage(rightBmp, 0, 0, width, height);
    ctx.restore();

    ctx.fillStyle = "rgba(255, 255, 255, 0.85)";
    ctx.fillRect(Math.max(0, dividerX - 1), 0, 2, height);

    const blob = await new Promise<Blob | null>((ok) => canvas.toBlob(ok, "image/png"));
    if (!blob) throw new Error("Could not encode comparison image.");
    const url = URL.createObjectURL(blob);
    return { url, revoke: () => URL.revokeObjectURL(url) };
  } finally {
    leftBmp.close();
    rightBmp.close();
  }
}

const radToDeg = (rad: number) => Math.round((rad * 180) / Math.PI);

function assetTag(asset?: Pick<Asset, "id" | "name"> | null): string {
  if (!asset) return "";
  return `asset_id=${asset.id}${asset.name ? ` ("${asset.name}")` : ""}`;
}

export function describeImageCapture(asset?: Pick<Asset, "id" | "name"> | null): string {
  const ref = assetTag(asset);
  return `${PREVIEW_NOTE_PREFIX}Annotated image preview${ref ? ` (${ref})` : ""}; drawings/notes on the image highlight what to look at or fix.`;
}

export function describeVideoCapture(timeSec: number, asset?: Pick<Asset, "id" | "name"> | null): string {
  const ref = assetTag(asset);
  return `${PREVIEW_NOTE_PREFIX}Annotated video frame at ${formatVideoTime(timeSec)} (${timeSec.toFixed(2)}s)${ref ? ` (${ref})` : ""}; drawings/notes on the image highlight what to look at or fix.`;
}

export type MeshCaptureMeta = {
  uv?: boolean;
  wireframe?: boolean;
  normals?: boolean;
  bones?: boolean;
  part?: string;
  clip?: string;
  time?: number;
  orbit?: { theta: number; phi: number; radius: number };
  target?: { x: number; y: number; z: number };
};

export function describeMeshCapture(asset: Asset, meta: MeshCaptureMeta): string {
  const details: string[] = [assetTag(asset)];
  if (meta.uv) {
    details.push("mode=UV layout");
  } else {
    const flags = [meta.wireframe && "wireframe", meta.normals && "normals", meta.bones && "bones"].filter(Boolean);
    if (flags.length) details.push(`view=${flags.join("+")}`);
  }
  if (meta.part && meta.part !== "all") details.push(`part="${meta.part}"`);
  if (meta.clip) {
    details.push(`clip="${meta.clip}"${meta.time != null ? ` @ ${meta.time.toFixed(2)}s` : ""}`);
  }
  if (!meta.uv && meta.orbit) {
    details.push(`orbit=(theta=${radToDeg(meta.orbit.theta)}°, phi=${radToDeg(meta.orbit.phi)}°, r=${meta.orbit.radius.toFixed(3)}m)`);
  }
  if (!meta.uv && meta.target) {
    details.push(`target=(${meta.target.x.toFixed(3)}, ${meta.target.y.toFixed(3)}, ${meta.target.z.toFixed(3)})`);
  }
  return `${PREVIEW_NOTE_PREFIX}Annotated 3D model preview (${details.join(", ")}); drawings/notes on the image highlight what to look at or fix.`;
}

export function describeCompareCapture(
  kind: "image" | "mesh",
  left: Asset,
  right: Asset,
  split: number,
  extra?: string,
): string {
  const pct = Math.round(Math.min(1, Math.max(0, split)) * 100);
  const label = kind === "mesh" ? "3D comparison" : "image comparison";
  return `${PREVIEW_NOTE_PREFIX}Annotated ${label} split at ${pct}% (left: ${assetTag(left)}; right: ${assetTag(right)}${extra ? `; ${extra}` : ""}); drawings/notes on the image highlight what to look at or fix.`;
}

export function withMarkedRegion(
  note: string,
  region?: [number, number, number, number] | null,
  includeViewHint = false,
): string {
  if (!region) return note;
  const coords = region.map((v) => v.toFixed(3)).join(", ");
  const hint = includeViewHint ? ` (use view_asset(..., region=[${coords}]) for full-resolution crop)` : "";
  return `${note} Marked region (0..1): [${coords}]${hint}.`;
}
