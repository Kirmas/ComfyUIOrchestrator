/** Stills of 3D meshes, rendered once per asset and kept.
 *
 * A grid cell used to mount a live WebGL viewer for every mesh on every visit,
 * so a project with a dozen models re-parsed a dozen GLBs each time it opened.
 * Now the first time a mesh is on screen its front is captured into a small
 * image, stored in IndexedDB keyed by asset id (assets are immutable, so the
 * key never goes stale), and every later view is a plain <img>.
 *
 * IndexedDB rather than the Cache API: Cache API only exists in secure
 * contexts, and this app is served over plain http on the LAN. Per-browser
 * storage is the trade-off -- a second device renders its own stills once.
 */

const DB_NAME = "comfy-orchestrator-mesh-stills";
const STORE = "stills";

let dbPromise: Promise<IDBDatabase | null> | null = null;

function openDb(): Promise<IDBDatabase | null> {
  dbPromise ??= new Promise((resolve) => {
    if (typeof indexedDB === "undefined") return resolve(null);
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(STORE);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => resolve(null);
  });
  return dbPromise;
}

async function readBlob(assetId: string): Promise<Blob | null> {
  const db = await openDb();
  if (!db) return null;
  return new Promise((resolve) => {
    const request = db.transaction(STORE, "readonly").objectStore(STORE).get(assetId);
    request.onsuccess = () => resolve((request.result as Blob | undefined) ?? null);
    request.onerror = () => resolve(null);
  });
}

async function writeBlob(assetId: string, blob: Blob): Promise<void> {
  const db = await openDb();
  if (!db) return;
  await new Promise<void>((resolve) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(blob, assetId);
    tx.oncomplete = () => resolve();
    tx.onerror = () => resolve();
  });
}

// One object URL per asset for the life of the page: every cell showing the
// same mesh shares it, and the lookup happens once, not once per mount.
const urlByAsset = new Map<string, Promise<string | null>>();

/** An object URL for the stored still of this asset, or null if none exists yet. */
export function loadStill(assetId: string): Promise<string | null> {
  let entry = urlByAsset.get(assetId);
  if (!entry) {
    entry = readBlob(assetId).then((blob) => (blob ? URL.createObjectURL(blob) : null));
    urlByAsset.set(assetId, entry);
  }
  return entry;
}

/** Forgets the stored still for an asset, so the next render captures a fresh one. */
export async function dropStill(assetId: string): Promise<void> {
  const pending = urlByAsset.get(assetId);
  urlByAsset.delete(assetId);
  const url = await pending;
  if (url) URL.revokeObjectURL(url);
  const db = await openDb();
  if (!db) return;
  await new Promise<void>((resolve) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).delete(assetId);
    tx.oncomplete = () => resolve();
    tx.onerror = () => resolve();
  });
}

/** Keeps a freshly captured still Blob and returns the URL to show it with. */
export async function saveStillBlob(assetId: string, blob: Blob): Promise<string> {
  await writeBlob(assetId, blob);
  const url = URL.createObjectURL(blob);
  urlByAsset.set(assetId, Promise.resolve(url));
  return url;
}

/** Keeps a freshly captured still and returns the URL to show it with. */
export async function saveStill(assetId: string, dataUrl: string): Promise<string> {
  const blob = await (await fetch(dataUrl)).blob();
  return saveStillBlob(assetId, blob);
}

// Keep at most 2 parallel Web Worker captures on desktop (1 on mobile) so at
// least 4 of the browser's 6 HTTP/1.1 connections stay free for navigation,
// images, and SSE at all times.
export const WORKER_CONCURRENCY =
  typeof navigator !== "undefined" &&
  (navigator.hardwareConcurrency ?? 4) >= 6 &&
  !/Mobi|Android|iPhone|iPad/i.test(navigator.userAgent)
    ? 2
    : 1;

// Captures are bounded and abortable. Each fallback capture mounts a live WebGL
// viewer (maxConcurrent=1), while OffscreenCanvas Web Workers may run up to
// WORKER_CONCURRENCY at once. Navigation can suspend/abort active downloads
// immediately to free HTTP/1.1 connection slots.
export interface RenderSlotTicket {
  ready: Promise<AbortSignal>;
  release: () => void;
}

interface SlotEntry {
  maxConcurrent: number;
  controller: AbortController;
  released: boolean;
  resolve: (signal: AbortSignal) => void;
}

const active = new Set<SlotEntry>();
const waiting: SlotEntry[] = [];
let suspendDepth = 0;

function activeLimit(): number {
  let limit = Infinity;
  for (const entry of active) {
    if (entry.maxConcurrent < limit) limit = entry.maxConcurrent;
  }
  return limit;
}

function pump(): void {
  if (suspendDepth > 0) return;
  let i = 0;
  while (i < waiting.length) {
    const entry = waiting[i];
    if (entry.released) {
      waiting.splice(i, 1);
      continue;
    }
    const allowed = Math.min(activeLimit(), entry.maxConcurrent);
    if (active.size < allowed) {
      waiting.splice(i, 1);
      active.add(entry);
      entry.resolve(entry.controller.signal);
      continue;
    }
    i += 1;
  }
}

export function acquireRenderSlot(maxConcurrent = 1): RenderSlotTicket {
  let resolve!: (signal: AbortSignal) => void;
  const ready = new Promise<AbortSignal>((res) => {
    resolve = res;
  });
  const entry: SlotEntry = {
    maxConcurrent: Math.max(1, maxConcurrent),
    controller: new AbortController(),
    released: false,
    resolve,
  };
  waiting.push(entry);
  pump();

  const release = () => {
    if (entry.released) return;
    entry.released = true;
    entry.controller.abort();
    if (active.delete(entry)) {
      pump();
    } else {
      const idx = waiting.indexOf(entry);
      if (idx !== -1) waiting.splice(idx, 1);
      entry.resolve(entry.controller.signal);
    }
  };

  return { ready, release };
}

export function isMeshCaptureBusy(): boolean {
  return active.size > 0 || waiting.length > 0;
}

export function suspendMeshCaptures(): () => void {
  suspendDepth += 1;
  for (const entry of active) entry.controller.abort();
  let resumed = false;
  return () => {
    if (resumed) return;
    resumed = true;
    suspendDepth = Math.max(0, suspendDepth - 1);
    pump();
  };
}

export function abortActiveMeshCaptures(): void {
  for (const entry of active) entry.controller.abort();
}
