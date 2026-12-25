"""Offline: batch submit -> restart -> poll -> cells filled, allowance settled. Google is faked.

Covers both inline mode (nested response.output.inlinedResponses, camelCase inlineData,
TEXT+IMAGE responseModalities, no redundant batch.model) and JSONL file mode (waiting
for uploaded file ACTIVE, downloading responsesFile).
"""
import asyncio, base64, io, json, os, sys, tempfile, unittest, uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

scratch = tempfile.TemporaryDirectory()
os.environ.update(DATABASE_URL="sqlite+aiosqlite:///" + scratch.name + "/test.db", MEDIA_DIR=scratch.name + "/media")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import httpx
from PIL import Image
from sqlalchemy import select
from app.core import google_batch, google_budget, google_nodes
from app.core.storage import get_storage
from app.db.base import Base, async_session_maker, engine
from app.db.models import Asset, AssetKind, GoogleBatch, GoogleBudget, GoogleCharge, Job, Node, NodeKind, NodeStatus, Project, Track
from app.worker.tasks import recover_orphaned_jobs

google_nodes.LEDGER = Path(scratch.name) / "ledger.json"
google_nodes.FILE_POLL_INTERVAL = 0.0


def png_bytes():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, "PNG")
    return out.getvalue()


def png():
    return base64.b64encode(png_bytes()).decode()


class FakeGoogle:
    def __init__(self, *, mode="inline"):
        self.mode = mode
        self.lines, self.creates, self.state = [], 0, "BATCH_STATE_RUNNING"
        self.file_polls = 0
        self.requests = []
        self.upload_mime = None

    def __call__(self, request: httpx.Request):
        url = str(request.url)
        path = request.url.path
        if path == "/upload/v1beta/files":
            self.upload_mime = request.headers.get("X-Goog-Upload-Header-Content-Type")
            return httpx.Response(200, headers={"x-goog-upload-url": "https://up.test/session"})
        if url.startswith("https://up.test"):
            self.lines = [json.loads(line) for line in request.content.decode().splitlines()]
            return httpx.Response(200, json={"file": {"name": "files/in", "state": "PROCESSING"}})
        if path == "/v1beta/files/in":
            self.file_polls += 1
            return httpx.Response(200, json={"name": "files/in", "state": "ACTIVE"})
        if url.endswith(":batchGenerateContent"):
            self.creates += 1
            batch = json.loads(request.content)["batch"]
            assert "model" not in batch, f"batch.model should not be set: {batch.keys()}"
            assert "displayName" in batch
            if self.mode == "inline":
                items = batch["inputConfig"]["requests"]["requests"]
                self.requests = [r["request"] for r in items]
                self.lines = [{"key": r["metadata"]["key"]} for r in items]
            else:
                assert batch["inputConfig"]["fileName"] == "files/in"
                self.requests = [l["request"] for l in self.lines]
            return httpx.Response(200, json={"name": "batches/1"})
        if url.endswith("/v1beta/batches/1"):
            if self.mode == "inline":
                return httpx.Response(200, json={
                    "metadata": {"state": self.state},
                    "response": {
                        "output": {
                            "inlinedResponses": {"inlinedResponses": self.results()} if self.state.endswith("SUCCEEDED") else {}
                        }
                    },
                })
            return httpx.Response(200, json={
                "metadata": {"state": self.state},
                "response": {"output": {"responsesFile": "files/out"}} if self.state.endswith("SUCCEEDED") else {},
            })
        if "/download/v1beta/files/out:download" in url:
            content = "\n".join(json.dumps({"key": r["metadata"]["key"], **{k: v for k, v in r.items() if k != "metadata"}}) for r in self.results())
            return httpx.Response(200, content=content.encode())
        return httpx.Response(404)

    def results(self):
        ok = {"metadata": {"key": self.lines[0]["key"]}, "response": {
            "candidates": [{"content": {"parts": [{"text": "ok"}, {"inlineData": {"mimeType": "image/png", "data": png()}}]}}],
            "usageMetadata": {"candidatesTokenCount": 1120, "promptTokenCount": 100}}}
        return [ok, {"metadata": {"key": self.lines[1]["key"]}, "error": {"message": "blocked"}}]


class TestBatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        if google_nodes.LEDGER.exists():
            google_nodes.LEDGER.unlink()

    async def _run_round_trip(self, *, mode="inline"):
        chat = "a" * 12 if mode == "inline" else "b" * 12
        storage = get_storage()
        ref_key = await storage.put_object(png_bytes(), "image/png")
        async with async_session_maker() as db:
            project = Project(name=f"Test-{mode}")
            db.add(project)
            await db.flush()
            ids = []
            for idx in range(2):
                track = Track(project_id=project.id)
                db.add(track)
                await db.flush()
                if idx == 0:
                    ref_node = Node(kind=NodeKind.asset, node_type="asset.single", step_index=0, track_id=track.id, status=NodeStatus.done)
                    db.add(ref_node)
                    await db.flush()
                    db.add(Asset(node_id=ref_node.id, kind=AssetKind.image, storage_key=ref_key, mime_type="image/png"))
                node = Node(kind="workflow", node_type="native.google_image", step_index=1, track_id=track.id,
                            params={"prompt": "a cat", "model": "gemini-nano-banana-3", "batch": True, "image_size": "1K", "aspect_ratio": "1:1"})
                db.add(node)
                await db.flush()
                ids.append(node.id)
            db.add(GoogleBudget(chat_id=chat, ceiling=1.0, spent=0))
            await db.commit()

        price = google_nodes.estimate("image", {"model": "gemini-nano-banana-3", "batch": True})
        self.assertAlmostEqual(price, 0.0168)
        await google_budget.admit(chat, [(n, price, 1) for n in ids], what="batch")
        async with async_session_maker() as db:
            await google_batch.create(db, [await db.get(Node, n) for n in ids], chat)

        fake = FakeGoogle(mode=mode)
        real = httpx.AsyncClient
        limit = google_batch.INLINE_LIMIT if mode == "inline" else 1
        with patch.object(google_batch, "INLINE_LIMIT", limit), \
                patch.object(google_batch.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake))), \
                patch.object(google_nodes.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake))), \
                patch.object(google_nodes, "api_key", AsyncMock(return_value="k")):
            await google_batch.tick()  # submits
            self.assertEqual(len(fake.lines), 2)
            # verify request schema
            self.assertEqual(fake.requests[0]["generationConfig"]["responseModalities"], ["TEXT", "IMAGE"])
            self.assertEqual(fake.requests[0]["generationConfig"]["imageConfig"], {"imageSize": "1K", "aspectRatio": "1:1"})
            inline_part = fake.requests[0]["contents"][0]["parts"][1]
            self.assertIn("inlineData", inline_part)
            self.assertEqual(inline_part["inlineData"]["mimeType"], "image/png")
            if mode == "file":
                self.assertEqual(fake.upload_mime, "jsonl")
                self.assertGreaterEqual(fake.file_polls, 1)
            await recover_orphaned_jobs()  # a restart must leave them waiting
            await google_batch.tick()  # still running
            async with async_session_maker() as db:
                self.assertEqual({str(getattr(j.status, "value", j.status)) for j in (await db.scalars(select(Job))).all()}, {"running"})
            fake.state = "BATCH_STATE_SUCCEEDED"
            await google_batch.tick()
        self.assertEqual(fake.creates, 1)

        async with async_session_maker() as db:
            self.assertEqual(sorted(str(getattr(j.status, "value", j.status)) for j in (await db.scalars(select(Job))).all()), ["done", "error"])
            self.assertEqual(sorted([str(getattr((await db.get(Node, n)).status, "value", (await db.get(Node, n)).status)) for n in ids]), ["done", "error"])
            self.assertEqual((await db.get(Node, ids[1])).error, "blocked")
            self.assertEqual(len((await db.scalars(select(Asset))).all()), 2)  # 1 ref input + 1 generated output
            self.assertEqual((await db.scalar(select(GoogleBatch))).state, "done")
            self.assertEqual((await db.scalars(select(GoogleCharge))).all(), [])
            self.assertAlmostEqual((await db.get(GoogleBudget, chat)).spent, (1120 * 30 + 100 * 1.5) / 1e6 / 2, places=4)

    async def test_inline_round_trip(self):
        await self._run_round_trip(mode="inline")

    async def test_file_round_trip(self):
        await self._run_round_trip(mode="file")

    def test_build_request_image_size_per_model(self):
        req_25 = google_nodes.build_request("image", {"model": "gemini-2.5-flash-image", "image_size": "2K", "aspect_ratio": "Auto", "prompt": "x"}, {})
        self.assertNotIn("imageConfig", req_25["generationConfig"])
        req_lite = google_nodes.build_request("image", {"model": "gemini-3.1-flash-lite-image", "image_size": "4K", "aspect_ratio": "16:9", "prompt": "x"}, {})
        self.assertEqual(req_lite["generationConfig"]["imageConfig"], {"imageSize": "1K", "aspectRatio": "16:9"})


if __name__ == "__main__":
    unittest.main()
