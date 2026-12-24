import { useEffect, useRef, useState } from "react";
import type { CSSProperties, PointerEvent } from "react";
import type { Asset } from "../types";
import { api, resolveAssetUrl } from "../api/client";
import { useT } from "../i18n";
import { frontOf, orbitAttr } from "../meshFronts";
import { MaskPreview } from "./MaskPreview";
import { fixViewerModel, ModelViewer, useModelViewerReady, type ModelViewerElement } from "./Mesh3D";

const channels: Record<string, string> = {
  base_color: "Base Color",
  metallic: "Metallic",
  roughness: "Roughness",
  normal: "Normal",
  occlusion: "Occlusion",
  emissive: "Emissive",
  mask: "Mask",
};
type Camera = { eye: number[]; target: number[]; fov: number };
type Range = [number, number];
export type Projection = { camera?: Camera; hidden?: Range[]; channels?: string[]; mask_png?: string | null };
type Preview = { image: string; faces: string; width: number; height: number };
type RecordValue = { sources: string[]; frame?: number[]; value: { channel: string } };
type Choice = { channel?: string; source?: string; frame?: number[] };
export type MapSettings = Record<string, Choice>;

function records(asset: Asset): RecordValue[] {
  const metadata = asset.meta?.node_metadata as { mesh_projection?: RecordValue[] } | undefined;
  return metadata?.mesh_projection ?? [];
}
export function mapLabel(asset: Asset) {
  // A generated view (Tripo "Views from Image") carries its own label.
  if (typeof asset.meta.view === "string") return asset.meta.view;
  const names = new Set(
    records(asset)
      .map((r) => channels[r.value.channel])
      .filter(Boolean),
  );
  return Array.from(names).join(" / ");
}

export function BakeInputs({
  slots,
  value,
  change,
}: {
  slots: { fieldName: string; fieldLabel: string; asset: Asset }[];
  value: MapSettings;
  change: (v: MapSettings) => void;
}) {
  const t = useT();
  return (
    <>
      {slots
        .filter((s) => s.fieldName !== "mesh")
        .map((s) => {
          const entries = records(s.asset),
            choice = value[s.fieldName] ?? {};
          const patch = (v: Choice) => change({ ...value, [s.fieldName]: { ...choice, ...v } });
          return (
            <div className="field-row" key={s.fieldName}>
              <label>{s.fieldLabel}</label>
              {entries.length > 1 && (
                <select
                  aria-label={t("projection.source")}
                  value={entries.findIndex(
                    (r) =>
                      r.sources.includes(choice.source ?? "") &&
                      JSON.stringify(r.frame) === JSON.stringify(choice.frame),
                  )}
                  onChange={(e) => {
                    const r = entries[Number(e.target.value)];
                    patch({ source: r?.sources[0], frame: r?.frame });
                  }}
                >
                  <option value={-1}>{t("projection.source")}</option>
                  {entries.map((r, i) => (
                    <option key={i} value={i}>
                      {channels[r.value.channel]} · {r.sources[0].slice(0, 8)} · {i + 1}
                    </option>
                  ))}
                </select>
              )}
              {s.fieldName !== "mask" && (
                <select
                  aria-label={t("projection.channel")}
                  value={choice.channel ?? ""}
                  onChange={(e) => patch({ channel: e.target.value })}
                >
                  <option value="">{mapLabel(s.asset) || t("projection.missing")}</option>
                  {Object.entries(channels)
                    .filter(([k]) => k !== "mask")
                    .map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                </select>
              )}
            </div>
          );
        })}
    </>
  );
}

function mergedRanges(old: Range[], ids: Set<number>): Range[] {
  const ranges: Range[] = [...old, ...Array.from(ids, (id) => [id, id] as Range)].sort((a, b) => a[0] - b[0]);
  const merged: Range[] = [];
  for (const [a, b] of ranges) {
    const last = merged.at(-1);
    if (last && a <= last[1] + 1) last[1] = Math.max(last[1], b);
    else merged.push([a, b]);
  }
  return merged;
}

function orbit(camera: Camera): number[] {
  const [x, y, z] = camera.eye.map((v, i) => v - camera.target[i]);
  const r = Math.hypot(x, y, z);
  return [Math.atan2(x, z), Math.acos(Math.max(-1, Math.min(1, y / r))), r];
}

export function MeshProjectionEditor({
  asset,
  value,
  width,
  height,
  change,
}: {
  asset: Asset;
  value: Projection;
  width: number;
  height: number;
  change: (v: Projection) => void;
}) {
  const t = useT();
  const ready = useModelViewerReady();
  const viewer = useRef<ModelViewerElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const selected = useRef(new Set<number>());
  const previous = useRef<number[] | null>(null);
  const [count, setCount] = useState(0);
  const [radius, setRadius] = useState(14);
  const [mode, setMode] = useState<"camera" | "faces" | "mask">(value.camera ? "faces" : "camera");
  const [channel, setChannel] = useState("shaded");
  const [preview, setPreview] = useState<{ url: string; ids: Uint32Array; w: number; h: number } | null>(
    null,
  );
  const [error, setError] = useState("");
  const chosen = value.channels ?? ["base_color", "metallic", "roughness", "normal"];
  const aspect = width / height;
  const request = JSON.stringify({ camera: value.camera, hidden: value.hidden ?? [], aspect, channel });
  const live = mode === "camera";
  const [loaded, setLoaded] = useState(false);
  const savedFov = value.camera?.fov;
  useEffect(() => {
    const element = viewer.current;
    if (!element || !live || !ready) return;
    function onLoad() {
      if (!element) return;
      if (fixViewerModel(element)) element.jumpCameraToGoal();
      if (savedFov) {
        const framing = Math.max(1, element.getIdealAspect() / aspect);
        element.fieldOfView =
          (Math.atan(Math.tan((savedFov * Math.PI) / 360) / framing) * 360) / Math.PI + "deg";
      }
      setLoaded(true);
    }
    element.addEventListener("load", onLoad);
    if ((element as ModelViewerElement & { loaded?: boolean }).loaded) onLoad();
    return () => element.removeEventListener("load", onLoad);
  }, [live, ready, asset.id, savedFov, aspect]);

  useEffect(() => {
    if (live) return;
    let active = true;
    setPreview(null);
    setError("");
    selected.current.clear();
    setCount(0);
    void (async () => {
      const result = await api.post<Preview>(
        "/api/assets/" + asset.id + "/projection-preview",
        JSON.parse(request),
      );
      const bytes = Uint8Array.from(atob(result.faces), (c) => c.charCodeAt(0));
      const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate"));
      const ids = new Uint32Array(await new Response(stream).arrayBuffer());
      if (active)
        setPreview({ url: "data:image/png;base64," + result.image, ids, w: result.width, h: result.height });
    })().catch((e) => {
      if (active) setError(String(e));
    });
    return () => {
      active = false;
    };
  }, [asset.id, request, live]);

  function capture() {
    const v = viewer.current;
    if (!v) return;
    const { theta, phi, radius: r } = v.getCameraOrbit(),
      p = v.getCameraTarget();
    const target = [p.x, p.y, p.z];
    const eye = [
      p.x + r * Math.sin(phi) * Math.sin(theta),
      p.y + r * Math.cos(phi),
      p.z + r * Math.sin(phi) * Math.cos(theta),
    ];
    change({ ...value, camera: { eye, target, fov: v.getFieldOfView() }, mask_png: null });
    setMode("faces");
  }
  function stroke(e: PointerEvent<HTMLCanvasElement>) {
    if (!preview || !canvas.current?.hasPointerCapture(e.pointerId)) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - rect.left) * preview.w) / rect.width,
      y = ((e.clientY - rect.top) * preview.h) / rect.height;
    const r = (radius * preview.w) / rect.width;
    const [px, py] = previous.current ?? [x, y];
    const steps = Math.max(1, Math.ceil(Math.hypot(x - px, y - py) / Math.max(r / 2, 1)));
    for (let step = 1; step <= steps; step++) {
      const cx = px + ((x - px) * step) / steps,
        cy = py + ((y - py) * step) / steps;
      for (let j = Math.max(0, Math.floor(cy - r)); j < Math.min(preview.h, cy + r); j++) {
        for (let i = Math.max(0, Math.floor(cx - r)); i < Math.min(preview.w, cx + r); i++) {
          const id = preview.ids[j * preview.w + i];
          if (id && (i - cx) ** 2 + (j - cy) ** 2 <= r * r) selected.current.add(id);
        }
      }
    }
    previous.current = [x, y];
    const ctx = canvas.current.getContext("2d");
    if (ctx) {
      const overlay = ctx.createImageData(preview.w, preview.h);
      for (let i = 0; i < preview.ids.length; i++)
        if (selected.current.has(preview.ids[i])) {
          overlay.data[4 * i] = 255;
          overlay.data[4 * i + 1] = 100;
          overlay.data[4 * i + 3] = 145;
        }
      ctx.putImageData(overlay, 0, 0);
    }
    setCount(selected.current.size);
  }
  const stageStyle = { "--projection-aspect": aspect } as CSSProperties;
  return (
    <section className="projection-editor" style={stageStyle}>
      <div className="projection-tools">
        {Object.entries(channels).map(([key, label]) => (
          <label key={key}>
            <input
              type="checkbox"
              checked={chosen.includes(key)}
              onChange={(e) =>
                change({
                  ...value,
                  channels: e.target.checked ? [...chosen, key] : chosen.filter((ch) => ch !== key),
                })
              }
            />
            {label}
          </label>
        ))}
      </div>
      {live ? (
        <>
          {ready && (
            <div className="projection-stage">
              <ModelViewer
                ref={viewer}
                src={resolveAssetUrl(asset.view_url ?? asset.url)}
                camera-controls
                camera-orbit={orbitAttr(value.camera ? orbit(value.camera) : frontOf(asset))}
                camera-target={value.camera?.target.map((n) => n.toFixed(8) + "m").join(" ")}
                interaction-prompt="none"
                style={{ width: "100%", height: "100%", display: "block" }}
              />
            </div>
          )}
          <button type="button" disabled={!loaded} onClick={capture}>
            {t("projection.capture")}
          </button>
        </>
      ) : (
        <>
          <div className="projection-tools">
            <button
              type="button"
              onClick={() => {
                setLoaded(false);
                setMode("camera");
              }}
            >
              {t("projection.camera")}
            </button>
            <button type="button" aria-pressed={mode === "faces"} onClick={() => setMode("faces")}>
              {t("projection.faces")}
            </button>
            <button type="button" aria-pressed={mode === "mask"} onClick={() => setMode("mask")}>
              {t("projection.mask")}
            </button>
            <select
              aria-label={t("projection.channel")}
              value={channel}
              onChange={(e) => setChannel(e.target.value)}
            >
              <option value="shaded">{t("projection.shaded")}</option>
              {Object.entries(channels)
                .filter(([k]) => k !== "mask")
                .map(([k, l]) => (
                  <option key={k} value={k}>
                    {l}
                  </option>
                ))}
            </select>
          </div>
          {error ? (
            <p role="alert">{error}</p>
          ) : !preview ? (
            <p role="status">{t("projection.loading")}</p>
          ) : mode === "mask" ? (
            <MaskPreview
              imageUrl={preview.url}
              maskPng={value.mask_png ?? null}
              onCommit={(mask_png) =>
                change({
                  ...value,
                  mask_png,
                  channels: chosen.includes("mask") ? chosen : [...chosen, "mask"],
                })
              }
            />
          ) : (
            <>
              <div className="projection-stage">
                <img src={preview.url} alt={t("projection.faces")} />
                <canvas
                  ref={canvas}
                  width={preview.w}
                  height={preview.h}
                  className="projection-overlay"
                  onPointerDown={(e) => {
                    e.currentTarget.setPointerCapture(e.pointerId);
                    previous.current = null;
                    stroke(e);
                  }}
                  onPointerMove={stroke}
                  onPointerUp={() => {
                    previous.current = null;
                  }}
                />
              </div>
              <div className="projection-tools">
                <label>
                  {t("projection.brush")}{" "}
                  <input
                    type="range"
                    min={1}
                    max={70}
                    value={radius}
                    onChange={(e) => setRadius(+e.target.value)}
                  />
                </label>
                <button
                  type="button"
                  disabled={!count}
                  onClick={() =>
                    change({ ...value, hidden: mergedRanges(value.hidden ?? [], selected.current) })
                  }
                >
                  {t("projection.hide")} ({count})
                </button>
                <button
                  type="button"
                  disabled={!value.hidden?.length}
                  onClick={() => change({ ...value, hidden: [] })}
                >
                  {t("projection.show")}
                </button>
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
