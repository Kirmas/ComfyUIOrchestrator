import type { AgentChat, BridgeClient } from "./types";

/** The PC section of the chat list: projects, each with its chats. */

export interface PcProject {
  name: string;
  folders: string[];
}

export interface PcGroup {
  key: string;
  kind: "project" | "tasks" | "other";
  deviceId: string;
  pcName: string;
  project?: PcProject;
  chats: AgentChat[];
}

const norm = (path: string) => path.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();

/** The project a folder is in: first the one that starts there (a folder can be
 * in several), like Config.project_of in the PC's common.py. */
export function projectOf(folder: string, projects: PcProject[]): PcProject | undefined {
  const at = norm(folder);
  return (
    projects.find((p) => norm(p.folders[0]) === at) ??
    projects.find((p) => p.folders.some((f) => at === norm(f) || at.startsWith(norm(f) + "/")))
  );
}

/** `known`: the projects of each PC by device id, also of one that is off now. */
export function groupPcChats(chats: AgentChat[], pcs: BridgeClient[], known: Record<string, PcProject[]>): PcGroup[] {
  const names = new Map<string, string>();
  for (const c of chats) if (c.pc) names.set(c.pc.device_id, c.pc.name);
  for (const c of pcs) names.set(c.device_id, c.name);
  return [...names].flatMap(([deviceId, pcName]) => {
    const projects = known[deviceId] ?? [];
    const mine = chats.filter((c) => c.pc?.device_id === deviceId);
    const home = new Map(mine.map((c) => [c, c.pc_task ? undefined : projectOf(c.pc!.folder, projects)]));
    const group = (kind: PcGroup["kind"], id: string, list: AgentChat[], project?: PcProject): PcGroup => ({
      key: `${deviceId}:${kind}:${id}`, kind, deviceId, pcName, project, chats: list,
    });
    return [
      ...projects.map((p) => group("project", norm(p.folders[0]), mine.filter((c) => home.get(c) === p), p)),
      ...[group("other", "", mine.filter((c) => !c.pc_task && !home.get(c))), group("tasks", "", mine.filter((c) => c.pc_task))].filter(
        (g) => g.chats.length > 0,
      ),
    ];
  });
}
