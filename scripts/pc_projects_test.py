"""Projects of the PC companion: from Claude Desktop, from old settings, by hand.

    python3 scripts/pc_projects_test.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="pc_projects_"))
os.environ.update(HOME=str(tmp), APPDATA=str(tmp / "Roaming"))
os.environ.pop("LOCALAPPDATA", None)
REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "backend/app/bridge_plugins/pc/OrchestratorPC"), str(REPO / "backend/app/bridge_plugins/blender/orchestrator_bridge")]
import companion  # noqa: E402
import desktop_chats  # noqa: E402
from common import Config  # noqa: E402

for name in ("UE5", "Promo", "Final", "own"):
    (tmp / name).mkdir()
P = {name: str(tmp / name) for name in ("UE5", "Promo", "Final", "own")}


def setup(values: dict, *answers: str) -> list:
    said = iter(answers)
    companion.ask = lambda q: next(said)
    data = Path(tempfile.mkdtemp(dir=tmp))
    cfg = Config(data)
    cfg.save(**values)
    companion.folders_to_project(cfg)
    if answers:
        companion.ask_projects(cfg)
    assert next(said, None) is None, "a question was not asked"
    return [(p["name"], p["folders"]) for p in Config(data).projects]


# no Desktop: folders by hand become a project
assert setup({}, P["own"], P["UE5"], "", "Game") == [("Game", [P["own"], P["UE5"]])]
assert setup({}, P["own"], "", "") == [("own", [P["own"]])]

org = tmp / "Roaming/Claude/claude-code-sessions/a/o"
org.mkdir(parents=True)
for n, (folder, at) in enumerate([(P["Final"], 5), (P["Promo"], 9), (P["Promo"], 1), (str(tmp / "gone"), 7)]):
    (org / f"local_{n}.json").write_text(json.dumps({"sessionId": f"local_{n}", "cliSessionId": str(n), "cwd": folder, "lastActivityAt": at, "isArchived": True}))
presets = tmp / "Roaming/Claude/ccd-session-presets.json"


def environments(*own: dict) -> None:
    presets.write_text(json.dumps({"byAccount": {
        "a": {"presets": list(own), "builtIns": {}},
        "other": {"presets": [{"id": "x", "name": "Work", "target": {"kind": "local", "cwd": P["own"]}}]},
    }}))


def env(id_: str, name: str, cwd: str, *more: str, **target) -> dict:
    return {"id": id_, "name": name, "lastUsedAt": 5, "target": {"kind": "local", "cwd": cwd, **({"additionalFolders": list(more)} if more else {}), **target}}


# no environments: the folders of Desktop's chats
promo, final = ("Promo", [P["Promo"]]), ("Final", [P["Final"]])
assert setup({}, "") == [promo, final], "Enter takes Desktop's projects, no folder is asked"
assert setup({}, "2") == [final]
assert setup({}, "n", P["own"], "", "") == [("own", [P["own"]])]
# settings from before: one project, started where Desktop's chats are
old = {"folders": [P["UE5"], P["Promo"]]}
assert setup(old) == [("Promo", [P["Promo"], P["UE5"]])]

# an environment is the project; ssh, WSL, a whole drive, another account and a gone folder are not
ssh = env("s", "Home", "/root/x", kind="ssh")
environments(env("f", "Babylon", P["Promo"], P["UE5"]), ssh, env("w", "Wsl", P["own"], wslDistro="Debian"), env("d", "Drive", "/"), env("g", "Gone", str(tmp / "gone")))
babylon = ("Babylon", [P["Promo"], P["UE5"]])
assert setup({}, "") == [babylon, final]
assert setup(old) == [babylon], "the folders allowed before are that environment"
assert setup(old, "") == [babylon, final], "only what is new is offered"
assert setup(old, "n", "n") == [babylon]
assert setup({"folders": [P["Promo"], P["own"]]}) == [("Promo", [P["Promo"], P["own"]])], "other folders: not taken for it"

# it follows Desktop
cfg = Config(Path(tempfile.mkdtemp(dir=tmp)))
cfg.save(**old)
companion.folders_to_project(cfg)
mine = {"name": "by hand", "folders": [P["own"], P["Promo"]]}
cfg.save(projects=[mine, *cfg.projects])
assert cfg.project_of(P["Promo"])["name"] == "Babylon", "the project that starts there"
assert cfg.project_of(P["own"])["name"] == "by hand"


def followed() -> list:
    desktop_chats.follow(cfg)
    assert Config(cfg.data).projects == cfg.projects and cfg.projects[0] == mine
    return [(p["name"], p["folders"]) for p in cfg.projects[1:]]


environments(env("f", "Game", P["Promo"], P["Final"]))
assert not cfg.allowed(P["Final"])
assert followed() == [("Game", [P["Promo"], P["Final"]])]
assert cfg.allowed(P["Final"]) and not cfg.allowed(P["UE5"])
environments(ssh)
assert followed() == [("Game", [P["Promo"], P["Final"]])], "deleted there: stays"
presets.write_text('{"byAcc')
assert followed() == [("Game", [P["Promo"], P["Final"]])], "half-written: stays"
print("ALL OK")
