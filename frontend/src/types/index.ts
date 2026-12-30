export type BackendKind = "comfyui" | "api_provider" | "native";
export type ExecutionType = "comfyui_workflow" | "api_call" | "native";
export type NodeStatus = "draft" | "queued" | "running" | "done" | "error" | "discarded";
export type JobStatus = "pending" | "waiting_for_backend" | "running" | "done" | "error" | "cancelled";
export type AssetKind = "image" | "mesh" | "mask" | "video" | "audio" | "other";
export type BackendMode = "auto" | "comfyui_only" | "api_only" | "manual";
export type NodeKind = "asset" | "workflow";

export interface Backend {
  id: string;
  name: string;
  kind: BackendKind;
  base_url: string | null;
  is_active: boolean;
  last_heartbeat_at: string | null;
  last_stats: Record<string, unknown>;
  // api_provider kind only -- one key per Backend row, shared by every node
  // type that points a Capability at it. `has_api_key`/`used_today` are
  // read-only (never the raw key; used_today is computed server-side).
  provider: string | null;
  has_api_key: boolean;
  daily_limit: number | null;
  used_today: number;
  created_at: string;
}

export interface ComfyProgress {
  percent: number;
  step: number;
  max: number;
  elapsed: string;
  remaining: string | null;
  rate: string | null;
}

/** What core/comfy_log.py makes of one ComfyUI. "silent" = it answers and has
 * work, but its log hasn't moved for a while -- suspicious, not proof of a hang. */
export interface ComfyStatus {
  id: string;
  name: string;
  state: "unknown" | "down" | "idle" | "working" | "silent";
  queue: number;
  /** Takes connections but answers nothing: running, stuck in something. */
  blocked: boolean;
  silent_s: number;
  vram_total: number;
  vram_free: number;
  vram_moved_s: number | null;
  progress: ComfyProgress | null;
  last_line: string | null;
  log_available: boolean;
}

export interface ComfyLogLine {
  t: string;
  text: string;
  level: "info" | "warning" | "error";
  progress: ComfyProgress | null;
}

/** One model file installed on a ComfyUI, with what the backend read off its name. */
export interface ModelFileInfo {
  name: string;
  family: string;
  variant: "base" | "distilled" | "default";
  size: string | null;
  quant: string;
}
/** What a (PC, workflow) model override picks from: the model files the workflow's
 * loaders name (`used`, with their input key) vs those installed on the PC
 * (`installed`, input key -> files). */
export interface CapabilityModels {
  used: (ModelFileInfo & { key: string })[];
  installed: Record<string, ModelFileInfo[]>;
}

export interface Capability {
  id: string;
  backend_id: string;
  node_type_slug: string;
  enabled: boolean;
  execution_type: ExecutionType;
  config: Record<string, unknown>;
  created_at: string;
}

export interface ParamField {
  name: string;
  // "mask" is a params-stored bilevel PNG (base64), not a workflow input
  // slot -- see native.mask in node_types.py and MaskPreview.tsx.
  // "layer_mask" is the same storage for a mask painted over two stacked
  // image slots rather than one -- see native.transplant and
  // TransplantPreview.tsx.
  type: "image" | "video" | "audio" | "text" | "int" | "float" | "seed" | "enum" | "file" | "bool" | "mask" | "layer_mask" | "mesh_view" | "mesh_maps";
  label?: string;
  required?: boolean;
  // Not every capability for this node_type_slug has to honor this field --
  // a capability whose workflow doesn't wire it up just omits it from its
  // param_mapping, and the value is silently ignored for that backend.
  optional?: boolean;
  // image/file only: this field's value is a constant baked onto the node
  // type itself (NodeTemplate.defaults[name], base64) rather than something
  // each grid cell picks -- see slotFields() in templateUtils.ts, which is
  // what excludes it from row-span/per-cell resolution.
  fixed?: boolean;
  default?: unknown;
  min?: number;
  max?: number;
  slider?: {
    field?: string;
    toggle: string;
    when: boolean;
    default: boolean;
    max: number;
    by?: Record<string, { min?: number; max: number; toggleMax?: number }>;
  };
  when?: { field: string; values: string[] };
  options?: string[];
  // enum only: option -> minimum Studio plan needed to use it
  option_min_plan?: Record<string, string>;
  // "text" only: when false, renders a plain single-line <input type="text">
  // without prompt helpers (Refs bar, idea picker, macro preview).
  multiline?: boolean;
  // "image"/"file" slots only: which AssetKind this slot's resolved picture
  // is semantically expected to be (defaults to "image" when absent) -- e.g.
  // "mask" for a slot that feeds an ImageToMask inside the workflow. NOT the
  // same thing as `type: "mask"` above (a painted bilevel PNG stored
  // directly in Node.params, not a slot at all -- see native.mask). Read
  // only by defaultInputsForSchema (templateUtils.ts) to smart-default a
  // fresh slot's cell_index to whatever row already holds a matching kind;
  // never enforced beyond that default.
  expects_kind?: AssetKind;
}

export interface ParamSchema {
  fields: ParamField[];
}

export interface NodeTemplate {
  id: string;
  node_type_slug: string;
  name: string;
  param_schema: ParamSchema;
  // Absent from GET /api/node-templates' list response on purpose (a "fixed"
  // image/file field can bake megabytes of base64 in here) -- present only
  // from a single-template read. Fetch via nodeTemplatesApi.getDefaults(slug)
  // when something actually needs a template's defaults.
  defaults?: Record<string, unknown>;
  created_at: string;
  // What this node type does. Resolved server-side from the best available
  // source -- hand-written, agent-distilled, or derived from the workflows --
  // with description_source saying which. fingerprint holds the derived facts
  // behind it (model, LoRAs, image inputs, prompt), values shown per backend
  // where the backends differ.
  description?: string;
  description_source?: "auto" | "manual" | "agent";
  fingerprint?: Record<string, string>;
  // Sub-group this type is listed under in the node-type picker. Derived
  // server-side from the family of the models its capabilities load, unless
  // someone set a label by hand -- category_source says which. Empty means
  // nothing about the type says which model it runs on.
  category?: string;
  category_source?: "auto" | "manual";
  prompt_instruction?: string | null;
  // "template.<slug>" for a real DB-backed type, "native.<slug>" for one
  // synthesized from the backend's native registry (no DB row behind it).
  node_type: string;
}

export interface Project {
  id: string;
  name: string;
  start_kind: NodeKind | null;
  // Pure display toggle -- Grid.tsx hides workflow columns when set. Persisted
  // here purely so it's remembered across reloads; nothing server-side reads it.
  asset_only_view: boolean;
  // Folder on the projects page; null = top level.
  category_id: string | null;
  // Hand-picked card picture; null = random.
  preview_asset_id: string | null;
  // What the card shows: the picked picture, else a random one from the
  // project, re-drawn on every list load. Null when the project has none.
  preview_url: string | null;
  created_at: string;
  // Has a design doc with text in it -- a global doc can only be attached to one that doesn't.
  has_design_doc?: boolean;
}

export interface ProjectCategory {
  id: string;
  name: string;
  parent_id: string | null;
  created_at: string;
}

export interface ProjectImage {
  id: string;
  preview_url: string;
}

// Backend-computed derived layout (GET /api/projects/{id}/layout). The client
// renders workflow spans / blocked cells from this instead of recomputing the
// span formula (which used to drift between the two sides).
export interface GridLayout {
  spans: Record<string, { desired: number; achieved: number; visual_achieved: number }>;
  blocked_cells: [number, number][];
}

// A comment thread: messages attached to a set of nodes, drawn as a frame
// around them. No coordinates -- the frame is derived from where its members
// currently sit, so it follows them when they move. One thread per set of
// cells, and the person ("user") and an agent working through MCP ("agent")
// talk in the same one.
export interface AnnotationMessage {
  id: string;
  // The author. An edit never changes it, and only the author may edit.
  source: "user" | "agent";
  text: string;
  created_at: string;
  updated_at: string;
}

export interface Annotation {
  id: string;
  project_id: string;
  node_ids: string[];
  // Done: nothing in it is removed, it just stops asking for attention. Any
  // new message reopens it.
  resolved: boolean;
  resolved_at: string | null;
  resolved_by: "user" | "agent" | null;
  // Oldest first; the last one is where the conversation stands.
  messages: AnnotationMessage[];
  created_at: string;
  updated_at: string;
}

export interface Track {
  id: string;
  project_id: string;
  // Which grid scope this track belongs to; null = the project's main grid.
  dashboard_id: string | null;
  // Ordering is a doubly-linked list on the backend (prev/next). row_index is
  // NOT sent by the API anymore -- it's derived client-side from a track's
  // position in list order (the store assigns it in setTracks) purely for
  // rendering/positional math, and never round-trips to the server. This is
  // what killed the old reindex-on-every-delete data-loss bug: there's no
  // stored number left to gap or desync.
  prev_track_id: string | null;
  next_track_id: string | null;
  row_index: number;
  spawned_from_node_id: string | null;
  spawned_from_output_id: string | null;
  created_at: string;
}

// Where one image/file slot of a workflow node reads its picture from --
// positionally matched to the slot fields of its param_schema (see
// templateUtils.slotFields, resolve_node_inputs in worker/tasks.py).
//
// Two types, not six. `self_prev`, `track_below_prev`, `upload` and `text`
// predate the row-span paradigm and were deleted in 2026-08: nothing in the
// app created any of them and no row in the DB carried one (checked across
// every node, sub-dashboards included). cell_index generalized the first two
// -- they were index 0 and index 1 -- and explicit absorbed upload.
export type InputRef =
  // node_id is optional: an asset in the project's reference library (the idea
  // board's) has no owning node at all, and resolution on both ends goes by
  // asset id anyway (explicit_ref_asset / resolveSlotAsset). It stays part of
  // the ref when there IS an owner, since that's what the grid draws its "ref"
  // arrow from.
  | { type: "explicit"; node_id?: string; output_id: string }
  // Row-span paradigm positional ref: reads whatever asset node's row (its
  // own track's row_index) equals this workflow node's own home row + index,
  // in the column right before it -- reaching every row a spanning workflow
  // node can grow into.
  | { type: "cell_index"; index: number };

export interface NodeItem {
  id: string;
  track_id: string;
  step_index: number;
  kind: NodeKind;
  // Authoritative discriminator: "asset.select" / "asset.single" /
  // "native.<slug>" / "template.<slug>" (see backend/app/core/node_types.py).
  // null only for a fresh workflow cell that hasn't picked a template yet.
  node_type: string | null;
  inputs: InputRef[];
  params: Record<string, unknown>;
  status: NodeStatus;
  backend_used_id: string | null;
  requested_variants: number;
  backend_mode: BackendMode;
  manual_backend_id: string | null;
  // Explicit opt-in for paid api_call capabilities -- never implied by
  // backend_mode="auto"/"api_only". See backend/app/db/models.py's
  // Node.use_api docstring.
  use_api: boolean;
  error: string | null;
  // Read-only, set exactly once by the backend when a workflow node
  // materializes its result as this (following) asset node -- see
  // backend/app/db/models.py's Node.created_by_node_id docstring. NULL for
  // every manually-placed asset (upload, "+ asset", RefAsset). Rigidly
  // binds this node to its creator's own output position -- see Grid.tsx's
  // isPositionAllowedFor.
  created_by_node_id: string | null;
  // Read-only, set only via POST /api/nodes/{id}/collapse|expand -- lives on
  // the pass-through asset node of a workflow -> asset -> workflow chain
  // (this asset's own created_by_node_id is that chain's first workflow;
  // this field, once set, points at the second). Non-null folds the 3-cell
  // chain into one card in NodeCell.tsx and locks both workflow nodes (no
  // generate/reroll/discard) since collapsing is for finished history the
  // user doesn't intend to regenerate.
  collapse_target_id: string | null;
  // Set on an `asset.subgraph` node -- the smart pointer -- naming the
  // dashboard it opens. Read-only: written only by the /api/dashboards
  // endpoints, never through a generic PATCH.
  subgraph_dashboard_id: string | null;
  // Read-only cosmetic cap on how many of this workflow's declared OPTIONAL
  // slots its card renders tall for -- null means "show them all" (every
  // node before this field existed). Written only by
  // POST /api/nodes/{id}/recompute-span (see Grid.tsx's shrinkWorkflowToFit).
  // See backend/app/db/models.py's Node.visible_slot_count docstring.
  visible_slot_count: number | null;
  // Opt-out from a parent container dashboard's collage preview -- see
  // backend/app/db/models.py's Node.exclude_from_dashboard_preview
  // docstring. Toggled from the node's own card (SubgraphNodeView).
  exclude_from_dashboard_preview: boolean;
  // Marked True when created by an AI agent over MCP. Removable by the user in
  // the UI. delete_node over MCP is only permitted while this remains True.
  is_agent_created: boolean;
  created_at: string;
}

export interface Dashboard {
  id: string;
  project_id: string;
  name: string;
  start_kind: NodeKind | null;
  // Same purely-cosmetic toggle as Project.asset_only_view, for this scope.
  asset_only_view: boolean;
  // The main pointer. Deleting it is refused while node_count > 0; if the
  // dashboard is empty and other pointers remain, one is auto-promoted.
  owner_node_id: string | null;
  // The asset inside this subgraph that stands for it -- the face every
  // pointer shows. Lives on the dashboard so two pointers can't diverge.
  result_asset_id: string | null;
  result_asset_url: string | null;
  // Only non-empty when asset_only_view is set AND result_asset_id is null:
  // a shuffled pool of child asset nodes' faces that SubgraphNodeView rotates
  // a random few of every couple seconds, container-dashboard style.
  preview_assets: Asset[];
  node_count: number;
  pointer_count: number;
}

export interface Asset {
  id: string;
  node_id: string | null;
  // Set instead of node_id for a project-library asset -- one the idea board
  // owns and no grid cell does (see BoardItem below / roadmap.md §1).
  project_id?: string | null;
  storage_key: string;
  mime_type: string;
  kind: AssetKind;
  selected: boolean;
  tags?: string[];
  meta: Record<string, unknown>;
  // The person's own name (no extension); null for a generated asset nobody
  // named yet. Downloads are named server-side (assets.py::resolve_download_name).
  name?: string | null;
  created_at: string;
  url: string | null;
  /** Grid-sized thumbnail out of the asset file's own prefix block. Always safe
   * to use as an <img src>: the route falls back to the original for anything
   * that has no preview (a picture already smaller than one, a mesh). */
  preview_url?: string | null;
  // Whole picture, uncropped, page-sized (the design doc); preview_url is a centre square.
  fit_url?: string | null;
  /** The *original's* pixel size, read server-side off that prefix block --
   * naturalWidth on a loaded <img> can't answer this once the <img> is showing
   * a 384x384 preview. */
  width?: number | null;
  height?: number | null;
  /** A mesh's size, read off its GLB file (null for other kinds, or a file that
   * isn't a GLB). */
  vertex_count?: number | null;
  triangle_count?: number | null;
  /** A mesh's own format ("glb", "stl"); every format is kind "mesh". `view_url`
   * is a GLB the viewer can load when `url` (the original) isn't one. */
  mesh_format?: string | null;
  view_url?: string | null;
  /** A mesh's person-chosen front: [theta, phi (radians), radius]. null = default. */
  front_orbit?: number[] | null;
  /** Video/audio timing properties from server-side prefix descriptor or metadata */
  duration_ms?: number | null;
  fps?: number | null;
}

// ---------- Idea board ----------
// A sticker holds exactly one kind of content, so `kind` is also the
// content-type discriminator. Unlike a grid node, whose position is derived
// from track_id/step_index, a sticker's x/y IS its only truth -- that freedom
// is the point of the board.
export type BoardItemKind = "text" | "image" | "audio" | "video" | "mesh" | "frame" | "ink" | "connector" | "comment";

export interface Board {
  id: string;
  project_id: string;
  name: string;
  created_at: string;
}

export interface BoardItem {
  id: string;
  board_id: string;
  kind: BoardItemKind;
  x: number;
  y: number;
  w: number;
  h: number;
  z: number;
  color: string | null;
  text: string;
  // Handle for the `{tag}` prompt macro. Unique per project, enforced server-side.
  tag: string | null;
  asset_id: string | null;
  shape: string | null;
  path: string | null;
  stroke_width: number | null;
  source_item_id: string | null;
  target_item_id: string | null;
  source: "user" | "agent";
  created_at: string;
  updated_at: string;
  asset_url: string | null;
  asset_mime_type: string | null;
  // Labels on the underlying library asset (not the `tag` above, which is the
  // text sticker's prompt-macro handle). Set here on the board; read by the
  // grid's reference picker to filter.
  asset_tags: string[];
}

export interface IdeaText {
  item_id: string;
  tag: string | null;
  text_markdown: string;
  // What actually gets inserted into a prompt: markdown belongs on the board,
  // not in front of a sampler.
  text_plain: string;
}

export interface MacroResolveResult {
  resolved: string;
  unresolved: string[];
}

export interface Job {
  id: string;
  node_id: string;
  backend_id: string | null;
  variant_index: number;
  status: JobStatus;
  external_job_id: string | null;
  retries: number;
  error: string | null;
  progress: number;
  // Raw ComfyUI step counters behind `progress` -- null until the first
  // progress ws message of a run arrives, or for a non-comfyui_workflow job.
  progress_step: number | null;
  progress_max: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export type ProgressEvent =
  | {
      type: "job" | "node";
      job_id?: string;
      node_id: string;
      status: string;
      progress?: number;
      error?: string | null;
    }
  | {
      type: "node_deleted";
      node_id: string;
    }
  // Something in the project's comment threads changed -- possibly an agent
  // writing through MCP, which this tab would otherwise never hear about.
  | { type: "annotations" }
  // Something in the project's grid/container structure changed (dashboard
  // renamed/created/result changed, track created/deleted/moved, node updated
  // or moved) -- triggers a debounced reload without pressing F5.
  | { type: "grid_changed"; dashboard_id?: string | null };

// ---------- Template creation wizard ----------
export interface WorkflowNodeInfo {
  node_id: string;
  class_type: string;
  title: string | null;
  // Same value space as AssetKind -- see workflow_analyzer.WorkflowNodeInfo's
  // own docstring for why this is a kind string rather than a mask-only bool.
  likely_kind: string | null;
  input_key?: string;
}

export interface DetectedField {
  key: string;
  label: string;
  type: string;
  node_id: string;
  input_key: string;
  default: unknown;
  // Set only for a ComfyUI combo widget, read from the chosen backend's
  // /object_info at analyze time -- a workflow.json records the picked value
  // but never the list it came from. Present => type is "enum".
  options?: string[] | null;
  // True => this same (node_id, input_key) is also a param_schema variable
  // (settable per node instance) -- informational only, shown as a hint;
  // CapabilityTextFieldsModal edits it the same way as any other field here.
  is_variable?: boolean;
}

export interface WorkflowAnalysis {
  input_image_nodes: WorkflowNodeInfo[];
  output_nodes: WorkflowNodeInfo[];
  detected_fields: DetectedField[];
  duplicate_titles: string[];
}

// A capability's config.param_mapping entry (comfyui_workflow execution
// type only -- see backend/app/core/template_engine.py's build_workflow).
// node_id is what actually gets resolved against workflow_json; title is
// carried along only for error messages / display, captured once at wizard
// time from the same workflow_json snapshot so it can never drift out of
// sync with it the way a title-only lookup could (two nodes sharing a
// title, ComfyUI doesn't enforce uniqueness -- 2026-07-18 incident).
export interface ParamMappingEntry {
  node_id: string;
  title: string | null;
  input_key: string;
}

// Settings' Storage section (backend/app/api/routes/system.py,
// core/storage_migration.py) -- picking/migrating MEDIA_DIR from the UI.
export interface StorageInfo {
  media_dir: string;
  disk: { total: number; used: number; free: number };
  size_bytes: number;
  file_count: number;
  asset_count: number;
}

export interface DirEntry {
  name: string;
  path: string;
  writable: boolean;
}

export interface DirBrowseResult {
  path: string;
  parent: string | null;
  entries: DirEntry[];
}

export type MigrationStatusValue = "idle" | "copying" | "verifying" | "done" | "error";

export interface MigrationStatus {
  status: MigrationStatusValue;
  new_path: string | null;
  files_done: number;
  files_total: number;
  bytes_done: number;
  bytes_total: number;
  error: string | null;
}

// Settings' orphan-file scan (core/storage_gc.py) -- files under MEDIA_DIR
// with no matching Asset.storage_key row, left behind by a cascade delete
// (Project/Track) that cleaned up DB rows but never the files.
export interface OrphanFile {
  path: string;
  size_bytes: number;
  modified_at: number;
  mime_type_guess: string;
}

export interface OrphanScanResult {
  orphan_files: OrphanFile[];
  missing_file_count: number;
  // Non-empty means the scan is incomplete (e.g. couldn't stat a path) --
  // "0 orphans" must never be read as "everything's clean" when this isn't
  // empty (2026-08-07 incident: a symlinked subdirectory was silently
  // invisible to every count until this was added).
  scan_errors: string[];
}

// A real Asset row (real file, real DB row) with neither node_id nor
// project_id set -- invisible to every UI surface (Board lists project_id
// rows, Grid lists node_id rows). Distinct from OrphanFile: this one IS
// tracked, it's just unreachable from anywhere.
export interface UnownedAsset {
  id: string;
  storage_key: string;
  mime_type: string;
  size_bytes: number | null;
  created_at: string;
  // True if some asset.refasset node or dashboard result still points at
  // this id despite the missing project_id -- delete is refused for these,
  // only adopt is offered.
  referenced: boolean;
}

export interface UnownedAssetScanResult {
  unowned_assets: UnownedAsset[];
}

// Agent chats (backend/app/api/routes/agent_chats.py -> agent_runner/runner.py).
// A chat lives in the runner, not the DB: it has to outlive the orchestrator
// restarting. Statuses: idle | running | awaiting_approval | stopped | error |
// interrupted. "project" chats are bound to one project and only have its MCP
// tools; "dev" chats work on the codebase itself (cwd = the dev copy).
export type AgentChatKind = "project" | "dev" | "pc";

export interface AgentChat {
  id: string;
  kind: AgentChatKind;
  title: string;
  project_id?: string;
  project_name?: string;
  repo?: string;
  /** "pc" chats: which computer and folder Claude works in there. */
  pc?: { device_id: string; name: string; folder: string; inbox: string };
  /** A code task another agent gave to this PC chat (scripts/pc_task.py). */
  pc_task?: { from_chat: string | null; name: string; returned: number };
  // Night mode: a dev chat started by another agent's bug report (report_bug)
  // rather than by the person, and where it is in the pipeline.
  origin?: "agent";
  stage?: string;
  verdict?: string;
  outcome?: string;
  status: string;
  // What the next turn will run on (picked in the chat header) vs what the
  // CLI reported the last turn actually ran on.
  requested_model: string;
  model?: string;
  // Absent on chats from before providers existed: those are Claude.
  provider?: AgentProviderId;
  // Per-chat knobs, where the provider has them: reasoning effort (null = the
  // CLI's own default) and the faster-output mode.
  effort?: string | null;
  fast_mode?: boolean;
  orchestrator_mode?: boolean;
  auto_resume_on_reset?: boolean;
  quota_reset_at?: number | null;
  // Dev chats: how tool calls get approved -- auto (classifier), default
  // (ask for everything not allowlisted) or acceptEdits.
  permission_mode?: string;
  /** The modes this chat may use; absent where there is no choice. */
  permission_modes?: string[];
  // Whether a message may carry pictures from the person's machine.
  accepts_images?: boolean;
  accepts_files?: boolean;
  supports_compact?: boolean;
  context_tokens?: number | null;
  context_window?: number | null;
  // Filed away by the person: hidden from the list unless "show done" is on.
  done?: boolean;
  // When the runner's sweeper will delete it (unix seconds); null if never.
  deletes_at?: number | null;
  // Handoff state (docs/agent-handoff/stage1-brief.md)
  // Our own compact (/trim): this chat was continued in a new one / is the new one.
  trimmed_to?: { chat_id: string; at: number };
  trimmed_from?: { chat_id: string; at: number };
  // Manual transfer to another provider/model.
  transferred_to?: { chat_id: string; provider: string; model: string; target_label?: string; at: number };
  transferred_from?: { chat_id: string; provider: string; model: string; target_label?: string; at: number };
  handed_off_to?: {
    chat_id: string;
    target: string;
    target_label?: string;
    reason: string;
    at: number;
  };
  handoff_from?: {
    chat_id: string;
    target: string;
    target_label?: string;
    reason: string;
    chain: string[];
  };
  pending_handoff?: {
    request_id: string;
    target: string;
    target_label?: string;
    task: string;
    reason: string;
    done_so_far?: string;
    focus?: string[];
    expires_at: number;
    scarce?: boolean;
    limits_detail?: HandoffLimitsDetail;
  };
  /** Messages written while the agent was busy; they go out as the next turn. */
  queue?: { id: string; text: string; images: string[]; files: { name: string; size: number }[]; ts: number }[];
  created_at: number;
  updated_at: number;
  last_seq: number;
}

// A picture going out with a message: base64 without the data: prefix.
export interface AgentImageUpload {
  media_type: string;
  data: string;
}

// Any file going out with a message (dev chats): base64 without a prefix.
export interface AgentFileUpload {
  name: string;
  data: string;
}

export type AgentEvent = { seq: number; ts: number } & (
  // images: attachment names, served by agentChatsApi.attachmentUrl.
  | { type: "user"; text: string; origin?: "agent" | "other_agent" | "handoff" | "system"; from_chat?: string; from_chat_title?: string; images?: string[]; injected?: boolean; files?: { name: string; size: number }[] }
  | { type: "text"; text: string; origin?: "system" }
  | { type: "image"; images: string[] }
  | { type: "media"; asset_id: string; mime_type: string; name: string; caption: string }
  | { type: "tool_use"; id: string; name: string; input: string }
  | { type: "tool_result"; tool_use_id: string; is_error: boolean; content: string }
  | { type: "result"; is_error: boolean; subtype?: string; duration_ms?: number; cost_usd?: number; num_turns?: number }
  | { type: "prompt_suggestion"; text: string }
  | { type: "error"; text: string }
  | { type: "quota_resume"; auto_resume: boolean; resume_at: number | null }
  | { type: "status"; status: string }
  | { type: "model"; model: string }
  | { type: "mode"; mode: string }
  | { type: "desktop_stale" }
  | { type: "permission_request"; request_id: string; tool: string; description: string; input: string; allowed_decisions?: PermissionDecision[] }
  | { type: "permission_decision"; request_id: string; decision: PermissionDecision | "cancelled" | "deny_unattended" }
  | { type: "ask_user_question"; request_id: string; input: AskUserQuestionInput }
  | { type: "ask_user_answer"; request_id: string; answers: Record<string, string> }
  | { type: "handoff_request"; request_id: string; target: string; target_label: string; reason: string; task: string; task_preview: string; expires_at: number; timeout_seconds: number; scarce?: boolean; limits_detail?: HandoffLimitsDetail }
  | { type: "handoff_declined"; request_id: string; target: string; target_label: string; timeout?: boolean }
  | { type: "handoff_out"; request_id?: string; chat_id: string; target: string; target_label: string; reason: string; at: number }
  | { type: "night"; text: string }
  | { type: "queue"; count: number }
);

export type PermissionDecision = "allow" | "allow_session" | "deny";

export type HandoffDecision = "allow_once" | "allow_always" | "deny_once" | "deny_always";

export interface HandoffLimitsDetail {
  window_id: string;
  label?: string;
  group?: string;
  used: number;
  resets_at?: number | null;
  duration?: number | null;
  ahead?: number | null;
}

export interface HandoffTarget {
  target: string;
  label: string;
  mode: "auto" | "ask";
  scarce?: boolean;
  note?: string;
  limits_detail?: HandoffLimitsDetail;
}

export interface HandoffRules {
  rules: Record<string, "allow" | "deny">;
}

// Hand-written description of a handoff target, shown to agents choosing one.
export interface HandoffProfile {
  good_for: string;
  appetite: string;
  draws_natively: boolean;
}

export interface HandoffProfiles {
  profiles: Record<string, HandoffProfile>;
  targets: { target: string; label: string }[];
}

// The built-in AskUserQuestion tool's own input schema (reverse-engineered
// against a live `claude -p --input-format stream-json` run, 2026-10-01 --
// not documented anywhere the runner could import it from).
export interface AskUserQuestionOption {
  label: string;
  description?: string;
}
export interface AskUserQuestionItem {
  question: string;
  header: string;
  options: AskUserQuestionOption[];
  multiSelect?: boolean;
}
export interface AskUserQuestionInput {
  questions: AskUserQuestionItem[];
}

export interface AgentModel {
  id: string;
  label: string;
  efforts?: string[];
  // Claude: the exact model an alias ("opus") currently resolves to.
  resolved?: string;
  // Antigravity: the Orchestrator model id paired with this planner model.
  orchestrator?: string;
  // Antigravity: the usage-limit pool this model draws from.
  group?: string;
}

// Which agent CLI answers a chat. The runner owns the list (providers.py):
// each has its own models and, for dev chats, its own permission modes.
export type AgentProviderId = "claude" | "codex" | "agy";

export interface AgentProviderInfo {
  id: AgentProviderId;
  label: string;
  // Installed on the runner's machine.
  available: boolean;
  models: AgentModel[];
  default: string;
  permission_modes: string[];
  pc_modes?: string[];
  // Project chats need a CLI that can be limited to the orchestrator's tools.
  supports_project: boolean;
  supports_compact?: boolean;
  // Reasoning-effort levels the CLI takes (empty = no such knob) and the
  // models that have its faster-output mode (empty = no fast mode).
  efforts: string[];
  fast_models: string[];
  orchestrator_models?: string[];
}

// Usage limits per provider, as the runner last read them (providers.py
// LimitsStore). Utilization is 0..1; times are epoch seconds.
export interface AgentLimitWindow {
  id: string;
  utilization: number | null;
  resets_at: number | null;
  label?: string;
  group?: string;
  disabled?: boolean;
}
export interface AgentLimits {
  status: string | null;
  updated_at: number;
  windows: AgentLimitWindow[];
}

// agent_runner/cli_updates.py: installed vs newest version of an agent CLI.
export interface AgentCliUpdateResult {
  at: number;
  ok: boolean;
  exit_code: number;
  before: string | null;
  after: string | null;
  output: string;
}
export interface AgentLogin {
  provider: AgentProviderId;
  logged_in: boolean | null; // null = couldn't ask the CLI
  expires_at?: string | null;
  session: {
    state: "running" | "done" | "failed";
    url: string | null;
    device_code: string | null; // shown to the person (Codex)
    takes_code: boolean; // the person pastes one back (Claude, Antigravity)
    code_sent: boolean;
    expires_at: number;
    output: string;
  } | null;
}
export interface AgentCliVersion {
  provider: AgentProviderId;
  installed: string | null;
  latest: string | null;
  outdated: boolean;
  updating: boolean;
  last_update: AgentCliUpdateResult | null;
  busy_chats: number;
}

// Night mode (agent_runner/night.py): one session per night, decided as a
// whole in the morning.
export interface NightReportSummary {
  id: string;
  title: string;
  stage: string;
  verdict: string | null;
  outcome: string | null;
}

export interface NightSession {
  id: string;
  branch: string;
  branch_created: boolean;
  base: string;
  stash: string | null;
  started_at: number;
  reports: NightReportSummary[];
  commits: { sha: string; report_id: string; summary: string; files: string[] }[];
  notes: { ts: number; text: string }[];
  outcome?: "accepted" | "rejected";
  outcome_detail?: string;
  finished_at?: number;
}

export interface NightStatus {
  available: boolean;
  accept_reports: boolean;
  busy: boolean;
  queued: number;
  session: NightSession | null;
  history: NightSession[];
}

/** What a `node:`/`board:`/`asset:` reference in a design doc stands for right
 * now (routes/design_docs.py). `missing`: deleted, or never existed. */
export interface DesignDocRef {
  missing: boolean;
  label: string | null;
  asset: Asset | null;
  text: string | null;
}

export interface DesignDoc {
  doc_id: string | null;
  lang: string;
  content: string;
  updated_at: string | null;
  refs: Record<string, DesignDocRef>;
}

/** A design doc as a thing on the projects page: global ones live in a folder
 * (category_id), a project's own hangs off its project (project_id). */
export interface DesignDocSummary {
  id: string;
  title: string;
  project_id: string | null;
  category_id: string | null;
  created_at: string;
}

// --- Live Blender scenes (backend core/blender_scene.py) ---------------------
export interface SceneInputInfo {
  asset_id: string;
  kind: string;
  file: string;
  auto_import: boolean;
  objects: string[];
  triangles?: number;
  simplified_from?: number;
  note?: string;
}

/** An Unreal/Blender editor connected over the bridge (routes/bridge.py). */
export type BridgeApp = "unreal" | "blender" | "pc";

export interface BridgeClient {
  id: string;
  device_id: string;
  app: BridgeApp;
  name: string;
  version: string;
  /** "view": stills of it can be asked for; "live": a live viewport too; "agent": runs PC chats. */
  features: string[];
  connected_at: string;
  /** The computer's address, for Unreal's own Pixel Streaming page. */
  host: string | null;
  busy: number;
  /** Agent CLIs ready on this PC independently of the server's installations. */
  providers?: AgentProviderId[];
  autostart?: boolean | null;
  folders?: string[];
  /** The same folders by project; a chat starts in a project's first one and may use all of them. */
  projects?: { name: string; folders: string[] }[];
  /** Open Claude Desktop chats in folders that this PC does not share. */
  desktop_hidden?: number;
  problem?: string;
}

/** An app the person approved (routes/bridge.py BridgeDevice). */
export interface BridgeDevice {
  id: string;
  app: BridgeApp;
  name: string;
  created_at: string | null;
  expires_at: string;
  last_seen_at: string | null;
  online: boolean;
}

/** A plugin asking to pair; `code` is also shown in the app itself. */
export interface BridgePairRequest {
  id: string;
  app: BridgeApp;
  name: string;
  code: string;
  remote: string;
  created_at: string;
}

export interface BridgeSendResult {
  client: BridgeClient;
  ok: boolean;
  pending?: boolean;
  message: string;
}

export interface SceneSummary {
  id: string;
  /** A call is running in the scene right now (an agent's scene_run, a render). */
  busy?: boolean;
  name: string;
  state: "starting" | "running" | "closed";
  owner: string | null;
  created_at: number; // unix seconds
  last_activity: number;
  inputs: SceneInputInfo[];
  runs: number;
  renders: number;
  rss_mb: number | null;
  peak_rss_mb: number;
  disk_bytes: number;
  error: string | null;
  has_preview: boolean;
  has_checkpoint: boolean;
  preview_url?: string;
  render_url?: string;
}

export interface SceneListing {
  scenes: SceneSummary[];
  live: number;
  max_live: number;
  disk_bytes: number;
  mem_available_mb: number;
  available: boolean;
}

export interface SceneObjectInfo {
  name: string;
  type: string;
  parent: string | null;
  dimensions: number[];
  vertices?: number;
  faces?: number;
  modifiers?: string[];
  materials?: string[];
  bone_count?: number;
}

/** The Scenes page viewport's camera: az 0 = front, 90 = the model's right side; el 0 = level, 90 = from above. */
export interface SceneViewParams {
  az: number;
  el: number;
  /** Only for the legacy "frame the content" camera; a free camera (target + dist) ignores it. */
  zoom?: number;
  /** Free camera: the world point it looks at and how far away it is. Steady while an animation changes the model's size. */
  target?: [number, number, number];
  dist?: number;
  select: string[];
  only: boolean;
  size: number;
  frame?: number | null;
  /** Share of hair strands drawn, 0..1 (0.1 = a light stand-in; 1 = the real groom, can take minutes). */
  hair?: number;
  fast?: boolean;
  textures?: boolean;
  /** Changes when the scene did (an agent edited it): forces a redraw of an unchanged camera. */
  nonce?: number;
  /** {armature: action} shown for this picture only. */
  anim?: Record<string, string>;
}

/** Where a free camera should look to see some objects however they move (GET /api/scenes/{id}/frame). */
export interface SceneFrameInfo {
  center: number[];
  radius: number;
  dist: number;
  min: number[];
  max: number[];
}

/** An armature that deforms the picked meshes, with the actions that fit its bones (GET /api/scenes/{id}/animations). */
export interface SceneAnimation {
  armature: string;
  current: string | null;
  meshes: string[];
  actions: { name: string; start: number; end: number }[];
}

export interface SceneInfo {
  scene: SceneSummary;
  blender: {
    frame_range: [number, number];
    fps: number;
    objects: SceneObjectInfo[];
    actions: { name: string; frame_range: number[] }[];
    bounds: { min: number[]; max: number[] };
  };
}

/** What converting a mesh learned (GET /api/assets/{id}/view-info): for an FBX its
 * animation clips, bone count, whether it has a mesh of its own (else the
 * viewer draws a stick skeleton) and whether any clip moves the root. */
export interface MeshViewInfo {
  clips?: { name: string; frames: number; seconds: number; root_motion: boolean }[];
  fps?: number;
  bones?: number;
  has_mesh?: boolean;
  /** Every mesh the file holds (a file can carry several models). */
  meshes?: { name: string; vertices: number }[];
  /** What each drawable part is (Alembic): a mesh, or a groom of `strands` strands of which `sent` were sent. */
  parts?: { name: string; kind: string; strands?: number; sent?: number; has_color?: boolean }[];
  /** Alembic: the file is a per-frame cache and only `frame_start` is shown. */
  source?: { format: string; frames: number; frame_start: number; frame_end: number; static_first_frame: boolean };
  root_motion?: boolean;
}

export type PowerState = "idle" | "waiting_idle" | "countdown" | "shutting_down" | "error";

export interface PowerConfig {
  url: string;
  node: string;
  token_id: string;
  has_token_secret: boolean;
  verify_ssl: boolean;
  delay_seconds: number;
  configured: boolean;
}

export interface PowerConfigUpdate {
  url?: string;
  node?: string;
  token_id?: string;
  token_secret?: string;
  clear_token_secret?: boolean;
  verify_ssl?: boolean;
  delay_seconds?: number;
}

export interface PowerStatus {
  state: PowerState;
  reason: string;
  requested_by: "user" | "agent" | null;
  requested_by_chat_id: string | null;
  delay_seconds: number;
  scheduled_at: number | null;
  countdown_started_at: number | null;
  shutdown_at: number | null;
  remaining_seconds: number | null;
  active_blockers: string[];
  error: string | null;
  last_cancelled_reason: string | null;
  last_cancelled_at: number | null;
}

export interface PowerOverview {
  config: PowerConfig;
  status: PowerStatus;
  pcs?: Pick<BridgeClient, "id" | "device_id" | "name">[];
}

export interface PowerTestResult {
  ok: boolean;
  version?: string;
  has_power_mgmt?: boolean | null;
  node_reachable?: boolean | null;
  detail: string;
}

export type CloudProviderId = "onedrive" | "gdrive";

export interface CloudBackupQuota {
  total: number | null;
  used: number | null;
  free: number | null;
}

export interface CloudBackupEntry {
  filename: string;
  id: string;
  created_at: string | null;
  archive_bytes: number;
  media_bytes: number | null;
  asset_count: number | null;
  media_file_count: number | null;
  db_tables: number | null;
  compression: string;
  encrypted: boolean;
  sha256: string | null;
}

export interface CloudProviderStatus {
  id: CloudProviderId;
  connected: boolean;
  account: string | null;
  quota: CloudBackupQuota | null;
  backups: CloudBackupEntry[];
  error: string | null;
  refreshed_at: number | null;
}

export interface CloudBackupConfig {
  enabled: boolean;
  folder: string;
  keep: number;
  schedule_day: number;
  schedule_hour: number;
  has_password: boolean;
}

export interface CloudBackupConfigUpdate {
  enabled?: boolean;
  folder?: string;
  keep?: number;
  schedule_day?: number;
  schedule_hour?: number;
  password?: string;
  clear_password?: boolean;
}

export type CloudBackupOpStatus =
  | "idle"
  | "preparing"
  | "archiving"
  | "uploading"
  | "pruning"
  | "downloading"
  | "verifying"
  | "applying"
  | "restarting"
  | "done"
  | "error";

export interface CloudBackupProviderResult {
  ok: boolean;
  filename?: string;
  archive_bytes?: number;
  pruned?: string[];
  error?: string;
}

export interface CloudBackupOperation {
  status: CloudBackupOpStatus;
  kind: "backup" | "restore" | null;
  trigger: "manual" | "scheduled" | null;
  provider: string | null;
  progress_pct: number;
  bytes_done: number;
  bytes_total: number;
  speed_bps: number;
  eta_seconds: number | null;
  detail: string;
  error: string | null;
  cancellable: boolean;
  started_at: number | null;
  finished_at: number | null;
  results: Record<string, CloudBackupProviderResult>;
}

export interface CloudBackupLastBackup {
  at: string;
  trigger: "manual" | "scheduled";
  filename: string;
  archive_bytes: number;
  media_bytes: number;
  ok: boolean;
  results: Record<string, CloudBackupProviderResult>;
}

export interface CloudBackupLastRestore {
  at: string;
  provider: CloudProviderId;
  filename: string;
  ok: boolean;
}

export interface CloudBackupOverview {
  rclone_available: boolean;
  rclone_version: string | null;
  rclone_modern: boolean;
  zstd_available: boolean;
  config: CloudBackupConfig;
  next_run_at: string | null;
  last_backup: CloudBackupLastBackup | null;
  last_restore: CloudBackupLastRestore | null;
  providers: Record<CloudProviderId, CloudProviderStatus>;
  operation: CloudBackupOperation;
}
