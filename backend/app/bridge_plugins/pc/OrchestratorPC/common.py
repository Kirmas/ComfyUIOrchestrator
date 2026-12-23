"""Shared by the companion and the tools it gives to Claude: settings on disk
and calls to the orchestrator with this PC's own device key."""
import json
import mimetypes
import os
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

TEXT = {".txt", ".log", ".md", ".csv", ".ini", ".json", ".cpp", ".h", ".cs", ".py", ".patch", ".diff"}
HERE = Path(__file__).resolve().parent


class Config:
    def __init__(self, data: Path):
        self.data = data
        self.path = data / "config.json"
        self.values = json.loads(self.path.read_text("utf-8")) if self.path.is_file() else {}

    def save(self, **changes) -> None:
        self.values.update(changes)
        self.data.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, indent=1, ensure_ascii=False), "utf-8")
        if os.name != "nt":
            tmp.chmod(0o600)
        tmp.replace(self.path)

    @property
    def server(self) -> str:
        return self.values.get("server", "")

    @property
    def projects(self) -> list[dict]:
        """[{name, folders, desktop?}]: Claude starts in the first folder of a
        project and may work in all of them; `desktop`: the id of the Claude
        Desktop environment it was taken from and follows."""
        return self.values.get("projects") or []

    @property
    def folders(self) -> list[str]:
        """Everything allowed here."""
        return list(dict.fromkeys(f for p in self.projects for f in p["folders"]))

    def project_of(self, folder: str | Path) -> dict | None:
        real = Path(folder).resolve()
        # A folder can be in several projects: first the one that starts in it.
        for p in sorted(self.projects, key=lambda p: Path(p["folders"][0]).resolve() != real):
            if any(real == r or r in real.parents for r in (Path(f).resolve() for f in p["folders"])):
                return p
        return None

    @property
    def inbox(self) -> Path:
        return self.data / "inbox"

    @property
    def tasks(self) -> Path:
        return self.data / "tasks"

    def allowed(self, path: str | Path, extra: tuple = ()) -> bool:
        """Inside a folder the person named here (links resolved)?"""
        real = Path(path).resolve()
        roots = [Path(f).resolve() for f in [*self.folders, *extra]]
        return any(real == r or r in real.parents for r in roots)


class ServerError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def call(cfg: Config, method: str, path: str, body=None, *, raw: bool = False, timeout: float = 60, content_type: str = "application/json"):
    """One request. Raises ServerError when the server answered with an error,
    OSError when it did not answer (worth a retry)."""
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
    headers = {"Content-Type": content_type}
    if cfg.values.get("key"):
        headers["Authorization"] = f"Bearer {cfg.values['key']}"
    req = Request(cfg.server + path, data=body, method=method, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as res:
            data = res.read()
            return (data, res.headers) if raw else (json.loads(data) if data else None)
    except HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            text = str(json.loads(text)["detail"])
        except (ValueError, KeyError, TypeError):
            pass
        if exc.code >= 500:  # restarting: a server going down answers open requests with a 500
            raise OSError(text) from exc
        raise ServerError(exc.code, text) from exc
    except URLError as exc:
        raise OSError(str(exc.reason)) from exc


def upload(cfg: Config, path: str, name: str, data: bytes, fields: dict) -> dict:
    boundary = uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    # Text says so, for a preview in the chat; anything else is told by its content.
    kind = "text/plain" if Path(name).suffix.lower() in TEXT else mimetypes.guess_type(name)[0] or "application/octet-stream"
    safe = name.replace('"', "_").replace("\r", "_").replace("\n", "_")
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
                 f"Content-Type: {kind}\r\n\r\n".encode() + data + b"\r\n")
    return call(cfg, "POST", path, b"".join(parts) + f"--{boundary}--\r\n".encode(), timeout=600,
                content_type=f"multipart/form-data; boundary={boundary}")
