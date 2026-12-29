import { create } from "zustand";
import { resolveAssetUrl } from "../api/client";
import { assetsApi } from "../api/endpoints";
import { assetFace } from "../assetNodes";
import type { BoardItem, BoardItemKind, NodeItem } from "../types";
import { useProjectStore } from "./projectStore";

/** A grid cell attached to the next message from the agent dock. The agent
 * gets the ids (and reads the rest through MCP); the preview, if any, goes
 * along as an image so it can see the picture without a tool call. */
export type AgentNodeRef = {
  projectId: string;
  /** The source project, when different from the project owning the draft. */
  sourceProjectId?: string;
  subgraphDashboardId?: string | null;
  nodeId: string;
  dashboardId: string | null;
  label: string;
  previewUrl: string | null;
};

/** A moodboard (idea board) sticker attached to the next message of a project
 * chat. The agent gets the board/item/asset ids and reads the rest via MCP;
 * an image sticker's picture rides along as an inline image. */
export type AgentBoardRef = {
  projectId: string;
  sourceProjectId?: string;
  boardId: string;
  itemId: string;
  kind: BoardItemKind;
  assetId: string | null;
  tag: string | null;
  assetTags: string[];
  textSnippet: string | null;
  label: string;
  previewUrl: string | null;
};

/** An annotated preview snapshot (3D angle, video frame, image markup, compare)
 * queued to be absorbed directly into the active project chat's unsent draft
 * as inline image data -- never uploaded as a new Asset and never sent right away. */
export type AgentCapture = {
  id: string;
  projectId: string;
  file: File;
  note: string;
};

/** A viewport picture from a Blender scene (Scenes page) attached to the next
 * message: the picture itself goes along, the camera and the picked objects as
 * text so the agent can look at the same angle (scene_view). Kept in memory
 * only -- it is a screenshot, not worth localStorage. */
export type AgentSceneView = {
  sceneId: string;
  sceneName: string;
  az: number;
  el: number;
  /** The free camera: where it looks (world units) and how far away. */
  target: number[] | null;
  dist: number | null;
  only: boolean;
  frame: number | null;
  /** {armature: action} the picture was taken with. */
  actions: Record<string, string>;
  objects: string[];
  image: Blob;
};

/** The project-chat dock shown over the grid, board and design doc
 * (AgentDock.tsx). A store rather than props because the gestures that feed
 * it live deep in Grid/NodeCell/Board, and the dock itself sits in App. */
type AgentDockState = {
  activeProjectId: string | null;
  open: boolean;
  /** Tapping a grid cell or board sticker attaches it instead of doing what a tap does. */
  picking: boolean;
  refs: AgentNodeRef[];
  boardRefs: AgentBoardRef[];
  captures: AgentCapture[];
  sceneView: AgentSceneView | null;
  setActiveProjectId: (id: string | null) => void;
  setSceneView: (v: AgentSceneView | null) => void;
  setOpen: (open: boolean) => void;
  setPicking: (picking: boolean) => void;
  addRef: (ref: AgentNodeRef) => void;
  removeRef: (projectId: string, nodeId: string) => void;
  /** Only this project's: the others wait for their own dock. */
  clearRefs: (projectId: string) => void;
  addBoardRef: (ref: AgentBoardRef) => void;
  removeBoardRef: (projectId: string, itemId: string) => void;
  clearBoardRefs: (projectId: string) => void;
  addCapture: (capture: Omit<AgentCapture, "id">) => void;
  consumeCaptures: (projectId: string, ids: string[]) => void;
  removeCapture: (id: string) => void;
};

// Attached-but-unsent cells and board stickers survive a reload, like the draft
// text does (chatDrafts.ts). Just ids and labels, so localStorage is plenty.
const LAST_PROJECT_KEY = "comfy-orchestrator:lastProjectId";
const REFS_KEY = "comfy-orchestrator:agentDockRefs";
const BOARD_REFS_KEY = "comfy-orchestrator:agentDockBoardRefs";

function storedList<T>(key: string, valid: (item: unknown) => item is T): T[] {
  try {
    const list = JSON.parse(localStorage.getItem(key) ?? "[]");
    return Array.isArray(list) ? list.filter(valid) : [];
  } catch {
    return [];
  }
}

export const useAgentDock = create<AgentDockState>((set) => ({
  activeProjectId: localStorage.getItem(LAST_PROJECT_KEY),
  open: false,
  picking: false,
  refs: storedList(REFS_KEY, (r): r is AgentNodeRef => Boolean(r && typeof r === "object" && "projectId" in r && "nodeId" in r && r.projectId && r.nodeId)),
  boardRefs: storedList(
    BOARD_REFS_KEY,
    (r): r is AgentBoardRef =>
      Boolean(r && typeof r === "object" && "projectId" in r && "boardId" in r && "itemId" in r && r.projectId && r.boardId && r.itemId),
  ),
  captures: [],
  sceneView: null,
  setActiveProjectId: (activeProjectId) => set({ activeProjectId }),
  setSceneView: (sceneView) => set(sceneView ? { sceneView, open: true, picking: false } : { sceneView }),
  setOpen: (open) => set(open ? { open } : { open, picking: false }),
  setPicking: (picking) => set({ picking }),
  // Attaching always ends a pick and brings the sheet back with the chip in it.
  addRef: (ref) =>
    set((s) => ({
      refs: s.refs.some((r) => r.projectId === ref.projectId && r.nodeId === ref.nodeId) ? s.refs : [...s.refs, ref],
      open: true,
      picking: false,
    })),
  removeRef: (projectId, nodeId) =>
    set((s) => ({ refs: s.refs.filter((r) => r.projectId !== projectId || r.nodeId !== nodeId) })),
  clearRefs: (projectId) => set((s) => ({ refs: s.refs.filter((r) => r.projectId !== projectId) })),
  addBoardRef: (ref) =>
    set((s) => ({
      boardRefs: s.boardRefs.some((r) => r.projectId === ref.projectId && r.itemId === ref.itemId) ? s.boardRefs : [...s.boardRefs, ref],
      open: true,
      picking: false,
    })),
  removeBoardRef: (projectId, itemId) =>
    set((s) => ({ boardRefs: s.boardRefs.filter((r) => r.projectId !== projectId || r.itemId !== itemId) })),
  clearBoardRefs: (projectId) => set((s) => ({ boardRefs: s.boardRefs.filter((r) => r.projectId !== projectId) })),
  addCapture: (capture) =>
    set((s) => ({
      captures: [...s.captures, { ...capture, id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}` }],
      open: true,
      picking: false,
    })),
  consumeCaptures: (projectId, ids) => {
    const drop = new Set(ids);
    set((s) => ({ captures: s.captures.filter((c) => c.projectId !== projectId || !drop.has(c.id)) }));
  },
  removeCapture: (id) => set((s) => ({ captures: s.captures.filter((c) => c.id !== id) })),
}));

useAgentDock.subscribe((s, prev) => {
  if (s.refs !== prev.refs) localStorage.setItem(REFS_KEY, JSON.stringify(s.refs));
  if (s.boardRefs !== prev.boardRefs) localStorage.setItem(BOARD_REFS_KEY, JSON.stringify(s.boardRefs));
});

/** Current project id even when Grid is not mounted (e.g. Board, Doc, Scenes, Agent). */
export function getActiveProjectId(): string | null {
  return useAgentDock.getState().activeProjectId ?? useProjectStore.getState().projectId ?? localStorage.getItem(LAST_PROJECT_KEY);
}

/** Attach a grid cell: position and type for the chip, the cell's face (if
 * it's a picture) for the agent to look at. A workflow cell has no face; the
 * agent reads its settings and results by id. */
export async function attachNodeToAgent(node: NodeItem, typeLabel: string): Promise<void> {
  const { projectId, tracks, dashboardId } = useProjectStore.getState();
  if (!projectId) return;
  const row = tracks.find((tr) => tr.id === node.track_id)?.row_index;
  await addAgentNodeRef(node, {
    projectId,
    dashboardId,
    label: `${typeLabel} · ${row === undefined ? "?" : row + 1}:${node.step_index + 1}`,
  });
}

export async function addAgentNodeRef(
  node: NodeItem,
  ref: Omit<AgentNodeRef, "nodeId" | "subgraphDashboardId" | "previewUrl">,
): Promise<void> {
  const face = node.kind === "asset" ? await assetFace(node).catch(() => null) : null;
  const src = face?.kind === "image" ? (face.fit_url ?? face.url) : null;
  useAgentDock.getState().addRef({
    ...ref,
    nodeId: node.id,
    subgraphDashboardId: node.subgraph_dashboard_id,
    previewUrl: src ? resolveAssetUrl(src) : null,
  });
}

/** Short human-readable label for a moodboard sticker chip / picker row. */
export function boardItemLabel(item: BoardItem): string {
  if (item.kind === "text") {
    const firstLine = item.text.trim().split(/\r?\n/)[0]?.trim() ?? "";
    if (item.tag) {
      const snippet = firstLine ? ` ${firstLine.slice(0, 40)}${firstLine.length > 40 ? "…" : ""}` : "";
      return `{${item.tag}}${snippet}`;
    }
    return firstLine ? `${firstLine.slice(0, 50)}${firstLine.length > 50 ? "…" : ""}` : "Note";
  }
  return item.asset_tags.length ? item.asset_tags.join(" · ") : item.kind;
}

/** Attach a moodboard sticker to the active project chat's unsent draft. */
export function attachBoardItemToAgent(
  item: BoardItem,
  opts?: { projectId?: string; sourceProjectId?: string; labelPrefix?: string },
): boolean {
  const projectId = opts?.projectId ?? getActiveProjectId();
  if (!projectId) return false;
  const previewUrl =
    item.kind === "image"
      ? item.asset_id && item.asset_mime_type?.includes("svg")
        ? resolveAssetUrl(assetsApi.fitUrl(item.asset_id))
        : resolveAssetUrl(item.asset_url) || null
      : null;
  const textSnippet = item.kind === "text" ? item.text.trim().slice(0, 240) || null : null;
  const label = [opts?.labelPrefix, boardItemLabel(item)].filter(Boolean).join(" / ");
  useAgentDock.getState().addBoardRef({
    projectId,
    sourceProjectId: opts?.sourceProjectId,
    boardId: item.board_id,
    itemId: item.id,
    kind: item.kind,
    assetId: item.asset_id,
    tag: item.tag,
    assetTags: item.asset_tags,
    textSnippet,
    label,
    previewUrl,
  });
  return true;
}

/** Queue an annotated preview snapshot to attach inline to the active project chat's draft. */
export function attachPreviewCaptureToAgent(file: File, note: string, projectId?: string | null): boolean {
  const pid = projectId ?? getActiveProjectId();
  if (!pid) return false;
  useAgentDock.getState().addCapture({ projectId: pid, file, note });
  return true;
}
