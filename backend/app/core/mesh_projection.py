"""Offscreen camera and UV passes shared by the editor, capture and bake nodes."""

import math
from contextlib import contextmanager
from threading import Lock

import moderngl as gl
import numpy as np
from PIL import Image

from app.core.projection_mesh import CHANNELS, ProjectionMesh

_render_lock = Lock()
_BAND = {"metallic": 2, "roughness": 1, "occlusion": 0}

_VERTEX = """
#version 330
in vec3 position;
in vec2 uv, opacity_uv;
uniform mat4 vp;
uniform bool bake;
uniform vec4 tile;
out vec2 coord, alpha_coord;
out vec4 clip;
void main() {
    coord = uv; alpha_coord = opacity_uv;
    clip = vp * vec4(position, 1.0);
    gl_Position = bake ? vec4((uv * tile.xy + tile.zw) * 2.0 - 1.0, 0, 1) : clip;
}
"""
_FRAGMENT = """
#version 330
in vec2 coord, alpha_coord;
in vec4 clip;
uniform int first_face, band, hide_width;
uniform bool bake, preview, normal_map;
uniform float alpha_cutoff;
uniform sampler2D material_map, opacity_map, hidden_faces, visible_faces, visible_depth, edit_map, edit_mask;
uniform vec4 frame, mask_frame;
uniform ivec2 wrap_mode, alpha_wrap;
layout(location=0) out vec4 color;
layout(location=1) out vec4 face;

vec2 wrapped(vec2 p, ivec2 mode) {
    for (int i=0; i<2; ++i) {
        if (mode[i] == 33648) p[i] = 1.0 - abs(mod(p[i], 2.0) - 1.0);
        if (mode[i] == 33071) p[i] = clamp(p[i], 0.0, 1.0);
    }
    return p;
}
bool inside(vec2 p) { return all(greaterThanEqual(p,vec2(0))) && all(lessThan(p,vec2(1))); }
void main() {
    int id = first_face + gl_PrimitiveID;
    if (texelFetch(hidden_faces, ivec2(id % hide_width, id / hide_width), 0).r > 0.5) discard;
    if (alpha_cutoff >= 0.0 && texture(opacity_map,wrapped(alpha_coord, alpha_wrap)).a < alpha_cutoff) discard;
    face = vec4(id & 255, (id>>8) & 255, (id>>16) & 255, (id>>24) & 255)/255.0;
    if (!bake) {
        vec4 data = texture(material_map, wrapped(coord, wrap_mode));
        color = vec4(band < 0 ? data.rgb : vec3(data[max(band,0)]), 1.0);
        if (preview) {
            vec3 n = normalize(cross(dFdx(clip.xyz), dFdy(clip.xyz)));
            color.rgb *= 0.55 + 0.45 * abs(dot(n,normalize(vec3(-0.45,0.6,0.8))));
        }
        return;
    }
    if (clip.w <= 0.0) discard;
    vec3 proj = clip.xyz / clip.w * 0.5 + 0.5;
    if (!inside(proj.xy) || proj.z < 0.0 || proj.z > 1.0) discard;
    vec2 screen = proj.xy * vec2(textureSize(visible_faces,0));
    ivec2 pixel = ivec2(screen);
    // During UV rasterization each derivative is per atlas texel. Convert
    // the depth gradient to camera pixels before comparing with a pixel sample.
    vec3 dx = dFdx(vec3(screen, proj.z)), dy = dFdy(vec3(screen, proj.z));
    float det = dx.x * dy.y - dx.y * dy.x;
    vec2 slope = abs(det) > 1e-12
        ? vec2(dx.z * dy.y - dy.z * dx.y, dx.x * dy.z - dy.x * dx.z) / det
        : vec2(0.0);
    ivec4 hit = ivec4(round(texelFetch(visible_faces,pixel,0)*255.0));
    int hit_id = hit.r | (hit.g<<8) | (hit.b<<16) | (hit.a<<24);
    // Adjacent small triangles can share a screen pixel. Compare its actual
    // surface depth as well as its triangle, never paint through empty sky.
    float z = texelFetch(visible_depth,pixel,0).r;
    if (hit_id == 0) discard;
    if (hit_id != id) {
        vec2 offset = vec2(pixel) + 0.5 - screen;
        float footprint = dot(abs(offset), abs(slope));
        if (abs(z - proj.z) > 0.000002 + min(2.0 * footprint, 0.0005)) discard;
    }
    vec2 top = vec2(proj.x, 1.0-proj.y);
    vec2 edit = (top-frame.xy)/frame.zw, mask = (top-mask_frame.xy)/mask_frame.zw;
    if (!inside(edit) || !inside(mask)) discard;
    color = texture(edit_map, edit);
    color.a *= texture(edit_mask,mask).r;
    if (color.a <= 0.0) discard;
    if (normal_map) {
        vec3 n = color.rgb * 2.0 - 1.0;
        color.rgb = normalize(vec3(n.xy, max(0.0001,n.z)))*0.5 + 0.5;
    }
}
"""


def dimensions(width, height):
    w, h = int(width), int(height)
    if not (16 <= w <= 4096 and 16 <= h <= 4096):
        raise ValueError("Projection dimensions must be between 16 and 4096 pixels")
    return w, h


def view_camera(mesh, camera, aspect):
    if not camera:
        center = (mesh.minimum + mesh.maximum) * 0.5
        radius = max(float(np.linalg.norm(mesh.maximum - mesh.minimum)) * 0.5, 0.001)
        distance = (
            radius * 1.08 / math.sin(min(math.atan(math.tan(math.radians(15)) * aspect), math.radians(15)))
        )
        camera = {"eye": (center + [0, 0, distance]).tolist(), "target": center.tolist(), "fov": 30}
    eye, target = (np.asarray(camera[k], dtype=float) for k in ("eye", "target"))
    fov = float(camera["fov"])
    if (
        eye.shape != (3,)
        or target.shape != (3,)
        or not np.isfinite([eye, target]).all()
        or not 0.1 < fov < 179
    ):
        raise ValueError("Invalid camera position, target or field of view")
    forward = target - eye
    length = np.linalg.norm(forward)
    if length < 1e-10:
        raise ValueError("Camera position and target coincide")
    forward /= length
    up = np.asarray(camera.get("up", [0, 1, 0]), dtype=float)
    if up.shape != (3,) or not np.isfinite(up).all():
        raise ValueError("Invalid camera up vector")
    right = np.cross(forward, up)
    if np.linalg.norm(right) < 1e-8:
        right = np.cross(forward, [0, 0, 1])
    right /= np.linalg.norm(right)
    view = np.eye(4)
    view[:3, :3] = np.stack((right, np.cross(right, forward), -forward))
    view[:3, 3] = -view[:3, :3] @ eye
    mid = (mesh.minimum + mesh.maximum) * 0.5
    center_z = (mid - eye) @ forward
    span = max(float(((mesh.maximum - mesh.minimum) * 0.5) @ np.abs(forward)), length * 1e-5)
    near = max(length * 1e-5, (center_z - span) * 0.8)
    far = max(near * 2, (center_z + span) * 1.2)
    f = 1 / math.tan(math.radians(fov) * 0.5)
    proj = np.array(
        [
            [f / aspect, 0, 0, 0],
            [0, f, 0, 0],
            [0, 0, (far + near) / (near - far), 2 * far * near / (near - far)],
            [0, 0, -1, 0],
        ]
    )
    saved = {"eye": eye.tolist(), "target": target.tolist(), "up": up.tolist(), "fov": fov, "aspect": aspect}
    return saved, np.ascontiguousarray((proj @ view).T, dtype="f4").tobytes()


def _open_context():
    # glcontext enumerates both hardware and Mesa's software device. The API
    # service can see a hardware device even when it cannot initialize it.
    failures = []
    for index in range(32):
        try:
            return gl.create_standalone_context(backend="egl", device_index=index)
        except Exception as exc:
            message = str(exc)
            if "requested device index" in message:
                break
            failures.append(f"device {index}: {message}")
            if "eglInitialize failed" not in message and "eglCreateContext" not in message:
                break
    detail = "; ".join(failures) or "no EGL devices found"
    raise ValueError(f"Could not open an OpenGL context for mesh projection ({detail})")


@contextmanager
def renderer(data):
    with _render_lock:
        mesh = ProjectionMesh(data)
        ctx = _open_context()
        try:
            ctx.gc_mode = "auto"
            yield Renderer(ctx, mesh)
        finally:
            ctx.release()


class Renderer:
    def __init__(self, ctx, mesh):
        self.ctx, self.mesh = ctx, mesh
        self.shader = ctx.program(vertex_shader=_VERTEX, fragment_shader=_FRAGMENT)
        self.textures = {}
        self.vertices = [(ctx.buffer(s.positions), ctx.buffer(s.indices)) for s in mesh.surfaces]
        for i, key in enumerate(
            (
                "material_map",
                "opacity_map",
                "hidden_faces",
                "visible_faces",
                "visible_depth",
                "edit_map",
                "edit_mask",
            )
        ):
            self.shader[key].value = i
        self.shader["tile"].value = (1, 1, 0, 0)

    def upload(self, image, unit):
        texture = self.ctx.texture(image.size, len(image.getbands()), image.tobytes())
        texture.filter = (gl.LINEAR, gl.LINEAR)
        texture.repeat_x = texture.repeat_y = False
        texture.use(unit)
        return texture

    def setup(self, camera, hidden, aspect):
        camera, matrix = view_camera(self.mesh, camera, aspect)
        self.shader["vp"].write(matrix)
        width = min(self.mesh.face_count + 1, 4096)
        bits = np.zeros((self.mesh.face_count // width + 1, width), dtype="u1")
        for start, end in hidden:
            if not (
                isinstance(start, int) and isinstance(end, int) and 1 <= start <= end <= self.mesh.face_count
            ):
                raise ValueError("Hidden polygon indices do not fit this mesh")
            bits.ravel()[start : end + 1] = 255
        self.hidden = self.ctx.texture((width, len(bits)), 1, bits.tobytes(), alignment=1)
        self.hidden.use(2)
        self.shader["hide_width"].value = width
        return camera

    def material_texture(self, mat, channel, unit):
        key = (mat, channel)
        if key not in self.textures:
            self.textures[key] = self.upload(self.mesh.image(mat, channel), unit)
        tex = self.textures[key]
        tex.use(unit)
        _, info = self.mesh.binding(mat, channel)
        sampler = {}
        if "index" in info:
            spec = self.mesh.doc["textures"][info["index"]]
            if "sampler" in spec:
                sampler = self.mesh.doc["samplers"][spec["sampler"]]
        wrap = (sampler.get("wrapS", 10497), sampler.get("wrapT", 10497))
        tex.repeat_x, tex.repeat_y = (v == 10497 for v in wrap)
        return wrap

    def draw(self, channel, *, material=None):
        bake = material is not None
        self.shader["bake"].value = bake
        self.shader["band"].value = _BAND.get(channel, -1)
        self.shader["normal_map"].value = channel == "normal"
        for s, (positions, indices) in zip(self.mesh.surfaces, self.vertices):
            if bake and s.material != material:
                continue
            uv = self.mesh.uv(s, channel)
            if uv is None:
                if bake:
                    raise ValueError(f"Material {material} has no UV coordinates for {CHANNELS[channel]}")
                uv = np.zeros((len(s.positions), 2), dtype="f4")
            alpha_uv = self.mesh.uv(s, "base_color")
            mat = self.mesh.doc["materials"][s.material]
            self.shader["first_face"].value = s.first_face
            self.shader["alpha_cutoff"].value = (
                mat.get("alphaCutoff", 0.5)
                if mat.get("alphaMode") == "MASK"
                else 0.001
                if mat.get("alphaMode") == "BLEND"
                else -1.0
            )
            wrap = self.material_texture(s.material, channel, 0)
            self.shader["wrap_mode"].value = wrap
            self.shader["alpha_wrap"].value = self.material_texture(s.material, "base_color", 1)
            self.ctx.disable(gl.CULL_FACE)
            if not bake and not mat.get("doubleSided"):
                self.ctx.enable(gl.CULL_FACE)
            coord = self.ctx.buffer(uv)
            opacity = self.ctx.buffer(alpha_uv) if alpha_uv is not None else coord
            vao = self.ctx.vertex_array(
                self.shader,
                [(positions, "3f", "position"), (coord, "2f", "uv"), (opacity, "2f", "opacity_uv")],
                indices,
            )
            if bake:
                lo = np.floor(uv.min(axis=0)).astype(int)
                hi = np.maximum(lo, np.ceil(uv.max(axis=0)).astype(int) - 1)
                for axis, mode in enumerate(wrap):
                    if mode == 33071:
                        lo[axis] = hi[axis] = 0
                if (hi[0] - lo[0] + 1) * (hi[1] - lo[1] + 1) > 1024:
                    raise ValueError("UVs span too many repeated tiles for a single texture bake")
                for y in range(lo[1], hi[1] + 1):
                    for x in range(lo[0], hi[0] + 1):
                        sx = -1 if wrap[0] == 33648 and x % 2 else 1
                        sy = -1 if wrap[1] == 33648 and y % 2 else 1
                        self.shader["tile"].value = (sx, sy, -x * sx + (sx < 0), -y * sy + (sy < 0))
                        vao.render()
            else:
                vao.render()
            vao.release()
            coord.release()
            if opacity is not coord:
                opacity.release()

    def capture(self, size, channel, preview=False):
        color, ids = (self.ctx.texture(size, 4) for _ in range(2))
        depth = self.ctx.depth_texture(size)
        depth.compare_func = ""
        fbo = self.ctx.framebuffer([color, ids], depth)
        fbo.use()
        fbo.clear()
        self.ctx.enable(gl.DEPTH_TEST)
        self.shader["preview"].value = preview
        self.draw(channel)
        return fbo, ids, depth

    def bake(self, image, mask, value, frame, mask_frame, texture_size):
        channel = value["channel"]
        if channel not in CHANNELS:
            raise ValueError("Choose a material image to bake")
        camera = value["camera"]
        self.setup(camera, value.get("hidden", []), camera["aspect"])
        # Rebuild visibility at the original framing even for a downstream crop.
        size = tuple(value["size"])
        dimensions(*size)
        view, ids, depth = self.capture(size, channel)
        ids.use(3)
        depth.use(4)
        source = self.upload(image.convert("RGBA"), 5)
        brush = self.upload(mask.convert("L") if mask else Image.new("L", (1, 1), 255), 6)
        self.shader["frame"].value = tuple(frame)
        self.shader["mask_frame"].value = tuple(mask_frame)
        self.ctx.disable(gl.DEPTH_TEST)
        for material in dict.fromkeys(s.material for s in self.mesh.surfaces):
            original = self.mesh.image(material, channel)
            size = original.size
            longest = max(size)
            if longest < texture_size:
                size = tuple(max(1, round(side * texture_size / longest)) for side in size)
            layer = self.ctx.texture(size, 4)
            target = self.ctx.framebuffer([layer])
            target.use()
            target.clear()
            self.draw(channel, material=material)
            patch = Image.frombytes("RGBA", size, layer.read())
            coverage = patch.getchannel("A")
            if coverage.getbbox():
                if original.size != size:
                    original = original.resize(size, Image.Resampling.BILINEAR)
                if channel in _BAND:
                    bands = list(original.split())
                    index = _BAND[channel]
                    bands[index] = Image.composite(patch.getchannel("R"), bands[index], coverage)
                    original = Image.merge("RGBA", bands)
                else:
                    alpha = original.getchannel("A")
                    original.paste(patch, mask=coverage)
                    original.putalpha(alpha)
                self.mesh.write_image(material, channel, original)
                self.textures.pop((material, channel), None)
            target.release()
            layer.release()
        view.release()
        ids.release()
        depth.release()
        source.release()
        brush.release()


def read_frame(fbo, attachment=0):
    return Image.frombytes("RGBA", fbo.size, fbo.read(attachment=attachment, components=4)).transpose(
        Image.Transpose.FLIP_TOP_BOTTOM
    )
