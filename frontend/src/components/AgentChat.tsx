import { LAST_AGENT_CHAT_KEY } from "../agentNav";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type UIEvent } from "react";
import { agentChatsApi, bridgeApi, nodesApi } from "../api/endpoints";
import { useLangStore, useT } from "../i18n";
import type { TKey } from "../locales/en";
import { renderMarkdown } from "../markdown";
import { openPlace, type PlaceKind } from "../nodeNav";
import { AgentProviderIcon } from "./AgentProviderIcon";
import { NightPanel } from "./NightPanel";
import type {
  BridgeClient,
  AgentChat as Chat,
  AgentCliVersion,
  AgentLogin,
  AgentLimits,
  AgentLimitWindow,
  AgentModel,
  AgentChatKind,
  AgentEvent,
  AgentFileUpload,
  AgentImageUpload,
  AgentProviderId,
  AgentProviderInfo,
  AskUserQuestionInput,
  AskUserQuestionItem,
  HandoffDecision,
  HandoffProfile,
  HandoffProfiles,
  PermissionDecision,
} from "../types";
import { loadChatDraft, saveChatDraft } from "../chatDrafts";
import { useAgentDock, type AgentBoardRef, type AgentNodeRef, type AgentSceneView } from "../state/agentDock";
import { copyTextToClipboard, cx, toAbsoluteUrl } from "../utils";
import { groupPcChats, type PcGroup, type PcProject } from "../pcProjects";
import { AgentReferencePicker } from "./AgentReferencePicker";
import { MeshAssetPreview } from "./MeshAssetPreview";
import { ImageMarkup } from "./ImageMarkup";
import { LiveViewButton, splitPictureNotes, withPictureNotes } from "./LiveView";
import { FullSizeModal } from "./NodeCell";

const LAST_CHAT_KEY = LAST_AGENT_CHAT_KEY;
// The PC section: groups folded or unfolded by hand, and each PC's projects,
// so its chats stay in their places while it is off.
const PC_FOLDED_KEY = "comfy-orchestrator:agentPcFolded";
const PC_PROJECTS_KEY = "comfy-orchestrator:agentPcProjects";
function stored<T extends object>(key: string): T {
  try {
    return (JSON.parse(localStorage.getItem(key) ?? "null") ?? {}) as T;
  } catch {
    return {} as T;
  }
}
// A new chat starts on whatever model was picked last, not always the default.
// Per provider: a Claude alias means nothing to Codex.
const lastModelKey = (provider: AgentProviderId) => `comfy-orchestrator:lastAgentModel:${provider}`;
// Same for a dev chat's permission mode.
const lastModeKey = (provider: AgentProviderId, kind?: AgentChatKind) =>
  `comfy-orchestrator:lastAgentPermissionMode:${provider}${kind === "pc" ? ":pc" : ""}`;

/** What an approval card says: the agent's own words first, the raw call folded. */
function describeRequest(input: string, description?: string): { summary: string; detail: string } {
  try {
    const call = JSON.parse(input);
    const { command, description: said, ...rest } = call;
    const more = Object.keys(rest).length ? JSON.stringify(rest, null, 2) : "";
    return {
      summary: description || said || rest.file_path || rest.url || "",
      detail: typeof command === "string" ? [command, more].filter(Boolean).join("\n\n") : JSON.stringify(call, null, 2),
    };
  } catch {
    return { summary: description || "", detail: input }; // cut short by the runner
  }
}
const lastEffortKey = (provider: AgentProviderId) => `comfy-orchestrator:lastAgentEffort:${provider}`;
const lastFastKey = (provider: AgentProviderId) => `comfy-orchestrator:lastAgentFast:${provider}`;
const lastOrchestratorKey = (provider: AgentProviderId) => `comfy-orchestrator:lastAgentOrchestrator:${provider}`;
const LIMITS_POLL_MS = 30000;

interface SpeechRecognitionAlternativeLike {
  transcript: string;
}

interface SpeechRecognitionResultLike {
  isFinal: boolean;
  0: SpeechRecognitionAlternativeLike;
}

interface SpeechRecognitionEventLike {
  results: {
    length: number;
    [index: number]: SpeechRecognitionResultLike;
  };
}

interface SpeechRecognitionLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((e: SpeechRecognitionEventLike) => void) | null;
  onerror: ((e: { error: string }) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

type SpeechRecognitionCtor = new () => SpeechRecognitionLike;

function getSpeechRecognitionCtor(): SpeechRecognitionCtor | null {
  const w = window as unknown as {
    SpeechRecognition?: SpeechRecognitionCtor;
    webkitSpeechRecognition?: SpeechRecognitionCtor;
  };
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null;
}

const AUTO_SPEAK_KEY = "comfy-orchestrator:agentAutoSpeak";

function pickBestVoice(voices: SpeechSynthesisVoice[], langPrefix: string): SpeechSynthesisVoice | null {
  const matching = voices.filter((v) => v.lang.toLowerCase().startsWith(langPrefix.toLowerCase()));
  if (!matching.length) return null;
  const score = (v: SpeechSynthesisVoice) => {
    const n = v.name.toLowerCase();
    let s = 0;
    if (n.includes("natural") || n.includes("neural")) s += 4;
    if (n.includes("online") || n.includes("google")) s += 2;
    if (!v.localService) s += 1;
    return s;
  };
  return [...matching].sort((a, b) => score(b) - score(a))[0] ?? null;
}

function stripMarkdownForSpeech(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/^\s*>\s?/gm, "")
    .replace(/^\s*[-*+]\s+/gm, "")
    .replace(/[*_~]+/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function splitSpeechChunks(text: string, maxLen = 220): string[] {
  if (text.length <= maxLen) return [text];
  const sentences = text.split(/(?<=[.!?…])\s+/);
  const chunks: string[] = [];
  let current = "";
  for (const s of sentences) {
    if (!s) continue;
    if (current && current.length + 1 + s.length > maxLen) {
      chunks.push(current);
      current = s;
    } else {
      current = current ? `${current} ${s}` : s;
    }
  }
  if (current) chunks.push(current);
  return chunks;
}
// Each read runs `<cli> --version` for every CLI; the newest version is cached
// an hour in the runner anyway.
const CLI_VERSIONS_POLL_MS = 10 * 60 * 1000;
// The CLI's own picker calls xhigh "Extra"; ids stay what --effort takes.
// Family + version of a model, for showing only the newest of each family.
// Claude aliases carry the exact model they resolve to; a date suffix
// (claude-haiku-4-5-20251001) is a snapshot, not a version.
const LOGIN_POLL_MS = 2000;

function modelRank(model: AgentModel) {
  const codex = /^gpt-(\d+(?:\.\d+)*)-(.+)$/.exec(model.id);
  if (codex) return { family: codex[2], version: codex[1] };
  const claude = /^claude-([a-z]+)-(\d+(?:-\d+)?)(?:-\d{8})?$/.exec(model.resolved ?? model.id);
  if (claude) return { family: claude[1], version: claude[2].replace("-", ".") };
  const gemini = /^gemini-(\d+(?:\.\d+)*)-([a-z]+)$/.exec(model.id);
  if (gemini) {
    // Gemini 4 Hydrogen superseded Gemini 3.8 Flash as the fast/light tier.
    const family = gemini[2] === "flash" ? "hydrogen" : gemini[2];
    return { family, version: gemini[1] };
  }
  if (model.id.startsWith("gpt-oss-")) return { family: "oss", version: model.id.slice("gpt-oss-".length) };
  return null;
}

// Family strengths. Codex: relative Standard credit rates for the current
// lineup, https://learn.chatgpt.com/docs/models and .../docs/pricing
const FAMILY_HINTS: Record<string, TKey> = {
  astra: "agent.modelFamily.astra",
  sol: "agent.modelFamily.sol",
  terra: "agent.modelFamily.terra",
  luna: "agent.modelFamily.luna",
  fable: "agent.modelFamily.fable",
  opus: "agent.modelFamily.opus",
  sonnet: "agent.modelFamily.sonnet",
  haiku: "agent.modelFamily.haiku",
  neon: "agent.modelFamily.neon",
  carbon: "agent.modelFamily.carbon",
  argon: "agent.modelFamily.argon",
  hydrogen: "agent.modelFamily.hydrogen",
  oss: "agent.modelFamily.oss",
};

// Newest of each family; several entries of one version (an alias and its
// pinned id) all stay -- the runner already keeps only the alias.
function latestModels(models: AgentModel[]) {
  const latest = new Map<string, string>();
  for (const model of models) {
    const rank = modelRank(model);
    if (!rank) continue;
    const previous = latest.get(rank.family);
    if (!previous || rank.version.localeCompare(previous, undefined, { numeric: true }) > 0) {
      latest.set(rank.family, rank.version);
    }
  }
  return models.filter((model) => {
    const rank = modelRank(model);
    return !rank || latest.get(rank.family) === rank.version;
  });
}

function modelLimitGroup(providerId: AgentProviderId | undefined, model: AgentModel): string | undefined {
  if (model.group) return model.group;
  if (providerId !== "agy") return undefined;
  if (model.id === "gemini-4-argon" || model.id.endsWith("-argon")) return "Gemini 4 Argon";
  if (model.id.startsWith("gemini-")) return "Gemini Models";
  return "Claude and GPT models";
}

const EFFORT_LABELS: Record<string, string> = { xhigh: "xhigh (Extra)", ultracode: "ultracode ✦" };
const LIMIT_LABELS: Record<string, TKey> = {
  five_hour: "agent.limits.fiveHour",
  seven_day: "agent.limits.sevenDay",
  "gemini-weekly": "agent.limits.weekly",
  "gemini-5h": "agent.limits.fiveHour",
  "3p-weekly": "agent.limits.weekly",
  "3p-5h": "agent.limits.fiveHour",
  "gemini-argon-wtu-weekly": "agent.limits.argonWeekly",
};
const LIMIT_GROUP_LABELS: Record<string, TKey> = {
  "Gemini Models": "agent.limits.groupGemini",
  "Claude and GPT models": "agent.limits.group3p",
  "Gemini 4 Argon": "agent.limits.groupArgon",
};
const limitWindowOrder = (id: string) =>
  id === "five_hour" || id.endsWith("-5h") ? 0 : id === "seven_day" || id.endsWith("-weekly") ? 1 : 2;
const SHOW_DONE_KEY = "comfy-orchestrator:agentShowDone";
// The runner owns the list (and its order); these are just the names shown.
const MODE_LABELS: Record<string, TKey> = {
  desktop: "agent.mode.desktop",
  ask: "agent.mode.ask",
  auto: "agent.mode.auto",
  default: "agent.mode.default",
  acceptEdits: "agent.mode.acceptEdits",
  workspace: "agent.mode.workspace",
  readOnly: "agent.mode.readOnly",
  full: "agent.mode.full",
  edits: "agent.mode.edits",
  plan: "agent.mode.plan",
};
const MODE_HINTS: Record<string, TKey> = {
  desktop: "agent.modeHint.desktop",
  ask: "agent.modeHint.ask",
  auto: "agent.modeHint.auto",
  default: "agent.modeHint.default",
  acceptEdits: "agent.modeHint.acceptEdits",
  workspace: "agent.modeHint.workspace",
  readOnly: "agent.modeHint.readOnly",
  full: "agent.modeHint.full",
  edits: "agent.modeHint.edits",
  plan: "agent.modeHint.plan",
};
const LIST_POLL_MS = 5000;
const RECONNECT_MS = 3000;
const BOTTOM_THRESHOLD_PX = 60;
// Either the CLI is working or it is paused on a question for the person;
// in both a new message would be refused and Stop is what's on offer.
const BUSY = new Set(["running", "awaiting_approval"]);

function effectiveUserOrigin(
  e: Extract<AgentEvent, { type: "user" }>,
  chat: Chat,
  firstUserSeq: number | null,
): "person" | "system" | "other_agent" | "agent" | "handoff" {
  if (e.origin) return e.origin;
  const text = e.text || "";
  if (text.startsWith('[PC task "')) return "other_agent";
  if (
    text.startsWith("[orchestrator] Node ") ||
    text.startsWith("[runner] ") ||
    text.startsWith("[System] ") ||
    (text.startsWith("[orchestrator] Note: a scheduled server shutdown") && !text.includes("\n\n")) ||
    text.startsWith("The node's task was updated. Continue in this chat using these latest instructions.") ||
    text.startsWith("You stopped without calling finish_task.") ||
    text.startsWith("The orchestrator server restarted while you were working,") ||
    (text.startsWith("Task: ") && text.includes("\n\nThis is an unattended TASK started from a node in the project "))
  ) {
    return "system";
  }
  if (chat.pc_task && e.seq === firstUserSeq && !e.images?.length && !e.files?.length) {
    return "other_agent";
  }
  return "person";
}
const DECIDED: Record<string, TKey> = {
  allow: "agent.permission.decided.allow",
  allow_session: "agent.permission.decided.allow_session",
  deny: "agent.permission.decided.deny",
  cancelled: "agent.permission.decided.cancelled",
  deny_unattended: "agent.permission.decided.deny_unattended",
};
const HANDOFF_DECIDED: Record<string, TKey> = {
  allow_once: "agent.handoff.decided.allow_once",
  allow_always: "agent.handoff.decided.allow_always",
  deny_once: "agent.handoff.decided.deny_once",
  deny_always: "agent.handoff.decided.deny_always",
  timeout: "agent.handoff.decided.timeout",
};
// Sidebar entry for the night mode panel, selected like a chat.
const NIGHT_ID = "__night__";
const HANDOFF_RULES_ID = "__handoff_rules__";
// The model sees at most ~1568px on the long side anyway; bigger only costs
// upload time from a phone. Past the byte cap a PNG falls back to JPEG.
const IMAGE_MAX_SIDE = 1568;
const IMAGE_MAX_BYTES = 3.5 * 1024 * 1024;

type Attachment = AgentImageUpload & {
  preview: string;
  /** What the PC said about it (LiveView), sent along for the agent. */
  note?: string;
};
type FileAttachment = AgentFileUpload & { size: number };

const FILE_MAX_BYTES = 500 * 1024 * 1024;

function readFileAttachment(file: File): Promise<FileAttachment> {
  return new Promise((ok, fail) => {
    const reader = new FileReader();
    reader.onload = () => {
      const url = reader.result as string;
      ok({ name: file.name, size: file.size, data: url.slice(url.indexOf(",") + 1) });
    };
    reader.onerror = () => fail(reader.error);
    reader.readAsDataURL(file);
  });
}

function formatSize(n: number): string {
  return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
}

/** A picture from the person's machine, shrunk to what the model can use. */
async function readAttachment(file: File): Promise<Attachment> {
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, IMAGE_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
  let blob: Blob = file;
  if (scale < 1 || file.size > IMAGE_MAX_BYTES || !["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext("2d")!.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const encode = (type: string) => new Promise<Blob | null>((ok) => canvas.toBlob(ok, type, 0.9));
    blob = (file.type === "image/png" && (await encode("image/png"))) || file;
    if (blob === file || blob.size > IMAGE_MAX_BYTES) blob = (await encode("image/jpeg"))!;
  }
  bitmap.close();
  const dataUrl = await new Promise<string>((ok, fail) => {
    const reader = new FileReader();
    reader.onload = () => ok(reader.result as string);
    reader.onerror = () => fail(reader.error);
    reader.readAsDataURL(blob);
  });
  return { media_type: blob.type, data: dataUrl.slice(dataUrl.indexOf(",") + 1), preview: dataUrl };
}

/** Remember the chat to open next time the Agent tab is shown. */
export function rememberAgentChat(id: string) {
  localStorage.setItem(LAST_CHAT_KEY, id);
}

/** A new chat on whatever model/effort/mode was picked last for this provider. */
export async function createAgentChat(
  kind: AgentChatKind,
  projectId: string | null,
  provider: AgentProviderInfo,
  pc?: { clientId: string; folder: string },
): Promise<Chat> {
  const lastModel = localStorage.getItem(lastModelKey(provider.id));
  const model = provider.models.some((m) => m.id === lastModel)
    ? lastModel!
    : (provider.models.find((m) => lastModel?.startsWith(m.id))?.id ?? undefined);
  const effectiveModelId = model ?? provider.default;
  const modelInfo = provider.models.find((m) => m.id === effectiveModelId);
  const modelEfforts = modelInfo?.efforts ?? provider.efforts;
  const lastMode = localStorage.getItem(lastModeKey(provider.id, kind));
  const modes = kind === "pc" ? provider.pc_modes ?? [] : provider.permission_modes;
  const permissionMode = kind !== "project" && lastMode && modes.includes(lastMode) ? lastMode : undefined;
  const lastEffort = localStorage.getItem(lastEffortKey(provider.id));
  const effort = lastEffort && modelEfforts.includes(lastEffort) ? lastEffort : undefined;
  const fastMode = provider.fast_models.length > 0 && localStorage.getItem(lastFastKey(provider.id)) === "1";
  const orchestratorMode =
    (provider.orchestrator_models?.includes(effectiveModelId) ?? Boolean(modelInfo?.orchestrator)) &&
    localStorage.getItem(lastOrchestratorKey(provider.id)) === "1";
  return agentChatsApi.create(kind, kind === "project" ? projectId : null, {
    provider: provider.id,
    model,
    permissionMode,
    effort,
    fastMode,
    orchestratorMode,
    pc,
  });
}

/** Agent chats. Three kinds, listed in their own sections:
 * - project: an agent bound to the selected project, working only through the
 *   orchestrator's MCP tools;
 * - dev: Claude Code in the dev copy of this app, able to change the site
 *   itself; tool calls it isn't already allowed to make come here as
 *   Allow / Deny cards. Offered only when the runner has it enabled;
 * - pc: Claude or Codex on the person's PC, in a project allowed there (PcSection).
 * The chats live in the agent runner (agent_runner/runner.py), so they keep
 * going while this page is closed or the orchestrator restarts -- reopening
 * just replays the transcript. */
export function AgentChat({ projectId }: { projectId: string | null }) {
  const t = useT();
  const [chats, setChats] = useState<Chat[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(() => localStorage.getItem(LAST_CHAT_KEY));
  const [error, setError] = useState<string | null>(null);
  const [providers, setProviders] = useState<AgentProviderInfo[]>([]);
  const [pcs, setPcs] = useState<BridgeClient[]>([]);
  const [kinds, setKinds] = useState<AgentChatKind[]>([]);
  const [showDone, setShowDone] = useState(() => localStorage.getItem(SHOW_DONE_KEY) === "1");

  useEffect(() => {
    agentChatsApi
      .providers()
      .then((r) => setProviders(r.providers ?? []))
      .catch(() => setProviders([]));
    agentChatsApi
      .kinds()
      .then((r) => setKinds(r.kinds))
      .catch(() => setKinds([]));
  }, []);

  // The companion can update before the runner. Refresh its capabilities
  // after the person restarts the runner with the page still open.
  const waitingForPcProvider = pcs.some((pc) =>
    (pc.providers ?? []).some((id) => !providers.some((p) => p.id === id && p.pc_modes?.length)),
  );
  useEffect(() => {
    if (!waitingForPcProvider) return;
    const id = setInterval(() => {
      agentChatsApi.providers().then((data) => setProviders(data.providers ?? [])).catch(() => {});
    }, LIST_POLL_MS);
    return () => clearInterval(id);
  }, [waitingForPcProvider]);

  const reload = () =>
    agentChatsApi
      .list()
      .then((list) => {
        setError(null);
        setChats(list);
      })
      .catch((err) => setError(err instanceof Error ? err.message : String(err)));

  useEffect(() => {
    reload();
    const id = setInterval(reload, LIST_POLL_MS);
    return () => clearInterval(id);
  }, []);

  const select = (id: string | null) => {
    setSelectedId(id);
    if (id) rememberAgentChat(id);
    else localStorage.removeItem(LAST_CHAT_KEY);
  };

  const createChat = async (kind: AgentChatKind, provider: AgentProviderInfo, pc?: { clientId: string; folder: string }) => {
    try {
      const chat = await createAgentChat(kind, projectId, provider, pc);
      setChats((cs) => [chat, ...cs]);
      select(chat.id);
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    }
  };

  const removeChat = async (chat: Chat) => {
    if (!confirm(t("agent.confirmDelete", { title: chat.title || t("agent.untitled") }))) return;
    await agentChatsApi.remove(chat.id);
    if (selectedId === chat.id) select(null);
    reload();
  };

  const setDone = async (chat: Chat, done: boolean) => {
    await agentChatsApi.setDone(chat.id, done);
    reload();
  };

  const toggleShowDone = (on: boolean) => {
    setShowDone(on);
    localStorage.setItem(SHOW_DONE_KEY, on ? "1" : "0");
  };

  // Project chats need a CLI that can be limited to the orchestrator's tools;
  // dev chats can run on any installed one.
  const projectProviders = providers.filter((p) => p.available && p.supports_project);
  const devProviders = providers.filter((p) => p.available);
  const allProjectChats = chats.filter((c) => c.kind === "project" && c.project_id === projectId);
  const allDevChats = chats.filter((c) => c.kind === "dev");
  // A remembered project chat from another project isn't in any visible list.
  // A done one stays open until you leave it; it's only the list that hides it.
  const allPcChats = chats.filter((c) => c.kind === "pc");
  const selected = [...allProjectChats, ...allDevChats, ...allPcChats].find((c) => c.id === selectedId) ?? null;
  const listed = (c: Chat) => showDone || !c.done;
  const projectChats = allProjectChats.filter(listed);
  const devChats = allDevChats.filter(listed);
  const doneCount = chats.filter((c) => c.done && (c.kind !== "project" || c.project_id === projectId)).length;
  const nightSelected = selectedId === NIGHT_ID && kinds.includes("dev");
  const handoffRulesSelected = selectedId === HANDOFF_RULES_ID;

  const renderItem = (c: Chat) => (
    <div key={c.id} className={cx("agent-chat-item", c.id === selectedId && "active", c.done && "done")} onClick={() => select(c.id)}>
      <span className={cx("agent-status-dot", `agent-status-${c.status}`)} title={statusLabel(t, c.status)} />
      <span className="agent-chat-title">
        {c.origin === "agent" && <span title={t("agent.fromAgent")}>🤖 </span>}
        <AgentProviderIcon provider={c.provider} size={13} />{" "}
        {c.trimmed_to ? "🗜 " : c.transferred_to ? "↪ " : ""}{c.title || t("agent.untitled")}
      </span>
      {c.done && c.deletes_at != null && (
        <span className="agent-chat-ttl" title={t("agent.doneTtlHint")}>
          🗑 {t("agent.daysLeft", { count: Math.max(0, Math.ceil((c.deletes_at * 1000 - Date.now()) / 86_400_000)) })}
        </span>
      )}
      <button
        className="agent-chat-delete"
        title={c.done ? t("agent.undone") : t("agent.markDone")}
        onClick={(e) => {
          e.stopPropagation();
          setDone(c, !c.done);
        }}
      >
        {c.done ? "↺" : "✓"}
      </button>
      <button
        className="agent-chat-delete"
        title={t("agent.delete")}
        onClick={(e) => {
          e.stopPropagation();
          removeChat(c);
        }}
      >
        ✕
      </button>
    </div>
  );

  return (
    <div className={cx("agent-view", (selected || nightSelected || handoffRulesSelected) && "has-selection")}>
      <div className="agent-sidebar">
        {error && <div className="error-text">{error}</div>}
        <div className="agent-section-head">
          <span>{t("agent.section.project")}</span>
          {projectId && (
            <span className="agent-provider-buttons">
              {projectProviders.map((p) => (
                <button key={p.id} onClick={() => createChat("project", p)} title={t("agent.newProjectChatWith", { provider: p.label })}>
                  <AgentProviderIcon provider={p.id} />
                </button>
              ))}
            </span>
          )}
        </div>
        {!projectId ? (
          <div className="node-cell-hint">{t("app.pickProjectForAgent")}</div>
        ) : projectChats.length === 0 && !error ? (
          <div className="node-cell-hint">{t("agent.noChats")}</div>
        ) : (
          projectChats.map(renderItem)
        )}
        {kinds.includes("dev") && (
          <>
            <div className="agent-section-head">
              <span>{t("agent.section.dev")}</span>
              <span className="agent-provider-buttons">
                {devProviders.map((p) => (
                  <button key={p.id} onClick={() => createChat("dev", p)} title={t("agent.newDevChatWith", { provider: p.label })}>
                    <AgentProviderIcon provider={p.id} />
                  </button>
                ))}
              </span>
            </div>
            <div className={cx("agent-chat-item", nightSelected && "active")} onClick={() => select(NIGHT_ID)}>
              <span className="agent-chat-title">🌙 {t("night.title")}</span>
            </div>
            {devChats.length === 0 ? <div className="node-cell-hint">{t("agent.noDevChats")}</div> : devChats.map(renderItem)}
          </>
        )}
        {kinds.includes("pc") && (
          <PcSection
            chats={allPcChats.filter(listed)}
            hasChats={allPcChats.length > 0}
            selectedId={selectedId}
            renderItem={renderItem}
            providers={providers}
            pcs={pcs}
            setPcs={setPcs}
            onCreate={(provider, clientId, folder) => createChat("pc", provider, { clientId, folder })}
          />
        )}
        <LimitsPanel providers={providers} />
        <LoginsPanel providers={providers} />
        <CliVersionsPanel providers={providers} />
        <div className={cx("agent-chat-item", handoffRulesSelected && "active")} onClick={() => select(HANDOFF_RULES_ID)}>
          <span className="agent-chat-title">⚙️ {t("agent.handoff.rules")}</span>
        </div>
        {doneCount > 0 && (
          <label className="agent-show-done" title={t("agent.doneTtlHint")}>
            <input type="checkbox" checked={showDone} onChange={(e) => toggleShowDone(e.target.checked)} />
            {t("agent.showDone", { count: doneCount })}
          </label>
        )}
      </div>
      <div className="agent-main">
        {nightSelected ? (
          <NightPanel onOpenChat={select} onBack={() => select(null)} />
        ) : handoffRulesSelected ? (
          <HandoffRulesPanel onBack={() => select(null)} />
        ) : selected ? (
          <ChatView
            key={selected.id}
            chat={selected}
            provider={providers.find((p) => p.id === (selected.provider ?? "claude"))}
            providers={selected.pc ? pcProviders(providers, pcs.find((pc) => pc.device_id === selected.pc?.device_id)) : providers}
            onBack={() => select(null)}
            onChanged={reload}
            onSetDone={(done) => setDone(selected, done)}
            onOpenChat={select}
          />
        ) : (
          <div className="agent-empty">{t("agent.pickOrCreate")}</div>
        )}
      </div>
    </div>
  );
}

function pcProviders(providers: AgentProviderInfo[], pc?: BridgeClient): AgentProviderInfo[] {
  if (!pc) return [];
  const ready = pc.providers ?? (pc.problem ? [] : ["claude"]);
  // Before a runner restart only Claude is supported, even on an updated PC.
  return providers.filter((p) => ready.includes(p.id) && (p.pc_modes?.length ?? (p.id === "claude" ? 1 : 0)));
}

function PcStartup({ pc, onChange }: { pc: BridgeClient; onChange: (updated: BridgeClient) => void }) {
  const t = useT();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!pc.features.includes("pc_control") || pc.autostart == null) return null;
  const toggle = async () => {
    setBusy(true);
    setError("");
    try {
      onChange(await bridgeApi.pcControl(pc, pc.autostart ? "autostart_off" : "autostart_on"));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div>
      <label className="agent-pc-startup">
        <input type="checkbox" checked={pc.autostart} onChange={toggle} disabled={busy} />
        {t("agent.pcStartup")}
      </label>
      {error && <div className="error-text">{error}</div>}
    </div>
  );
}

/** PC chats by project, with a button for each available agent. */
function PcSection({
  chats,
  hasChats,
  selectedId,
  renderItem,
  providers,
  pcs,
  setPcs,
  onCreate,
}: {
  chats: Chat[];
  hasChats: boolean;
  selectedId: string | null;
  renderItem: (c: Chat) => ReactNode;
  providers: AgentProviderInfo[];
  pcs: BridgeClient[];
  setPcs: React.Dispatch<React.SetStateAction<BridgeClient[]>>;
  onCreate: (provider: AgentProviderInfo, clientId: string, folder: string) => void;
}) {
  const t = useT();
  const [known, setKnown] = useState(() => stored<Record<string, PcProject[]>>(PC_PROJECTS_KEY));
  const [folded, setFolded] = useState(() => stored<Record<string, boolean>>(PC_FOLDED_KEY));

  useEffect(() => {
    const load = () =>
      bridgeApi
        .clients()
        .then((list) => {
          const on = list.filter((c) => c.app === "pc");
          setPcs(on);
          if (on.length === 0) return;
          const now = { ...stored<Record<string, PcProject[]>>(PC_PROJECTS_KEY), ...Object.fromEntries(on.map((c) => [c.device_id, c.projects ?? []])) };
          localStorage.setItem(PC_PROJECTS_KEY, JSON.stringify(now));
          setKnown(now);
        })
        .catch(() => setPcs([]));
    load();
    const id = setInterval(load, LIST_POLL_MS);
    return () => clearInterval(id);
  }, [setPcs]);

  const groups = groupPcChats(chats, pcs, known);
  const manyPcs = new Set(groups.map((g) => g.deviceId)).size > 1;
  // Other agents' tasks are rarely the person's to read: folded until opened.
  const isFolded = (g: PcGroup) => folded[g.key] ?? g.kind === "tasks";
  const toggle = (g: PcGroup) => {
    const next = { ...folded, [g.key]: !isFolded(g) };
    setFolded(next);
    localStorage.setItem(PC_FOLDED_KEY, JSON.stringify(next));
  };

  return (
    <>
      <div className="agent-section-head">
        <span>{t("agent.section.pc")}</span>
      </div>
      {pcs.length === 0 ? (
        <div className="node-cell-hint">{t(hasChats ? "agent.pcOff" : "agent.pcNone")}</div>
      ) : (
        pcs.map((c) => (
          <div key={c.id} className="node-cell-hint">
            <span className="bridge-dot online" /> {c.name}
            {c.problem ? `: ${c.problem}` : !c.projects?.length && `: ${t("agent.pcNoFolders")}`}
            <PcStartup pc={c} onChange={(updated) => setPcs((list) => list.map((pc) => pc.id === updated.id ? updated : pc))} />
            {c.features.includes("codex") && !c.providers?.includes("codex") && <div>{t("agent.pcCodexSetup")}</div>}
            {c.providers?.includes("codex") && (
              <div>{t(!pcProviders(providers, c).some((p) => p.id === "codex")
                ? "agent.pcCodexRestart" : c.features.includes("codex_chats")
                  ? "agent.pcCodexShared" : "agent.pcCodexShare")}</div>
            )}
            {c.features.includes("agy") && !c.providers?.includes("agy") && <div>{t("agent.pcAgySetup")}</div>}
            {c.providers?.includes("agy") && (
              <div>{t(!pcProviders(providers, c).some((p) => p.id === "agy")
                ? "agent.pcAgyRestart" : c.features.includes("agy_chats")
                  ? "agent.pcAgyShared" : "agent.pcAgyShare")}</div>
            )}
            {!!c.desktop_hidden && <div>{t("agent.pcHiddenChats", { count: c.desktop_hidden })}</div>}
          </div>
        ))
      )}
      {groups.map((g) => {
        const shut = isFolded(g);
        // Folding never hides a chat that works, waits for an answer or is open now.
        const shown = shut ? g.chats.filter((c) => c.id === selectedId || c.status === "running" || c.status === "awaiting_approval") : g.chats;
        const pc = pcs.find((c) => c.device_id === g.deviceId);
        const name = g.project?.name ?? t(g.kind === "tasks" ? "agent.pcTasks" : "agent.pcOther");
        return (
          <div key={g.key}>
            <div className="agent-pc-project">
              <button className="agent-pc-project-name" aria-expanded={!shut} onClick={() => toggle(g)} title={g.project?.folders.join("\n")}>
                <span aria-hidden>{shut ? "▸" : "▾"}</span> {g.kind === "tasks" ? "🤖" : "📁"} {name}
                {manyPcs && <small> · {g.pcName}</small>}
                {shut && g.chats.length > 0 && <small> {g.chats.length}</small>}
              </button>
              {pc && g.project && (
                <span className="agent-provider-buttons">
                  {pcProviders(providers, pc).map((p) => {
                    const label = t("agent.newPcChat", { project: name, provider: p.label });
                    return (
                      <button key={p.id} onClick={() => onCreate(p, pc.id, g.project!.folders[0])} title={label} aria-label={label}>
                        <AgentProviderIcon provider={p.id} />
                      </button>
                    );
                  })}
                </span>
              )}
            </div>
            {(!shut || shown.length > 0) && (
              <div className="agent-pc-chats">
                {shown.length > 0 ? shown.map(renderItem) : <div className="node-cell-hint">{t("agent.pcNoChats")}</div>}
              </div>
            )}
          </div>
        );
      })}
    </>
  );
}

/** "in 2 h 2 min" / "in 3 d 4 h" until an epoch-seconds moment. */
const UUID_RE = /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;
// id -> is it a grid node? (an id in a message may as well be an asset or a chat)
const nodeIdCache = new Map<string, PlaceKind | null>();

/** Ids in message text that are grid nodes, looked up once each. The agent
 * writes plain ids; the chat turns the ones that are nodes into links. */
function useKnownNodeIds(texts: string[]): (id: string) => PlaceKind | null {
  const [, bump] = useState(0);
  const key = texts.join("\n");
  useEffect(() => {
    const fresh = [...new Set(key.match(UUID_RE) ?? [])].map((i) => i.toLowerCase()).filter((i) => !nodeIdCache.has(i));
    if (!fresh.length) return;
    fresh.forEach((i) => nodeIdCache.set(i, null));
    nodesApi
      .exist(fresh)
      .then((r) => {
        Object.entries(r.kinds).forEach(([i, k]) => nodeIdCache.set(i.toLowerCase(), k));
        bump((n) => n + 1);
      })
      .catch(() => fresh.forEach((i) => nodeIdCache.delete(i)));
  }, [key]);
  return (id) => nodeIdCache.get(id.toLowerCase()) ?? null;
}

/** Plain (or `backticked`) node ids -> markdown links the renderer makes clickable. */
function linkNodeIds(text: string, kindOf: (id: string) => PlaceKind | null): string {
  return text.replace(/(`?)(?<![:\/\w-])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![\w-])\1/gi, (m, _t, id: string) => {
    const kind = kindOf(id);
    return kind ? `[${id.slice(0, 8)}](${kind}:${id})` : m;
  });
}

/** Click on a rendered `node:<id>` link in a message: open that grid cell. */
function onNodeLinkClick(ev: React.MouseEvent) {
  const a = (ev.target as HTMLElement).closest<HTMLElement>("a[data-place]");
  if (!a?.dataset.place || !a.dataset.id) return;
  ev.preventDefault();
  openPlace(a.dataset.place as PlaceKind, a.dataset.id);
}

function ChatMarkdown({ text, isNodeId }: { text: string; isNodeId: (id: string) => PlaceKind | null }) {
  const t = useT();
  const copyLabel = t("common.copy");
  return (
    <div
      dangerouslySetInnerHTML={{ __html: renderMarkdown(text, {
        nodeLinks: true,
        linkNodeIds: (line) => linkNodeIds(line, isNodeId),
        copyCodeLabel: copyLabel,
      }) }}
      onClick={async (event) => {
        const button = (event.target as HTMLElement).closest<HTMLButtonElement>("button.agent-code-copy");
        const code = button?.parentElement?.querySelector("pre > code");
        if (!button || !code) {
          onNodeLinkClick(event);
          return;
        }
        if (button.dataset.copying) return;
        button.dataset.copying = "true";
        try {
          await copyTextToClipboard(code.textContent ?? "");
          button.textContent = t("agent.copied");
        } catch {
          button.textContent = t("agent.copyCodeFailed");
        }
        window.setTimeout(() => {
          button.textContent = copyLabel;
          delete button.dataset.copying;
        }, 2000);
      }}
    />
  );
}

function untilText(t: ReturnType<typeof useT>, epochSeconds: number): string {
  const minutes = Math.max(0, Math.round((epochSeconds * 1000 - Date.now()) / 60000));
  if (minutes < 60) return t("agent.limits.inMin", { m: minutes });
  if (minutes < 24 * 60) return t("agent.limits.inHourMin", { h: Math.floor(minutes / 60), m: minutes % 60 });
  return t("agent.limits.inDayHour", { d: Math.floor(minutes / 1440), h: Math.floor((minutes % 1440) / 60) });
}

function formatResetClock(epochSeconds: number): string {
  const dt = new Date(epochSeconds * 1000);
  const hoursAhead = (epochSeconds * 1000 - Date.now()) / 3600000;
  if (hoursAhead > 20) {
    return dt.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }
  return dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/** "5 min ago" for an epoch-seconds moment in the past. */
function agoText(t: ReturnType<typeof useT>, epochSeconds: number): string {
  const minutes = Math.max(0, Math.round((Date.now() - epochSeconds * 1000) / 60000));
  return minutes < 60 ? t("agent.limits.minAgo", { m: minutes }) : t("agent.limits.hourAgo", { h: Math.floor(minutes / 60) });
}

function renderScarceNotice(t: ReturnType<typeof useT>, e: AgentEvent & { type: "handoff_request" }): string {
  const d = e.limits_detail;
  if (!d) {
    return t("agent.handoff.scarceNoticeSimple", { target: e.target_label || e.target });
  }
  const label = (d.group && LIMIT_GROUP_LABELS[d.group] ? t(LIMIT_GROUP_LABELS[d.group]) : (d.label || d.window_id));
  const pct = Math.round((d.used ?? 0) * 100);
  let winStr = "";
  if (d.duration === 18000 || d.window_id.includes("5h") || d.window_id.includes("five_hour")) {
    winStr = t("agent.handoff.window5h");
  } else if (d.duration === 604800 || d.window_id.includes("weekly") || d.window_id.includes("seven_day")) {
    winStr = t("agent.handoff.window7d");
  } else if (d.duration) {
    winStr = t("agent.handoff.windowGeneric", { h: Math.round(d.duration / 3600) });
  }
  if (d.resets_at) {
    const resetTime = new Date(d.resets_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return t("agent.handoff.scarceNotice", { label, pct, window: winStr, reset: resetTime });
  }
  return t("agent.handoff.scarceNoticeNoReset", { label, pct, window: winStr });
}

/** Plan usage per provider: how much of each window is used and when it
 * resets. The runner keeps the last reading (every turn brings a fresh one for
 * free); the refresh button spends a tiny turn to take one now. Only providers
 * that report limits show up. */
function LimitsPanel({ providers }: { providers: AgentProviderInfo[] }) {
  const t = useT();
  const [limits, setLimits] = useState<Record<string, AgentLimits>>({});
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    const load = () => agentChatsApi.limits().then(setLimits, () => {});
    load();
    const id = setInterval(load, LIMITS_POLL_MS);
    return () => clearInterval(id);
  }, []);

  const refresh = async (provider: AgentProviderInfo) => {
    setBusy(provider.id);
    try {
      setLimits(await agentChatsApi.refreshLimits(provider.id));
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  };

  const shown = providers.filter((p) => p.available && (limits[p.id] || p.id === "claude"));
  if (shown.length === 0) return null;
  return (
    <div className="agent-limits">
      {shown.map((p) => {
        const reading = limits[p.id];
        const groups: { name?: string; windows: AgentLimitWindow[] }[] = [];
        if (reading?.windows) {
          for (const w of reading.windows) {
            const gName = w.group;
            const last = groups[groups.length - 1];
            if (last && last.name === gName) {
              last.windows.push(w);
            } else {
              groups.push({ name: gName, windows: [w] });
            }
          }
          for (const grp of groups) {
            grp.windows.sort((a, b) => limitWindowOrder(a.id) - limitWindowOrder(b.id));
          }
        }
        return (
          <div key={p.id} className="agent-limits-provider">
            <div className="agent-limits-head">
              <AgentProviderIcon provider={p.id} size={13} /> <span>{t("agent.limits.title")}</span>
              <button className="agent-chat-delete" title={t("agent.limits.refresh")} disabled={busy === p.id} onClick={() => refresh(p)}>
                {busy === p.id ? "…" : "↻"}
              </button>
            </div>
            {!reading && <div className="node-cell-hint">{t("agent.limits.none")}</div>}
            {groups.map((grp, idx) => (
              <div key={grp.name ?? idx} className={cx(grp.name && "agent-limit-group")}>
                {grp.name && (
                  <div className="agent-limit-group-header">
                    {LIMIT_GROUP_LABELS[grp.name] ? t(LIMIT_GROUP_LABELS[grp.name]) : grp.name}
                  </div>
                )}
                {grp.windows.map((w) => {
                  const pct = w.disabled ? null : (w.utilization === null ? null : Math.round(w.utilization * 100));
                  return (
                    <div key={w.id} className={cx("agent-limit-row", w.disabled && "disabled")}>
                      <div className="agent-limit-label">
                        <span>{LIMIT_LABELS[w.id] ? t(LIMIT_LABELS[w.id]) : (w.label || w.id)}</span>
                        <span className="node-cell-hint">
                          {w.disabled ? (
                            t("agent.limits.disabled")
                          ) : (
                            <>
                              {w.resets_at ? `${t("agent.limits.resets", { when: untilText(t, w.resets_at) })} · ` : ""}
                              {pct === null ? "?" : `${pct}%`}
                            </>
                          )}
                        </span>
                      </div>
                      <div className="agent-limit-bar">
                        <div
                          className={cx("agent-limit-fill", !w.disabled && pct !== null && pct >= 90 && "hot")}
                          style={{ width: `${w.disabled ? 0 : (pct ?? 0)}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            ))}
            {reading && <div className="node-cell-hint">{t("agent.limits.asOf", { ago: agoText(t, reading.updated_at) })}</div>}
          </div>
        );
      })}
    </div>
  );
}

/** Each CLI's sign-in, and signing in again without SSH (agent_runner/cli_login.py):
 * the CLI prints a link, the person opens it and either pastes the code back
 * (Claude, Antigravity) or types the shown one there (Codex). */
function LoginsPanel({ providers }: { providers: AgentProviderInfo[] }) {
  const t = useT();
  const [logins, setLogins] = useState<AgentLogin[]>([]);
  const [codes, setCodes] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const running = logins.some((l) => l.session?.state === "running");

  const load = () => agentChatsApi.logins().then((r) => setLogins(r.providers), () => {});

  useEffect(() => {
    load();
    const id = setInterval(load, running ? LOGIN_POLL_MS : CLI_VERSIONS_POLL_MS);
    return () => clearInterval(id);
  }, [running]);

  const act = async (provider: AgentLogin["provider"], call: () => Promise<AgentLogin>) => {
    setBusy(provider);
    try {
      const res = await call();
      setLogins((prev) => prev.map((p) => (p.provider === provider ? res : p)));
      setCodes((prev) => ({ ...prev, [provider]: "" }));
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  };

  if (!logins.length) return null;
  return (
    <div className="agent-limits">
      <div className="agent-limits-head">
        <span>{t("agent.login.title")}</span>
      </div>
      {logins.map((l) => {
        const label = providers.find((p) => p.id === l.provider)?.label ?? l.provider;
        const s = l.session;
        const expires = l.logged_in && l.expires_at ? new Date(l.expires_at) : null;
        const expiresSoon = !!expires && expires.getTime() - Date.now() < 3 * 24 * 3600 * 1000;
        const code = codes[l.provider] ?? "";
        return (
          <div key={l.provider} className="agent-cli-row">
            <AgentProviderIcon provider={l.provider} size={13} />
            <span className={cx("agent-cli-version", (l.logged_in === false || expiresSoon) && "outdated")} title={label}>
              {l.logged_in === null ? "?" : l.logged_in ? "✓" : t("agent.login.signedOut")}
              {expires && ` ${t("agent.login.until", { date: expires.toLocaleDateString() })}`}
            </span>
            {s?.state === "running" ? (
              <button className="agent-cli-update" disabled={busy === l.provider} onClick={() => agentChatsApi.cancelLogin(l.provider).then(load, (err) => alert(String(err)))}>
                {t("agent.login.cancel")}
              </button>
            ) : (
              <button className="agent-cli-update" disabled={busy === l.provider} onClick={() => act(l.provider, () => agentChatsApi.loginStep(l.provider))}>
                {busy === l.provider ? "…" : t("agent.login.signIn")}
              </button>
            )}
            {s?.state === "running" && (
              <div className="agent-login-steps">
                {s.url ? (
                  <a href={s.url} target="_blank" rel="noreferrer">
                    {t("agent.login.open", { provider: label })}
                  </a>
                ) : (
                  <span>…</span>
                )}
                {s.device_code && (
                  <>
                    <span>{t("agent.login.typeThere")}</span>
                    <code className="agent-login-code">{s.device_code}</code>
                  </>
                )}
                {s.takes_code && !s.code_sent && (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (code.trim()) act(l.provider, () => agentChatsApi.loginStep(l.provider, code.trim()));
                    }}
                  >
                    <input
                      value={code}
                      placeholder={t("agent.login.paste")}
                      autoComplete="off"
                      onChange={(e) => setCodes((prev) => ({ ...prev, [l.provider]: e.target.value }))}
                    />
                    <button type="submit" disabled={!code.trim() || busy === l.provider}>
                      OK
                    </button>
                  </form>
                )}
                {s.code_sent && <span>{t("agent.login.checking")}</span>}
              </div>
            )}
            {s?.state === "done" && <span className="agent-login-done">{t("agent.login.done")}</span>}
            {s?.state === "failed" && (
              <span className="agent-cli-failed" title={s.output}>
                {t("agent.login.failed")}: {s.output.trim().split("\n").pop()}
              </span>
            )}
          </div>
        );
      })}
    </div>
  );
}

/** Installed vs newest version of each agent CLI, with a button running the
 * CLI's own `update` (agent_runner/cli_updates.py). */
function CliVersionsPanel({ providers }: { providers: AgentProviderInfo[] }) {
  const t = useT();
  const [versions, setVersions] = useState<AgentCliVersion[]>([]);
  const [checking, setChecking] = useState(false);
  const [updating, setUpdating] = useState<string | null>(null);

  const load = (refresh = false) => agentChatsApi.cliVersions(refresh).then((r) => setVersions(r.providers), () => {});

  useEffect(() => {
    load();
    const id = setInterval(() => load(), CLI_VERSIONS_POLL_MS);
    return () => clearInterval(id);
  }, []);

  const check = async () => {
    setChecking(true);
    await load(true);
    setChecking(false);
  };

  const update = async (v: AgentCliVersion, label: string) => {
    const busyNote = v.busy_chats > 0 ? `\n\n${t("agent.cli.busyWarning", { count: v.busy_chats })}` : "";
    if (!confirm(t("agent.cli.confirm", { provider: label, from: v.installed ?? "?", to: v.latest ?? "?" }) + busyNote)) return;
    setUpdating(v.provider);
    try {
      const res = await agentChatsApi.updateCli(v.provider);
      setVersions((prev) => prev.map((p) => (p.provider === v.provider ? res : p)));
      if (!res.ok) alert(t("agent.cli.failed", { code: res.exit_code }) + "\n\n" + res.output.slice(-1500));
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setUpdating(null);
    }
  };

  const restart = async () => {
    const busyCount = versions.reduce((n, v) => n + v.busy_chats, 0);
    const busyNote = busyCount > 0 ? `\n\n${t("agent.runner.busyWarning", { count: busyCount })}` : "";
    if (!confirm(t("agent.runner.confirmRestart") + busyNote)) return;
    try {
      await agentChatsApi.restartRunner();
      alert(t("agent.runner.restarting"));
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div className="agent-limits">
      <div className="agent-limits-head">
        <span>{t("agent.cli.title")}</span>
        <button className="agent-chat-delete" title={t("agent.runner.restart")} onClick={restart}>
          ⟳
        </button>
        <button className="agent-chat-delete" title={t("agent.cli.check")} disabled={checking} onClick={check}>
          {checking ? "…" : "↻"}
        </button>
      </div>
      {versions.map((v) => {
        const label = providers.find((p) => p.id === v.provider)?.label ?? v.provider;
        const busy = updating === v.provider || v.updating;
        return (
          <div key={v.provider} className="agent-cli-row">
            <AgentProviderIcon provider={v.provider} size={13} />
            <span className={cx("agent-cli-version", v.outdated && "outdated")}>
              {v.installed ?? "?"}
              {v.outdated && ` → ${v.latest}`}
            </span>
            {v.outdated || busy ? (
              <button className="agent-cli-update" disabled={busy} onClick={() => update(v, label)}>
                {busy ? t("agent.cli.updating") : t("agent.cli.update")}
              </button>
            ) : (
              <span className="node-cell-hint" title={v.latest ? undefined : t("agent.cli.unknownLatest")}>
                {v.latest ? "✓" : "?"}
              </span>
            )}
            {v.last_update && !v.last_update.ok && !busy && (
              <span className="agent-cli-failed" title={v.last_update.output.slice(-1500)}>
                {t("agent.cli.failed", { code: v.last_update.exit_code })}
              </span>
            )}
          </div>
        );
      })}
    </div>
  );
}

function HandoffCountdown({ expiresAt }: { expiresAt: number }) {
  const t = useT();
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const iv = setInterval(() => setNowSec(Date.now() / 1000), 1000);
    return () => clearInterval(iv);
  }, []);
  const remaining = Math.max(0, Math.round(expiresAt - nowSec));
  return <span className="agent-handoff-countdown">⏱ {t("agent.handoff.secondsRemaining", { s: remaining })}</span>;
}

function HandoffRulesPanel({ onBack }: { onBack: () => void }) {
  const t = useT();
  const [rules, setRules] = useState<Record<string, "allow" | "deny"> | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    agentChatsApi.getHandoffRules().then(
      (res) => {
        setRules(res.rules || {});
        setLoading(false);
      },
      (err) => {
        console.error("Failed to load handoff rules:", err);
        setLoading(false);
      },
    );
  }, []);

  const updateRule = async (pairKey: string, decision: string) => {
    if (!rules) return;
    const nextRules = { ...rules };
    if (decision === "remove") {
      delete nextRules[pairKey];
    } else if (decision === "allow" || decision === "deny") {
      nextRules[pairKey] = decision;
    }
    setRules(nextRules);
    try {
      await agentChatsApi.updateHandoffRules(nextRules);
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    }
  };

  const entries = Object.entries(rules || {});

  return (
    <div className="agent-handoff-rules-panel">
      <div className="agent-header">
        <button className="agent-back" onClick={onBack}>
          ←
        </button>
        <strong>⚙️ {t("agent.handoff.rules")}</strong>
      </div>
      <div className="agent-handoff-rules-body">
        {loading ? (
          <div className="node-cell-hint">…</div>
        ) : entries.length === 0 ? (
          <div className="node-cell-hint">{t("agent.handoff.noRules")}</div>
        ) : (
          <div className="agent-handoff-rules-list">
            {entries.map(([pair, decision]) => (
              <div key={pair} className="agent-handoff-rule-item">
                <span className="agent-handoff-rule-pair">{pair}</span>
                <select
                  className="agent-model"
                  value={decision}
                  onChange={(e) => updateRule(pair, e.target.value)}
                >
                  <option value="allow">{t("agent.handoff.ruleAllow")}</option>
                  <option value="deny">{t("agent.handoff.ruleDeny")}</option>
                  <option value="remove">{t("agent.handoff.ruleRemove")}</option>
                </select>
              </div>
            ))}
          </div>
        )}
        <HandoffProfilesEditor />
      </div>
    </div>
  );
}

/** What each handoff target is good for, as agents see it. Edited by hand on
 * purpose: nothing infers it at run time. */
function HandoffProfilesEditor() {
  const t = useT();
  const [data, setData] = useState<HandoffProfiles | null>(null);
  const [drafts, setDrafts] = useState<Record<string, HandoffProfile>>({});

  useEffect(() => {
    agentChatsApi.getHandoffProfiles().then(
      (res) => {
        setData(res);
        setDrafts(res.profiles);
      },
      (err) => console.error("Failed to load handoff profiles:", err),
    );
  }, []);

  if (!data) return null;
  const draftOf = (target: string): HandoffProfile =>
    drafts[target] ?? { good_for: "", appetite: "", draws_natively: false };
  const edit = (target: string, patch: Partial<HandoffProfile>) =>
    setDrafts((d) => ({ ...d, [target]: { ...draftOf(target), ...patch } }));
  const save = async (target: string) => {
    try {
      const res = await agentChatsApi.updateHandoffProfile(target, draftOf(target));
      setData((prev) => (prev ? { ...prev, profiles: res.profiles } : prev));
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    }
  };
  const dirty = (target: string) => JSON.stringify(draftOf(target)) !== JSON.stringify(data.profiles[target] ?? null);

  return (
    <div className="agent-handoff-profiles">
      <strong>{t("agent.handoff.profiles")}</strong>
      <div className="node-cell-hint">{t("agent.handoff.profilesHint")}</div>
      {data.targets.map(({ target, label }) => {
        const p = draftOf(target);
        return (
          <div key={target} className="agent-handoff-profile">
            <div className="agent-handoff-rule-pair">{label}</div>
            <input value={p.good_for} placeholder={t("agent.handoff.goodFor")} onChange={(e) => edit(target, { good_for: e.target.value })} />
            <input value={p.appetite} placeholder={t("agent.handoff.appetite")} onChange={(e) => edit(target, { appetite: e.target.value })} />
            <label>
              <input type="checkbox" checked={p.draws_natively} onChange={(e) => edit(target, { draws_natively: e.target.checked })} />{" "}
              {t("agent.handoff.drawsNatively")}
            </label>
            {dirty(target) && (
              <button className="primary" onClick={() => save(target)}>
                {t("agent.handoff.saveProfile")}
              </button>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function statusLabel(t: ReturnType<typeof useT>, status: string): string {
  switch (status) {
    case "running":
      return t("agent.status.running");
    case "awaiting_approval":
      return t("agent.status.awaitingApproval");
    case "stopped":
      return t("agent.status.stopped");
    case "error":
      return t("agent.status.error");
    case "interrupted":
      return t("agent.status.interrupted");
    default:
      return t("agent.status.idle");
  }
}

/** Streams one chat's transcript over SSE. EventSource reconnects by itself
 * after a dropped connection (sending Last-Event-ID); a hard failure (the
 * orchestrator answering 503 while the runner is down, say) closes it for
 * good, so that case is retried here with `after` = the last event we hold. */
function useChatEvents(chatId: string) {
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const lastSeq = useRef(0);

  useEffect(() => {
    lastSeq.current = 0;
    setEvents([]);
    let source: EventSource | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;
    let flushTimer: ReturnType<typeof setTimeout> | null = null;
    let pending: AgentEvent[] = [];
    let disposed = false;

    const flush = () => {
      flushTimer = null;
      if (disposed || !pending.length) return;
      const batch = pending;
      pending = [];
      setEvents((es) => es.concat(batch));
    };

    const open = () => {
      source = new EventSource(agentChatsApi.eventsUrl(chatId, lastSeq.current));
      source.onopen = () => setConnected(true);
      source.onmessage = (msg) => {
        const event = JSON.parse(msg.data) as AgentEvent;
        if (event.seq <= lastSeq.current) return;
        lastSeq.current = event.seq;
        pending.push(event);
        if (flushTimer === null) flushTimer = setTimeout(flush, 16);
      };
      source.onerror = () => {
        setConnected(false);
        if (source?.readyState === EventSource.CLOSED && !disposed) {
          retry = setTimeout(open, RECONNECT_MS);
        }
      };
    };
    open();
    return () => {
      disposed = true;
      source?.close();
      if (retry) clearTimeout(retry);
      if (flushTimer !== null) clearTimeout(flushTimer);
    };
  }, [chatId]);

  return { events, connected };
}

/** One question/options card for the built-in AskUserQuestion tool. Picking
 * an option toggles it (multiSelect: several at once, joined with ", " to
 * match exactly what the CLI's own answer format uses -- verified live,
 * 2026-10-01); typing free text clears any picks for that question and vice
 * versa. Submit is disabled until every question has an answer. */
function AskUserQuestionCard({
  input,
  onSubmit,
  t,
}: {
  input: AskUserQuestionInput;
  onSubmit: (answers: Record<string, string>) => void;
  t: ReturnType<typeof useT>;
}) {
  const [picked, setPicked] = useState<Record<string, string[]>>({});
  const [freeText, setFreeText] = useState<Record<string, string>>({});

  const answerFor = (q: AskUserQuestionItem): string => (picked[q.question]?.length ? picked[q.question].join(", ") : (freeText[q.question] ?? "").trim());
  const complete = input.questions.every((q) => answerFor(q));

  const toggle = (q: AskUserQuestionItem, label: string) => {
    setPicked((m) => {
      const cur = m[q.question] ?? [];
      const next = q.multiSelect ? (cur.includes(label) ? cur.filter((l) => l !== label) : [...cur, label]) : cur[0] === label ? [] : [label];
      return { ...m, [q.question]: next };
    });
    setFreeText((m) => ({ ...m, [q.question]: "" }));
  };

  return (
    <div className="agent-question">
      {input.questions.map((q) => (
        <div key={q.question} className="agent-question-item">
          <div className="agent-question-header">{q.header}</div>
          <div className="agent-question-text">{q.question}</div>
          <div className="agent-question-options">
            {q.options.map((opt) => (
              <button
                key={opt.label}
                type="button"
                className={cx("agent-question-option", (picked[q.question] ?? []).includes(opt.label) && "selected")}
                title={opt.description}
                onClick={() => toggle(q, opt.label)}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <input
            className="agent-question-other"
            placeholder={t("agent.question.other")}
            value={freeText[q.question] ?? ""}
            onChange={(e) => {
              const value = e.target.value;
              setFreeText((m) => ({ ...m, [q.question]: value }));
              setPicked((m) => ({ ...m, [q.question]: [] }));
            }}
          />
        </div>
      ))}
      <button
        className="primary"
        disabled={!complete}
        onClick={() => onSubmit(Object.fromEntries(input.questions.map((q) => [q.question, answerFor(q)])))}
      >
        {t("agent.question.submit")}
      </button>
    </div>
  );
}

function formatTokens(count: number | null | undefined): string {
  if (!count) return "0";
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(count % 1_000_000 === 0 ? 0 : 1)}M`;
  return `${Math.round(count / 1000)}k`;
}

interface ChatMediaItem {
  id: string;
  url: string;
  mimeType: string;
  name?: string;
  previewUrl?: string;
  downloadUrl?: string;
  // Set only for an orchestrator asset (a "media" event). A 3D model needs the
  // asset record itself, not just a URL, so only those can show one.
  assetId?: string;
}

const TEXT_PREVIEW_LIMIT = 256 * 1024;

function ChatTextPreview({ url }: { url: string }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<{ text: string; truncated: boolean } | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!open || preview) return;
    const controller = new AbortController();
    setFailed(false);
    async function load() {
      try {
        const response = await fetch(url, {
          headers: { Range: `bytes=0-${TEXT_PREVIEW_LIMIT}` },
          signal: controller.signal,
        });
        const length = response.headers.get("Content-Length");
        if (!response.ok || length === null || Number(length) > TEXT_PREVIEW_LIMIT + 1) {
          await response.body?.cancel();
          throw new Error("File preview unavailable");
        }
        const bytes = await response.arrayBuffer();
        if (!controller.signal.aborted) {
          const decoder = new TextDecoder();
          const truncated = bytes.byteLength > TEXT_PREVIEW_LIMIT;
          setPreview({
            text: decoder.decode(bytes.slice(0, TEXT_PREVIEW_LIMIT), { stream: truncated }),
            truncated,
          });
        }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void load();
    return () => controller.abort();
  }, [open, preview, url]);

  return (
    <div className="agent-text-preview">
      <button type="button" className="agent-media-action" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
        {t(open ? "agent.hideFilePreview" : "agent.previewFile")}
      </button>
      {open && (
        failed ? <div role="status">{t("agent.filePreviewError")}</div>
          : preview ? (
            <>
              <pre tabIndex={0}>{preview.text}</pre>
              {preview.truncated && <small>{t("agent.filePreviewTruncated")}</small>}
            </>
          ) : <div role="status">{t("agent.filePreviewLoading")}</div>
      )}
    </div>
  );
}

function isTextPreviewType(mimeType: string) {
  const type = mimeType.split(";", 1)[0];
  return type.startsWith("text/") || type === "application/json" || type.endsWith("+json");
}

function ChatMedia({
  items,
  large = false,
  caption = "",
  onQuote,
  onMarkup,
  onAttachToChat,
}: {
  items: ChatMediaItem[];
  large?: boolean;
  caption?: string;
  onQuote?: (item: ChatMediaItem) => void;
  /** Takes the picture with the person's drawing on it. */
  onMarkup?: (file: File) => Promise<void>;
  /** Takes an annotated snapshot captured from any full-size preview (image, video frame, 3D angle). */
  onAttachToChat?: (file: File, note: string) => void | Promise<void>;
}) {
  const t = useT();
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [previewItem, setPreviewItem] = useState<ChatMediaItem | null>(null);
  const [markupItem, setMarkupItem] = useState<ChatMediaItem | null>(null);

  const copyLink = async (item: ChatMediaItem) => {
    try {
      await copyTextToClipboard(toAbsoluteUrl(item.url));
      setCopiedId(item.id);
      setTimeout(() => setCopiedId((c) => (c === item.id ? null : c)), 2000);
    } catch {
      window.alert(t("logs.copyFailed"));
    }
  };

  return (
    <>
      <div className={cx("agent-images", large && "agent-generated-images")}>
        {items.map((item) => (
          <div key={item.id} className="agent-media-item">
            {item.mimeType.startsWith("image/") ? (
              <a
                href={item.url}
                target="_blank"
                rel="noreferrer"
                className="agent-media-preview-link"
                onClick={(e) => {
                  if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
                  e.preventDefault();
                  setPreviewItem(item);
                }}
              >
                <img src={item.previewUrl ?? item.url} alt={caption || item.name || ""} loading="lazy" />
              </a>
            ) : item.mimeType.startsWith("video/") ? (
              <video src={item.url} controls preload="metadata" />
            ) : item.mimeType.startsWith("audio/") ? (
              <audio src={item.url} controls preload="metadata" />
            ) : item.mimeType.startsWith("model/") && item.assetId ? (
              <MeshAssetPreview assetId={item.assetId} onAttachToChat={onAttachToChat} />
            ) : null}
            {isTextPreviewType(item.mimeType) && <ChatTextPreview key={item.url} url={item.url} />}
            <div className="agent-media-actions">
              {item.downloadUrl && (
                <a className="agent-media-download" href={item.downloadUrl} download={item.name || true}>
                  ↓ {t("agent.downloadFile")}{item.name ? ` · ${item.name}` : ""}
                </a>
              )}
              {item.mimeType.startsWith("video/") && (
                <button
                  type="button"
                  className="agent-media-action"
                  title={t("preview.openFullSize")}
                  onClick={() => setPreviewItem(item)}
                >
                  🔍 {t("preview.openShort")}
                </button>
              )}
              {onMarkup && item.mimeType.startsWith("image/") && (
                <button type="button" className="agent-media-action" onClick={() => setMarkupItem(item)}>
                  ✏️ {t("markup.draw")}
                </button>
              )}
              {onQuote && (
                <button
                  type="button"
                  className="agent-media-action"
                  title={t("agent.quoteImageTitle")}
                  onClick={() => onQuote(item)}
                >
                  ↩ {t("agent.quote")}
                </button>
              )}
              <button
                type="button"
                className="agent-media-action"
                title={t("agent.copyLinkTitle")}
                onClick={() => copyLink(item)}
              >
                {copiedId === item.id ? `✓ ${t("agent.copied")}` : `🔗 ${t("agent.copyLink")}`}
              </button>
            </div>
          </div>
        ))}
      </div>
      {caption && <div className="agent-media-caption">{caption}</div>}
      {previewItem && (
        <FullSizeModal
          url={previewItem.url}
          mediaKind={previewItem.mimeType.startsWith("video/") ? "video" : "image"}
          onAttachToChat={onAttachToChat}
          onClose={() => setPreviewItem(null)}
        />
      )}
      {markupItem && onMarkup && (
        <ImageMarkup url={markupItem.url} name={markupItem.name} onDone={onMarkup} onClose={() => setMarkupItem(null)} />
      )}
    </>
  );
}

function ChatImages({
  chatId,
  images,
  generated = false,
  onQuote,
  onMarkup,
  onAttachToChat,
}: {
  chatId: string;
  images: string[];
  generated?: boolean;
  onQuote?: (item: ChatMediaItem) => void;
  /** Takes the picture with the person's drawing on it. */
  onMarkup?: (file: File) => Promise<void>;
  onAttachToChat?: (file: File, note: string) => void | Promise<void>;
}) {
  return (
    <ChatMedia
      large={generated}
      onQuote={onQuote}
      onMarkup={onMarkup}
      onAttachToChat={onAttachToChat}
      items={images.map((name) => {
        const url = agentChatsApi.attachmentUrl(chatId, name);
        return {
          id: name,
          name,
          url,
          mimeType: "image/*",
          previewUrl: generated ? agentChatsApi.attachmentUrl(chatId, name, true) : undefined,
          downloadUrl: generated ? agentChatsApi.attachmentUrl(chatId, name, false, true) : undefined,
        };
      })}
    />
  );
}

/** What the agent dock (AgentDock.tsx) adds to a chat: every message says
 * where it was sent from, and grid cells / board stickers can ride along with it. */
export type ChatDockExtras = {
  /** One line of English service text naming the view the message came from. */
  origin: () => string;
  refs: AgentNodeRef[];
  onRemoveRef: (nodeId: string) => void;
  boardRefs: AgentBoardRef[];
  onRemoveBoardRef: (itemId: string) => void;
  /** A Blender-scene viewport screenshot waiting to go with the message (Scenes page). */
  sceneView: AgentSceneView | null;
  onRemoveSceneView: () => void;
  onSent: () => void;
  onPick: () => void;
  onPickOtherProject: () => void;
};

const BOARD_REF_ICON: Record<string, string> = {
  text: "📝",
  video: "🎬",
  audio: "🔊",
  mesh: "🧊",
};

function describeBoardRefs(boardRefs: AgentBoardRef[]): string {
  if (!boardRefs.length) return "";
  const lines = boardRefs.map((r) => {
    const ids = [
      `project_id=${r.sourceProjectId ?? r.projectId}`,
      `board_id=${r.boardId}`,
      `board_item_id=${r.itemId}`,
      `kind=${r.kind}`,
    ];
    if (r.assetId) ids.push(`asset_id=${r.assetId}`);
    if (r.tag) ids.push(`tag={${r.tag}}`);
    if (r.assetTags.length) ids.push(`tags=${JSON.stringify(r.assetTags)}`);
    const role = r.sourceProjectId ? "Board sticker from another project" : "Idea board sticker";
    const snippet = r.textSnippet ? ` — ${JSON.stringify(r.textSnippet)}` : "";
    return `- ${role} (${ids.join(", ")}): ${r.label}${snippet}`;
  });
  return `Attached idea board items:\n${lines.join("\n")}`;
}

function describeRefs(refs: AgentNodeRef[]): string {
  if (!refs.length) return "";
  const lines = refs.map((r) => {
    const ids = [
      `project_id=${r.sourceProjectId ?? r.projectId}`,
      `node_id=${r.nodeId}`,
    ];
    ids.push(r.dashboardId ? `dashboard_id=${r.dashboardId}` : "main grid");
    if (r.subgraphDashboardId) ids.push(`subgraph_dashboard_id=${r.subgraphDashboardId}`);
    const role = r.sourceProjectId ? "Source example from another project" : "Current project cell";
    return `- ${role} (${ids.join(", ")}): ${r.label}`;
  });
  return `Attached grid cells:\n${lines.join("\n")}`;
}

/** The text half of an attached scene viewport: camera, picked objects, and how to see the same thing. */
function describeSceneView(v: AgentSceneView | null): string {
  if (!v) return "";
  const cam = `az=${Math.round(v.az)}° (0 = front, 90 = the model's right side), el=${Math.round(v.el)}°` +
    (v.target && v.dist ? `, looking at world point (${v.target.map((n) => n.toFixed(2)).join(", ")}) from ${v.dist.toFixed(2)} away` : "") +
    (v.frame != null ? `, frame=${v.frame}` : "");
  const acts = Object.entries(v.actions);
  const anim = acts.length ? ` Animations shown: ${acts.map(([arm, act]) => `${arm} = "${act}"`).join(", ")}.` : "";
  const objs = v.objects.length ? `Objects the person ticked (only these are drawn): ${v.objects.join(", ")}.` : "No objects ticked.";
  const call = [
    `scene_id="${v.sceneId}"`,
    `az=${Math.round(v.az)}`,
    `el=${Math.round(v.el)}`,
    ...(v.target && v.dist
      ? [`target=${JSON.stringify(v.target.map((n) => Math.round(n * 1000) / 1000))}`, `dist=${v.dist.toFixed(3)}`]
      : []),
    `select=${JSON.stringify(v.objects)}`,
    `only=${v.only}`,
    ...(v.frame != null ? [`frame=${v.frame}`] : []),
    ...(acts.length ? [`actions=${JSON.stringify(v.actions)}`] : []),
  ].join(", ");
  return (
    `Attached Blender scene viewport screenshot: scene_id=${v.sceneId} ("${v.sceneName}"). Camera: ${cam}. ${objs}${anim} Any drawings/notes on the image highlight what the person wants to point out.\n` +
    `To look at the same view yourself: scene_view(${call}).`
  );
}

export function ChatView({
  chat,
  provider,
  providers,
  onBack,
  onChanged,
  onSetDone,
  onOpenChat,
  dock,
}: {
  chat: Chat;
  provider: AgentProviderInfo | undefined;
  providers?: AgentProviderInfo[];
  onBack: () => void;
  onChanged: () => void;
  onSetDone: (done: boolean) => void;
  onOpenChat?: (chatId: string) => void;
  dock?: ChatDockExtras;
}) {
  const t = useT();
  const uiLang = useLangStore((s) => s.lang);
  const { events, connected } = useChatEvents(chat.id);
  const isNodeId = useKnownNodeIds(events.flatMap((e) => (e.type === "text" || e.type === "user" ? [e.text] : [])));
  const firstUserSeq = useMemo(() => events.find((ev) => ev.type === "user")?.seq ?? null, [events]);
  const renderTextWithNodeLinks = (text: string) =>
    linkNodeIds(text, isNodeId) !== text ? <ChatMarkdown text={text} isNodeId={isNodeId} /> : text;
  const [draft, setDraft] = useState("");
  const [listening, setListening] = useState(false);
  const [autoSpeak, setAutoSpeak] = useState<boolean>(() => localStorage.getItem(AUTO_SPEAK_KEY) === "1");
  const [googleTtsAvailable, setGoogleTtsAvailable] = useState(false);
  const [ttsVoices, setTtsVoices] = useState<SpeechSynthesisVoice[]>([]);
  const [speakingSeq, setSpeakingSeq] = useState<number | null>(null);
  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const voiceBaseRef = useRef("");
  const lastSpokenTurnSeqRef = useRef<number | null>(null);
  const speakTokenRef = useRef(0);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [markupIndex, setMarkupIndex] = useState<number | null>(null);
  const [fileAttachments, setFileAttachments] = useState<FileAttachment[]>([]);
  // 0..1 while a message with files is being uploaded; null otherwise.
  const [uploadFraction, setUploadFraction] = useState<number | null>(null);
  const [readingFiles, setReadingFiles] = useState(0);
  const [sending, setSending] = useState(false);
  const [compactMenuOpen, setCompactMenuOpen] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [transferOpen, setTransferOpen] = useState(false);
  const eligibleProviders = useMemo(
    () => (providers ?? []).filter((p) => chat.kind === "pc" || (p.available && (chat.kind !== "project" || p.supports_project))),
    [providers, chat.kind],
  );
  const [transferProvider, setTransferProvider] = useState<AgentProviderId | "">("");
  const [transferModel, setTransferModel] = useState<string>("");
  const [transferAutoStart, setTransferAutoStart] = useState<boolean>(chat.status === "error");
  const [legacyModelsChatId, setLegacyModelsChatId] = useState<string | null>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const compactMenuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setCompactMenuOpen(false);
  }, [chat.id]);

  useEffect(() => {
    if (!compactMenuOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (compactMenuRef.current && !compactMenuRef.current.contains(e.target as Node)) {
        setCompactMenuOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setCompactMenuOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [compactMenuOpen]);

  const isFrozen = !!chat.handed_off_to;

  const handoffDecisions = useMemo(() => {
    const map = new Map<string, string>();
    for (const e of events) {
      if (e.type === "handoff_declined") map.set(e.request_id, e.timeout ? "timeout" : "deny_once");
      else if (e.type === "handoff_out" && e.request_id) map.set(e.request_id, "allow_once");
    }
    return map;
  }, [events]);

  const handleHandoffDecision = (requestId: string, decision: HandoffDecision) => {
    agentChatsApi.decideHandoff(chat.id, requestId, decision).then(
      (res) => {
        onChanged();
        if (res.chat_id && onOpenChat) {
          onOpenChat(res.chat_id);
        }
      },
      (err) => alert(err instanceof Error ? err.message : String(err)),
    );
  };

  const attach = async (files: Iterable<File>, note?: string) => {
    for (const file of files) {
      if (file.type.startsWith("image/") && chat.accepts_images) {
        try {
          const a = await readAttachment(file);
          setAttachments((list) => [...list, { ...a, note }]);
        } catch {
          alert(t("agent.imageFailed", { name: file.name || "image" }));
        }
      } else if (chat.accepts_files) {
        if (file.size > FILE_MAX_BYTES) {
          alert(t("agent.fileTooBig", { name: file.name }));
          continue;
        }
        setReadingFiles((n) => n + 1);
        try {
          const f = await readFileAttachment(file);
          setFileAttachments((list) => [...list, f]);
        } catch {
          alert(t("agent.imageFailed", { name: file.name || "file" }));
        } finally {
          setReadingFiles((n) => n - 1);
        }
      }
    }
  };

  // A chat that can't take pictures gets no Draw button at all.
  const onMarkup =
    chat.accepts_images && !isFrozen
      ? async (file: File) => {
          await attach([file]);
          textareaRef.current?.focus();
        }
      : undefined;

  const onAttachToChat =
    chat.accepts_images && !isFrozen
      ? async (file: File, note: string) => {
          await attach([file], note);
          textareaRef.current?.focus();
        }
      : undefined;

  const quoteMedia = async (item: ChatMediaItem) => {
    if (chat.accepts_images && item.mimeType.startsWith("image/")) {
      try {
        const resp = await fetch(item.previewUrl ?? item.url);
        if (resp.ok) {
          const blob = await resp.blob();
          const file = new File([blob], item.name || `${item.id}.png`, { type: blob.type || "image/png" });
          const a = await readAttachment(file);
          setAttachments((list) => (list.some((existing) => existing.data === a.data) ? list : [...list, a]));
        }
      } catch (err) {
        console.warn("Could not attach media directly", err);
      }
    }
    const label = item.name ? `[${t("agent.image")}: ${item.name}]` : `[${t("agent.image")}]`;
    const quoteLine = `> ${label}\n`;
    setDraft((prev) => (prev ? `${prev.trimEnd()}\n\n${quoteLine}` : quoteLine));
    textareaRef.current?.focus();
  };

  const quoteText = (text: string) => {
    const sel = window.getSelection()?.toString()?.trim();
    const target = sel || text.trim();
    if (!target) return;
    const quoted = target
      .split("\n")
      .map((line) => `> ${line}`)
      .join("\n");
    setDraft((prev) => (prev ? `${prev.trimEnd()}\n\n${quoted}\n\n` : `${quoted}\n\n`));
    textareaRef.current?.focus();
  };

  // The stream is the source of truth for status; the list's copy may be up
  // to one poll behind.
  const status = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      const e = events[i];
      if (e.type === "status") return e.status;
    }
    return chat.status;
  }, [events, chat.status]);
  const running = BUSY.has(status);

  // Latest follow-up suggestion from the CLI (cleared once a new turn starts
  // or the user sends a message).
  const suggestion = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      const e = events[i];
      if (e.type === "prompt_suggestion") return e.text;
      if (e.type === "user") return "";
      if (e.type === "status" && BUSY.has(e.status)) return "";
    }
    return "";
  }, [events]);

  // The queue lives in the chat's meta; the stream only says it changed.
  const lastQueueSeq = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) if (events[i].type === "queue") return events[i].seq;
    return 0;
  }, [events]);
  useEffect(() => {
    if (lastQueueSeq) onChanged();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastQueueSeq]);

  const { lastQuotaEvent, lastUserSeq, lastErrorSeq } = useMemo(() => {
    let qEv: Extract<AgentEvent, { type: "quota_resume" }> | null = null;
    let uSeq = 0;
    let errSeq = 0;
    for (let i = events.length - 1; i >= 0; i--) {
      const e = events[i];
      if (!qEv && e.type === "quota_resume") qEv = e;
      if (!uSeq && e.type === "user") uSeq = e.seq;
      if (!errSeq && e.type === "error") errSeq = e.seq;
    }
    return { lastQuotaEvent: qEv, lastUserSeq: uSeq, lastErrorSeq: errSeq > uSeq ? errSeq : 0 };
  }, [events]);

  useEffect(() => {
    if (lastQuotaEvent) onChanged();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastQuotaEvent?.seq]);

  const autoResume = chat.transferred_to ? false : (lastQuotaEvent ? lastQuotaEvent.auto_resume : Boolean(chat.auto_resume_on_reset));
  const quotaResetAt = status === "error" && !chat.transferred_to
    ? (lastQuotaEvent && lastQuotaEvent.seq > lastUserSeq ? lastQuotaEvent.resume_at : (chat.quota_reset_at ?? null))
    : null;

  const [, setQuotaTick] = useState(0);
  useEffect(() => {
    if (quotaResetAt == null) return;
    const id = setInterval(() => setQuotaTick((n) => n + 1), 15000);
    return () => clearInterval(id);
  }, [quotaResetAt]);

  const toggleAutoResume = async (next: boolean) => {
    try {
      await agentChatsApi.setAutoResumeOnReset(chat.id, next);
      onChanged();
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    }
  };

  const { decisions: decisionsBySeq, questionAnswers: questionAnswersBySeq } = useMemo(() => {
    const decisions = new Map<number, string>();
    const questionAnswers = new Map<number, Record<string, string> | "cancelled">();
    const openPerms = new Map<string, number[]>();
    const openQuestions = new Map<string, number[]>();
    for (const e of events) {
      if (e.type === "permission_request") {
        const list = openPerms.get(e.request_id);
        if (list) list.push(e.seq);
        else openPerms.set(e.request_id, [e.seq]);
      } else if (e.type === "ask_user_question") {
        const list = openQuestions.get(e.request_id);
        if (list) list.push(e.seq);
        else openQuestions.set(e.request_id, [e.seq]);
      } else if (e.type === "permission_decision") {
        const permSeq = openPerms.get(e.request_id)?.shift();
        if (permSeq !== undefined) {
          decisions.set(permSeq, e.decision);
        } else if (e.decision === "cancelled") {
          const qSeq = openQuestions.get(e.request_id)?.shift();
          if (qSeq !== undefined) questionAnswers.set(qSeq, "cancelled");
        }
      } else if (e.type === "ask_user_answer") {
        const qSeq = openQuestions.get(e.request_id)?.shift();
        if (qSeq !== undefined) questionAnswers.set(qSeq, e.answers);
      }
    }
    return { decisions, questionAnswers };
  }, [events]);

  const decide = (requestId: string, decision: PermissionDecision) =>
    agentChatsApi.decide(chat.id, requestId, decision).then(onChanged, (err) => alert(err instanceof Error ? err.message : String(err)));

  const answerQuestion = (requestId: string, answers: Record<string, string>) =>
    agentChatsApi.answerQuestion(chat.id, requestId, answers).then(onChanged, (err) => alert(err instanceof Error ? err.message : String(err)));

  const results = useMemo(() => {
    const map = new Map<string, Extract<AgentEvent, { type: "tool_result" }>>();
    for (const e of events) if (e.type === "tool_result") map.set(e.tool_use_id, e);
    return map;
  }, [events]);

  // Follow the bottom unless the person scrolled up. Starts stuck, so an
  // opened chat lands on its last message even as replay events, media, and
  // below-transcript panels shift the layout.
  const contentRef = useRef<HTMLDivElement>(null);
  const stuckToBottom = useRef(true);
  const lastScrollTop = useRef(0);
  const followBottom = useCallback(() => {
    const el = boxRef.current;
    if (!el || !stuckToBottom.current) return;
    el.scrollTop = el.scrollHeight;
    lastScrollTop.current = el.scrollTop;
  }, []);
  useLayoutEffect(followBottom, [events, status, followBottom]);
  useEffect(() => {
    stuckToBottom.current = true;
    lastScrollTop.current = 0;
    const box = boxRef.current;
    const content = contentRef.current;
    const observer = new ResizeObserver(() => followBottom());
    if (box) observer.observe(box);
    if (content) observer.observe(content);
    followBottom();
    return () => observer.disconnect();
  }, [chat.id, followBottom]);

  const handleTranscriptScroll = (e: UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget;
    const curTop = el.scrollTop;
    const distanceFromBottom = el.scrollHeight - curTop - el.clientHeight;
    if (distanceFromBottom <= BOTTOM_THRESHOLD_PX) {
      stuckToBottom.current = true;
      if (curTop > lastScrollTop.current || distanceFromBottom <= 2) {
        lastScrollTop.current = curTop;
      }
      return;
    }
    if (stuckToBottom.current) {
      // Only unstick when scrollTop genuinely moved UP (user scrolled up),
      // never because scrollHeight grew or clientHeight shrank before
      // followBottom caught up.
      if (curTop < lastScrollTop.current - 2) {
        stuckToBottom.current = false;
        lastScrollTop.current = curTop;
      }
    } else {
      lastScrollTop.current = curTop;
    }
  };

  // Unsent text and pictures survive a reload (chatDrafts.ts). Loaded once;
  // anything typed before the load finishes is preserved alongside saved data.
  const draftLoaded = useRef(false);
  const [draftReady, setDraftReady] = useState(false);
  const absorbingRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    let alive = true;
    draftLoaded.current = false;
    setDraftReady(false);
    loadChatDraft(chat.id)
      .then((saved) => {
        if (!alive) return;
        if (saved) {
          setDraft((d) => d || saved.text);
          setAttachments((a) => (a.length ? [...saved.attachments, ...a] : saved.attachments));
        }
      })
      .finally(() => {
        if (!alive) return;
        draftLoaded.current = true;
        setDraftReady(true);
      });
    return () => {
      alive = false;
    };
  }, [chat.id]);
  useEffect(() => {
    if (!draftLoaded.current) return;
    const id = setTimeout(() => saveChatDraft(chat.id, { text: draft, attachments }), 400);
    return () => clearTimeout(id);
  }, [chat.id, draft, attachments]);

  const projectChatProjectId = chat.kind === "project" ? chat.project_id : null;
  const dockStoreRefs = useAgentDock((s) => s.refs);
  const dockStoreBoardRefs = useAgentDock((s) => s.boardRefs);
  const dockStoreCaptures = useAgentDock((s) => s.captures);
  const dockStoreSceneView = useAgentDock((s) => s.sceneView);

  const refs = dock ? dock.refs : projectChatProjectId ? dockStoreRefs.filter((r) => r.projectId === projectChatProjectId) : [];
  const boardRefs = dock
    ? dock.boardRefs
    : projectChatProjectId
      ? dockStoreBoardRefs.filter((r) => r.projectId === projectChatProjectId)
      : [];
  const sceneView = dock ? dock.sceneView : projectChatProjectId ? dockStoreSceneView : null;
  const pendingCaptures = useMemo(
    () => (projectChatProjectId ? dockStoreCaptures.filter((c) => c.projectId === projectChatProjectId) : []),
    [dockStoreCaptures, projectChatProjectId],
  );
  const canAttach = !!(chat.accepts_images || chat.accepts_files);

  useEffect(() => {
    if (!draftReady || isFrozen || !projectChatProjectId || !pendingCaptures.length) return;
    const fresh = pendingCaptures.filter((c) => !absorbingRef.current.has(c.id));
    if (!fresh.length) return;
    for (const c of fresh) absorbingRef.current.add(c.id);
    useAgentDock.getState().consumeCaptures(projectChatProjectId, fresh.map((c) => c.id));
    if (!chat.accepts_images) {
      alert(t("preview.chatNoImages"));
      return;
    }
    void (async () => {
      for (const c of fresh) await attach([c.file], c.note);
      textareaRef.current?.focus();
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftReady, isFrozen, projectChatProjectId, pendingCaptures, chat.accepts_images]);

  useEffect(() => {
    agentChatsApi.ttsStatus().then((r) => setGoogleTtsAvailable(r.available)).catch(() => {});
  }, []);

  useEffect(() => {
    if (typeof window === "undefined" || !("speechSynthesis" in window)) return;
    const load = () => setTtsVoices(window.speechSynthesis.getVoices());
    load();
    window.speechSynthesis.addEventListener?.("voiceschanged", load);
    return () => window.speechSynthesis.removeEventListener?.("voiceschanged", load);
  }, []);

  const stopAudio = () => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current = null;
    }
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
  };

  useEffect(() => {
    lastSpokenTurnSeqRef.current = null;
    return () => {
      recognitionRef.current?.abort();
      recognitionRef.current = null;
      setListening(false);
      speakTokenRef.current += 1;
      stopAudio();
      if (typeof window !== "undefined" && "speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
      setSpeakingSeq(null);
    };
  }, [chat.id]);

  const stopSpeaking = () => {
    speakTokenRef.current += 1;
    stopAudio();
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
    setSpeakingSeq(null);
  };

  const speakBrowser = (clean: string, seq: number, token: number) => {
    if (typeof window === "undefined" || !("speechSynthesis" in window)) {
      if (speakTokenRef.current === token) setSpeakingSeq(null);
      alert(t("agent.ttsUnsupported"));
      return;
    }
    window.speechSynthesis.cancel();
    const chunks = splitSpeechChunks(clean);
    const cyr = (clean.match(/[а-яА-ЯіІїЇєЄґҐ]/g) ?? []).length;
    const lat = (clean.match(/[a-zA-Z]/g) ?? []).length;
    const detectedLang = cyr > 0 && (cyr >= lat || cyr / Math.max(1, cyr + lat) >= 0.3) ? "uk" : uiLang;
    const ttsLang = detectedLang === "uk" ? "uk-UA" : "en-US";
    const voice = pickBestVoice(ttsVoices, detectedLang);
    setSpeakingSeq(seq);
    const speakNext = (idx: number) => {
      if (speakTokenRef.current !== token || idx >= chunks.length) {
        if (speakTokenRef.current === token) setSpeakingSeq(null);
        return;
      }
      const utter = new SpeechSynthesisUtterance(chunks[idx]);
      utter.lang = voice?.lang ?? ttsLang;
      if (voice) utter.voice = voice;
      utter.onend = () => speakNext(idx + 1);
      utter.onerror = () => {
        if (speakTokenRef.current === token) setSpeakingSeq(null);
      };
      window.speechSynthesis.speak(utter);
    };
    speakNext(0);
  };

  const speakMessage = async (rawText: string, seq: number) => {
    const clean = stripMarkdownForSpeech(rawText);
    if (!clean) return;
    const token = ++speakTokenRef.current;
    stopAudio();
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
    if (googleTtsAvailable) {
      setSpeakingSeq(seq);
      try {
        const blob = await agentChatsApi.ttsAudio(clean.slice(0, 4000), uiLang);
        if (speakTokenRef.current !== token) return;
        const url = URL.createObjectURL(blob);
        const audio = new Audio(url);
        audioUrlRef.current = url;
        audioRef.current = audio;
        audio.onended = () => {
          if (speakTokenRef.current === token) {
            stopAudio();
            setSpeakingSeq(null);
          }
        };
        audio.onerror = () => {
          if (speakTokenRef.current === token) {
            stopAudio();
            setSpeakingSeq(null);
          }
        };
        await audio.play();
        return;
      } catch {
        if (speakTokenRef.current !== token) return;
        stopAudio();
      }
    }
    speakBrowser(clean, seq, token);
  };

  const toggleAutoSpeak = () => {
    if (!autoSpeak && !googleTtsAvailable && (typeof window === "undefined" || !("speechSynthesis" in window))) {
      alert(t("agent.ttsUnsupported"));
      return;
    }
    const next = !autoSpeak;
    localStorage.setItem(AUTO_SPEAK_KEY, next ? "1" : "0");
    if (!next) stopSpeaking();
    setAutoSpeak(next);
  };

  useEffect(() => {
    if (!autoSpeak) {
      lastSpokenTurnSeqRef.current = null;
      return;
    }
    const maxSeq = events.length ? events[events.length - 1].seq : 0;
    if (lastSpokenTurnSeqRef.current === null) {
      lastSpokenTurnSeqRef.current = maxSeq;
      return;
    }
    let latestResultIdx = -1;
    for (let i = events.length - 1; i >= 0; i--) {
      const ev = events[i];
      if (ev.seq <= lastSpokenTurnSeqRef.current) break;
      if (ev.type === "result") {
        latestResultIdx = i;
        break;
      }
    }
    if (latestResultIdx === -1) return;
    lastSpokenTurnSeqRef.current = events[latestResultIdx].seq;
    // Speak only the final assistant text of the completed turn (skipping intermediate
    // pre-tool chatter and ignoring non-text turns).
    for (let i = latestResultIdx - 1; i >= 0; i--) {
      const ev = events[i];
      if (ev.type === "user" || ev.type === "result") break;
      if (ev.type === "text") {
        speakMessage(ev.text, ev.seq);
        break;
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [events, autoSpeak]);

  const toggleVoice = () => {
    if (listening) {
      recognitionRef.current?.stop();
      return;
    }
    const Ctor = getSpeechRecognitionCtor();
    if (!Ctor) {
      alert(t("agent.voiceUnsupported"));
      return;
    }
    const rec = new Ctor();
    rec.lang = uiLang === "uk" ? "uk-UA" : "en-US";
    rec.continuous = true;
    rec.interimResults = true;
    voiceBaseRef.current = draft;
    rec.onresult = (e) => {
      let spoken = "";
      for (let i = 0; i < e.results.length; i++) {
        spoken += e.results[i][0].transcript;
      }
      const trimmed = spoken.trimStart();
      const base = voiceBaseRef.current;
      const sep = base && !/\s$/.test(base) && trimmed ? " " : "";
      setDraft(base + sep + trimmed);
    };
    rec.onerror = (e) => {
      if (e.error === "not-allowed" || e.error === "service-not-allowed") {
        alert(t("agent.voiceBlocked"));
      } else if (e.error !== "aborted" && e.error !== "no-speech") {
        alert(t("agent.voiceError", { error: e.error }));
      }
    };
    rec.onend = () => {
      recognitionRef.current = null;
      setListening(false);
    };
    try {
      rec.start();
      recognitionRef.current = rec;
      setListening(true);
    } catch (err) {
      recognitionRef.current = null;
      setListening(false);
      alert(t("agent.voiceError", { error: err instanceof Error ? err.message : String(err) }));
    }
  };

  const send = async () => {
    if (recognitionRef.current) {
      recognitionRef.current.stop();
      recognitionRef.current = null;
      setListening(false);
    }
    const text = draft.trim();
    if ((!text && !attachments.length && !fileAttachments.length && !refs.length && !boardRefs.length && !sceneView) || sending || isFrozen) return;
    setSending(true);
    try {
      const images = attachments.map(({ media_type, data }) => ({ media_type, data }));
      const hasDockContext = Boolean(dock || refs.length || boardRefs.length || sceneView);
      let body = text;
      if (hasDockContext) {
        body = [dock ? dock.origin() : "", describeRefs(refs), describeBoardRefs(boardRefs), describeSceneView(sceneView), text]
          .filter(Boolean)
          .join("\n\n");
        // A cell's or board image's picture goes along so the agent sees it
        // without a tool call; one that fails to load still leaves its id in text.
        if (chat.accepts_images && sceneView) {
          const mime = sceneView.image.type || "image/png";
          const ext = mime === "image/jpeg" ? "jpg" : "png";
          const { media_type, data } = await readAttachment(new File([sceneView.image], `scene-view.${ext}`, { type: mime }));
          images.push({ media_type, data });
        }
        if (chat.accepts_images) {
          for (const r of refs) {
            if (!r.previewUrl) continue;
            try {
              const resp = await fetch(r.previewUrl);
              if (!resp.ok) continue;
              const blob = await resp.blob();
              const { media_type, data } = await readAttachment(new File([blob], "cell", { type: blob.type || "image/png" }));
              images.push({ media_type, data });
            } catch (err) {
              console.warn("Could not attach cell preview", err);
            }
          }
          for (const br of boardRefs) {
            if (!br.previewUrl) continue;
            try {
              const resp = await fetch(br.previewUrl);
              if (!resp.ok) continue;
              const blob = await resp.blob();
              const { media_type, data } = await readAttachment(new File([blob], "board-item", { type: blob.type || "image/png" }));
              images.push({ media_type, data });
            } catch (err) {
              console.warn("Could not attach board preview", err);
            }
          }
        }
      }
      body = withPictureNotes(body, attachments.flatMap((a) => a.note ?? []));
      if (fileAttachments.length) setUploadFraction(0);
      await agentChatsApi.send(
        chat.id,
        body,
        images,
        fileAttachments.map(({ name, data }) => ({ name, data })),
        fileAttachments.length ? setUploadFraction : undefined,
      );
      setDraft("");
      setAttachments([]);
      setFileAttachments([]);
      stuckToBottom.current = true;
      followBottom();
      if (dock) {
        dock.onSent();
      } else if (projectChatProjectId) {
        const st = useAgentDock.getState();
        st.clearRefs(projectChatProjectId);
        st.clearBoardRefs(projectChatProjectId);
        if (st.sceneView) st.setSceneView(null);
      }
      onChanged();
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
      setUploadFraction(null);
    }
  };

  const compact = async () => {
    if (sending || running) return;
    if (!confirm(t("agent.confirmCompact"))) return;
    setSending(true);
    try {
      await agentChatsApi.send(chat.id, "/compact", []);
      onChanged();
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  // Our own compact: a new chat carrying a text digest; this one is marked.
  const trim = async () => {
    if (sending || running) return;
    if (!confirm(t("agent.confirmTrim"))) return;
    setSending(true);
    try {
      const next = await agentChatsApi.send(chat.id, "/trim", []);
      onChanged();
      if (onOpenChat) onOpenChat(next.id);
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const openTransfer = () => {
    const curId = chat.provider ?? "claude";
    const def = eligibleProviders.find((p) => p.id !== curId) ?? eligibleProviders[0];
    if (!def) return;
    setTransferProvider(def.id);
    setTransferModel(def.default);
    setTransferAutoStart(status === "error");
    setTransferOpen((v) => !v);
  };

  const doTransfer = async () => {
    if (sending || !transferProvider) return;
    setSending(true);
    try {
      const next = await agentChatsApi.transfer(chat.id, {
        provider: transferProvider,
        model: transferModel || undefined,
        auto_start: transferAutoStart,
      });
      setTransferOpen(false);
      onChanged();
      if (onOpenChat) onOpenChat(next.id);
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const lastResultEvent = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      if (events[i].type === "result") return events[i];
    }
    return null;
  }, [events]);
  const contextTokens = (lastResultEvent as any)?.context_tokens ?? chat.context_tokens;
  const contextWindow = (lastResultEvent as any)?.context_window ?? chat.context_window;
  const compactPct = contextTokens && contextWindow
    ? Math.min(100, Math.round((contextTokens / contextWindow) * 100))
    : 0;
  const compactFillColor = compactPct >= 80 ? "rgba(229, 72, 77, 0.22)" : "rgba(74, 140, 247, 0.18)";
  const compactStyle = compactPct > 0
    ? { background: `linear-gradient(to right, ${compactFillColor} ${compactPct}%, var(--bg) ${compactPct}%)` }
    : undefined;

  return (
    <>
      <div className="agent-header">
        <button className="agent-back" onClick={onBack}>
          ←
        </button>
        <span className="agent-header-title">{chat.title || t("agent.untitled")}</span>
        <span className={cx("agent-status-dot", `agent-status-${status}`)} />
        <span className="node-cell-hint">
          {statusLabel(t, status)}
          {status === "error" && autoResume && quotaResetAt != null && quotaResetAt * 1000 > Date.now() && (
            <> · ↻ {formatResetClock(quotaResetAt)}</>
          )}
        </span>
        {chat.pc && (
          <span className="node-cell-hint" title={`${chat.pc.name}: ${chat.pc.folder}`}>
            · {chat.pc.name} 📁 {chat.pc.folder.split(/[\\/]/).pop()}
          </span>
        )}
        {!connected && <span className="node-cell-hint">· {t("agent.reconnecting")}</span>}
        {dock && !isFrozen && chat.origin !== "agent" && (
          <label
            className={cx("agent-auto-resume-toggle", autoResume && "active")}
            style={{ marginLeft: "auto" }}
            title={t("agent.autoResume.hint")}
          >
            <input
              type="checkbox"
              checked={autoResume}
              onChange={(ev) => void toggleAutoResume(ev.target.checked)}
            />
            <span>↻ {t("agent.autoResume.short")}</span>
          </label>
        )}
        {!dock && <span className="agent-header-controls">
        <span title={provider?.label}>
          <AgentProviderIcon provider={chat.provider} />
        </span>
        {chat.permission_modes && chat.origin !== "agent" && provider && (
          <select
            className="agent-model"
            value={chat.permission_mode}
            title={provider.id === "codex" && chat.permission_mode === "auto" ? t("agent.modeHint.codexAuto") : MODE_HINTS[chat.permission_mode ?? ""] ? t(MODE_HINTS[chat.permission_mode ?? ""]) : undefined}
            onChange={async (e) => {
              const mode = e.target.value;
              if (chat.kind !== "project") localStorage.setItem(lastModeKey(chat.provider ?? "claude", chat.kind), mode);
              await agentChatsApi.setPermissionMode(chat.id, mode);
              onChanged();
            }}
          >
            {chat.permission_modes.map((m) => (
              <option key={m} value={m}>
                {provider.id === "codex" && m === "auto" ? t("agent.mode.codexAuto") : MODE_LABELS[m] ? t(MODE_LABELS[m]) : m}
              </option>
            ))}
          </select>
        )}
        {provider && (() => {
          // The runner already maps a legacy id to what the chat runs on.
          const effectiveRequestedModel = chat.requested_model;
          const selectedModel = provider.models.find((m) => m.id === effectiveRequestedModel);
          const hasOrchestrator =
            Boolean(selectedModel?.orchestrator) ||
            Boolean(provider.orchestrator_models?.includes(effectiveRequestedModel));
          const modelEfforts = selectedModel?.efforts ?? provider.efforts;
          const latestIds = new Set(latestModels(provider.models).map((m) => m.id));
          const visibleModels = provider.models.filter((m) =>
            latestIds.has(m.id) || m.id === effectiveRequestedModel,
          );
          const visibleIds = new Set(visibleModels.map((m) => m.id));
          const legacyModels = provider.models.filter((m) => !visibleIds.has(m.id));
          const showLegacyModels = legacyModelsChatId === chat.id;
          const modelTitle = chat.model ? t("agent.lastRanOn", { model: chat.model }) : t("agent.modelHint");
          const selectModel = async (model: string) => {
            localStorage.setItem(lastModelKey(chat.provider ?? "claude"), model);
            await agentChatsApi.setModel(chat.id, model);
            const targetModel = provider.models.find((m) => m.id === model);
            const targetEfforts = targetModel?.efforts ?? provider.efforts;
            if (chat.effort && targetEfforts.length > 0 && !targetEfforts.includes(chat.effort)) {
              const newEffort = targetEfforts.includes("medium") ? "medium" : targetEfforts[0];
              localStorage.setItem(lastEffortKey(chat.provider ?? "claude"), newEffort);
              await agentChatsApi.setEffort(chat.id, newEffort);
            }
            onChanged();
          };
          const modelOption = (model: AgentModel) => {
            const { id, label } = model;
            const family = modelRank(model)?.family;
            const hint = family ? FAMILY_HINTS[family] : undefined;
            return (
              <button
                key={id}
                type="button"
                className="agent-model-option"
                aria-pressed={id === effectiveRequestedModel}
                onClick={(event) => {
                  const picker = event.currentTarget.closest("details");
                  picker?.querySelector("summary")?.focus();
                  if (picker) picker.open = false;
                  if (id !== effectiveRequestedModel) void selectModel(id);
                }}
              >
                <span>{label}</span>
                {hint && <small>{t(hint)}</small>}
              </button>
            );
          };
          const renderModelList = (list: AgentModel[]) => {
            if (!list.some((m) => modelLimitGroup(provider.id, m))) {
              return list.map(modelOption);
            }
            const grouped = new Map<string, AgentModel[]>();
            for (const m of list) {
              const g = modelLimitGroup(provider.id, m) ?? "";
              const bucket = grouped.get(g);
              if (bucket) bucket.push(m);
              else grouped.set(g, [m]);
            }
            return Array.from(grouped.entries()).map(([groupName, items]) => (
              <div key={groupName} className="agent-model-group">
                {groupName && (
                  <div className="agent-model-group-header">
                    {LIMIT_GROUP_LABELS[groupName] ? t(LIMIT_GROUP_LABELS[groupName]) : groupName}
                  </div>
                )}
                {items.map(modelOption)}
              </div>
            ));
          };
          return (
            <>
              {modelEfforts.length > 0 && !(hasOrchestrator && chat.orchestrator_mode) && (
                <select
                  className="agent-model"
                  value={chat.effort ?? ""}
                  title={t("agent.effortHint")}
                  onChange={async (e) => {
                    const effort = e.target.value;
                    localStorage.setItem(lastEffortKey(chat.provider ?? "claude"), effort);
                    await agentChatsApi.setEffort(chat.id, effort);
                    onChanged();
                  }}
                >
                  <option value="">{t("agent.effort.default")}</option>
                  {modelEfforts.map((level) => (
                    <option key={level} value={level}>
                      {EFFORT_LABELS[level] ?? level}
                    </option>
                  ))}
                </select>
              )}
              {hasOrchestrator && (
                <button
                  className={cx("agent-done-toggle", chat.orchestrator_mode && "active")}
                  title={t("agent.orchestratorHint")}
                  onClick={async () => {
                    const on = !chat.orchestrator_mode;
                    localStorage.setItem(lastOrchestratorKey(chat.provider ?? "agy"), on ? "1" : "0");
                    await agentChatsApi.setOrchestratorMode(chat.id, on);
                    onChanged();
                  }}
                >
                  🧭 {t("agent.orchestrator")}
                </button>
              )}
              {provider.fast_models.length > 0 && (
                <button
                  className={cx("agent-done-toggle", chat.fast_mode && "active")}
                  disabled={!provider.fast_models.includes(chat.requested_model)}
                  title={provider.fast_models.includes(chat.requested_model) ? t(provider.id === "codex" ? "agent.fastHintCodex" : "agent.fastHint") : t("agent.fastOnlyOn", { models: provider.fast_models.map((id) => provider.models.find((m) => m.id === id)?.label ?? id).join(", ") })}
                  onClick={async () => {
                    const on = !chat.fast_mode;
                    localStorage.setItem(lastFastKey(chat.provider ?? "claude"), on ? "1" : "0");
                    await agentChatsApi.setFastMode(chat.id, on);
                    onChanged();
                  }}
                >
                  ⚡ {t("agent.fast")}
                </button>
              )}
              {provider.models.length > 0 && (
                <details
                  key={chat.id}
                  className="agent-model agent-model-picker"
                  onBlur={(event) => {
                    if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
                  }}
                  onKeyDown={(event) => {
                    if (event.key === "Escape" && event.currentTarget.open) {
                      event.stopPropagation();
                      event.currentTarget.querySelector("summary")?.focus();
                      event.currentTarget.open = false;
                    }
                  }}
                >
                  <summary title={modelTitle}>{selectedModel?.label ?? effectiveRequestedModel ?? provider.default}</summary>
                  <div className="agent-model-options">
                    {!selectedModel && effectiveRequestedModel && modelOption({ id: effectiveRequestedModel, label: effectiveRequestedModel })}
                    {renderModelList(visibleModels)}
                    {legacyModels.length > 0 && (
                      <button
                        type="button"
                        className="agent-model-option"
                        aria-expanded={showLegacyModels}
                        onClick={() => setLegacyModelsChatId(showLegacyModels ? null : chat.id)}
                      >
                        {t(showLegacyModels ? "agent.hideLegacyModels" : "agent.showLegacyModels")}
                      </button>
                    )}
                    {showLegacyModels && renderModelList(legacyModels)}
                  </div>
                </details>
              )}
            </>
          );
        })()}
        {!isFrozen && chat.origin !== "agent" && (
          <label
            className={cx("agent-auto-resume-toggle", autoResume && "active")}
            title={t("agent.autoResume.hint")}
          >
            <input
              type="checkbox"
              checked={autoResume}
              onChange={(ev) => void toggleAutoResume(ev.target.checked)}
            />
            <span>↻ {t("agent.autoResume.short")}</span>
          </label>
        )}
        <button
          className={cx("agent-done-toggle", chat.done && "active")}
          title={chat.done ? t("agent.undone") : t("agent.markDone")}
          onClick={() => onSetDone(!chat.done)}
        >
          ✓ {t("agent.done")}
        </button>
        </span>}
      </div>
      <div
        className="agent-transcript"
        ref={boxRef}
        onScroll={handleTranscriptScroll}
        // Pictures load after their message is placed and push the bottom down.
        onLoadCapture={followBottom}
      >
        <div className="agent-transcript-content" ref={contentRef}>
        {events.map((e) => {
          switch (e.type) {
            case "user": {
              const origin = effectiveUserOrigin(e, chat, firstUserSeq);
              if (origin === "agent") {
                return (
                  <div key={e.seq} className="agent-msg agent-msg-report">
                    <div className="agent-meta">🤖 {t("agent.reportFromAgent")}</div>
                    {renderTextWithNodeLinks(e.text)}
                  </div>
                );
              }
              if (origin === "other_agent") {
                return (
                  <div key={e.seq} className="agent-msg agent-msg-other-agent">
                    <div className="agent-meta">
                      🤖 {t("agent.fromOtherAgent")}
                      {e.from_chat_title ? ` · ${e.from_chat_title}` : ""}
                    </div>
                    {renderTextWithNodeLinks(e.text)}
                  </div>
                );
              }
              if (origin === "handoff") {
                return (
                  <details key={e.seq} className="agent-msg agent-msg-handoff" open={false}>
                    <summary className="agent-handoff-summary">
                      🔄 {t("agent.handoff.fromCard", { source: chat.handoff_from?.target_label || chat.handoff_from?.target || "previous chat" })}
                    </summary>
                    <pre className="agent-handoff-body">{e.text}</pre>
                  </details>
                );
              }
              if (origin === "system") {
                return (
                  <div key={e.seq} className="agent-msg agent-msg-system">
                    <div className="agent-meta">⚙️ {t("agent.systemMessage")}</div>
                    {renderTextWithNodeLinks(e.text)}
                  </div>
                );
              }
              const { text: own, notes } = splitPictureNotes(e.text);
              return (
                <div key={e.seq} className="agent-msg agent-msg-user">
                  {e.images && e.images.length > 0 && (
                    <ChatImages chatId={chat.id} images={e.images} onQuote={quoteMedia} onMarkup={onMarkup} onAttachToChat={onAttachToChat} />
                  )}
                  {e.files?.map((f, i) => (
                    <div key={i} className="agent-file-chip">📎 {f.name} · {formatSize(f.size)}</div>
                  ))}
                  {renderTextWithNodeLinks(own)}
                  {notes.map((n, i) => (
                    <details key={i} className="agent-picture-note">
                      <summary>🖥 {t("agent.pictureNote")}</summary>
                      {n}
                    </details>
                  ))}
                </div>
              );
            }
            case "media":
              return (
                <div key={e.seq} className="agent-msg agent-msg-assistant">
                  <ChatMedia
                    large
                    caption={e.caption}
                    onQuote={quoteMedia}
                    onMarkup={onMarkup}
                    onAttachToChat={onAttachToChat}
                    items={[{
                      id: e.asset_id, assetId: e.asset_id, name: e.name, mimeType: e.mime_type,
                      url: agentChatsApi.assetMediaUrl(e.asset_id),
                      previewUrl: e.mime_type.startsWith("image/") ? agentChatsApi.assetMediaUrl(e.asset_id, "fit") : undefined,
                      downloadUrl: agentChatsApi.assetMediaUrl(e.asset_id, "file", true),
                    }]}
                  />
                </div>
              );
            case "image":
              return (
                <div key={e.seq} className="agent-msg agent-msg-assistant">
                  <ChatImages chatId={chat.id} images={e.images} generated onQuote={quoteMedia} onMarkup={onMarkup} onAttachToChat={onAttachToChat} />
                </div>
              );
            case "text":
              if (e.origin === "system") {
                return (
                  <div key={e.seq} className="agent-msg agent-msg-system">
                    <div className="agent-meta">⚙️ {t("agent.systemMessage")}</div>
                    {renderTextWithNodeLinks(e.text)}
                  </div>
                );
              }
              return (
                <div key={e.seq} className="agent-msg agent-msg-assistant">
                  <ChatMarkdown text={e.text} isNodeId={isNodeId} />
                  <div className="agent-msg-actions">
                    <button
                      type="button"
                      className="agent-msg-action"
                      title={t(speakingSeq === e.seq ? "agent.ttsStop" : "agent.ttsSpeak")}
                      onClick={() => (speakingSeq === e.seq ? stopSpeaking() : speakMessage(e.text, e.seq))}
                    >
                      {speakingSeq === e.seq ? "⏹" : "🔊"}
                    </button>
                    <button
                      type="button"
                      className="agent-msg-action"
                      title={t("agent.quoteMessageTitle")}
                      onClick={() => quoteText(e.text)}
                    >
                      ↩ {t("agent.quote")}
                    </button>
                  </div>
                </div>
              );
            case "tool_use": {
              const result = results.get(e.id);
              return (
                <details key={e.seq} className={cx("agent-tool", result?.is_error && "error")}>
                  <summary>
                    {result ? (result.is_error ? "✗" : "✓") : "…"} {e.name.replace(/^mcp__orchestrator__/, "")}
                  </summary>
                  <pre>{e.input}</pre>
                  {result && <pre className="agent-tool-result">{result.content}</pre>}
                </details>
              );
            }
            case "result":
              return (
                <div key={e.seq} className="agent-meta">
                  {e.duration_ms != null && `${(e.duration_ms / 1000).toFixed(1)}s`}
                  {e.cost_usd != null && ` · $${e.cost_usd.toFixed(3)}`}
                </div>
              );
            case "night":
              return (
                <div key={e.seq} className="agent-msg agent-msg-night">
                  🌙 {e.text}
                </div>
              );
            case "error": {
              const showQuotaToggle = !isFrozen && chat.origin !== "agent" && e.seq === lastErrorSeq && quotaResetAt != null;
              const isPast = quotaResetAt != null && quotaResetAt * 1000 <= Date.now();
              return (
                <div key={e.seq} className="agent-msg agent-msg-error">
                  {e.text}
                  {showQuotaToggle && quotaResetAt != null && (
                    <label className="agent-quota-resume-row">
                      <input
                        type="checkbox"
                        checked={autoResume}
                        onChange={(ev) => void toggleAutoResume(ev.target.checked)}
                      />
                      <span>
                        {isPast
                          ? t(autoResume ? "agent.autoResume.resumingNow" : "agent.autoResume.readyNow")
                          : t(autoResume ? "agent.autoResume.scheduled" : "agent.autoResume.afterReset", {
                              time: formatResetClock(quotaResetAt),
                              until: untilText(t, quotaResetAt),
                            })}
                      </span>
                    </label>
                  )}
                </div>
              );
            }
            case "permission_request": {
              const decision = decisionsBySeq.get(e.seq);
              const { summary, detail } = describeRequest(e.input, e.description);
              return (
                <div key={e.seq} className={cx("agent-permission", !decision && "pending")}>
                  <div className="node-cell-hint">{t("agent.permission.asks", { tool: e.tool })}</div>
                  {summary && <strong>{summary}</strong>}
                  <details open={!summary}>
                    <summary>{t("agent.permission.details")}</summary>
                    <pre>{detail}</pre>
                  </details>
                  {decision ? (
                    <div className="agent-meta">{DECIDED[decision] ? t(DECIDED[decision]) : decision}</div>
                  ) : (
                    <div className="agent-permission-actions">
                      <button disabled={e.allowed_decisions && !e.allowed_decisions.includes("allow")} className="primary" onClick={() => decide(e.request_id, "allow")}>
                        {t("agent.permission.allow")}
                      </button>
                      {(!e.allowed_decisions || e.allowed_decisions.includes("allow_session")) && <button onClick={() => decide(e.request_id, "allow_session")} title={t("agent.permission.allowSessionHint")}>
                        {t("agent.permission.allowSession")}
                      </button>}
                      <button className="agent-stop" onClick={() => decide(e.request_id, "deny")}>
                        {t("agent.permission.deny")}
                      </button>
                    </div>
                  )}
                </div>
              );
            }
            case "permission_decision":
              return null;
            case "ask_user_question": {
              const resolved = questionAnswersBySeq.get(e.seq);
              return (
                <div key={e.seq} className={cx("agent-permission", "agent-question-card", !resolved && "pending")}>
                  <strong>{t("agent.permission.asks", { tool: "AskUserQuestion" })}</strong>
                  {resolved === "cancelled" ? (
                    <div className="agent-meta">{t("agent.question.cancelled")}</div>
                  ) : resolved ? (
                    <div className="agent-meta">
                      {t("agent.question.answered")}
                      {Object.entries(resolved).map(([q, a]) => (
                        <div key={q}>
                          — {q}: {a}
                        </div>
                      ))}
                    </div>
                  ) : (
                    <AskUserQuestionCard input={e.input} t={t} onSubmit={(answers) => answerQuestion(e.request_id, answers)} />
                  )}
                </div>
              );
            }
            case "ask_user_answer":
              return null;
            case "model":
              return (
                <div key={e.seq} className="agent-meta">
                  {t("agent.modelSwitched", { model: provider?.models.find((m) => m.id === e.model)?.label ?? e.model })}
                </div>
              );
            case "mode":
              return (
                <div key={e.seq} className="agent-meta">
                  {t("agent.modeSwitched", { mode: MODE_LABELS[e.mode] ? t(MODE_LABELS[e.mode]) : e.mode })}
                </div>
              );
            case "desktop_stale":
              return (
                <div key={e.seq} className="agent-meta">
                  ⚠️ {t("agent.desktopStale")}
                </div>
              );
            case "status":
              return e.status === "stopped" ? (
                <div key={e.seq} className="agent-meta">
                  {t("agent.status.stopped")}
                </div>
              ) : null;
            case "handoff_request": {
              const decision = handoffDecisions.get(e.request_id) || (chat.pending_handoff?.request_id === e.request_id ? null : (e.expires_at && e.expires_at < Date.now() / 1000 ? "timeout" : null));
              const isScarce = Boolean(e.scarce || (chat.pending_handoff?.request_id === e.request_id && chat.pending_handoff?.scarce));
              return (
                <div key={e.seq} className={cx("agent-permission", !decision && "pending")}>
                  <div>
                    <strong>🔄 {t("agent.handoff.asks", { target: e.target_label || e.target })}</strong>
                    {e.reason && <span className="node-cell-hint"> — {e.reason}</span>}
                  </div>
                  {isScarce && (
                    <div className="agent-handoff-scarce-notice">
                      ⚠️ {renderScarceNotice(t, e)}
                    </div>
                  )}
                  <pre>{e.task_preview || e.task}</pre>
                  {decision ? (
                    <div className="agent-meta">{HANDOFF_DECIDED[decision] ? t(HANDOFF_DECIDED[decision]) : decision}</div>
                  ) : isScarce ? (
                    <div className="agent-permission-actions">
                      <button className="primary" onClick={() => handleHandoffDecision(e.request_id, "allow_once")}>
                        {t("agent.handoff.yes")}
                      </button>
                      <button className="agent-stop" onClick={() => handleHandoffDecision(e.request_id, "deny_once")}>
                        {t("agent.handoff.no")}
                      </button>
                      {e.expires_at && <HandoffCountdown expiresAt={e.expires_at} />}
                    </div>
                  ) : (
                    <div className="agent-permission-actions">
                      <button className="primary" onClick={() => handleHandoffDecision(e.request_id, "allow_once")}>
                        {t("agent.handoff.allowOnce")}
                      </button>
                      <button onClick={() => handleHandoffDecision(e.request_id, "allow_always")}>
                        {t("agent.handoff.allowAlways")}
                      </button>
                      <button className="agent-stop" onClick={() => handleHandoffDecision(e.request_id, "deny_once")}>
                        {t("agent.handoff.denyOnce")}
                      </button>
                      <button className="agent-stop" onClick={() => handleHandoffDecision(e.request_id, "deny_always")}>
                        {t("agent.handoff.denyAlways")}
                      </button>
                      {e.expires_at && <HandoffCountdown expiresAt={e.expires_at} />}
                    </div>
                  )}
                </div>
              );
            }
            case "handoff_declined":
              return (
                <div key={e.seq} className="agent-msg agent-msg-error">
                  🚫 {t("agent.handoff.declined", { target: e.target_label || e.target })}{e.timeout ? ` (${t("agent.handoff.decided.timeout")})` : ""}
                </div>
              );
            case "handoff_out":
              return null;
            default:
              return null;
          }
        })}
        {status === "running" && <div className="agent-meta">{t("agent.working")}</div>}
        </div>
      </div>
      {!!chat.queue?.length && (
        <div className="agent-queue">
          {chat.queue.map((q) => (
            <div key={q.id} className="agent-queue-item">
              <span className="agent-queue-text">{q.text || (q.files.length ? "📎" : "🖼")}</span>
              <button title={t("agent.queueNowHint")} onClick={() => agentChatsApi.queueNow(chat.id, q.id).then(onChanged, (err) => alert(err instanceof Error ? err.message : String(err)))}>
                {t("agent.queueNow")}
              </button>
              <button title={t("agent.queueRemove")} onClick={() => agentChatsApi.queueRemove(chat.id, q.id).then(onChanged)}>
                ✕
              </button>
            </div>
          ))}
        </div>
      )}
      {chat.trimmed_to && (
        <div className="agent-handoff-frozen-banner">
          <span>🗜 {t("agent.trimmedBanner")}</span>
          {onOpenChat && (
            <button className="primary" onClick={() => onOpenChat(chat.trimmed_to!.chat_id)}>
              {t("agent.handoff.open")}
            </button>
          )}
        </div>
      )}
      {chat.transferred_to && (
        <div className="agent-handoff-frozen-banner">
          <span>
            ↪ {t("agent.transferredBanner", { target: chat.transferred_to.target_label || `${chat.transferred_to.provider}:${chat.transferred_to.model}` })}
          </span>
          {onOpenChat && (
            <button className="primary" onClick={() => onOpenChat(chat.transferred_to!.chat_id)}>
              {t("agent.handoff.open")}
            </button>
          )}
        </div>
      )}
      {chat.handed_off_to && (
        <div className="agent-handoff-frozen-banner">
          <span>
            🔒 {t("agent.handoff.frozenBanner", { target: chat.handed_off_to.target_label || chat.handed_off_to.target })}
          </span>
          {onOpenChat && (
            <button className="primary" onClick={() => onOpenChat(chat.handed_off_to!.chat_id)}>
              {t("agent.handoff.open")}
            </button>
          )}
        </div>
      )}
      {attachments.length > 0 && (
        <div className="agent-images agent-attachments">
          {attachments.map((a, i) => (
            <span key={i} className="agent-attachment">
              <img src={a.preview} alt="" title={t("markup.draw")} onClick={() => setMarkupIndex(i)} />
              <button
                title={t("agent.removeImage")}
                onClick={() => setAttachments((list) => list.filter((_, j) => j !== i))}
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      {markupIndex !== null && attachments[markupIndex] && (
        <ImageMarkup
          url={attachments[markupIndex].preview}
          onDone={async (file) => {
            const drawn = await readAttachment(file);
            setAttachments((list) => list.map((a, i) => (i === markupIndex ? { ...drawn, note: a.note } : a)));
          }}
          onClose={() => setMarkupIndex(null)}
        />
      )}
      {(uploadFraction !== null || readingFiles > 0) && (
        <div className="agent-upload">
          <progress max={1} value={uploadFraction ?? undefined} />
          <span>
            {uploadFraction !== null
              ? t("agent.upload.sending", { pct: Math.round(uploadFraction * 100) })
              : t("agent.upload.reading")}
          </span>
        </div>
      )}
      {fileAttachments.length > 0 && (
        <div className="agent-images agent-attachments">
          {fileAttachments.map((f, i) => (
            <span key={i} className="agent-attachment agent-file-chip">
              📎 {f.name} · {formatSize(f.size)}
              <button
                title={t("agent.removeImage")}
                onClick={() => setFileAttachments((list) => list.filter((_, j) => j !== i))}
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      {sceneView && (
        <div className="agent-dock-refs">
          <span className="agent-dock-ref">
            <span className="agent-dock-ref-label">
              🧊 {sceneView.sceneName}
              {sceneView.objects.length ? ` · ${sceneView.objects.length}` : ""}
            </span>
            <button
              title={t("agent.removeImage")}
              onClick={() => (dock ? dock.onRemoveSceneView() : useAgentDock.getState().setSceneView(null))}
            >
              ✕
            </button>
          </span>
        </div>
      )}
      {refs.length > 0 && (
        <div className="agent-dock-refs">
          {refs.map((r) => (
            <span key={r.nodeId} className="agent-dock-ref">
              {r.previewUrl ? <img src={r.previewUrl} alt="" /> : <span>🔗</span>}
              <span className="agent-dock-ref-label">{r.label}</span>
              <button
                title={t("agent.removeImage")}
                disabled={sending}
                onClick={() =>
                  dock ? dock.onRemoveRef(r.nodeId) : projectChatProjectId && useAgentDock.getState().removeRef(projectChatProjectId, r.nodeId)
                }
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      {boardRefs.length > 0 && (
        <div className="agent-dock-refs">
          {boardRefs.map((r) => (
            <span key={r.itemId} className="agent-dock-ref">
              {r.previewUrl ? <img src={r.previewUrl} alt="" /> : <span>{BOARD_REF_ICON[r.kind] ?? "📌"}</span>}
              <span className="agent-dock-ref-label">{r.label}</span>
              <button
                title={t("agent.removeImage")}
                disabled={sending}
                onClick={() =>
                  dock
                    ? dock.onRemoveBoardRef(r.itemId)
                    : projectChatProjectId && useAgentDock.getState().removeBoardRef(projectChatProjectId, r.itemId)
                }
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      {!dock && pickerOpen && projectChatProjectId && (
        <AgentReferencePicker projectId={projectChatProjectId} onClose={() => setPickerOpen(false)} />
      )}
      {transferOpen && eligibleProviders.length > 0 && (
        <div className="agent-transfer-panel" style={{ padding: "8px 12px", borderTop: "1px solid var(--border)", display: "flex", flexDirection: "column", gap: 8, background: "var(--bg-elevated, var(--bg))" }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <strong style={{ fontSize: 13 }}>↪ {t("agent.transferTitle")}</strong>
            <button type="button" onClick={() => setTransferOpen(false)} aria-label="Close">✕</button>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            <select
              value={transferProvider}
              onChange={(e) => {
                const pid = e.target.value as AgentProviderId;
                setTransferProvider(pid);
                const p = eligibleProviders.find((x) => x.id === pid);
                setTransferModel(p?.default ?? "");
              }}
            >
              {eligibleProviders.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
            <select
              value={transferModel}
              onChange={(e) => setTransferModel(e.target.value)}
            >
              {(eligibleProviders.find((p) => p.id === transferProvider)?.models ?? []).map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
          </div>
          <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={transferAutoStart}
              onChange={(e) => setTransferAutoStart(e.target.checked)}
            />
            <span>{t("agent.transferAutoStart")}</span>
          </label>
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <button type="button" onClick={() => setTransferOpen(false)} disabled={sending}>
              {t("common.cancel")}
            </button>
            <button type="button" className="primary" onClick={doTransfer} disabled={sending || !transferProvider}>
              ↪ {t("agent.transferStart")}
            </button>
          </div>
        </div>
      )}
      {!isFrozen && !draft && !running && suggestion && (
        <div className="agent-suggestion-bar">
          <button
            type="button"
            className="agent-suggestion-chip"
            title={t("agent.suggestionAccept")}
            onClick={() => {
              setDraft(suggestion);
              textareaRef.current?.focus();
            }}
          >
            <span className="agent-suggestion-text">{suggestion}</span>
            <span className="agent-suggestion-kbd">Tab</span>
          </button>
        </div>
      )}
      <div
        className="agent-input"
        onDragOver={canAttach ? (e) => e.preventDefault() : undefined}
        onDrop={
          canAttach
            ? (e) => {
                e.preventDefault();
                attach(e.dataTransfer.files);
              }
            : undefined
        }
      >
        <div className="agent-input-tools">
        {canAttach && (
          <>
            <button className="agent-attach" title={t(chat.accepts_files ? "agent.attachFiles" : "agent.attach")} disabled={isFrozen || sending} onClick={() => fileRef.current?.click()}>
              📎
            </button>
            <input
              ref={fileRef}
              type="file"
              accept={chat.accepts_files ? undefined : "image/*"}
              multiple
              hidden
              disabled={isFrozen || sending}
              onChange={(e) => {
                attach(Array.from(e.target.files ?? []));
                e.target.value = "";
              }}
            />
          </>
        )}
        {chat.accepts_images && (
          <LiveViewButton
            disabled={isFrozen || sending}
            onAttach={async (file, note) => {
              await attach([file], note);
              textareaRef.current?.focus();
            }}
          />
        )}
        {dock && (
          <button className="agent-attach" title={t("agentDock.pickTitle")} disabled={isFrozen || sending} onClick={dock.onPick}>
            🎯
          </button>
        )}
        {(dock || projectChatProjectId) && (
          <button
            className="agent-attach"
            title={t("agentDock.pickerTitle")}
            aria-label={t("agentDock.pickerTitle")}
            disabled={isFrozen || sending}
            onClick={() => (dock ? dock.onPickOtherProject() : setPickerOpen(true))}
          >
            ↗
          </button>
        )}
        <button
          type="button"
          className={cx("agent-attach", listening && "listening")}
          title={t(listening ? "agent.voiceStop" : "agent.voiceStart")}
          aria-label={t(listening ? "agent.voiceStop" : "agent.voiceStart")}
          aria-pressed={listening}
          disabled={isFrozen || sending}
          onClick={toggleVoice}
        >
          {listening ? "⏹" : "🎤"}
        </button>
        <button
          type="button"
          className={cx("agent-attach", autoSpeak && "speaking")}
          title={t(autoSpeak ? "agent.ttsAutoOn" : "agent.ttsAutoOff")}
          aria-label={t(autoSpeak ? "agent.ttsAutoOn" : "agent.ttsAutoOff")}
          aria-pressed={autoSpeak}
          onClick={toggleAutoSpeak}
        >
          {autoSpeak ? "🔊" : "🔇"}
        </button>
        </div>
        <textarea
          ref={textareaRef}
          value={draft}
          placeholder={isFrozen ? t("agent.handoff.chatFrozen") : !draft && suggestion ? suggestion : t("agent.placeholder")}
          disabled={isFrozen || sending}
          onChange={(e) => setDraft(e.target.value)}
          onPaste={
            canAttach && !isFrozen
              ? (e) => {
                  const files = Array.from(e.clipboardData.files).filter((f) => chat.accepts_files || f.type.startsWith("image/"));
                  if (files.length) {
                    e.preventDefault();
                    attach(files);
                  }
                }
              : undefined
          }
          onKeyDown={(e) => {
            if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !draft && suggestion && !isFrozen) {
              e.preventDefault();
              setDraft(suggestion);
              return;
            }
            if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
              e.preventDefault();
              send();
            }
          }}
          rows={3}
        />
        <div className="agent-input-actions">
          <div className="agent-compact-wrap" ref={compactMenuRef}>
            <button
              type="button"
              className={cx("agent-compact-btn", "agent-compact-toggle", chat.supports_compact && compactPct >= 80 && "hot", compactMenuOpen && "open")}
              style={chat.supports_compact ? compactStyle : undefined}
              title={t("agent.moreActions")}
              aria-label={t("agent.moreActions")}
              aria-expanded={compactMenuOpen}
              onClick={() => setCompactMenuOpen((v) => !v)}
              disabled={isFrozen}
            >
              {chat.supports_compact && <span className="agent-compact-pct">{compactPct}%</span>}
              <span>⋯</span>
            </button>
            <div className={cx("agent-compact-row", compactMenuOpen && "open")}>
              {chat.supports_compact && (
                <button
                  type="button"
                  className={cx("agent-compact-btn", compactPct >= 80 && "hot")}
                  style={compactStyle}
                  title={t("agent.compactHint", {
                    used: formatTokens(contextTokens),
                    total: formatTokens(contextWindow),
                    pct: `${compactPct}%`,
                  })}
                  onClick={() => {
                    setCompactMenuOpen(false);
                    compact();
                  }}
                  disabled={running || sending || isFrozen}
                >
                  <span className="agent-compact-label">{t("agent.compact")}</span>
                  <span className="agent-compact-pct">{compactPct}%</span>
                </button>
              )}
              <button
                type="button"
                className="agent-compact-btn"
                title={t("agent.trimHint")}
                onClick={() => {
                  setCompactMenuOpen(false);
                  trim();
                }}
                disabled={running || sending || isFrozen}
              >
                <span className="agent-compact-label">🗜 {t("agent.trim")}</span>
              </button>
              {eligibleProviders.length > 0 && (
                <button
                  type="button"
                  className="agent-compact-btn"
                  title={t("agent.transferHint")}
                  onClick={() => {
                    setCompactMenuOpen(false);
                    openTransfer();
                  }}
                  disabled={sending || isFrozen}
                >
                  <span className="agent-compact-label">↪ {t("agent.transfer")}</span>
                </button>
              )}
            </div>
          </div>
          {running && (
            <button className="agent-stop" onClick={() => agentChatsApi.stop(chat.id).then(onChanged)}>
              {t("agent.stop")}
            </button>
          )}
          <button className="primary" onClick={send} disabled={(!draft.trim() && !attachments.length && !fileAttachments.length && !refs.length && !boardRefs.length && !sceneView) || sending || isFrozen}>
            {running ? t("agent.queueAdd") : t("agent.send")}
          </button>
        </div>
      </div>
    </>
  );
}
