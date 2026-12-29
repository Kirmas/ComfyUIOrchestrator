import { useEffect, useRef, useState } from "react";
import { assetsApi, boardApi, dashboardsApi, nodeTemplatesApi, projectsApi, tracksApi } from "../api/endpoints";
import { useT } from "../i18n";
import { addAgentNodeRef, attachBoardItemToAgent, boardItemLabel } from "../state/agentDock";
import type { BoardItem, BoardItemKind, NodeItem, Project } from "../types";

type Location = { id: string; name: string };
type Cell = { node: NodeItem; label: string; containerName?: string };
type Tab = "board" | "grid" | "other";
type OtherMode = "grid" | "board";

const BOARD_PICK_KINDS = new Set<BoardItemKind>(["text", "image", "video", "audio", "mesh"]);
const KIND_ICON: Partial<Record<BoardItemKind, string>> = {
  text: "📝",
  video: "🎬",
  audio: "🔊",
  mesh: "🧊",
};

async function loadGridCells(sourceId: string, dashboardId: string | null): Promise<Cell[]> {
  const [tracks, templates] = await Promise.all([
    projectsApi.tracks(sourceId, dashboardId),
    nodeTemplatesApi.list(),
  ]);
  const rows = await Promise.all(tracks.map((track) => tracksApi.nodes(track.id)));
  const names = new Map(templates.map((tpl) => [tpl.node_type, tpl.name]));
  const ids = new Set(rows.flat().flatMap((node) => (node.subgraph_dashboard_id ? [node.subgraph_dashboard_id] : [])));
  const containers = await Promise.all(
    [...ids].map((id) =>
      dashboardsApi.get(id).then(
        (dashboard) => [id, dashboard.name] as const,
        () => [id, ""] as const,
      ),
    ),
  );
  const containerNames = new Map(containers);
  return rows.flatMap((nodes, row) =>
    nodes
      .sort((a, b) => a.step_index - b.step_index)
      .map((node) => {
        const containerName = node.subgraph_dashboard_id ? containerNames.get(node.subgraph_dashboard_id) : undefined;
        const name = containerName || (node.node_type && names.get(node.node_type)) || node.node_type || node.kind;
        return { node, containerName, label: `${name} · ${row + 1}:${node.step_index + 1}` };
      }),
  );
}

async function loadBoardStickers(sourceProjectId: string): Promise<BoardItem[]> {
  const board = await boardApi.get(sourceProjectId);
  const items = await boardApi.items(board.id);
  return items.filter((item) => BOARD_PICK_KINDS.has(item.kind));
}

export function AgentReferencePicker({
  projectId,
  initialTab = "board",
  onClose,
}: {
  projectId: string;
  initialTab?: Tab;
  onClose: () => void;
}) {
  const t = useT();
  const dialog = useRef<HTMLDialogElement>(null);
  const [tab, setTab] = useState<Tab>(initialTab);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [otherProject, setOtherProject] = useState<Project | null>(null);
  const [otherMode, setOtherMode] = useState<OtherMode>("grid");
  const [path, setPath] = useState<Location[]>([]);
  const [cells, setCells] = useState<Cell[] | null>(null);
  const [boardItems, setBoardItems] = useState<BoardItem[] | null>(null);
  const [error, setError] = useState("");
  const [attaching, setAttaching] = useState(false);

  const dashboardId = path.at(-1)?.id ?? null;
  const activeGridProjectId = tab === "grid" ? projectId : tab === "other" && otherMode === "grid" ? otherProject?.id ?? null : null;
  const activeBoardProjectId = tab === "board" ? projectId : tab === "other" && otherMode === "board" ? otherProject?.id ?? null : null;

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  useEffect(() => {
    if (tab !== "other") return;
    let active = true;
    projectsApi.list().then(
      (list) => {
        if (active) setProjects(list.filter((item) => item.id !== projectId));
      },
      (err: unknown) => {
        if (active) setError(String(err));
      },
    );
    return () => {
      active = false;
    };
  }, [tab, projectId]);

  useEffect(() => {
    if (!activeGridProjectId) return;
    let active = true;
    setCells(null);
    setError("");
    loadGridCells(activeGridProjectId, dashboardId).then(
      (list) => {
        if (active) setCells(list);
      },
      (err: unknown) => {
        if (active) setError(String(err));
      },
    );
    return () => {
      active = false;
    };
  }, [activeGridProjectId, dashboardId]);

  useEffect(() => {
    if (!activeBoardProjectId) return;
    let active = true;
    setBoardItems(null);
    setError("");
    loadBoardStickers(activeBoardProjectId).then(
      (list) => {
        if (active) setBoardItems(list);
      },
      (err: unknown) => {
        if (active) setError(String(err));
      },
    );
    return () => {
      active = false;
    };
  }, [activeBoardProjectId]);

  const switchTab = (next: Tab) => {
    if (next === tab) return;
    setError("");
    setCells(null);
    setBoardItems(null);
    setPath([]);
    if (next !== "other") setOtherProject(null);
    setTab(next);
  };

  const switchOtherMode = (next: OtherMode) => {
    if (next === otherMode) return;
    setError("");
    setCells(null);
    setBoardItems(null);
    setPath([]);
    setOtherMode(next);
  };

  const attachCell = async ({ node, label }: Cell) => {
    setAttaching(true);
    try {
      const source = tab === "other" ? otherProject : null;
      await addAgentNodeRef(node, {
        projectId,
        sourceProjectId: source?.id,
        dashboardId,
        label: [source?.name, ...path.map((item) => item.name), label].filter(Boolean).join(" / "),
      });
      onClose();
    } catch (err) {
      setError(String(err));
      setAttaching(false);
    }
  };

  const attachSticker = (item: BoardItem) => {
    const source = tab === "other" ? otherProject : null;
    attachBoardItemToAgent(item, {
      projectId,
      sourceProjectId: source?.id,
      labelPrefix: source?.name,
    });
    onClose();
  };

  const renderBoardRow = (item: BoardItem) => {
    const thumbUrl = item.kind === "image" && item.asset_id ? assetsApi.previewUrl(item.asset_id) : null;
    return (
      <button type="button" key={item.id} className="agent-reference-board-row" disabled={attaching} onClick={() => attachSticker(item)}>
        {thumbUrl ? (
          <img className="agent-reference-thumb" src={thumbUrl} alt="" loading="lazy" decoding="async" />
        ) : (
          <span className="agent-reference-thumb agent-reference-icon">{KIND_ICON[item.kind] ?? "📌"}</span>
        )}
        <span className="agent-reference-meta">
          <span>{boardItemLabel(item)}</span>
          {item.kind === "text" && item.text.trim().length > 50 && (
            <span className="agent-reference-snippet">{item.text.trim().slice(0, 120)}</span>
          )}
        </span>
      </button>
    );
  };

  const renderGridRows = (list: Cell[]) =>
    list.map((cell) => {
      const child = cell.node.subgraph_dashboard_id;
      return (
        <div className="agent-reference-row" key={cell.node.id}>
          <button type="button" disabled={attaching} onClick={() => void attachCell(cell)}>
            {cell.label}
          </button>
          {child && !path.some((item) => item.id === child) && (
            <button
              type="button"
              disabled={attaching}
              onClick={() => setPath([...path, { id: child, name: cell.containerName || cell.label }])}
            >
              {t("agentDock.openContainer")}
            </button>
          )}
        </div>
      );
    });

  const breadcrumb = tab === "other" && otherProject
    ? [otherProject.name, ...(otherMode === "grid" ? path.map((item) => item.name) : [])].join(" / ")
    : path.map((item) => item.name).join(" / ");

  return (
    <dialog
      ref={dialog}
      className="agent-reference-picker"
      aria-label={t("agentDock.pickerTitle")}
      onCancel={(event) => {
        event.preventDefault();
        if (!attaching) onClose();
      }}
    >
      <header>
        <strong>{t("agentDock.pickerTitle")}</strong>
        <button type="button" disabled={attaching} onClick={onClose} aria-label={t("common.close")}>
          ✕
        </button>
      </header>
      <div className="agent-reference-tabs" role="tablist">
        <button type="button" role="tab" aria-selected={tab === "board"} className={tab === "board" ? "active" : undefined} disabled={attaching} onClick={() => switchTab("board")}>
          {t("agentDock.tabBoard")}
        </button>
        <button type="button" role="tab" aria-selected={tab === "grid"} className={tab === "grid" ? "active" : undefined} disabled={attaching} onClick={() => switchTab("grid")}>
          {t("agentDock.tabGrid")}
        </button>
        <button type="button" role="tab" aria-selected={tab === "other"} className={tab === "other" ? "active" : undefined} disabled={attaching} onClick={() => switchTab("other")}>
          {t("agentDock.tabOther")}
        </button>
      </div>
      <div className="agent-reference-list">
        {tab === "other" && otherProject && (
          <>
            <div className="agent-reference-row">
              <button
                type="button"
                disabled={attaching}
                onClick={() => (otherMode === "grid" && path.length ? setPath(path.slice(0, -1)) : (setOtherProject(null), setPath([])))}
              >
                ← {t("agentDock.referenceBack")}
              </button>
              <span>{breadcrumb}</span>
            </div>
            <div className="agent-reference-subtabs">
              <button type="button" className={otherMode === "grid" ? "active" : undefined} disabled={attaching} onClick={() => switchOtherMode("grid")}>
                {t("agentDock.tabGrid")}
              </button>
              <button type="button" className={otherMode === "board" ? "active" : undefined} disabled={attaching} onClick={() => switchOtherMode("board")}>
                {t("agentDock.tabBoard")}
              </button>
            </div>
          </>
        )}
        {tab === "grid" && path.length > 0 && (
          <div className="agent-reference-row">
            <button type="button" disabled={attaching} onClick={() => setPath(path.slice(0, -1))}>
              ← {t("agentDock.referenceBack")}
            </button>
            <span>{breadcrumb}</span>
          </div>
        )}

        {error && <p role="alert">{error}</p>}

        {tab === "other" && !otherProject && !error && !projects && <p role="status">{t("common.loading")}</p>}
        {tab === "other" && !otherProject && projects?.map((item) => (
          <button
            type="button"
            key={item.id}
            onClick={() => {
              setOtherProject(item);
              setOtherMode("grid");
              setPath([]);
              setCells(null);
              setBoardItems(null);
              setError("");
            }}
          >
            {item.name}
          </button>
        ))}
        {tab === "other" && !otherProject && projects?.length === 0 && <p>{t("agentDock.noOtherProjects")}</p>}

        {activeGridProjectId && !error && !cells && <p role="status">{t("common.loading")}</p>}
        {activeGridProjectId && cells?.length === 0 && <p>{t("agentDock.noReferenceCells")}</p>}
        {activeGridProjectId && cells && renderGridRows(cells)}

        {activeBoardProjectId && !error && !boardItems && <p role="status">{t("common.loading")}</p>}
        {activeBoardProjectId && boardItems?.length === 0 && <p>{t("agentDock.noBoardItems")}</p>}
        {activeBoardProjectId && boardItems?.map(renderBoardRow)}
      </div>
    </dialog>
  );
}
