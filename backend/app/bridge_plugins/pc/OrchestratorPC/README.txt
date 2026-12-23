Orchestrator PC: Claude on this computer, driven from the Orchestrator page.

1. Unpack the folder where it may stay, for example D:\OrchestratorPC.
2. Run start.cmd. The first run downloads Python and Claude into this folder.
3. Type the Orchestrator's address, then approve the request on its Settings
   page (the same code must show in both places).
4. Log in to Claude in the browser window that opens.
5. Press Enter to work in the projects (environments) you have in Claude Desktop.
   Change one there, and it changes here. If there are none, name the folders.
6. Press Enter to make it the same Claude you already use on this PC: its
   memory, CLAUDE.md, skills, connectors and MCP servers (also Claude Desktop's,
   for example Blender). Memory belongs to a folder: the first one of the
   project.

While the window is open, the Agent tab has a "PC" section. Closing the window
turns it all off at once.

To change any of these answers:  start.cmd --setup
It updates itself from your Orchestrator, between turns, and starts again. Only
a new start.cmd has to be downloaded by hand (the window says so): unpack it
over this folder. data\ holds your settings, login and files and is not part of
the download.

If you chose "the same as my own Claude", the open Claude Desktop chats from the
allowed folders also appear on the page, with their messages, and new chats from
the page are added to Claude Desktop. Its files are only read.
