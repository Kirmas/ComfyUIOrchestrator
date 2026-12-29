import { useEffect, useMemo, useRef, useState, type MutableRefObject } from "react";
import type { Mesh, MeshStandardMaterial, Object3D } from "three";
import { useT } from "../i18n";

type Surface = { geometry: Mesh["geometry"]; start: number; end: number };

function collectMaterials(scene: Object3D | null) {
  const materials = new Map<MeshStandardMaterial, Surface[]>();
  scene?.traverseVisible(obj => {
    const mesh = obj as Mesh;
    if (!mesh.isMesh) return;
    const geometry = mesh.geometry;
    const authored = mesh.userData.authoredMaterial ?? mesh.material;
    const count = geometry.index?.count ?? geometry.getAttribute("position").count;
    const add = (material: MeshStandardMaterial, start: number, end: number) => {
      if (!material || !geometry.hasAttribute(uvName(material))) return;
      const surfaces = materials.get(material) ?? [];
      surfaces.push({ geometry, start, end: Math.min(end, count) });
      materials.set(material, surfaces);
    };
    if (Array.isArray(authored)) {
      for (const group of geometry.groups) add(authored[group.materialIndex ?? 0], group.start, group.start + group.count);
    } else add(authored, 0, count);
  });
  return [...materials.entries()];
}

function uvName(material: MeshStandardMaterial) {
  const channel = material.map?.channel;
  return channel ? `uv${channel}` : "uv";
}

function drawUvLayout(ctx: CanvasRenderingContext2D, material: MeshStandardMaterial, surfaces: Surface[], size: number) {
  const map = material.map;
  if (map?.matrixAutoUpdate) map.updateMatrix();
  const matrix = map?.matrix.elements;
  const attr = uvName(material);
  const position = (geometry: Mesh["geometry"], i: number) => {
    const uv = geometry.getAttribute(attr);
    const k = geometry.index ? geometry.index.getX(i) : i;
    const x = uv.getX(k), y = uv.getY(k);
    const u = matrix ? matrix[0]*x + matrix[3]*y + matrix[6] : x;
    const v = matrix ? matrix[1]*x + matrix[4]*y + matrix[7] : y;
    return [u, map?.flipY ? 1-v : v];
  };
  let minU = 0, minV = 0, maxU = 1, maxV = 1;
  for (const { geometry, start, end } of surfaces) {
    for (let i = start; i < end; i++) {
      const [u, v] = position(geometry, i);
      if (!Number.isFinite(u) || !Number.isFinite(v)) continue;
      minU = Math.min(minU, u); maxU = Math.max(maxU, u);
      minV = Math.min(minV, v); maxV = Math.max(maxV, v);
    }
  }
  ctx.clearRect(0, 0, size, size);
  const scale = size * 0.96 / Math.max(maxU - minU, maxV - minV);
  const left = (size - (maxU + minU) * scale) / 2;
  const top = (size - (maxV + minV) * scale) / 2;
  const tile = scale / 8;
  for (let y = 0; y < 8; y++) {
    for (let x = 0; x < 8; x++) {
      ctx.fillStyle = (x + y) % 2 ? "#29333e" : "#202933";
      ctx.fillRect(left + x * tile, top + y * tile, tile, tile);
    }
  }
  const image = map?.image;
  if (image instanceof HTMLImageElement || image instanceof HTMLCanvasElement ||
      (typeof ImageBitmap !== "undefined" && image instanceof ImageBitmap) ||
      (typeof OffscreenCanvas !== "undefined" && image instanceof OffscreenCanvas)) {
    ctx.drawImage(image, left, top, scale, scale);
  } else if (!map && material.color && material.color.getHex() !== 0xffffff) {
    ctx.fillStyle = material.color.getStyle();
    ctx.fillRect(left, top, scale, scale);
  }
  ctx.strokeStyle = map ? "rgba(185,225,244,0.62)" : "#a3d6eb";
  ctx.lineWidth = Math.max(0.7, size / 1300);
  for (const { geometry, start, end } of surfaces) {
    ctx.beginPath();
    for (let i = start; i + 2 < end; i += 3) {
      for (let j = 0; j < 3; j++) {
        const [u, v] = position(geometry, i + j);
        const x = left + u * scale, y = top + v * scale;
        if (j === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();
      if (i % 3072 === 3069) { ctx.stroke(); ctx.beginPath(); }
    }
    ctx.stroke();
  }
}

export function MeshUvLayout({ scene, canvasRef }: { scene: Object3D | null; canvasRef?: MutableRefObject<HTMLCanvasElement | null> }) {
  const t = useT();
  const internalRef = useRef<HTMLCanvasElement>(null);
  const ref = canvasRef ?? internalRef;
  const materials = useMemo(() => collectMaterials(scene), [scene]);
  const [selected, setSelected] = useState("");
  const active = materials.find(([material]) => material.uuid === selected) ?? materials[0];
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const draw = () => {
      const size = Math.max(1, Math.round(canvas.clientWidth * Math.min(devicePixelRatio, 2)));
      canvas.width = canvas.height = size;
      const ctx = canvas.getContext("2d");
      if (active && ctx) drawUvLayout(ctx, active[0], active[1], size);
    };
    draw();
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [active]);
  return <div className="mesh-uv-layout">
    <canvas ref={ref} aria-label={t("mesh.uv")} />
    {materials.length > 1 && <select className="mesh-uv-material" aria-label={t("mesh.uvMaterial")}
      value={active[0].uuid} onChange={e => setSelected(e.target.value)}>
      {materials.map(([material], i) => <option key={material.uuid} value={material.uuid}>
        {material.name || `${t("mesh.uvMaterial")} ${i + 1}`}
      </option>)}
    </select>}
    {!active && <span role="status">{t("mesh.noUv")}</span>}
  </div>;
}
