import type { BufferAttribute, Material, Mesh, Object3D } from "three";

/** Share of a groom's strands drawn until the person moves the slider. */
export const HAIR_DEFAULT_PCT = 5;

type SkinWeightAttr = {
  itemSize: number;
  count: number;
  array: ArrayLike<number>;
  isInterleavedBufferAttribute?: boolean;
  getX(i: number): number;
  getY(i: number): number;
  getZ(i: number): number;
  getW(i: number): number;
  clone(): SkinWeightAttr;
  constructor: new (array: Float32Array, itemSize: number, normalized: boolean) => unknown;
};

/** Re-normalizes quantized integer skin weights (e.g. glTF UNSIGNED_BYTE
 * WEIGHTS_0) into a Float32 BufferAttribute. Three.js GLTFLoader normalizes
 * into the original Uint8Array, leaving vertices with sum 254/255 or 256/255,
 * which tears vertices vertically when the mesh is far from the origin. */
export function fixSkinWeights(model: Object3D): boolean {
  let changed = false;
  model.traverse((node) => {
    if (!(node as { isSkinnedMesh?: boolean }).isSkinnedMesh) return;
    const geometry = (node as Mesh).geometry;
    const attr = geometry?.attributes?.skinWeight as unknown as SkinWeightAttr | undefined;
    if (!attr || attr.itemSize !== 4 || attr.array instanceof Float32Array) return;

    const out = new Float32Array(attr.count * 4);
    for (let i = 0; i < attr.count; i++) {
      const x = attr.getX(i);
      const y = attr.getY(i);
      const z = attr.getZ(i);
      const w = attr.getW(i);
      const sum = Math.abs(x) + Math.abs(y) + Math.abs(z) + Math.abs(w);
      const base = i * 4;
      if (sum > 0) {
        out[base] = x / sum;
        out[base + 1] = y / sum;
        out[base + 2] = z / sum;
        out[base + 3] = w / sum;
      } else {
        out[base] = 1;
      }
    }

    const posAttr = geometry.attributes.position as unknown as SkinWeightAttr | undefined;
    const AttrCtor =
      posAttr && !posAttr.isInterleavedBufferAttribute && posAttr.array instanceof Float32Array
        ? posAttr.constructor
        : !attr.isInterleavedBufferAttribute
          ? attr.constructor
          : attr.clone().constructor;
    geometry.setAttribute("skinWeight", new AttrCtor(out, 4, false) as unknown as BufferAttribute);
    changed = true;
  });
  return changed;
}

/** Detects failed translucent Modulate/blend exports (e.g. Unreal MetaHuman's
 * MI_Face_EyeShell): KHR_materials_unlit + alphaMode BLEND, yet 100% opaque
 * pure black with no textures or vertex colors. Real opaque black materials
 * (PBR or unlit) and semi-transparent/textured/vertex-colored ones are spared. */
function isBrokenBlackUnlitBlend(mat: Material | undefined, mesh: Mesh): boolean {
  if (!mat) return false;
  const m = mat as Material & {
    isMeshBasicMaterial?: boolean;
    map?: unknown;
    alphaMap?: unknown;
    envMap?: unknown;
    color?: { r: number; g: number; b: number };
  };
  if (m.isMeshBasicMaterial !== true) return false;
  if (m.transparent !== true) return false;
  if (m.opacity < 1) return false;
  if (m.map || m.alphaMap || m.envMap || m.vertexColors || mesh.geometry?.attributes?.color) return false;
  return Boolean(m.color && m.color.r === 0 && m.color.g === 0 && m.color.b === 0);
}

/** Hides meshes whose materials are all failed opaque-black BLEND+unlit overlays. */
export function hideBrokenUnlitOverlays(model: Object3D): boolean {
  let changed = false;
  model.traverse((node) => {
    const mesh = node as Mesh;
    if (!mesh.isMesh || !mesh.visible) return;
    const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
    if (mats.length > 0 && mats.every((m) => isBrokenBlackUnlitBlend(m, mesh))) {
      mesh.visible = false;
      changed = true;
    }
  });
  return changed;
}

/** Strips heavy GPU morphAttributes (avoiding huge WebGL2 TEXTURE_2D_ARRAY
 * allocations that exceed mobile MAX_ARRAY_TEXTURE_LAYERS and make heads
 * render invisible on phones). Source GLB files keep all morphs intact. */
export function stripHeavyMorphTargets(model: Object3D, hasAnimations: boolean): boolean {
  let changed = false;
  model.traverse((node) => {
    const mesh = node as Mesh;
    if (!mesh.isMesh || !mesh.geometry) return;
    const morphAttrs = mesh.geometry.morphAttributes;
    const morphCount = morphAttrs?.position?.length ?? morphAttrs?.normal?.length ?? 0;
    if (morphCount === 0) return;
    // Keep small GPU morph sets when animated clips exist.
    if (hasAnimations && morphCount <= 64) return;
    mesh.geometry.morphAttributes = {};
    mesh.morphTargetInfluences = undefined;
    mesh.morphTargetDictionary = undefined;
    changed = true;
  });
  return changed;
}

/** Applies runtime viewer workarounds for loaded glTF models. */
export function fixLoadedModel(model: Object3D, opts?: { hasAnimations?: boolean }): boolean {
  const fixedWeights = fixSkinWeights(model);
  const hidOverlays = hideBrokenUnlitOverlays(model);
  const strippedMorphs = stripHeavyMorphTargets(model, Boolean(opts?.hasAnimations));
  return fixedWeights || hidOverlays || strippedMorphs;
}

/** Draws only the first `pct`% of every groom's strands. The file orders them so any
 * prefix is an even sample of the head (core/blender_abc_to_glb.py), and each
 * groom's line primitive says so in its glTF extras: the draw range is all it takes. */
export function applyHairRange(model: Object3D, pct: number): void {
  model.traverse((obj) => {
    const { strands, strand_points: per, total_strands: total } = (obj.userData ?? {}) as Record<string, number>;
    const geometry = (obj as { geometry?: { setDrawRange(start: number, count: number): void } }).geometry;
    if (!strands || !per || !total || !geometry) return;
    const k = Math.min(strands, Math.max(1, Math.round((total * pct) / 100)));
    geometry.setDrawRange(0, k * (per - 1) * 2);
  });
}
