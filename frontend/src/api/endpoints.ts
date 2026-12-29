import { api, getApiBaseUrl, getApiToken, getWsBaseUrl } from "./client";
import type {
  ComfyLogLine,
  ComfyStatus,
  MeshViewInfo,
  AgentChat,
  AgentChatKind,
  AgentFileUpload,
  AgentImageUpload,
  AgentLimits,
  AgentLogin,
  AgentCliUpdateResult,
  AgentCliVersion,
  AgentProviderId,
  AgentProviderInfo,
  NightStatus,
  Annotation,
  Asset,
  Backend,
  CapabilityModels,
  Board,
  BoardItem,
  BridgeApp,
  BridgeClient,
  BridgeDevice,
  BridgePairRequest,
  BridgeSendResult,
  BoardItemKind,
  Capability,
  CloudBackupConfigUpdate,
  CloudBackupOverview,
  CloudProviderId,
  Dashboard,
  DesignDoc,
  DesignDocRef,
  DesignDocSummary,
  DetectedField,
  DirBrowseResult,
  GridLayout,
  HandoffDecision,
  HandoffProfile,
  HandoffProfiles,
  HandoffRules,
  HandoffTarget,
  IdeaText,
  InputRef,
  Job,
  MacroResolveResult,
  MigrationStatus,
  NodeItem,
  NodeKind,
  NodeTemplate,
  OrphanScanResult,
  PermissionDecision,
  PowerConfigUpdate,
  PowerOverview,
  PowerTestResult,
  Project,
  ProjectCategory,
  ProjectImage,
  StorageInfo,
  Track,
  UnownedAssetScanResult,
  WorkflowAnalysis,
  SceneInfo,
  SceneListing,
  SceneSummary,
  SceneAnimation,
  SceneFrameInfo,
  SceneViewParams,
} from "../types";

export const backendsApi = {
  list: () => api.get<Backend[]>("/api/backends"),
  create: (data: {
    name: string;
    kind: string;
    base_url?: string | null;
    provider?: string | null;
    api_key?: string | null;
    daily_limit?: number | null;
  }) => api.post<Backend>("/api/backends", data),
  update: (id: string, data: Partial<Backend> & { api_key?: string }) => api.patch<Backend>(`/api/backends/${id}`, data),
  remove: (id: string) => api.delete(`/api/backends/${id}`),
};

export const capabilitiesApi = {
  list: (params?: { node_type_slug?: string; backend_id?: string }) => {
    const q = new URLSearchParams(params as Record<string, string>).toString();
    return api.get<Capability[]>(`/api/capabilities${q ? `?${q}` : ""}`);
  },
  create: (data: Partial<Capability>) => api.post<Capability>("/api/capabilities", data),
  update: (id: string, data: Partial<Capability>) => api.patch<Capability>(`/api/capabilities/${id}`, data),
  remove: (id: string) => api.delete(`/api/capabilities/${id}`),
  textFields: (id: string) => api.get<DetectedField[]>(`/api/capabilities/${id}/text-fields`),
  // Writes the literal in this capability's own workflow_json, for ANY
  // detected text field -- including one that's already a param_schema
  // variable (DetectedField.is_variable): that's still what a never-touched
  // cell reads at generation time, see CLAUDE.md's MCP section.
  updateTextField: (id: string, data: { node_id: string; input_key: string; value: string }) =>
    api.patch<Capability>(`/api/capabilities/${id}/text-fields`, data),
  // What an override can pick from (workflow's own model files vs the PC's installed ones)
  models: (id: string) => api.get<CapabilityModels>(`/api/capabilities/${id}/models`),
  // Replaces the whole {workflow file -> file on this PC} map; 422 if a pair crosses family/variant.
  setModelOverrides: (id: string, overrides: Record<string, string>) =>
    api.put<Capability>(`/api/capabilities/${id}/model-overrides`, overrides),
  setPromptLink: (id: string, leaderId: string | null) =>
    api.patch<Capability>(`/api/capabilities/${id}/prompt-link`, { leader_id: leaderId }),
};

export const nodeTemplatesApi = {
  list: () => api.get<NodeTemplate[]>("/api/node-templates"),
  create: (data: Partial<NodeTemplate>) => api.post<NodeTemplate>("/api/node-templates", data),
  // category_override isn't part of NodeTemplate: the read side exposes the
  // *resolved* category (override or derived model family), while this writes
  // the override alone -- null clears it, back to the derived one.
  update: (id: string, data: Partial<NodeTemplate> & { category_override?: string | null }) =>
    api.patch<NodeTemplate>(`/api/node-templates/${id}`, data),
  remove: (id: string) => api.delete(`/api/node-templates/${id}`),
  // Descriptions are addressed by slug, not template id: native node types
  // have no template row but still have a description.
  setDescription: (slug: string, description: string) =>
    api.patch(`/api/node-templates/by-slug/${slug}/description`, { description }),
  resetDescription: (slug: string) => api.delete(`/api/node-templates/by-slug/${slug}/description`),
  getPromptInstruction: (slug: string) =>
    api.get<{ node_type_slug: string; prompt_instruction: string | null }>(`/api/node-templates/by-slug/${slug}/prompt-instruction`),
  setPromptInstruction: (slug: string, prompt_instruction: string | null) =>
    api.patch<{ node_type_slug: string; prompt_instruction: string | null }>(`/api/node-templates/by-slug/${slug}/prompt-instruction`, { prompt_instruction }),
  // list() strips `defaults` from every item (see the route's own docstring
  // -- a "fixed" image/file field can bake megabytes of base64 in there).
  // Fetch one type's defaults here instead, right when something actually
  // needs them -- addressed by slug, same reasoning as description above.
  getDefaults: (slug: string) =>
    api.get<{ node_type_slug: string; defaults: Record<string, unknown> }>(`/api/node-templates/by-slug/${slug}/defaults`),
  // backendId is the ComfyUI this node type is being created for: combo
  // widgets only become enum fields with real options if the analyzer can ask
  // that instance's /object_info, and a custom node present on one backend may
  // be missing on another.
  analyzeWorkflow: (file: File, backendId?: string) => {
    const form = new FormData();
    form.append("file", file);
    if (backendId) form.append("backend_id", backendId);
    return api.postForm<WorkflowAnalysis>("/api/node-templates/analyze-workflow", form);
  },
};

export const projectsApi = {
  list: () => api.get<Project[]>("/api/projects"),
  create: (name: string, categoryId: string | null = null) =>
    api.post<Project>("/api/projects", { name, category_id: categoryId }),
  // Only the fields present are changed; categoryId/previewAssetId accept an
  // explicit null (top level / back to a random picture).
  update: (id: string, patch: { name?: string; category_id?: string | null; preview_asset_id?: string | null }) =>
    api.patch<Project>(`/api/projects/${id}`, patch),
  images: (id: string) => api.get<ProjectImage[]>(`/api/projects/${id}/images`),
  get: (id: string) => api.get<Project>(`/api/projects/${id}`),
  // dashboardId null/omitted = the project's main grid; pass one to read that
  // sub-dashboard's own scope instead. Row order, spans and blocked cells only
  // mean anything within a single scope, so tracks and layout must always be
  // fetched for the same one.
  tracks: (id: string, dashboardId?: string | null, signal?: AbortSignal) =>
    api.get<Track[]>(`/api/projects/${id}/tracks${dashboardId ? `?dashboard_id=${dashboardId}` : ""}`, signal),
  // Backend-computed derived layout: workflow row-spans + blocked cells. The
  // client renders from this instead of recomputing the span formula.
  layout: (id: string, dashboardId?: string | null, signal?: AbortSignal) =>
    api.get<GridLayout>(`/api/projects/${id}/layout${dashboardId ? `?dashboard_id=${dashboardId}` : ""}`, signal),
  annotations: (id: string, signal?: AbortSignal) => api.get<Annotation[]>(`/api/projects/${id}/annotations`, signal),
  setAssetOnlyView: (id: string, value: boolean) => api.patch<Project>(`/api/projects/${id}`, { asset_only_view: value }),
  remove: (id: string) => api.delete(`/api/projects/${id}`),
};

export const projectCategoriesApi = {
  list: () => api.get<ProjectCategory[]>("/api/project-categories"),
  create: (name: string, parentId: string | null) =>
    api.post<ProjectCategory>("/api/project-categories", { name, parent_id: parentId }),
  update: (id: string, patch: { name?: string; parent_id?: string | null }) =>
    api.patch<ProjectCategory>(`/api/project-categories/${id}`, patch),
  remove: (id: string) => api.delete(`/api/project-categories/${id}`),
};

export const dashboardsApi = {
  get: (id: string, signal?: AbortSignal) => api.get<Dashboard>(`/api/dashboards/${id}`, signal),
  // Turns an existing empty asset cell into a smart pointer on a brand-new
  // dashboard, in one call -- a dashboard never exists without the pointer
  // that keeps it reachable.
  create: (nodeId: string, name: string) => api.post<Dashboard>("/api/dashboards", { node_id: nodeId, name }),
  addPointer: (dashboardId: string, nodeId: string) =>
    api.post<Dashboard>(`/api/dashboards/${dashboardId}/pointers`, { node_id: nodeId }),
  // Same gesture as create(), except the new dashboard starts out holding a
  // reproduction of `dashboardId` instead of being empty. What that reproduces
  // is decided per node kind on the backend (core/subgraph_copy.py): structure
  // and workflow settings are copied, pictures come across as references, and
  // a workflow's own output is left as a hole to generate into.
  copy: (dashboardId: string, nodeId: string, name: string) =>
    api.post<Dashboard>(`/api/dashboards/${dashboardId}/copy`, { node_id: nodeId, name }),
  rename: (id: string, name: string) => api.patch<Dashboard>(`/api/dashboards/${id}`, { name }),
  setAssetOnlyView: (id: string, value: boolean) => api.patch<Dashboard>(`/api/dashboards/${id}`, { asset_only_view: value }),
  downloadUrl: (id: string) => `${getApiBaseUrl()}/api/dashboards/${id}/download?token=${encodeURIComponent(getApiToken())}`,
  setResult: (id: string, assetId: string | null) =>
    api.post<Dashboard>(`/api/dashboards/${id}/result`, { asset_id: assetId }),
  transferOwnership: (id: string, nodeId: string) =>
    api.post<Dashboard>(`/api/dashboards/${id}/transfer-ownership`, { node_id: nodeId }),
};

export const annotationsApi = {
  // Continues the thread these exact cells already have, if any, instead of
  // stacking a second frame on them.
  create: (data: { project_id: string; node_ids: string[]; text: string }) =>
    api.post<Annotation>("/api/annotations", data),
  reply: (id: string, text: string) => api.post<Annotation>(`/api/annotations/${id}/messages`, { text }),
  setResolved: (id: string, resolved: boolean) => api.patch<Annotation>(`/api/annotations/${id}`, { resolved }),
  remove: (id: string) => api.delete(`/api/annotations/${id}`),
  // The backend lets only the author edit; the UI only offers it on the
  // person's own messages.
  editMessage: (messageId: string, text: string) =>
    api.patch<Annotation>(`/api/annotation-messages/${messageId}`, { text }),
  // Removing a thread's last message removes the thread.
  removeMessage: (messageId: string) => api.delete(`/api/annotation-messages/${messageId}`),
};

export const tracksApi = {
  // Placement is relative now (linked list): after_track_id, or place_at_head,
  // else appended at the tail. No row_index -- see Track type / core/track_order.py.
  create: (data: {
    project_id: string;
    // Which grid scope to join; null = the project's main grid. Ignored when
    // after_track_id is given -- splicing into a list means joining its scope.
    dashboard_id?: string | null;
    after_track_id?: string | null;
    place_at_head?: boolean;
    spawned_from_node_id?: string | null;
    spawned_from_output_id?: string | null;
  }) => api.post<Track>("/api/tracks", data),
  get: (id: string) => api.get<Track>(`/api/tracks/${id}`),
  // Moves a contiguous run of tracks into another grid scope (null = the
  // project's main grid). The backend validates that the selection is closed
  // under row-spans, creator/output pairs and spawned tracks, and realigns
  // column parity if the destination started on the other kind.
  moveToDashboard: (trackIds: string[], dashboardId: string | null) =>
    api.post<Track[]>("/api/tracks/move-to-dashboard", { track_ids: trackIds, dashboard_id: dashboardId }),
  nodes: (id: string, signal?: AbortSignal) => api.get<NodeItem[]>(`/api/tracks/${id}/nodes`, signal),
  remove: (id: string) => api.delete(`/api/tracks/${id}`),
};

export const nodesApi = {
  exist: (ids: string[]) => api.post<{ kinds: Record<string, "node" | "dashboard" | "project"> }>("/api/nodes/exist", { ids }),
  location: (id: string) =>
    api.get<{ node_id: string; project_id: string; dashboard_id: string | null; dashboard_name: string | null }>(`/api/nodes/${id}/location`),
  create: (data: {
    track_id: string;
    step_index: number;
    kind?: NodeKind;
    node_type?: string | null;
    inputs?: InputRef[];
    params?: Record<string, unknown>;
    requested_variants?: number;
    backend_mode?: string;
    manual_backend_id?: string | null;
    use_api?: boolean;
    is_agent_created?: boolean;
    // Forwarding-only: passes an EXISTING node's own created_by_node_id
    // through to a new node standing in for it (Grid.tsx's
    // onSelectCandidate settling a candidate into the vacated cell) --
    // never a fresh/arbitrary value. See backend's _ensure_output_binding,
    // which validates this exactly like a PATCH would.
    created_by_node_id?: string | null;
  }) => api.post<NodeItem>("/api/nodes", data),
  get: (id: string) => api.get<NodeItem>(`/api/nodes/${id}`),
  update: (id: string, data: Partial<NodeItem>) => api.patch<NodeItem>(`/api/nodes/${id}`, data),
  // Intent-only move: the backend owns all placement logic; the client just
  // names the target grid cell and re-fetches the authoritative layout after.
  move: (id: string, data: { target_row: number; target_step: number }) =>
    api.post<NodeItem[]>(`/api/nodes/${id}/move`, data),
  // Real copy of a workflow node (template + every local setting, none of its
  // results) at the named cell -- same intent-only shape as move above. Not the
  // asset world's reference: the copy is a second independent node. Unlike
  // move, this can cross dashboards -- target_dashboard_id names the scope
  // target_row/target_step are positions within (the grid displayed when the
  // gesture completes, which the "⧉" gesture lets be a different one than
  // where it started -- see Grid.tsx's completeCopyAt).
  duplicate: (id: string, data: { target_row: number; target_step: number; target_dashboard_id?: string | null }) =>
    api.post<NodeItem>(`/api/nodes/${id}/duplicate`, data),
  // Candidate fork -- backend owns the whole reshuffle (settle one, relocate
  // the leftover picker). Client just names the kept asset.
  pickCandidate: (id: string, keptAssetId: string) =>
    api.post<NodeItem>(`/api/nodes/${id}/pick-candidate`, { kept_asset_id: keptAssetId }),
  pickAllCandidates: (id: string) => api.post<void>(`/api/nodes/${id}/pick-all-candidates`, {}),
  remove: (id: string) => api.delete(`/api/nodes/${id}`),
  outputs: (id: string, signal?: AbortSignal) => api.get<Asset[]>(`/api/nodes/${id}/outputs`, signal),
  jobs: (id: string) => api.get<Job[]>(`/api/nodes/${id}/jobs`),
  generate: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/generate`),
  // Every variant still in flight; finished ones are kept.
  cancel: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/cancel`),
  discard: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/discard`),
  reroll: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/reroll`),
  // id here is the pass-through asset node's own id, not either workflow
  // node's -- see db/models.py's Node.collapse_target_id docstring.
  collapse: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/collapse`),
  expand: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/expand`),
  // Recomputes Node.visible_slot_count -- a cosmetic cap on how many of this
  // workflow's declared OPTIONAL input slots its card renders tall for, from
  // how many currently resolve to a real asset. Never shrinks below required
  // fields or grows a track; see db/models.py's Node.visible_slot_count.
  recomputeSpan: (id: string) => api.post<NodeItem>(`/api/nodes/${id}/recompute-span`),
  // `unnamed`: a clipboard paste, whose "image.png" isn't a real name.
  uploadAsset: (id: string, file: File, unnamed = false) => {
    const form = new FormData();
    form.append("file", file);
    if (unnamed) form.append("unnamed", "true");
    return api.postForm<Asset>(`/api/nodes/${id}/upload-asset`, form);
  },
};

export const assetsApi = {
  upload: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return api.postForm<Asset>("/api/assets/upload", form);
  },
  get: (id: string) => api.get<Asset>(`/api/assets/${id}`),
  select: (id: string, selected: boolean) => api.patch<Asset>(`/api/assets/${id}/select`, { selected }),
  move: (id: string, nodeId: string) => api.post<Asset>(`/api/assets/${id}/move`, { node_id: nodeId }),
  setTags: (id: string, tags: string[]) => api.patch<Asset>(`/api/assets/${id}/tags`, { tags }),
  viewInfo: (id: string) => api.get<MeshViewInfo>(`/api/assets/${id}/view-info`),
  setFront: (id: string, orbit: number[] | null) => api.patch<Asset>(`/api/assets/${id}/front`, { orbit }),
  rename: (id: string, name: string | null) => api.patch<Asset>(`/api/assets/${id}/name`, { name }),
  // A suggested "<dashboard name> N", numbered unique in that dashboard; null
  // outside a named sub-dashboard. Only a suggestion -- nothing is saved.
  containerName: (id: string) => api.get<{ name: string | null }>(`/api/assets/${id}/container-name`),
  remove: (id: string) => api.delete(`/api/assets/${id}`),
  // Same shape as build_asset_url server-side -- for a raw id with no
  // pre-built AssetRead.url around (e.g. Settings' unowned-assets scan,
  // which only returns bare ids/paths, not full asset reads).
  fileUrl: (id: string) => `${getApiBaseUrl()}/api/assets/${id}/file?token=${encodeURIComponent(getApiToken())}`,
  // Whole picture, uncropped, page-sized (build_fit_url) -- and for an SVG, a
  // raster of it, which is what makes a heavy vector map usable on the board.
  fitUrl: (id: string) => `${getApiBaseUrl()}/api/assets/${id}/fit?token=${encodeURIComponent(getApiToken())}`,
  // Same, for the thumbnail (build_preview_url).
  previewUrl: (id: string) => `${getApiBaseUrl()}/api/assets/${id}/preview?token=${encodeURIComponent(getApiToken())}`,
};

// The idea board and the project asset library it owns (roadmap.md §1). Note
// there is no "send a grid output to the board" call on purpose: the grid only
// ever references library assets, never owns them.
export const boardApi = {
  get: (projectId: string) => api.get<Board>(`/api/projects/${projectId}/board`),
  items: (boardId: string) => api.get<BoardItem[]>(`/api/boards/${boardId}/items`),
  createItem: (boardId: string, data: Partial<BoardItem> & { kind: BoardItemKind }) =>
    api.post<BoardItem>(`/api/boards/${boardId}/items`, data),
  updateItem: (itemId: string, data: Partial<BoardItem>) => api.patch<BoardItem>(`/api/board-items/${itemId}`, data),
  removeItem: (itemId: string) => api.delete(`/api/board-items/${itemId}`),

  // Project-scoped assets: no node, no cell, no column parity -- this is what
  // makes collecting loose references possible at all.
  assets: (projectId: string, tag?: string) =>
    api.get<Asset[]>(`/api/projects/${projectId}/assets${tag ? `?tag=${encodeURIComponent(tag)}` : ""}`),
  uploadAsset: (projectId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return api.postForm<Asset>(`/api/projects/${projectId}/assets`, form);
  },

  ideaTexts: (projectId: string) => api.get<IdeaText[]>(`/api/projects/${projectId}/idea-texts`),
  // Resolved server-side so the preview shown in a node's config is literally
  // the same computation the worker runs -- a macro must never hide what runs.
  resolveMacros: (projectId: string, text: string) =>
    api.post<MacroResolveResult>(`/api/projects/${projectId}/resolve-macros`, { text }),
};

export const designDocApi = {
  // A project's own doc (the project may not have one yet -- reads as empty).
  projectGet: (projectId: string, lang: string) =>
    api.get<DesignDoc>(`/api/projects/${projectId}/design-doc?lang=${lang}`),
  projectSave: (projectId: string, lang: string, content: string) =>
    api.put<DesignDoc>(`/api/projects/${projectId}/design-doc?lang=${lang}`, { content }),
  makeGlobal: (projectId: string, categoryId?: string | null) =>
    api.post<DesignDocSummary>(
      `/api/projects/${projectId}/design-doc/make-global`,
      categoryId === undefined ? {} : { category_id: categoryId },
    ),
  // Global docs, owned by a folder.
  list: (includeProjects = false) =>
    api.get<DesignDocSummary[]>(`/api/design-docs${includeProjects ? "?include_projects=true" : ""}`),
  create: (title: string, categoryId: string | null) =>
    api.post<DesignDocSummary>("/api/design-docs", { title, category_id: categoryId }),
  get: (id: string) => api.get<DesignDocSummary>(`/api/design-docs/${id}`),
  update: (id: string, patch: { title?: string; category_id?: string | null }) =>
    api.patch<DesignDocSummary>(`/api/design-docs/${id}`, patch),
  remove: (id: string) => api.delete(`/api/design-docs/${id}`),
  getText: (id: string, lang: string) => api.get<DesignDoc>(`/api/design-docs/${id}/text?lang=${lang}`),
  saveText: (id: string, lang: string, content: string) =>
    api.put<DesignDoc>(`/api/design-docs/${id}/text?lang=${lang}`, { content }),
  attach: (id: string, projectId: string) =>
    api.post<DesignDocSummary>(`/api/design-docs/${id}/attach`, { project_id: projectId }),
  createProject: (id: string) => api.post<Project>(`/api/design-docs/${id}/create-project`, {}),
  resolveRefs: (refs: string[]) => api.post<Record<string, DesignDocRef>>("/api/design-docs/refs", { refs }),
};

export const jobsApi = {
  get: (id: string) => api.get<Job>(`/api/jobs/${id}`),
  cancel: (id: string) => api.post<Job>(`/api/jobs/${id}/cancel`),
};

export const logsApi = {
  tail: (lines = 300) => api.get<{ lines: string[] }>(`/api/logs?lines=${lines}`),
  clear: () => api.delete("/api/logs"),
  comfyStatus: () => api.get<ComfyStatus[]>("/api/logs/comfy"),
  comfyLines: (id: string, lines = 500) => api.get<{ lines: ComfyLogLine[] }>(`/api/logs/comfy/${id}?lines=${lines}`),
};

export const systemApi = {
  storage: () => api.get<StorageInfo>("/api/system/storage"),
  browse: (path?: string) => api.get<DirBrowseResult>(`/api/system/storage/browse${path ? `?path=${encodeURIComponent(path)}` : ""}`),
  mkdir: (path: string) => api.post<{ path: string }>("/api/system/storage/browse/mkdir", { path }),
  migrate: (newPath: string) => api.post<MigrationStatus>("/api/system/storage/migrate", { new_path: newPath }),
  migrationStatus: () => api.get<MigrationStatus>("/api/system/storage/migrate/status"),

  orphans: () => api.get<OrphanScanResult>("/api/system/storage/orphans"),
  orphanPreviewUrl: (path: string) =>
    `${getApiBaseUrl()}/api/system/storage/orphans/preview?path=${encodeURIComponent(path)}&token=${encodeURIComponent(getApiToken())}`,
  deleteOrphan: (path: string) => api.post<void>("/api/system/storage/orphans/delete", { path }),
  adoptOrphan: (path: string, projectId: string) => api.post<Asset>("/api/system/storage/orphans/adopt", { path, project_id: projectId }),

  unownedAssets: () => api.get<UnownedAssetScanResult>("/api/system/unowned-assets"),
  deleteUnownedAsset: (assetId: string) => api.post<void>("/api/system/unowned-assets/delete", { asset_id: assetId }),
  adoptUnownedAsset: (assetId: string, projectId: string) =>
    api.post<Asset>("/api/system/unowned-assets/adopt", { asset_id: assetId, project_id: projectId }),

  power: () => api.get<PowerOverview>("/api/system/power"),
  updatePowerConfig: (body: PowerConfigUpdate) => api.put<PowerOverview>("/api/system/power/config", body),
  testPower: () => api.post<PowerTestResult>("/api/system/power/test"),
  scheduleShutdown: (body: { reason?: string; delay_seconds?: number; immediate?: boolean }) =>
    api.post<PowerOverview>("/api/system/power/shutdown", body),
  cancelShutdown: (reason?: string) => api.post<PowerOverview>("/api/system/power/cancel", reason ? { reason } : {}),

  cloudBackup: () => api.get<CloudBackupOverview>("/api/system/cloud-backup"),
  updateCloudBackupConfig: (body: CloudBackupConfigUpdate) => api.put<CloudBackupOverview>("/api/system/cloud-backup/config", body),
  connectCloudProvider: (provider: CloudProviderId, body: { token: string; client_id?: string; client_secret?: string }) =>
    api.post<CloudBackupOverview>(`/api/system/cloud-backup/providers/${provider}/connect`, body),
  disconnectCloudProvider: (provider: CloudProviderId) =>
    api.delete<CloudBackupOverview>(`/api/system/cloud-backup/providers/${provider}`),
  refreshCloudBackup: () => api.post<CloudBackupOverview>("/api/system/cloud-backup/refresh"),
  runCloudBackup: (providers?: CloudProviderId[]) =>
    api.post<CloudBackupOverview>("/api/system/cloud-backup/run", providers ? { providers } : {}),
  restoreCloudBackup: (body: { provider: CloudProviderId; filename: string; password?: string }) =>
    api.post<CloudBackupOverview>("/api/system/cloud-backup/restore", body),
  cancelCloudBackup: () => api.post<CloudBackupOverview>("/api/system/cloud-backup/cancel"),
};

export const agentChatsApi = {
  ttsStatus: () => api.get<{ available: boolean }>("/api/agent-chats/tts/status"),
  ttsAudio: async (text: string, lang: string): Promise<Blob> => {
    const token = getApiToken();
    const res = await fetch(`${getApiBaseUrl()}/api/agent-chats/tts`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({ text, lang }),
    });
    if (!res.ok) throw new Error(`TTS failed (${res.status})`);
    return res.blob();
  },
  list: () => api.get<AgentChat[]>("/api/agent-chats"),
  providers: () => api.get<{ providers: AgentProviderInfo[] }>("/api/agent-chats/models"),
  kinds: () => api.get<{ kinds: AgentChatKind[] }>("/api/agent-chats/kinds"),
  limits: () => api.get<Record<string, AgentLimits>>("/api/agent-chats/limits"),
  refreshLimits: (provider: AgentProviderId) => api.post<Record<string, AgentLimits>>(`/api/agent-chats/limits/${provider}`),
  logins: () => api.get<{ providers: AgentLogin[] }>("/api/agent-chats/logins"),
  // Without a code: start a sign-in. With one: answer the running sign-in.
  loginStep: (provider: AgentProviderId, code = "") => api.post<AgentLogin>(`/api/agent-chats/logins/${provider}`, { code }),
  cancelLogin: (provider: AgentProviderId) => api.delete(`/api/agent-chats/logins/${provider}`),
  cliVersions: (refresh = false) =>
    api.get<{ providers: AgentCliVersion[] }>(`/api/agent-chats/cli-versions${refresh ? "?refresh=true" : ""}`),
  restartRunner: () => api.post<{ restarting: boolean }>(`/api/agent-chats/runner/restart`),
  updateCli: (provider: AgentProviderId) =>
    api.post<AgentCliVersion & AgentCliUpdateResult>(`/api/agent-chats/cli-versions/${provider}/update`),
  setEffort: (id: string, effort: string) => api.patch<AgentChat>(`/api/agent-chats/${id}`, { effort }),
  setFastMode: (id: string, fastMode: boolean) => api.patch<AgentChat>(`/api/agent-chats/${id}`, { fast_mode: fastMode }),
  setOrchestratorMode: (id: string, orchestratorMode: boolean) =>
    api.patch<AgentChat>(`/api/agent-chats/${id}`, { orchestrator_mode: orchestratorMode }),
  setAutoResumeOnReset: (id: string, autoResume: boolean) =>
    api.patch<AgentChat>(`/api/agent-chats/${id}`, { auto_resume_on_reset: autoResume }),
  create: (
    kind: AgentChatKind,
    projectId: string | null,
    opts: {
      provider?: AgentProviderId;
      model?: string;
      permissionMode?: string;
      effort?: string;
      fastMode?: boolean;
      orchestratorMode?: boolean;
      pc?: { clientId: string; folder: string };
    } = {},
  ) =>
    api.post<AgentChat>("/api/agent-chats", {
      kind,
      project_id: projectId,
      provider: opts.provider,
      model: opts.model,
      permission_mode: opts.permissionMode,
      effort: opts.effort,
      fast_mode: opts.fastMode,
      orchestrator_mode: opts.orchestratorMode,
      pc_client_id: opts.pc?.clientId,
      folder: opts.pc?.folder,
    }),
  setPermissionMode: (id: string, mode: string) => api.patch<AgentChat>(`/api/agent-chats/${id}`, { permission_mode: mode }),
  decide: (id: string, requestId: string, decision: PermissionDecision) =>
    api.post<AgentChat>(`/api/agent-chats/${id}/permissions/${requestId}`, { decision }),
  answerQuestion: (id: string, requestId: string, answers: Record<string, string>) =>
    api.post<AgentChat>(`/api/agent-chats/${id}/questions/${requestId}`, { answers }),
  handoffTargets: (id: string) => api.get<HandoffTarget[]>(`/api/agent-chats/${id}/handoff-targets`),
  handoff: (id: string, payload: { target: string; task: string; reason: string; done_so_far?: string; focus?: string[] }) =>
    api.post<{ status: string; chat_id?: string }>(`/api/agent-chats/${id}/handoff`, payload),
  decideHandoff: (id: string, requestId: string, decision: HandoffDecision) =>
    api.post<{ status: string; chat_id?: string }>(`/api/agent-chats/${id}/handoffs/${requestId}`, { decision }),
  transfer: (id: string, payload: { provider: AgentProviderId; model?: string; effort?: string; auto_start?: boolean }) =>
    api.post<AgentChat>(`/api/agent-chats/${id}/transfer`, payload),
  getHandoffRules: () => api.get<HandoffRules>("/api/agent-chats/handoff-rules"),
  updateHandoffRules: (rules: Record<string, "allow" | "deny">) => api.put<HandoffRules>("/api/agent-chats/handoff-rules", { rules }),
  getHandoffProfiles: () => api.get<HandoffProfiles>("/api/agent-chats/handoff-profiles"),
  updateHandoffProfile: (target: string, profile: HandoffProfile) =>
    api.put<{ profiles: Record<string, HandoffProfile> }>("/api/agent-chats/handoff-profiles", { target, ...profile }),
  setModel: (id: string, model: string) => api.patch<AgentChat>(`/api/agent-chats/${id}`, { model }),
  setDone: (id: string, done: boolean) => api.patch<AgentChat>(`/api/agent-chats/${id}`, { done }),
  remove: (id: string) => api.delete(`/api/agent-chats/${id}`),
  send: (id: string, text: string, images: AgentImageUpload[] = [], files: AgentFileUpload[] = [], onProgress?: (fraction: number) => void) =>
    onProgress
      ? api.postProgress<AgentChat>(`/api/agent-chats/${id}/messages`, { text, images, files }, onProgress)
      : api.post<AgentChat>(`/api/agent-chats/${id}/messages`, { text, images, files }),
  assetMediaUrl: (assetId: string, rendition: "file" | "fit" = "file", download = false) =>
    `${getApiBaseUrl()}/api/assets/${encodeURIComponent(assetId)}/${rendition}?token=${encodeURIComponent(getApiToken())}${download ? "&download=true" : ""}`,
  attachmentUrl: (id: string, name: string, preview = false, download = false) =>
    `${getApiBaseUrl()}/api/agent-chats/${id}/attachments/${name}?token=${encodeURIComponent(getApiToken())}${preview ? "&preview=true" : ""}${download ? "&download=true" : ""}`,
  stop: (id: string) => api.post<AgentChat>(`/api/agent-chats/${id}/stop`),
  queueNow: (id: string, qid: string) => api.post<AgentChat>(`/api/agent-chats/${id}/queue/${qid}/now`),
  queueRemove: (id: string, qid: string) => api.delete(`/api/agent-chats/${id}/queue/${qid}`),
  // EventSource can't set headers, so the token rides in the query string
  // (auth_middleware accepts either). `after` replays from a known point
  // when we reconnect by hand; EventSource's own retries send Last-Event-ID.
  eventsUrl: (id: string, after: number) =>
    `${getApiBaseUrl()}/api/agent-chats/${id}/events?after=${after}&token=${encodeURIComponent(getApiToken())}`,
};

export const nightApi = {
  status: () => api.get<NightStatus>("/api/agent-night"),
  setAcceptReports: (accept: boolean) => api.patch<NightStatus>("/api/agent-night", { accept_reports: accept }),
  diff: () => api.get<{ diff: string }>("/api/agent-night/diff"),
  // Reject redeploys main, which restarts this very server -- the request
  // may well die with it; callers poll status() afterwards.
  finish: (action: "accept" | "reject") => api.post<{ steps: string[] }>(`/api/agent-night/${action}`),
};

export const pushApi = {
  vapidPublicKey: () => api.get<{ key: string }>("/api/push/vapid-public-key"),
  subscribe: (subscription: PushSubscriptionJSON) => api.post<void>("/api/push/subscribe", subscription),
  unsubscribe: (endpoint: string) => api.post<void>("/api/push/unsubscribe", { endpoint }),
};

export const bridgeApi = {
  clients: () => api.get<BridgeClient[]>("/api/bridge/clients"),
  pcControl: (pc: Pick<BridgeClient, "id" | "device_id">, action: "shutdown" | "autostart_on" | "autostart_off") =>
    api.post<BridgeClient>(`/api/bridge/pc/${pc.id}/control`, { device_id: pc.device_id, action }),
  send: (assetId: string, clientId: string) =>
    api.post<BridgeSendResult>("/api/bridge/send", { asset_id: assetId, client_id: clientId }),
  pairing: () => api.get<BridgePairRequest[]>("/api/bridge/pairing"),
  approve: (id: string) => api.post<BridgeDevice>(`/api/bridge/pairing/${id}/approve`),
  deny: (id: string) => api.post<void>(`/api/bridge/pairing/${id}/deny`),
  devices: () => api.get<BridgeDevice[]>("/api/bridge/devices"),
  revoke: (id: string) => api.delete(`/api/bridge/devices/${id}`),
  viewUrl: (clientId: string) => `${getWsBaseUrl()}/api/bridge/view/${clientId}/ws?token=${encodeURIComponent(getApiToken())}`,
  pluginUrl: (app: BridgeApp) =>
    `${getApiBaseUrl()}/api/bridge/plugins/${app}.zip?token=${encodeURIComponent(getApiToken())}`,
};

export const scenesApi = {
  list: () => api.get<SceneListing>("/api/scenes"),
  get: (id: string) => api.get<SceneSummary>(`/api/scenes/${id}`),
  frame: (id: string, select: string[], anim: Record<string, string>, frames: number[]) =>
    api.get<SceneFrameInfo>(
      `/api/scenes/${id}/frame?select=${encodeURIComponent(select.join(","))}&anim=${encodeURIComponent(JSON.stringify(anim))}&frames=${frames.join(",")}`,
    ),
  animations: (id: string, select: string[]) =>
    api.get<SceneAnimation[]>(`/api/scenes/${id}/animations?select=${encodeURIComponent(select.join(","))}`),
  info: (id: string) => api.get<SceneInfo>(`/api/scenes/${id}/info`),
  close: (id: string) => api.post<SceneSummary>(`/api/scenes/${id}/close`),
  remove: (id: string) => api.delete(`/api/scenes/${id}`),
  // A stored .blend (one asset) opens as a scene made from a copy of it.
  create: (assetIds: string[], name?: string) => api.post<SceneSummary>("/api/scenes", { asset_ids: assetIds, name }),
  // The whole scene as a .blend into the project's Storage.
  saveToStorage: (id: string, projectId: string, name?: string) =>
    api.post<Asset>(`/api/scenes/${id}/save-to-storage`, { project_id: projectId, name }),
  /** One orbit-camera picture (JPEG) as an <img src>; see SceneViewport. */
  viewUrl: (id: string, v: SceneViewParams) => {
    const q = new URLSearchParams({
      az: String(v.az),
      el: String(v.el),
      zoom: String(v.zoom ?? 1),
      select: v.select.join(","),
      only: String(v.only),
      size: String(v.size),
      token: getApiToken(),
    });
    if (v.frame != null) q.set("frame", String(v.frame));
    if (v.hair != null) q.set("hair", String(v.hair));
    if (v.fast) q.set("fast", "true");
    if (v.textures === false) q.set("textures", "false");
    if (v.nonce) q.set("n", String(v.nonce));
    if (v.target && v.dist) {
      q.set("tx", String(v.target[0]));
      q.set("ty", String(v.target[1]));
      q.set("tz", String(v.target[2]));
      q.set("dist", String(v.dist));
    }
    if (v.anim && Object.keys(v.anim).length) q.set("anim", JSON.stringify(v.anim));
    return `${getApiBaseUrl()}/api/scenes/${id}/view?${q}`;
  },
};

// Per-project file storage (.blend files kept so they are not lost). Rename,
// delete and download are the generic assetsApi calls.
export const storageApi = {
  list: (projectId: string) => api.get<Asset[]>(`/api/projects/${projectId}/storage`),
  upload: (projectId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return api.postForm<Asset>(`/api/projects/${projectId}/storage`, form);
  },
  downloadUrl: (id: string) => `${assetsApi.fileUrl(id)}&download=true`,
  // The "saved by an agent" note on a file; only the person can change it.
  setAgentMark: (projectId: string, id: string, agentSaved: boolean) =>
    api.patch<Asset>(`/api/projects/${projectId}/storage/${id}/agent-mark`, { agent_saved: agentSaved }),
};
