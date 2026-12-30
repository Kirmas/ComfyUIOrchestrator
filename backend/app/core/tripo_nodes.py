"""Studio workflow templates. Grid directions always refer to the project's views."""
from app.core.job_backend import AssetInput

GENERATORS = {
    "smart_low_poly_image": ("smart_mesh", "image_to_model"),
    "smart_low_poly_multiview": ("smart_mesh", "multiview_to_model"),
    "high_poly_image": ("hd", "image_to_model"),
    "high_poly_multiview": ("hd", "multiview_to_model"),
}
TEXTURERS = {
    "texture_model": "Multiview",
    "texture_image": "Image",
    "texture_text": "Text",
}
OPS = {
    **{slug: "Tripo · " + ("Smart Low Poly Mesh" if family == "smart_mesh" else "High Poly Mesh") +
       (" · Image" if tool == "image_to_model" else " · Multiview")
       for slug, (family, tool) in GENERATORS.items()},
    "uv_unwrap": "Tripo · Smart UV",
    "smart_retopology": "Tripo · Smart Retopology",
    "texture_model": "Tripo · Multiview Texture",
    "texture_image": "Tripo · Image Texture",
    "texture_text": "Tripo · Text Texture",
    "generate_pbr": "Tripo · PBR",
    "multiview_images": "Tripo · Views from Image",
}
PREFIX = "native.tripo_"
# Their results are alternatives for the person to pick from, not one finished output.
PICKER_OPS = {"multiview_images"}
VIEWS = ("front", "left", "right", "back")
# The order generate_multiview_images returns its pictures in; Studio sends no names.
# Left/right are the object's own sides.
MULTIVIEW_RESULTS = ("Front", "Right", "Back", "Left")
SMART_VERSIONS = {
    "P2.0": ("Nexus-v2.0-20260801", True, 25000, 50000),
    "P1.0 - Fast": ("Nexus-v1.0-20260214", False, 20000, 20000),
}
HD_VERSIONS = {
    "H3.5": ("v3.5-20261108", True, 500, 2000000, 5000000),
    "H3.1": ("v3.1-20260211", True, 500, 1000000, 2000000),
    "H3.0": ("v3.0-20250812", False, 20000, 1000000, 1000000),
    "H2.5": ("v2.5-20250123", False, 20000, 1000000, 1000000),
}
# Smart retopology of an existing HD/imported model (Studio tool smart_low_poly_model):
# label -> (version id, max quads); triangles go up to RETOPO_MAX_TRI on both.
RETOPO_VERSIONS = {
    "P2.0": ("P-v4.0-20261209", 25000),
    "P1.0": ("P-v3.0-20260909", 10000),
}
RETOPO_MAX_TRI = 20000
RETOPO_BY_ID = {v[0]: v for v in RETOPO_VERSIONS.values()}
PLANS = ("Basic", "Starter", "Pro", "Advanced", "Max")
# Minimum plan per Studio credit-rules.md ("unavailable" rows only; soft/uncertain rules are not blocked).
OPTION_MIN_PLAN = {"P2.0": "Starter"}
OP_MIN_PLAN = {"uv_unwrap": "Pro", "smart_low_poly_multiview": "Starter", "high_poly_multiview": "Starter"}
TOOL_MIN_PLAN = {"generate_multiview_images": "Starter", "uv_unwrap": "Pro", "segment_model": "Starter", "upscale_image": "Starter", "multiview_to_model": "Starter"}


def plan_error(tool, args, plan):
    """Why this call is unavailable on `plan`, or None. Unknown plan: no restriction."""
    if plan not in PLANS:
        return None
    need = TOOL_MIN_PLAN.get(tool)
    if tool in ("image_to_model", "text_to_model", "multiview_to_model"):
        if args.get("model_version") in ("Nexus-v2.0-20260801", "P-v4.0-20261209"):
            need = need if need and PLANS.index(need) > 1 else "Starter"
        if args.get("generate_parts"):
            need = need if need and PLANS.index(need) > 1 else "Starter"
    if tool == "smart_low_poly_model":
        if args.get("smart_uv"):
            need = "Pro"
        elif args.get("model_version") == "P-v4.0-20261209":
            need = "Starter"
    if need and PLANS.index(plan) < PLANS.index(need):
        return f"{tool} requires the {need} plan or higher (current: {plan})"
    return None


SMART_BY_ID = {v[0]: v for v in SMART_VERSIONS.values()}
HD_BY_ID = {v[0]: v for v in HD_VERSIONS.values()}


def provider_tool(op):
    if op in GENERATORS:
        return GENERATORS[op][1]
    if op in TEXTURERS:
        return "texture_model"
    if op == "multiview_images":
        return "generate_multiview_images"
    if op == "smart_retopology":
        return "smart_low_poly_model"
    return op


def fields(op):
    result = []
    family, tool = GENERATORS.get(op, (None, op))
    if not family and op != "multiview_images":
        result.append(dict(name="mesh", type="file", label="Mesh", required=True))
    if tool == "image_to_model" or op in ("texture_image", "multiview_images"):
        result.append(dict(name="image", type="image", label="Image", required=True))
    if tool in ("multiview_to_model", "texture_model"):
        result.extend(dict(name=v, label=v.title(), type="image", required=v == "front") for v in VIEWS)
    if op == "texture_text":
        result.append(dict(name="prompt_text", type="text", label="Prompt", default=""))
    if family == "smart_mesh":
        by = {k: {"max": max_tri, "toggleMax": max_quad} for k, (_, _, max_quad, max_tri) in SMART_VERSIONS.items()}
        result.extend([
            dict(name="model_version", type="enum", label="Model", options=list(SMART_VERSIONS), default="P2.0",
                 option_min_plan=OPTION_MIN_PLAN),
            dict(name="face_limit", type="int", label="Smart Mesh polygon count", default=4000, min=500, max=50000,
                 slider=dict(field="model_version", toggle="quad", when=True, default=True, max=25000, by=by)),
            dict(name="quad", type="bool", label="Smart Mesh quads", default=True,
                 when=dict(field="model_version", values=[k for k, (_, q, _, _) in SMART_VERSIONS.items() if q])),
        ])
    if family == "hd":
        by = {k: {"min": min_f, "max": max_det, "toggleMax": max_std} for k, (_, _, min_f, max_std, max_det) in HD_VERSIONS.items()}
        result.extend([
            dict(name="model_version", type="enum", label="Model", options=list(HD_VERSIONS), default="H3.5"),
            dict(name="hd_faces", type="int", label="HD triangle count", default=2000000, min=500, max=5000000,
                 slider=dict(field="model_version", toggle="ultra", when=False, default=False, max=2000000, by=by)),
            dict(name="ultra", type="bool", label="HD detailed geometry", default=False,
                 when=dict(field="model_version", values=[k for k, (_, u, _, _, _) in HD_VERSIONS.items() if u])),
        ])
    if op == "smart_retopology":
        by = {k: {"max": RETOPO_MAX_TRI, "toggleMax": max_quad} for k, (_, max_quad) in RETOPO_VERSIONS.items()}
        result.extend([
            dict(name="model_version", type="enum", label="Model", options=list(RETOPO_VERSIONS), default="P2.0",
                 option_min_plan=OPTION_MIN_PLAN),
            dict(name="face_limit", type="int", label="Retopology polygon count", default=10000, min=500, max=25000,
                 slider=dict(field="model_version", toggle="quad", when=True, default=True, max=25000, by=by)),
            dict(name="quad", type="bool", label="Quads", default=True),
            dict(name="do_bake", type="bool", label="Bake high-poly details", default=True),
            dict(name="smart_uv", type="bool", label="Smart UV (Pro)", default=False),
        ])
    if op in TEXTURERS:
        result.extend([
            dict(name="texture_quality", type="enum", label="Texture resolution", options=["2K", "4K", "8K"], default="4K"),
            dict(name="delight", type="bool", label="Remove lighting", default=True),
        ])
    return result


def arguments(op, values, with_assets=True):
    if op not in OPS:
        raise ValueError("Unknown Tripo workflow")
    params = {f["name"]: f["default"] for f in fields(op) if "default" in f}
    params.update(values)
    args = {}
    if op in GENERATORS:
        family, tool = GENERATORS[op]
        raw_ver = params["model_version"]
        if family == "smart_mesh":
            spec = SMART_VERSIONS.get(raw_ver) or SMART_BY_ID.get(raw_ver)
            if not spec:
                raise ValueError("Unknown Smart Mesh model version")
            version, has_quad, max_quad, max_tri = spec
            quad = bool(params["quad"]) if has_quad else False
            max_faces = max_quad if quad else max_tri
            face_limit = params["face_limit"]
            if not 500 <= face_limit <= max_faces:
                raise ValueError(f"Smart Mesh allows 500–{max_faces} {'quads' if quad else 'triangles'}")
            args.update(family=family, model_version=version, texture=False, face_limit=face_limit, quad=quad)
        if family == "hd":
            spec = HD_VERSIONS.get(raw_ver) or HD_BY_ID.get(raw_ver)
            if not spec:
                raise ValueError("Unknown HD model version")
            version, has_ultra, min_faces, max_std, max_det = spec
            ultra = bool(params["ultra"]) if has_ultra else False
            max_faces = max_det if ultra else max_std
            face_limit = params["hd_faces"]
            if not min_faces <= face_limit <= max_faces:
                raise ValueError("HD polygon count is outside the range for this geometry quality")
            args.update(family=family, model_version=version, texture=False, quad=False, face_limit=face_limit)
            if has_ultra:
                args["geometry_quality"] = "detailed" if ultra else "standard"
    if op == "smart_retopology":
        spec = RETOPO_VERSIONS.get(params["model_version"]) or RETOPO_BY_ID.get(params["model_version"])
        if not spec:
            raise ValueError("Unknown Smart Retopology model version")
        version, max_quad = spec
        quad = bool(params["quad"])
        max_faces = max_quad if quad else RETOPO_MAX_TRI
        face_limit = params["face_limit"]
        if not 500 <= face_limit <= max_faces:
            raise ValueError(f"Smart Retopology allows 500–{max_faces} {'quads' if quad else 'triangles'}")
        args.update(model_version=version, face_limit=face_limit, quad=quad,
                    do_bake=bool(params["do_bake"]), smart_uv=bool(params["smart_uv"]))
    if op in TEXTURERS:
        args.update(texture_quality={"2K": "standard", "4K": "detailed", "8K": "extreme"}[params["texture_quality"]],
                    delight=bool(params["delight"]))
        if op == "texture_text" and with_assets:
            prompt = str(params.get("prompt_text") or "").strip()
            if not prompt:
                raise ValueError("Missing prompt_text")
            args["prompt_text"] = prompt
    if with_assets:
        views = {}
        for f in fields(op):
            if f["type"] not in ("file", "image"):
                continue
            name = f["name"]
            value = values.get(name)
            if not isinstance(value, AssetInput):
                if f["required"]:
                    raise ValueError("Missing input cell: " + name)
                continue
            if value.kind != ("mesh" if name == "mesh" else "image"):
                raise ValueError("Unexpected asset type for " + name)
            if name == "mesh":
                args["source_model_id"] = "asset:" + value.asset_id
            elif name == "image":
                args["image_id" if op == "multiview_images" else "image_key"] = "asset:" + value.asset_id
            else:
                views[{"left":"right", "right":"left"}.get(name, name)] = "asset:" + value.asset_id
        if op == "texture_model":
            if len(views) < 2:
                raise ValueError("Multiview requires at least two views")
            args["images"] = views
        elif provider_tool(op) == "multiview_to_model":
            if len(views) < 2:
                raise ValueError("Multiview requires at least two views")
            args.update(views)
    return args
