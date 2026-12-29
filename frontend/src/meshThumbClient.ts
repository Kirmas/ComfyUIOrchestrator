import { WORKER_CONCURRENCY } from "./meshStills";

export class WorkerUnsupportedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "WorkerUnsupportedError";
  }
}

type WorkerResponse =
  | { type: "done"; id: number; blob: Blob }
  | { type: "aborted"; id: number }
  | { type: "error"; id: number; message: string; unsupported?: boolean };

interface PendingJob {
  id: number;
  resolve: (blob: Blob) => void;
  reject: (err: unknown) => void;
  cleanupAbort: () => void;
}

interface WorkerSlot {
  worker: Worker;
  busy: PendingJob | null;
}

let workerDisabled = false;
let nextJobId = 1;
const pool: WorkerSlot[] = [];

export function canUseWorkerThumb(): boolean {
  return (
    !workerDisabled &&
    typeof Worker !== "undefined" &&
    typeof OffscreenCanvas !== "undefined" &&
    typeof createImageBitmap !== "undefined"
  );
}

function makeAbortError(): DOMException {
  return new DOMException("Aborted", "AbortError");
}

function terminateAll(): void {
  while (pool.length > 0) {
    const slot = pool.pop()!;
    slot.worker.terminate();
    if (slot.busy) {
      const job = slot.busy;
      slot.busy = null;
      job.cleanupAbort();
      job.reject(new WorkerUnsupportedError("Worker renderer disabled"));
    }
  }
}

function createSlot(): WorkerSlot {
  const worker = new Worker(new URL("./meshThumbWorker.ts", import.meta.url), { type: "module" });
  const slot: WorkerSlot = { worker, busy: null };

  worker.onmessage = (ev: MessageEvent<WorkerResponse>) => {
    const msg = ev.data;
    const job = slot.busy;
    if (!job || job.id !== msg.id) return;
    slot.busy = null;
    job.cleanupAbort();
    if (msg.type === "done") {
      job.resolve(msg.blob);
    } else if (msg.type === "aborted") {
      job.reject(makeAbortError());
    } else if (msg.unsupported) {
      workerDisabled = true;
      terminateAll();
      job.reject(new WorkerUnsupportedError(msg.message));
    } else {
      job.reject(new Error(msg.message));
    }
  };

  worker.onerror = (ev) => {
    const job = slot.busy;
    slot.busy = null;
    worker.terminate();
    const idx = pool.indexOf(slot);
    if (idx !== -1) pool.splice(idx, 1);
    if (job) {
      job.cleanupAbort();
      job.reject(new Error(ev.message || "Mesh thumbnail worker crashed"));
    }
  };

  pool.push(slot);
  return slot;
}

function acquireSlot(): WorkerSlot {
  const idle = pool.find((s) => s.busy === null);
  if (idle) return idle;
  if (pool.length < WORKER_CONCURRENCY) return createSlot();
  return pool[0];
}

export function renderMeshThumbInWorker(url: string, front: number[] | null, signal: AbortSignal): Promise<Blob> {
  if (!canUseWorkerThumb()) {
    return Promise.reject(new WorkerUnsupportedError("OffscreenCanvas Web Worker unavailable"));
  }
  if (signal.aborted) {
    return Promise.reject(makeAbortError());
  }

  const slot = acquireSlot();
  const id = nextJobId++;

  return new Promise<Blob>((resolve, reject) => {
    const onAbort = () => {
      if (slot.busy?.id === id) {
        slot.busy = null;
        slot.worker.postMessage({ type: "cancel", id });
        job.cleanupAbort();
        reject(makeAbortError());
      }
    };
    const cleanupAbort = () => {
      signal.removeEventListener("abort", onAbort);
    };
    const job: PendingJob = { id, resolve, reject, cleanupAbort };
    slot.busy = job;
    signal.addEventListener("abort", onAbort, { once: true });
    slot.worker.postMessage({ type: "render", id, url, front });
  });
}
