Orchestrator PC runs Claude Code and Codex on this computer from the Agent tab.

1. Unpack the folder somewhere permanent such as D:\OrchestratorPC.
2. Run start.cmd. It downloads a private Python runtime on first use.
3. Enter the Orchestrator address and choose Claude, Codex or both.
4. Follow the sign-in prompts on this PC and select the projects the page may use.
   Check the folders before accepting. A project includes its subfolders.
5. Approve pairing on the Orchestrator Settings page. Check the same code appears
   on both screens.

To add Codex to an existing installation or change chat sharing, wait for work
to finish, close this window and run setup-codex.cmd. A signed-in Codex CLI may
already be detected. Setup offers to install the CLI if it is missing.
Codex runs as this Windows user with the local Codex profile, MCP servers,
project rules and permissions. The page adds its own Orchestrator and PC tools.
Settings selected only inside a Desktop window may differ.

When you enable sharing here, the page can list Codex chats and copy recent
message text for allowed folders. Both clients resume the same local Codex
thread. Use one window at a time and reopen the chat to refresh it. This needs
a recent Codex CLI and a common local profile. Projects in WSL and the cloud
are separate. New chats made here are stored by Codex in its own history.

Claude is downloaded into this folder. You can use your own Claude and its
memory, CLAUDE.md, skills, connectors, permissions, Desktop projects and chats,
or keep a separate Claude here. The main folder determines project memory.
Changes to an imported Claude Desktop environment also change its allowed folders.

In Agent > PC, select automatic startup to open start.cmd at Windows sign-in.
Clear it before moving this folder. Closing the window disconnects the PC.
Server > Shut down PC targets only the computer named in the confirmation.
Save your work first. The companion refuses while a PC chat is running.

To change the setup, run start.cmd --setup. This program updates itself from
your paired Orchestrator between turns. If start.cmd itself changes, the window
asks you to download it again. Keep data\ for local settings, login and files.
