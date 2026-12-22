"""Workflow-node node_type resolution -- the single place that turns the
namespaced discriminator ("native.<slug>" / "template.<slug>") into whatever
a caller actually needs: a param_schema to validate against, or a JobBackend
instance to run.

The `asset.*` half of the discriminator is resolved by core/asset_types.py
instead -- one class per asset kind, keyed the same way.

node_type is now the *only* thing consulted. The mirrored nodes.is_picker /
nodes.template_id columns this module used to keep in sync were written for
nobody's benefit and were dropped in migration 0017: "is this a picker" is
is_picker_type(node_type), "which template" is resolve_effective_template.

"native" node types are resolved via NATIVE_NODE_TYPES, a plain code registry --
no DB row, no FK, because (per memory/node_model_refactor_plan.md) they're a
closed, developer-authored set that only ever grows when someone writes a new
NativeBackend subclass, unlike "template" node types which are genuinely
open-ended, user-created-at-runtime data and stay in node_templates.
"""
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_task import AGENT_PROVIDERS, INPUT_SLOTS, AgentTaskBackend
from app.core.projection_nodes import BakeMeshMaps, RenderMeshMaps, IMAGE_SLOTS
from app.core.native_backend import (
    DEFAULT_RESIZE_SHARPEN,
    DEFAULT_TRANSPLANT_FEATHER,
    RESIZE_MODES,
    CharacterChartBackend,
    ConvertMeshBackend,
    CropBackend,
    MaskBackend,
    MergeMaskBackend,
    NativeBackend,
    ResizeBackend,
    ScaleMaskBackend,
    TransplantBackend,
    VideoExtractFrameBackend,
    VideoTrimBackend,
)
from app.db.models import Node, NodeTemplate


@dataclass
class NativeNodeType:
    slug: str
    name: str
    param_schema: dict[str, Any]
    defaults: dict[str, Any]
    backend_cls: type[NativeBackend]
    prompt_instruction: str | None = None
    pick_outputs: bool = False


NATIVE_NODE_TYPES: dict[str, NativeNodeType] = {
    "render_mesh_maps": NativeNodeType(
        slug="render_mesh_maps", name="Render Mesh Maps", backend_cls=RenderMeshMaps,
        defaults={}, pick_outputs=True, param_schema={"fields": [
            {"name": "mesh", "type": "file", "label": "Mesh", "required": True},
            {"name": "projection", "type": "mesh_view", "label": "Projection"},
            {"name": "width", "type": "int", "label": "Width", "default": 1024, "min": 16, "max": 4096},
            {"name": "height", "type": "int", "label": "Height", "default": 1024, "min": 16, "max": 4096},
        ]},
    ),
    "bake_mesh_maps": NativeNodeType(
        slug="bake_mesh_maps", name="Bake Mesh Maps", backend_cls=BakeMeshMaps,
        defaults={}, param_schema={"fields": [
            {"name": "mesh", "type": "file", "label": "Target mesh", "required": True},
            {"name": "image", "type": "image", "label": "Edited map", "required": True},
            {"name": "mask", "type": "image", "label": "Paint mask", "required": False},
            *[{"name": key, "type": "image", "label": f"Edited map {i}", "required": False}
              for i,key in enumerate(IMAGE_SLOTS[1:],2)],
            {"name": "map_settings", "type": "mesh_maps", "label": "Input maps"},
            {"name": "texture_size", "type": "int", "label": "Minimum texture size (long edge)", "default": 1024, "min": 16, "max": 4096},
        ]},
    ),
    "character_chart": NativeNodeType(
        slug="character_chart",
        name="Character Chart",
        param_schema={
            "fields": [
                {"name": "head_1", "type": "image", "label": "Head 1", "required": True},
                {"name": "head_2", "type": "image", "label": "Head 2", "required": True},
                {"name": "head_3", "type": "image", "label": "Head 3", "required": True},
                {"name": "head_4", "type": "image", "label": "Head 4", "required": True},
                {"name": "body_1", "type": "image", "label": "Body 1", "required": True},
                {"name": "body_2", "type": "image", "label": "Body 2", "required": True},
                {"name": "body_3", "type": "image", "label": "Body 3", "required": True},
                {"name": "body_4", "type": "image", "label": "Body 4", "required": True},
                {"name": "width", "type": "int", "label": "Chart Width", "default": 7680},
                {"name": "height", "type": "int", "label": "Chart Height", "default": 4320},
                {"name": "head_height_factor", "type": "float", "label": "Head Height Factor", "default": 1.0, "optional": True},
            ]
        },
        defaults={"width": 7680, "height": 4320, "head_height_factor": 1.0},
        backend_cls=CharacterChartBackend,
    ),
    "crop": NativeNodeType(
        slug="crop",
        name="Crop",
        param_schema={
            "fields": [
                {"name": "image", "type": "image", "label": "Image", "required": True},
                {"name": "crop_x", "type": "int", "label": "Crop X", "default": 0},
                {"name": "crop_y", "type": "int", "label": "Crop Y", "default": 0},
                {"name": "crop_width", "type": "int", "label": "Crop Width", "default": 512},
                {"name": "crop_height", "type": "int", "label": "Crop Height", "default": 512},
            ]
        },
        defaults={"crop_x": 0, "crop_y": 0, "crop_width": 512, "crop_height": 512},
        backend_cls=CropBackend,
    ),
    "resize": NativeNodeType(
        slug="resize",
        name="Resize Image",
        param_schema={
            "fields": [
                {"name": "image", "type": "image", "label": "Image", "required": True},
                {"name": "mode", "type": "enum", "label": "Resize by", "options": list(RESIZE_MODES), "default": RESIZE_MODES[0]},
                {"name": "size", "type": "float", "label": "Size (in the units above)", "default": 1024},
                {"name": "sharpen", "type": "float", "label": "Sharpen after downscale (%)", "default": DEFAULT_RESIZE_SHARPEN, "min": 0, "max": 150},
            ]
        },
        defaults={"mode": RESIZE_MODES[0], "size": 1024, "sharpen": DEFAULT_RESIZE_SHARPEN},
        backend_cls=ResizeBackend,
    ),
    "transplant": NativeNodeType(
        slug="transplant",
        name="Transplant",
        param_schema={
            "fields": [
                # Slot order is the layer order the editor stacks them in:
                # "target" on top (the image being fixed, kept everywhere the
                # user doesn't paint), "source" underneath (the older image
                # whose detail shows through where they do).
                {"name": "target", "type": "image", "label": "Target (top layer)", "required": True},
                {"name": "source", "type": "image", "label": "Source (underneath)", "required": True},
                {"name": "transplant_png", "type": "layer_mask", "label": "Transplanted area", "optional": True},
                {"name": "transplant_feather", "type": "float", "label": "Edge Feather (px)", "default": DEFAULT_TRANSPLANT_FEATHER, "optional": True},
            ]
        },
        defaults={"transplant_feather": DEFAULT_TRANSPLANT_FEATHER},
        backend_cls=TransplantBackend,
    ),
    "mask": NativeNodeType(
        slug="mask",
        name="Paint Mask",
        param_schema={
            "fields": [
                {"name": "image", "type": "image", "label": "Image", "required": True},
                {"name": "mask_png", "type": "mask", "label": "Mask", "optional": True},
            ]
        },
        defaults={},
        backend_cls=MaskBackend,
    ),
    "merge_mask": NativeNodeType(
        slug="merge_mask",
        name="Merge Mask",
        param_schema={
            "fields": [
                {"name": "mask_a", "type": "image", "label": "Mask A", "required": True},
                {"name": "mask_b", "type": "image", "label": "Mask B", "required": True},
            ]
        },
        defaults={},
        backend_cls=MergeMaskBackend,
    ),
    "scale_mask": NativeNodeType(
        slug="scale_mask",
        name="Scale Mask",
        param_schema={
            "fields": [
                {"name": "mask", "type": "image", "label": "Mask", "required": True},
                {"name": "scale_percent", "type": "float", "label": "Scale %", "default": 10.0},
            ]
        },
        defaults={"scale_percent": 10.0},
        backend_cls=ScaleMaskBackend,
    ),
    "convert_mesh": NativeNodeType(
        slug="convert_mesh",
        name="Convert 3D Format",
        param_schema={
            "fields": [
                {"name": "mesh", "type": "file", "label": "3D file", "required": True},
                {"name": "format", "type": "enum", "label": "Output format", "options": ["glb", "stl"], "default": "stl"},
            ]
        },
        defaults={"format": "stl"},
        backend_cls=ConvertMeshBackend,
    ),
    "video_trim": NativeNodeType(
        slug="video_trim",
        name="Video Trim",
        param_schema={
            "fields": [
                {"name": "video", "type": "video", "label": "Video", "required": True},
                {"name": "start_frame", "type": "int", "label": "Start Frame", "default": 0, "min": 0},
                {"name": "end_frame", "type": "int", "label": "End Frame (0 = end)", "default": 0, "min": 0},
            ]
        },
        defaults={"start_frame": 0, "end_frame": 0},
        backend_cls=VideoTrimBackend,
    ),
    "video_extract_frame": NativeNodeType(
        slug="video_extract_frame",
        name="Extract Frame",
        param_schema={
            "fields": [
                {"name": "video", "type": "video", "label": "Video", "required": True},
                {"name": "frame_index", "type": "int", "label": "Frame Index", "default": 0, "min": 0},
            ]
        },
        defaults={"frame_index": 0},
        backend_cls=VideoExtractFrameBackend,
    ),
}


# Keys Node.params may carry beyond the type's own fields: the worker's pinned
# seed, plus the "__" namespace (e.g. the cell's cosmetic "__label").
RESERVED_PARAM_KEYS = {"fixed_seed"}


def unknown_param_keys(effective: "EffectiveTemplate", params: dict[str, Any], existing: dict[str, Any] | None = None) -> list[str]:
    """Keys that nothing would ever read -- a run silently ignores them and uses
    the defaults instead. Keys already on the node are tolerated, so resending
    what get_node returned never fails over a leftover."""
    known = {f["name"] for f in (effective.param_schema or {}).get("fields", [])}
    known |= RESERVED_PARAM_KEYS | set(effective.defaults or {}) | set(existing or {})
    return sorted(k for k in params if k not in known and not k.startswith("__"))


def public_fields(schema: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The fields for a reader, without baked bytes: a "fixed" image/file/mask
    default can be megabytes of base64."""
    keep = ("name", "type", "label", "required", "optional", "default", "options", "min", "max")
    heavy = {"image", "file", "video", "audio", "mask", "layer_mask"}
    return [
        {k: f[k] for k in keep if k in f and not (k == "default" and f.get("type") in heavy)}
        for f in (schema or {}).get("fields", [])
    ]


def is_slot_field(field: dict[str, Any]) -> bool:
    """True for an image/file/video/audio field that draws its value from a grid cell each
    run (positionally, via Node.inputs -- see resolve_node_inputs in
    worker/tasks.py) and therefore needs a row of its own in the workflow
    node's span. False for one marked "fixed": its value is a constant
    (base64 bytes in NodeTemplate.defaults[field["name"]]) baked onto the
    node type itself, resolved the same way on every instance, so it never
    occupies a row or shows a per-cell picker."""
    return field.get("type") in ("image", "file", "video", "audio") and not field.get("fixed")


def drop_baked_params(schema: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
    """`params` without the "fixed" image/file fields. Their bytes live on the
    node type and a run always takes them from there, so a copy on a node is
    dead weight -- megabytes of base64 in every read of it."""
    baked = {
        f.get("name")
        for f in (schema or {}).get("fields", [])
        if f.get("type") in ("image", "file", "video", "audio") and f.get("fixed")
    }
    return {k: v for k, v in (params or {}).items() if k not in baked}


def slot_fields(schema: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [f for f in (schema or {}).get("fields", []) if is_slot_field(f)]


def slot_count(schema: dict[str, Any] | None) -> int:
    """How many rows a workflow node's card needs for per-cell image/file
    inputs -- the single source both the backend's row-span/growth logic
    (api/routes/nodes.py, core/grid_layout.py) and the frontend's
    slotFields() (templateUtils.ts) mirror. Excludes fixed image fields."""
    return len(slot_fields(schema))


def reserved_slot_target(node: Node, schema: dict[str, Any] | None) -> int:
    """How many rows this workflow node currently keeps reserved for its own
    OPTIONAL image/file slots -- Node.visible_slot_count when set, else the
    template's full declared max for an older/never-seeded node (see
    Node.visible_slot_count's own docstring in db/models.py).

    As of 2026-09-26 this, not the bare template max, is the true reservation
    target: grid_layout.py's compute_layout uses it for a node's own
    achieved/blocked_cells span, and worker/tasks.py's
    _splice_after_would_split_a_span must use the exact same number when
    deciding whether some OTHER node's span would be split by an insertion --
    otherwise it still treats a node's unreserved, since-freed rows (beyond
    its visible_slot_count) as part of that node's span, refusing splices
    that are perfectly safe now that those rows are legitimately available to
    whatever else got placed there."""
    return node.visible_slot_count if node.visible_slot_count is not None else slot_count(schema)


def image_field_count(schema: dict[str, Any] | None) -> int:
    """Every media (image/file/video/audio) field, fixed or not. Used only where
    the question is "how many media inputs does this node type's workflow.json
    need" (add_validated_capability's cross-backend consistency check) --
    a fixed field still needs its own param_mapping entry on every backend
    even though it doesn't affect row-span, so that check must not use
    slot_count()."""
    return len([f for f in (schema or {}).get("fields", []) if f.get("type") in ("image", "file", "video", "audio")])


@dataclass
class EffectiveTemplate:
    """Whatever the rest of the app needs about "what kind of workflow node is
    this", regardless of whether it came from the native registry or the DB."""

    node_type_slug: str
    param_schema: dict[str, Any]
    defaults: dict[str, Any]
    is_native: bool
    native: NativeNodeType | None = None
    db_template: NodeTemplate | None = None

    @property
    def settles_output(self) -> bool:
        return self.native is not None and not self.native.pick_outputs

    @property
    def prompt_instruction(self) -> str | None:
        if self.db_template is not None:
            return self.db_template.prompt_instruction
        if self.native is not None:
            return self.native.prompt_instruction
        return None

    @property
    def is_deterministic(self) -> bool:
        """True if requesting more than one variant would just produce N
        pixel-identical results at N times the cost -- native execution
        always is (no seed concept at all, is_native alone already covered
        it), and so is any comfyui_workflow template whose baked graph
        exposes no seed-type field for a variant to vary (e.g. a SAM3
        mask-extraction graph with no sampler in it at all -- see
        workflow_analyzer.py's SAMPLER_LITERAL_FIELDS/KNOWN_NODE_LITERAL_FIELDS,
        the only things that ever produce a "seed" field)."""
        if self.is_native:
            return True
        return not any(f.get("type") == "seed" for f in (self.param_schema or {}).get("fields", []))


def parse_node_type(node_type: str | None) -> tuple[str, str] | None:
    if not node_type or "." not in node_type:
        return None
    prefix, _, key = node_type.partition(".")
    return prefix, key


async def resolve_effective_template(db: AsyncSession, node: Node) -> EffectiveTemplate | None:
    """Node.node_type -> whatever describes its schema/execution, or None for
    an asset-kind node (no template concept applies) or an unset/draft
    workflow cell (node_type is still None, template not chosen yet)."""
    parsed = parse_node_type(node.node_type)
    if parsed is None:
        return None
    prefix, key = parsed

    if prefix == "native":
        native = NATIVE_NODE_TYPES.get(key)
        if native is None:
            return None
        return EffectiveTemplate(
            node_type_slug=native.slug, param_schema=native.param_schema, defaults=native.defaults, is_native=True, native=native
        )

    if prefix == "template":
        result = await db.execute(select(NodeTemplate).where(NodeTemplate.node_type_slug == key))
        template = result.scalars().first()
        if template is None:
            return None
        return EffectiveTemplate(
            node_type_slug=template.node_type_slug,
            param_schema=template.param_schema,
            defaults=template.defaults,
            is_native=False,
            db_template=template,
        )

    return None


# A node that hands its job to an agent (core/agent_task.py): every input is
# optional and of any kind, the person writes what to do, and what the agent
# passes to finish_task is the output. Always registered -- it needs the agent
# runner, not any particular tool; the prompt it builds mentions the Blender
# scenes only where Blender is installed.
NATIVE_NODE_TYPES["agent_task"] = NativeNodeType(
    slug="agent_task",
    name="Agent Task",
    param_schema={
        "fields": [
            {"name": "instruction", "type": "text", "label": "What should the agent do?"},
            *[{"name": name, "type": "file", "label": f"Input {i}", "required": False} for i, name in enumerate(INPUT_SLOTS, 1)],
            {"name": "provider", "type": "enum", "label": "Agent", "options": list(AGENT_PROVIDERS), "default": "claude"},
            {"name": "model", "type": "text", "label": "Model (empty = the agent's own default)", "optional": True, "multiline": False},
        ]
    },
    defaults={"provider": "claude"},
    backend_cls=AgentTaskBackend,
    prompt_instruction=(
        "`instruction` is a complete brief for a capable agent that works UNATTENDED and cannot ask questions: say what "
        "to produce, what each input is (Input 1..6 are the slots in order; they may be meshes, images, masks or "
        "anything else), the constraints, and what the result should look like. One sentence is rarely enough. Running "
        "the node opens an agent chat in this project; whatever the agent hands in becomes this node's output."
    ),
)


# Optional, gitignored extension point (see .gitignore) for native node types
# that must never end up in this repo's history -- nothing in this file
# depends on it existing, and a checkout without it behaves exactly as if
# this block weren't here at all.
try:
    from app.core.native_local import LOCAL_NATIVE_NODE_TYPES

    NATIVE_NODE_TYPES.update(LOCAL_NATIVE_NODE_TYPES)
except ImportError:
    pass

from app.core import tripo_nodes

for operation, title in tripo_nodes.OPS.items():
    slug = "tripo_" + operation
    fields = tripo_nodes.fields(operation)
    NATIVE_NODE_TYPES[slug] = NativeNodeType(
        slug=slug, name=title, param_schema={"fields": fields},
        defaults={f["name"]: f["default"] for f in fields if "default" in f},
        backend_cls=NativeBackend,
        prompt_instruction="Run this Studio workflow with run_node and the current chat_id. Inputs come from grid cells.",
    )

from app.core import google_nodes

for operation, title in google_nodes.OPS.items():
    fields = google_nodes.fields(operation)
    NATIVE_NODE_TYPES["google_" + operation] = NativeNodeType(
        slug="google_" + operation, name=title, param_schema={"fields": fields},
        defaults={f["name"]: f["default"] for f in fields if "default" in f},
        backend_cls=google_nodes.BACKENDS[operation], pick_outputs=True,
        prompt_instruction="A paid Google Gemini API call (prepaid balance). `prompt` says what to make; optional image "
                           "slots are references. Run it only when the person asked for it.",
    )
