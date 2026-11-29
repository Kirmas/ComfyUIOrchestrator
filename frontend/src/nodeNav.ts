/** Opening a grid cell from a link in a chat message.
 *
 * Same split as agentNav.ts: the link lives in AgentChat, the view switch in
 * App. `openNode` only fires an event; App resolves where the node lives
 * (project + dashboard), switches there, and leaves a `focus` request that Grid
 * fulfils once the cell is on screen (scroll to it and flash it). */
import { create } from "zustand";

export const OPEN_NODE_EVENT = "comfy-orchestrator:open-node";

export type PlaceKind = "node" | "dashboard" | "project";

export function openPlace(kind: PlaceKind, id: string): void {
  window.dispatchEvent(new CustomEvent(OPEN_NODE_EVENT, { detail: { kind, id } }));
}

interface NodeFocusState {
  focus: { nodeId: string; nonce: number } | null;
  request: (nodeId: string) => void;
  clear: () => void;
}

export const useNodeFocus = create<NodeFocusState>((set) => ({
  focus: null,
  request: (nodeId) => set({ focus: { nodeId, nonce: Date.now() } }),
  clear: () => set({ focus: null }),
}));
