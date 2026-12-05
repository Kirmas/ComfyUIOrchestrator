import { useEffect, useRef, useState } from "react";
import { dashboardsApi, nodeTemplatesApi, projectsApi, tracksApi } from "../api/endpoints";
import { useT } from "../i18n";
import { addAgentNodeRef } from "../state/agentDock";
import type { NodeItem, Project } from "../types";

type Location = { id: string; name: string };
type Cell = { node: NodeItem; label: string; containerName?: string };

export function AgentReferencePicker({ projectId, onClose }: { projectId: string; onClose: () => void }) {
  const t = useT();
  const dialog = useRef<HTMLDialogElement>(null);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [project, setProject] = useState<Project | null>(null);
  const [path, setPath] = useState<Location[]>([]);
  const [cells, setCells] = useState<Cell[] | null>(null);
  const [error, setError] = useState("");
  const [attaching, setAttaching] = useState(false);
  const dashboardId = path.at(-1)?.id ?? null;

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  useEffect(() => {
    let active = true;
    projectsApi.list().then(
      (list) => { if (active) setProjects(list.filter((item) => item.id !== projectId)); },
      (err: unknown) => { if (active) setError(String(err)); },
    );
    return () => { active = false; };
  }, [projectId]);

  useEffect(() => {
    if (!project) return;
    let active = true;
    async function loadGrid(sourceId: string) {
      const [tracks, templates] = await Promise.all([
        projectsApi.tracks(sourceId, dashboardId),
        nodeTemplatesApi.list(),
      ]);
      const rows = await Promise.all(tracks.map((track) => tracksApi.nodes(track.id)));
      if (!active) return;
      const names = new Map(templates.map((tpl) => [tpl.node_type, tpl.name]));
      const ids = new Set(rows.flat().flatMap((node) => node.subgraph_dashboard_id ? [node.subgraph_dashboard_id] : []));
      const containers = await Promise.all([...ids].map((id) =>
        dashboardsApi.get(id).then((dashboard) => [id, dashboard.name] as const, () => [id, ""] as const),
      ));
      const containerNames = new Map(containers);
      if (!active) return;
      setCells(rows.flatMap((nodes, row) => nodes.sort((a, b) => a.step_index - b.step_index).map((node) => {
        const containerName = node.subgraph_dashboard_id ? containerNames.get(node.subgraph_dashboard_id) : undefined;
        const name = containerName || (node.node_type && names.get(node.node_type)) || node.node_type || node.kind;
        return { node, containerName, label: `${name} · ${row + 1}:${node.step_index + 1}` };
      })));
    }
    loadGrid(project.id).catch((err: unknown) => { if (active) setError(String(err)); });
    return () => { active = false; };
  }, [project, dashboardId]);

  const navigate = (nextProject: Project | null, nextPath: Location[]) => {
    if (nextProject !== project || (nextPath.at(-1)?.id ?? null) !== dashboardId) {
      setCells(null);
      setError("");
    }
    setProject(nextProject);
    setPath(nextPath);
  };

  const attach = async ({ node, label }: Cell) => {
    if (!project) return;
    setAttaching(true);
    try {
      await addAgentNodeRef(node, {
        projectId,
        sourceProjectId: project.id,
        dashboardId,
        label: [project.name, ...path.map((item) => item.name), label].join(" / "),
      });
      onClose();
    } catch (err) {
      setError(String(err));
      setAttaching(false);
    }
  };

  return (
    <dialog ref={dialog} className="agent-reference-picker" aria-label={t("agentDock.otherProject")}
      onCancel={(event) => { event.preventDefault(); if (!attaching) onClose(); }}>
      <header>
        <strong>{t("agentDock.otherProject")}</strong>
        <button type="button" disabled={attaching} onClick={onClose} aria-label={t("common.close")}>✕</button>
      </header>
      <div className="agent-reference-list">
        {project && (
          <div className="agent-reference-row">
            <button type="button" disabled={attaching}
              onClick={() => path.length ? navigate(project, path.slice(0, -1)) : navigate(null, [])}>
              ← {t("agentDock.referenceBack")}
            </button>
            <span>{[project.name, ...path.map((item) => item.name)].join(" / ")}</span>
          </div>
        )}
        {error && <p role="alert">{error}</p>}
        {!error && (project ? !cells : !projects) && <p role="status">{t("common.loading")}</p>}
        {!project && projects?.map((item) => (
          <button type="button" key={item.id} onClick={() => navigate(item, [])}>{item.name}</button>
        ))}
        {!project && projects?.length === 0 && <p>{t("agentDock.noOtherProjects")}</p>}
        {project && cells?.length === 0 && <p>{t("agentDock.noReferenceCells")}</p>}
        {project && cells?.map((cell) => {
          const child = cell.node.subgraph_dashboard_id;
          return (
            <div className="agent-reference-row" key={cell.node.id}>
              <button type="button" disabled={attaching} onClick={() => void attach(cell)}>{cell.label}</button>
              {child && !path.some((item) => item.id === child) && (
                <button type="button" disabled={attaching}
                  onClick={() => navigate(project, [...path, { id: child, name: cell.containerName || cell.label }])}>
                  {t("agentDock.openContainer")}
                </button>
              )}
            </div>
          );
        })}
      </div>
    </dialog>
  );
}
