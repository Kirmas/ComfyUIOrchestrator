"""Offline verification for native.google_video (gemini-omni-1.2-flash).

Covers schema/API/set_node_inputs compatibility, Interactions API + Files API
request shaping, slot ordering, sparse/empty slots, legacy 2-image graphs,
full error passthrough without truncation, and budget/spend accounting.
Google HTTP calls are completely mocked via httpx.MockTransport.
"""
import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

scratch = tempfile.TemporaryDirectory()
os.environ.update(
    DATABASE_URL="sqlite+aiosqlite:///" + scratch.name + "/test.db",
    MEDIA_DIR=scratch.name + "/media",
    CACHE_DIR=scratch.name + "/cache",
    LOG_DIR=scratch.name + "/logs",
    API_TOKEN="test-token",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import httpx
from PIL import Image
from app.core import google_budget, google_nodes
from app.core.node_types import NATIVE_NODE_TYPES, resolve_effective_template
from app.core.storage import get_storage
from app.core.template_engine import PRUNE_FIELD
from app.db.base import Base, async_session_maker, engine
from app.db.models import (
    Asset,
    AssetKind,
    GoogleBudget,
    GoogleCharge,
    Job,
    JobStatusEnum,
    Node,
    NodeKind,
    NodeStatus,
    Project,
    Track,
)
from app.main import app
from app.worker.tasks import _finalize_node_if_done, resolve_node_inputs

google_nodes.LEDGER = Path(scratch.name) / "ledger.json"
google_nodes.FILE_POLL_INTERVAL = 0.0


def make_png(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


def make_mp4(tag: bytes) -> bytes:
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + tag


class FakeOmniGoogle:
    def __init__(
        self,
        *,
        out_video: bytes = b"\x00\x00\x00\x18ftypmp42OUTPUT",
        upload_fail_error: dict | None = None,
        interactions_status: int = 200,
        interactions_json: dict | None = None,
        output_poll_states: tuple[str, ...] = ("PROCESSING", "ACTIVE"),
        input_poll_states: tuple[str, ...] = ("PROCESSING", "ACTIVE"),
    ):
        self.out_video = out_video
        self.upload_fail_error = upload_fail_error
        self.interactions_status = interactions_status
        self.interactions_json = interactions_json
        self.output_poll_states = list(output_poll_states)
        self.input_poll_states = list(input_poll_states)
        self.uploads: list[tuple[str, str, bytes]] = []  # (display_name, mime, bytes)
        self.upload_urls: dict[str, tuple[str, str, int]] = {}
        self.files: dict[str, dict] = {}
        self.file_polls: dict[str, int] = {}
        self.interaction_requests: list[dict] = []
        self.counter = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path

        # 1. Start resumable upload
        if request.method == "POST" and path == "/upload/v1beta/files":
            assert request.headers.get("x-goog-api-key") == "fake-key"
            assert request.headers.get("X-Goog-Upload-Protocol") == "resumable"
            assert request.headers.get("X-Goog-Upload-Command") == "start"
            body = json.loads(request.content)
            display_name = body["file"]["display_name"]
            mime = request.headers["X-Goog-Upload-Header-Content-Type"]
            self.counter += 1
            fid = f"up{self.counter}"
            upload_url = f"https://generativelanguage.googleapis.com/upload/session/{fid}"
            self.upload_urls[upload_url] = (fid, display_name, mime)
            return httpx.Response(200, headers={"x-goog-upload-url": upload_url})

        # 2. Finalize resumable upload
        if request.method == "POST" and url in self.upload_urls:
            fid, display_name, mime = self.upload_urls[url]
            assert request.headers.get("X-Goog-Upload-Command") == "upload, finalize"
            raw = request.content
            self.uploads.append((display_name, mime, raw))
            self.files[f"files/{fid}"] = {
                "name": f"files/{fid}",
                "uri": f"https://generativelanguage.googleapis.com/v1beta/files/{fid}",
                "mimeType": mime,
                "state": self.input_poll_states[0],
            }
            self.file_polls[f"files/{fid}"] = 0
            return httpx.Response(200, json={"file": dict(self.files[f"files/{fid}"])})

        # 3. Download generated video
        if request.method == "GET" and path.startswith("/v1beta/files/") and path.endswith(":download"):
            assert request.headers.get("x-goog-api-key") == "fake-key"
            return httpx.Response(200, content=self.out_video, headers={"content-type": "video/mp4"})

        # 4. Poll file state
        if request.method == "GET" and path.startswith("/v1beta/files/"):
            name = path.removeprefix("/v1beta/")
            idx = self.file_polls.get(name, 0) + 1
            self.file_polls[name] = idx
            if name == "files/out1":
                state = self.output_poll_states[min(idx - 1, len(self.output_poll_states) - 1)]
                return httpx.Response(200, json={"name": name, "state": state, "mimeType": "video/mp4"})
            meta = dict(self.files[name])
            state = self.input_poll_states[min(idx, len(self.input_poll_states) - 1)]
            meta["state"] = state
            if state == "FAILED" and self.upload_fail_error is not None:
                meta["error"] = self.upload_fail_error
            return httpx.Response(200, json=meta)

        # 5. Interactions API create
        if request.method == "POST" and path == "/v1beta/interactions":
            assert request.headers.get("x-goog-api-key") == "fake-key"
            body = json.loads(request.content)
            self.interaction_requests.append(body)
            if self.interactions_status >= 400:
                return httpx.Response(self.interactions_status, json=self.interactions_json)
            if self.interactions_json is not None:
                return httpx.Response(200, json=self.interactions_json)
            return httpx.Response(
                200,
                json={
                    "id": "v1_test",
                    "status": "completed",
                    "model": body["model"],
                    "steps": [
                        {"type": "user_input", "content": [{"type": "video", "uri": "should-be-ignored"}]},
                        {"type": "thought", "content": [{"type": "thought", "text": "thinking"}]},
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "video",
                                    "mime_type": "video/mp4",
                                    "uri": "https://generativelanguage.googleapis.com/v1beta/files/out1:download?alt=media",
                                }
                            ],
                        },
                    ],
                },
            )

        return httpx.Response(404, json={"error": {"message": f"Unexpected {request.method} {url}"}})


class TestGoogleVideo(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop_ready = False

    async def asyncSetUp(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        if google_nodes.LEDGER.exists():
            google_nodes.LEDGER.unlink()

    def _patch_http(self, fake: FakeOmniGoogle):
        real_client = httpx.AsyncClient
        return (
            patch.object(google_nodes.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(fake))),
            patch.object(google_nodes, "api_key", AsyncMock(return_value="fake-key")),
        )

    async def test_schema_description_and_set_node_inputs(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-token"},
        ) as client:
            r = await client.get("/api/node-templates/by-slug/google_video/description")
            self.assertEqual(r.status_code, 200, r.text)
            desc = r.json()
            fields = desc["fields"]
            names = [f["name"] for f in fields]
            self.assertEqual(
                names,
                [
                    "prompt",
                    "image_1",
                    "image_2",
                    "image_3",
                    "image_4",
                    "image_5",
                    "image_6",
                    "video_1",
                    "video_2",
                    "video_3",
                    "model",
                    "aspect_ratio",
                    "resolution",
                    "duration",
                ],
            )
            by_name = {f["name"]: f for f in fields}
            for i in range(1, 7):
                self.assertEqual(by_name[f"image_{i}"]["type"], "image")
                self.assertFalse(by_name[f"image_{i}"]["required"])
            for i in range(1, 4):
                self.assertEqual(by_name[f"video_{i}"]["type"], "video")
                self.assertFalse(by_name[f"video_{i}"]["required"])
            self.assertEqual(by_name["model"]["options"], ["gemini-omni-1.2-flash"])
            self.assertEqual(by_name["aspect_ratio"]["options"], ["16:9", "9:16"])
            self.assertEqual(by_name["resolution"]["options"], ["720p", "360p", "1080p", "4k"])
            self.assertEqual((by_name["duration"]["min"], by_name["duration"]["max"]), (3, 15))

            instr = desc["prompt_instruction"] or ""
            self.assertIn("image_1..image_6", instr)
            self.assertIn("video_1..video_3", instr)
            self.assertIn("natural language", instr.lower())
            self.assertIn("video_config.task", instr)
            self.assertIn("15s", instr)
            self.assertIn("30s", instr)
            self.assertIn("EEA/CH/UK", instr)

            # Verify PATCH /api/nodes/{id} (backing set_node_inputs) persists all 9 slots
            proj = (await client.post("/api/projects", json={"name": "VideoTest"})).json()
            track = (await client.post("/api/tracks", json={"project_id": proj["id"]})).json()
            node = (
                await client.post(
                    "/api/nodes",
                    json={
                        "track_id": track["id"],
                        "step_index": 1,
                        "kind": "workflow",
                        "node_type": "native.google_video",
                        "params": {"prompt": "hello"},
                    },
                )
            ).json()
            rebind = [{"type": "cell_index", "index": i} for i in reversed(range(9))]
            patched = await client.patch(f"/api/nodes/{node['id']}", json={"inputs": rebind})
            self.assertEqual(patched.status_code, 200, patched.text)
            self.assertEqual([x["index"] for x in patched.json()["inputs"]], list(reversed(range(9))))

    async def test_text_only(self):
        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        backend = google_nodes.BACKENDS["video"]()
        with p1, p2:
            assets = await backend._run({}, {"prompt": "A marble rolling fast"})
        self.assertEqual(fake.uploads, [])
        self.assertEqual(len(fake.interaction_requests), 1)
        req = fake.interaction_requests[0]
        self.assertEqual(req["model"], "gemini-omni-1.2-flash")
        self.assertEqual(req["input"], [{"type": "text", "text": "A marble rolling fast"}])
        self.assertEqual(
            req["response_format"],
            {"type": "video", "aspect_ratio": "16:9", "resolution": "720p", "duration": "5s", "delivery": "uri"},
        )
        self.assertNotIn("generation_config", req)
        self.assertEqual(assets[0].kind, "video")
        self.assertEqual(assets[0].mime_type, "video/mp4")
        self.assertEqual(assets[0].data, fake.out_video)
        self.assertAlmostEqual(assets[0].meta["google_usd"], 0.35, places=4)

    async def test_images_only_sparse_order(self):
        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        img1, img3, img6 = make_png("red"), make_png("green"), make_png("blue")
        backend = google_nodes.BACKENDS["video"]()
        with p1, p2:
            await backend._run(
                {},
                {
                    "prompt": "Animate characters",
                    "image_1": img1,
                    "image_2": PRUNE_FIELD,
                    "image_3": img3,
                    "image_4": None,
                    "image_5": PRUNE_FIELD,
                    "image_6": img6,
                },
            )
        self.assertEqual(fake.uploads, [])
        items = fake.interaction_requests[0]["input"]
        self.assertEqual([x["type"] for x in items], ["image", "image", "image", "text"])
        self.assertEqual([base64.b64decode(x["data"]) for x in items[:3]], [img1, img3, img6])
        self.assertNotIn("generation_config", fake.interaction_requests[0])

    async def test_videos_only_sparse_order_and_files_api(self):
        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        vid1, vid3 = make_mp4(b"ONE"), make_mp4(b"THREE")
        backend = google_nodes.BACKENDS["video"]()
        with p1, p2:
            await backend._run(
                {},
                {
                    "prompt": "Follow motion",
                    "video_1": vid1,
                    "video_2": PRUNE_FIELD,
                    "video_3": vid3,
                    "duration": 8,
                },
            )
        self.assertEqual([u[0] for u in fake.uploads], ["video_1", "video_3"])
        self.assertEqual([u[2] for u in fake.uploads], [vid1, vid3])
        self.assertGreaterEqual(fake.file_polls["files/up1"], 1)
        self.assertGreaterEqual(fake.file_polls["files/up2"], 1)
        req = fake.interaction_requests[0]
        self.assertEqual([x["type"] for x in req["input"]], ["video", "video", "text"])
        self.assertEqual(
            [x["uri"] for x in req["input"][:2]],
            [
                "https://generativelanguage.googleapis.com/v1beta/files/up1",
                "https://generativelanguage.googleapis.com/v1beta/files/up2",
            ],
        )
        self.assertEqual(req["response_format"]["duration"], "8s")
        self.assertNotIn("generation_config", req)

    async def test_all_references_combined_exact_order(self):
        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        imgs = {f"image_{i}": make_png(["red", "green", "blue", "yellow", "cyan", "magenta"][i - 1]) for i in range(1, 7)}
        vids = {f"video_{i}": make_mp4(f"V{i}".encode()) for i in range(1, 4)}
        backend = google_nodes.BACKENDS["video"]()
        with p1, p2:
            await backend._run(
                {},
                {
                    **vids,  # intentionally reversed dict order to prove slot ordering is explicit
                    **imgs,
                    "prompt": "Combine everything",
                    "aspect_ratio": "9:16",
                    "resolution": "1080p",
                    "duration": 10,
                },
            )
        self.assertEqual([u[0] for u in fake.uploads], ["video_1", "video_2", "video_3"])
        req = fake.interaction_requests[0]
        self.assertEqual(
            [x["type"] for x in req["input"]],
            ["image"] * 6 + ["video"] * 3 + ["text"],
        )
        self.assertEqual([base64.b64decode(x["data"]) for x in req["input"][:6]], [imgs[f"image_{i}"] for i in range(1, 7)])
        self.assertEqual(
            [x["uri"] for x in req["input"][6:9]],
            [f"https://generativelanguage.googleapis.com/v1beta/files/up{i}" for i in range(1, 4)],
        )
        self.assertEqual(req["input"][9], {"type": "text", "text": "Combine everything"})
        self.assertEqual(
            req["response_format"],
            {"type": "video", "aspect_ratio": "9:16", "resolution": "1080p", "duration": "10s", "delivery": "uri"},
        )
        self.assertNotIn("generation_config", req)

    async def test_legacy_two_image_graph_compatibility(self):
        storage = get_storage()
        img1, img2 = make_png("white"), make_png("black")
        key1 = await storage.put_object(img1, "image/png")
        key2 = await storage.put_object(img2, "image/png")

        async with async_session_maker() as db:
            proj = Project(name="Legacy")
            db.add(proj)
            await db.flush()
            t1 = Track(project_id=proj.id)
            db.add(t1)
            await db.flush()
            t2 = Track(project_id=proj.id, prev_track_id=t1.id)
            db.add(t2)
            await db.flush()
            t1.next_track_id = t2.id

            a_node1 = Node(track_id=t1.id, step_index=0, kind=NodeKind.asset, node_type="asset.single", status=NodeStatus.done)
            a_node2 = Node(track_id=t2.id, step_index=0, kind=NodeKind.asset, node_type="asset.single", status=NodeStatus.done)
            wf = Node(
                track_id=t1.id,
                step_index=1,
                kind=NodeKind.workflow,
                node_type="native.google_video",
                inputs=[{"type": "cell_index", "index": 0}, {"type": "cell_index", "index": 1}],
                params={"prompt": "Smooth transition", "aspect_ratio": "16:9", "resolution": "720p", "duration": 5},
                visible_slot_count=2,
            )
            db.add_all([a_node1, a_node2, wf])
            await db.flush()
            db.add_all(
                [
                    Asset(node_id=a_node1.id, kind=AssetKind.image, storage_key=key1, mime_type="image/png"),
                    Asset(node_id=a_node2.id, kind=AssetKind.image, storage_key=key2, mime_type="image/png"),
                ]
            )
            await db.commit()
            effective = await resolve_effective_template(db, wf)
            resolved = await resolve_node_inputs(db, wf, effective.param_schema, effective.defaults)

        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        with p1, p2:
            await effective.native.backend_cls()._run({}, resolved)
        self.assertEqual(fake.uploads, [])
        items = fake.interaction_requests[0]["input"]
        self.assertEqual([x["type"] for x in items], ["image", "image", "text"])
        self.assertEqual([base64.b64decode(x["data"]) for x in items[:2]], [img1, img2])

    async def test_error_passthrough_no_truncation_and_node_error(self):
        long_msg = "Detailed Google error: " + ("X" * 700) + " [END_MARKER]"
        fake = FakeOmniGoogle(
            interactions_status=400,
            interactions_json={"error": {"code": 400, "message": long_msg, "details": [{"reason": "INVALID_ARGUMENT"}]}},
        )
        p1, p2 = self._patch_http(fake)
        backend = google_nodes.BACKENDS["video"]()
        self.assertFalse(backend.retryable)
        with p1, p2:
            with self.assertRaises(RuntimeError) as ctx:
                await backend._run({}, {"prompt": "test error"})
        err_text = str(ctx.exception)
        self.assertIn(long_msg, err_text)
        self.assertIn("[END_MARKER]", err_text)
        self.assertIn("INVALID_ARGUMENT", err_text)

        # Verify _finalize_node_if_done persists full error on Node.error
        async with async_session_maker() as db:
            proj = Project(name="ErrTest")
            db.add(proj)
            await db.flush()
            track = Track(project_id=proj.id)
            db.add(track)
            await db.flush()
            wf = Node(track_id=track.id, step_index=1, kind=NodeKind.workflow, node_type="native.google_video", status=NodeStatus.running)
            db.add(wf)
            await db.flush()
            job = Job(node_id=wf.id, variant_index=0, status=JobStatusEnum.error, error=err_text)
            db.add(job)
            await db.commit()
            await _finalize_node_if_done(db, wf.id, str(proj.id))
            refreshed = await db.get(Node, wf.id)
            self.assertEqual(refreshed.status, NodeStatus.error)
            self.assertEqual(refreshed.error, err_text)
            self.assertIn("[END_MARKER]", refreshed.error)

        # Files API FAILED state
        fail_fake = FakeOmniGoogle(
            input_poll_states=("PROCESSING", "FAILED"),
            upload_fail_error={"code": 3, "message": "Unsupported codec in uploaded clip " + ("Y" * 500) + " [FILE_FAIL_END]"},
        )
        p1, p2 = self._patch_http(fail_fake)
        with p1, p2:
            with self.assertRaises(RuntimeError) as ctx2:
                await backend._run({}, {"prompt": "edit", "video_1": make_mp4(b"BAD")})
        self.assertIn("[FILE_FAIL_END]", str(ctx2.exception))

        # 200 OK with no video (text refusal)
        refusal_text = "Cannot generate video: safety policy triggered. " + ("Z" * 500) + " [REFUSAL_END]"
        empty_fake = FakeOmniGoogle(
            interactions_json={
                "status": "completed",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": refusal_text}]}],
            }
        )
        p1, p2 = self._patch_http(empty_fake)
        with p1, p2:
            with self.assertRaises(RuntimeError) as ctx3:
                await backend._run({}, {"prompt": "blocked"})
        self.assertIn(refusal_text, str(ctx3.exception))
        self.assertIn("[REFUSAL_END]", str(ctx3.exception))

    async def test_budget_admit_settle_release(self):
        chat = "v" * 12
        async with async_session_maker() as db:
            proj = Project(name="Budget")
            db.add(proj)
            await db.flush()
            track = Track(project_id=proj.id)
            db.add(track)
            await db.flush()
            wf = Node(track_id=track.id, step_index=1, kind=NodeKind.workflow, node_type="native.google_video",
                      params={"prompt": "test", "resolution": "720p", "duration": 5})
            db.add(wf)
            db.add(GoogleBudget(chat_id=chat, ceiling=2.0, spent=0.0))
            await db.commit()
            nid = wf.id

        price = google_nodes.estimate("video", {"resolution": "720p", "duration": 5})
        self.assertAlmostEqual(price, 0.35, places=4)
        await google_budget.admit(chat, [(nid, price, 1)], what="video")
        self.assertAlmostEqual((await google_budget.status(chat))["spent_usd"], 0.35, places=4)

        fake = FakeOmniGoogle()
        p1, p2 = self._patch_http(fake)
        with p1, p2:
            assets = await google_nodes.BACKENDS["video"]()._run({}, {"prompt": "test", "resolution": "720p", "duration": 5})
        async with async_session_maker() as db:
            await google_budget.settle(db, nid, assets)
            await google_budget.release(db, nid)
            await db.commit()
            self.assertEqual((await db.get(GoogleCharge, nid)), None)
            self.assertAlmostEqual((await db.get(GoogleBudget, chat)).spent, 0.35, places=4)


if __name__ == "__main__":
    unittest.main()
