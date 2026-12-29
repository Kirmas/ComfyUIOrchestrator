## Agent chats (`agent_runner/`, `routes/agent_chats.py`, `AgentChat.tsx`)

The **Agent** tab has two kinds of chat with a Claude Code CLI agent: a
*project* chat, bound to the current project and working only through this
app's own `/mcp` (no shell, no files), and a *dev* chat, which is Claude Code
in this very dev copy -- it can change and deploy the site, and whatever its
permission rules don't allow comes to the page as Allow / Deny buttons
(opt-in via `RUNNER_DEV_ENABLED=1`; several dev chats may run at once -- see
**working-copy lease** below -- and a dev chat shares this working tree with any
terminal session, so don't run both on the same change). A dev chat can run on **Claude Code, Codex or Antigravity** (one `Provider` class each in `agent_runner/providers.py`, chosen by the brand-icon buttons next to "+"; project chats can use any of them too -- Codex in a read-only sandbox with only the orchestrator's MCP, Antigravity edits-only in one fixed folder -- but only Claude can be limited to nothing but MCP and ask Allow / Deny; the other two run headless with a fixed permission policy per chat, and night reports stay on Claude). The sessions live in a **separate user-level service, `comfy-agent-runner`**
(runs as keresh, `127.0.0.1:8765`), not in this process -- a restart of
`comfy-orchestrator-api` must not kill an agent mid-turn, and the transcript
stream (SSE keyed by a per-chat sequence) resumes by itself through the proxy.
The proxy authenticates to the runner with this instance's own `API_TOKEN`,
so the runner's `RUNNER_TOKENS` must list it (`agent_runner/install.sh`).
`deploy.sh` does not restart the runner. Details: `agent_runner/README.md`.
**Messages while an agent works** (`runner.py post_message`/`drain_queue`/
`queue_now`, providers' `inject`): writing to a busy chat is never a 409. Plain
text goes into the turn in flight (`Provider.inject`: Claude writes a stream-json
line to stdin -- the CLI reads it after the current tool result, verified live;
Codex uses `turn/steer` with `expectedTurnId`, refused steers fall back to the
queue; Antigravity can't -- `agy -p` runs a second message as a *separate* turn
after the first, verified live -- so it queues). Pictures/files, and anything
`inject` refuses, wait in `chat.meta["queue"]` and run as the next turn once the
current one ends; "send now" (`/queue/{id}/now`) interrupts the turn first.
A MCP agent that starts a node passes `run_node(chat_id=...)` (or
`notify_when_done`) and `core/node_watch.py` messages that chat when the node is
done/failed through the same path, so it need not poll (in-memory, a deploy
forgets it). A model sometimes skips the text it meant to write before an
`AskUserQuestion`; put the whole context in the question itself.

**Working-copy lease** (`agent_runner/edit_lock.py`, `runner.gate_change`,
`comfy_hook_bridge.py`): any number of dev chats talk at once, but only one may
CHANGE files. The first change (a file-writing tool, or a shell command not on
the read-only/`git add|commit` allow-list -- unknown counts as a change) takes
the lease until that chat's turn ends; another chat's change is refused with the
holder's name and gets a message when the copy is free. Reading, answering the
person and committing stay open. Enforced by a **PreToolUse hook** (works even in
bypass/auto permission modes -- verified on a live CLI): Claude via `--settings`,
Antigravity via the existing hook bridge. Codex's `preToolUse` hook exists but is
not wired (untested), so Codex takes the lease for the whole turn (`lease_mode`).
Night mode's `lock` refuses changes outright.

**Trim** (`agent_runner/soft_compact.py`, `runner.trim_chat`, the 🗜 button / `/trim`): a *manual* compact of our own. A CLI keeps the whole history, pictures as base64, and once a request passes the model API's limit (Gemini side: "message size ... exceeds 30.000MB") even the CLI's own `/compact` fails, since it must send that same history. `/trim` opens a **new** chat (same kind/provider/model/project) whose first turn gets a text digest from `events.jsonl` in front (pictures and tool output dropped, old messages shortened, recent ones near whole, shown assets kept by id) and marks the old one `trimmed_to` (banner + 🗜 in the list; not frozen, the person archives/deletes it). Never automatic, by the person's choice.

**Agent dock** (`AgentDock.tsx`, `state/agentDock.ts`): the project chats
are also reachable from the grid, board and design doc through a 💬 bubble
(bottom sheet on a phone, side panel when wide). It reuses the tab's own
`ChatView` (a `dock` prop, not a copy), and lists project chats only, never
dev chats. Every message sent from it starts with an English line
saying which view it came from. That line can't be switched off, by the
user's choice: to send without it, use the Agent tab. Grid cells and idea board
stickers attach via 🎯 pick-mode, the selection bar, the sticker action, or the
reference picker (in both the dock and project chats in the Agent tab); grid
cells go as node_id/dashboard_id text plus the face picture, board stickers as
board_id/board_item_id/asset_id text plus image preview. Full-size previews
(3D angles, video frames, images, compares, and `SceneViewport`) open
`ImageMarkup` and attach the annotated result inline to the active project
chat's unsent draft without creating an Orchestrator asset or sending
immediately. Unsent text/pictures persist per chat in IndexedDB (`chatDrafts.ts`),
attached cells and board stickers per project in localStorage.
**Night mode** (`agent_runner/night.py`): while the person has it switched on,
agents can file bugs in this app with the MCP tool `report_bug`; a dev agent
works each one unattended, refuses non-bugs with reasons, fixes real ones, and
the *runner* (not the agent) backs up prod, stashes work in progress, deploys,
health-checks, and commits on a `night/<session>` branch only once prod came
up -- else discards and redeploys. The morning accept/reject is for the whole
night (fast-forward main, or redeploy main); no partial picks, by the user's
choice. If you find the dev copy on a `night/*` branch with a stash named
"night session ...", a night session is open: decide it in the Agent tab
rather than by hand.

**Handoff** (`agent_runner/handoff.py`, config `handoff.json` in the runner's
data dir): a project-chat agent can pass its task to another provider+model
**one way** -- the source chat freezes for good, nothing comes back, so the
sender never verifies a result. The runner enforces everything, never the
agent's prompt: a chain ban per model *identity* (no returning the task through
another CLI), allow/deny rules per *target* (`provider:model`) learned from the
person's four-button card, a timeout that is a soft no, and limits judged per
pool by pace (100% or far ahead of the window's elapsed time = hidden from the
agent outright; moderately ahead = "scarce", which always asks Yes/No; under 30%
used is always ok). Model profiles (`good_for`/`appetite`/`draws_natively`) are
**hand-written and editable, never inferred**: the person refused a "learn
capabilities from observation" stage, and `draws_natively` means the model's
*own* image generator -- every agent can draw through the orchestrator anyway.
The new chat's first message is system-assembled (English service text, the
person's own messages verbatim and carried down the whole chain). On
Antigravity, project chats run hook mode `project`, which refuses commands and
file writes (`comfy_hook_bridge.py`). Briefs: `docs/agent-handoff/`.

## ComfyUI's log on the page (`core/comfy_log.py`, Logs > ComfyUI)

Polls each ComfyUI's `/internal/logs/raw` (a 300-entry ring, kept longer here) and says working / silent / down / free; the grid cell shows only trouble (`ComfyTrouble`). **A read timeout is not "down"**: ComfyUI blocks its whole process while loading a model; only a failed connection is down. Test: `scripts/comfy_log_unit_test.py`.
