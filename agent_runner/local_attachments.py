"""Turn local deliverable links into chat media using the existing asset API."""
from __future__ import annotations

import json
import mimetypes
import os
import re
import stat
import uuid
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS = 5
TEXT_SUFFIXES = {".txt", ".log", ".md", ".csv", ".memreport"}
FILE_SUFFIXES = TEXT_SUFFIXES | {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".zip"}
MARKDOWN = re.compile(
    r"(?ms)^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[^\n]*$|\Z)"
    r"|(?P<ticks>`+)[^\n]*?(?P=ticks)"
    r"|(?<![!\\])\[[^\]\n]+\]\((?:<(?P<angle>/[^>\n]+)>|(?P<plain>/[^()\s]+))\)"
)
LINE_REFERENCE = re.compile(r":\d+(?::\d+)?$")


def linked_files(text: str):
    for match in MARKDOWN.finditer(text):
        target = match["angle"] or match["plain"]
        if target and not target.startswith("//") and not LINE_REFERENCE.search(target):
            yield Path(target)


def allowed_file(path: Path, repo: Path) -> bool:
    if path.suffix.lower() not in FILE_SUFFIXES or any(
        part.startswith(".") for part in path.parts[1:]
    ):
        return False
    roots = [repo.resolve(), Path("/tmp"), *(
        Path(root).resolve() for root in os.environ.get("RUNNER_ATTACHMENT_ROOTS", "").split(os.pathsep)
        if root and Path(root).is_absolute()
    )]
    if any(path.is_relative_to(root) and root != Path("/") for root in roots):
        return True
    # Unreal installations live on the media disk, but only their reports
    # should be auto-published from that disk by default.
    media = Path.home() / "media"
    return (
        path.is_relative_to(media)
        and path.suffix.lower() == ".memreport"
        and "Saved/Profiling/MemReports" in path.parent.as_posix()
    )


def read_deliverable(path: Path) -> bytes:
    # Walk directory descriptors so neither a symlink nor a concurrent parent
    # rename can redirect the open to a different pathname.
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", dir_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, dir_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not 0 < info.st_size <= MAX_BYTES:
                return b""
            return file.read(MAX_BYTES + 1)
    finally:
        os.close(parent)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def upload_file(api_url: str, token: str, path: Path, data: bytes) -> dict:
    boundary = uuid.uuid4().hex
    name = re.sub(r'["\\\x00-\x1f\x7f]', "_", path.name)
    mime = "text/plain" if path.suffix.lower() in TEXT_SUFFIXES else (
        mimetypes.guess_type(name)[0] or "application/octet-stream"
    )
    request = Request(
        f"{api_url.rstrip('/')}/api/assets/upload",
        data=(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with build_opener(NoRedirect).open(request, timeout=10) as response:
        asset = json.load(response)
    return {
        "type": "media",
        "asset_id": str(uuid.UUID(asset["id"])),
        "mime_type": asset.get("mime_type") or mime,
        "name": asset.get("name") or name,
        "caption": "",
    }
