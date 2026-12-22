"""Metadata a node deliberately attaches to an asset and downstream jobs inherit.

Library tags and backend-specific Asset.meta fields have separate lifetimes.
Each namespace can carry several values when independent inputs meet.
"""

from copy import deepcopy
from typing import Any

KEY = "node_metadata"
PROJECTION = "mesh_projection"
# A flag about the JOB itself, kept in Job.input_metadata next to the inherited
# namespaces: the task is done by the chat that claimed it (agent_task.py). It
# is not a tag, so merge() skips it and no output asset inherits it.
SELF_RUN = "agent_self_run"


def is_self_run(input_metadata: dict | None) -> bool:
    return bool((input_metadata or {}).get(SELF_RUN))


def merge(groups) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for group in groups:
        for key, entries in (group or {}).items():
            if key == SELF_RUN:
                continue
            for entry in entries:
                values = result.setdefault(key, [])
                same = next(
                    (
                        v
                        for v in values
                        if v["value"] == entry["value"] and v.get("frame") == entry.get("frame")
                    ),
                    None,
                )
                if same is None:
                    values.append(deepcopy(entry))
                else:
                    same["sources"] = sorted(set(same["sources"]) | set(entry["sources"]))
    return result


def for_output(inherited, ref, source: str, managed) -> dict[str, Any]:
    meta = dict(ref.meta or {})
    # Only the orchestrator writes this part of the asset envelope.
    meta.pop(KEY, None)
    tags = merge([inherited])
    if ref.crop_frame is not None:
        for entries in tags.values():
            for entry in entries:
                if "frame" in entry:
                    x, y, w, h = entry["frame"]
                    u, v, a, b = ref.crop_frame
                    entry["frame"] = [x + w * u, y + h * v, w * a, h * b]
    for key, value in (ref.node_metadata or {}).items():
        if key not in managed:
            raise ValueError(f"Node does not own metadata namespace {key!r}")
        if value is None:
            tags.pop(key, None)
        else:
            record = {"value": value, "sources": [source]}
            if key in ref.spatial_metadata:
                record["frame"] = [0, 0, 1, 1]
            tags[key] = [record]
    if tags:
        meta[KEY] = tags
    return meta
