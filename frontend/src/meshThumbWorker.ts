import * as THREE from "three";
import { RoomEnvironment } from "three/examples/jsm/environments/RoomEnvironment.js";
import { MeshoptDecoder } from "three/examples/jsm/libs/meshopt_decoder.module.js";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import { HAIR_DEFAULT_PCT, applyHairRange, fixLoadedModel } from "./meshModelFixes";

const THUMB_SIZE = 384;
const DEFAULT_PHI = (75 * Math.PI) / 180;
const FOV_DEG = 30;

type WorkerRequest =
  | { type: "render"; id: number; url: string; front: number[] | null }
  | { type: "cancel"; id: number };

type WorkerResponse =
  | { type: "done"; id: number; blob: Blob }
  | { type: "aborted"; id: number }
  | { type: "error"; id: number; message: string; unsupported?: boolean };

const workerScope = self as unknown as {
  onmessage: ((ev: MessageEvent<WorkerRequest>) => void) | null;
  postMessage: (msg: WorkerResponse) => void;
};

const inFlight = new Map<number, AbortController>();

let rendererPromise: Promise<{
  canvas: OffscreenCanvas;
  renderer: THREE.WebGLRenderer;
  envTexture: THREE.Texture;
  loader: GLTFLoader;
}> | null = null;

function isAbort(err: unknown): boolean {
  return (err instanceof DOMException || err instanceof Error) && err.name === "AbortError";
}

async function getContext() {
  if (!rendererPromise) {
    rendererPromise = (async () => {
      const canvas = new OffscreenCanvas(THUMB_SIZE, THUMB_SIZE);
      const renderer = new THREE.WebGLRenderer({
        canvas,
        antialias: true,
        alpha: true,
        preserveDrawingBuffer: true,
      });
      renderer.setSize(THUMB_SIZE, THUMB_SIZE, false);
      renderer.outputColorSpace = THREE.SRGBColorSpace;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.0;

      const pmrem = new THREE.PMREMGenerator(renderer);
      const room = new RoomEnvironment();
      const envTexture = pmrem.fromScene(room, 0.04).texture;
      pmrem.dispose();
      room.traverse((obj) => {
        const mesh = obj as THREE.Mesh;
        if (mesh.geometry) mesh.geometry.dispose();
        const mats = mesh.material ? (Array.isArray(mesh.material) ? mesh.material : [mesh.material]) : [];
        for (const m of mats) m.dispose();
      });

      const loader = new GLTFLoader();
      await MeshoptDecoder.ready;
      loader.setMeshoptDecoder(MeshoptDecoder);

      return { canvas, renderer, envTexture, loader };
    })().catch((err) => {
      rendererPromise = null;
      throw err;
    });
  }
  return rendererPromise;
}

function disposeObject(root: THREE.Object3D): void {
  const textures = new Set<THREE.Texture>();
  const materials = new Set<THREE.Material>();
  const geometries = new Set<THREE.BufferGeometry>();

  root.traverse((obj) => {
    const mesh = obj as THREE.Mesh;
    if (mesh.geometry) geometries.add(mesh.geometry);
    if (mesh.material) {
      const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
      for (const mat of mats) materials.add(mat);
    }
  });

  for (const mat of materials) {
    for (const val of Object.values(mat)) {
      if (val && typeof val === "object" && (val as THREE.Texture).isTexture) {
        textures.add(val as THREE.Texture);
      }
    }
    mat.dispose();
  }

  for (const tex of textures) {
    const src = tex.source?.data as { close?: () => void } | undefined;
    tex.dispose();
    if (src && typeof src.close === "function") {
      try {
        src.close();
      } catch {
        // Ignore already-closed ImageBitmaps.
      }
    }
  }

  for (const geo of geometries) geo.dispose();
}

function frameCamera(box: THREE.Box3, front: number[] | null): THREE.PerspectiveCamera {
  const center = new THREE.Vector3();
  box.getCenter(center);
  const sphere = new THREE.Sphere();
  box.getBoundingSphere(sphere);
  const radius = Math.max(sphere.radius, 0.001);

  const hasFront = Array.isArray(front) && front.length >= 2 && Number.isFinite(front[0]) && Number.isFinite(front[1]);
  const theta = hasFront ? front[0] : 0;
  const phi = hasFront ? Math.max(0.05, Math.min(Math.PI - 0.05, front[1])) : DEFAULT_PHI;

  const halfFov = ((FOV_DEG / 2) * Math.PI) / 180;
  const distance = (radius * 1.08) / Math.sin(halfFov);
  const near = Math.max(distance * 0.001, 0.0001);
  const far = Math.max(distance + radius * 4, near * 10);

  const camera = new THREE.PerspectiveCamera(FOV_DEG, 1, near, far);
  const dir = new THREE.Vector3(
    Math.sin(phi) * Math.sin(theta),
    Math.cos(phi),
    Math.sin(phi) * Math.cos(theta),
  );
  camera.position.copy(center).addScaledVector(dir, distance);
  camera.lookAt(center);
  camera.updateMatrixWorld(true);
  return camera;
}

async function handleRender(id: number, url: string, front: number[] | null): Promise<void> {
  const controller = new AbortController();
  inFlight.set(id, controller);
  let loadedRoot: THREE.Object3D | null = null;

  try {
    let ctx: Awaited<ReturnType<typeof getContext>>;
    try {
      ctx = await getContext();
    } catch (err) {
      workerScope.postMessage({
        type: "error",
        id,
        message: err instanceof Error ? err.message : String(err),
        unsupported: true,
      });
      return;
    }

    if (controller.signal.aborted) {
      workerScope.postMessage({ type: "aborted", id });
      return;
    }

    const res = await fetch(url, { signal: controller.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const buffer = await res.arrayBuffer();
    if (controller.signal.aborted) {
      workerScope.postMessage({ type: "aborted", id });
      return;
    }

    const gltf = await ctx.loader.parseAsync(buffer, "");
    loadedRoot = gltf.scene;
    if (controller.signal.aborted) {
      workerScope.postMessage({ type: "aborted", id });
      return;
    }

    fixLoadedModel(loadedRoot, { hasAnimations: false });
    applyHairRange(loadedRoot, HAIR_DEFAULT_PCT);

    const scene = new THREE.Scene();
    scene.environment = ctx.envTexture;
    scene.add(new THREE.HemisphereLight(0xffffff, 0x444444, 0.7));
    const dirLight = new THREE.DirectionalLight(0xffffff, 0.8);
    dirLight.position.set(1.5, 2.5, 2);
    scene.add(dirLight);
    scene.add(loadedRoot);
    scene.updateMatrixWorld(true);

    const box = new THREE.Box3().setFromObject(loadedRoot);
    if (box.isEmpty()) throw new Error("Mesh has no renderable geometry");

    const camera = frameCamera(box, front);
    ctx.renderer.setClearColor(0x000000, 0);
    ctx.renderer.clear();
    ctx.renderer.render(scene, camera);

    let blob: Blob;
    try {
      blob = await ctx.canvas.convertToBlob({ type: "image/webp", quality: 0.9 });
    } catch {
      blob = await ctx.canvas.convertToBlob({ type: "image/png" });
    }
    if (controller.signal.aborted) {
      workerScope.postMessage({ type: "aborted", id });
      return;
    }
    workerScope.postMessage({ type: "done", id, blob });
  } catch (err) {
    if (controller.signal.aborted || isAbort(err)) {
      workerScope.postMessage({ type: "aborted", id });
    } else {
      workerScope.postMessage({
        type: "error",
        id,
        message: err instanceof Error ? err.message : String(err),
      });
    }
  } finally {
    inFlight.delete(id);
    if (loadedRoot) disposeObject(loadedRoot);
  }
}

workerScope.onmessage = (ev: MessageEvent<WorkerRequest>) => {
  const msg = ev.data;
  if (msg.type === "cancel") {
    inFlight.get(msg.id)?.abort();
    return;
  }
  void handleRender(msg.id, msg.url, msg.front);
};
