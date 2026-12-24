"""Offline: batch submit -> restart -> poll -> cells filled, allowance settled. Google is faked."""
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
from app.db.base import Base, async_session_maker, engine
from app.db.models import Asset, GoogleBatch, GoogleBudget, GoogleCharge, Job, Node, Project, Track
from app.worker.tasks import recover_orphaned_jobs

google_nodes.LEDGER = Path(scratch.name) / "ledger.json"


def png():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


class FakeGoogle:
    def __init__(self):
        self.lines, self.creates, self.state = [], 0, "BATCH_STATE_RUNNING"

    def __call__(self, request: httpx.Request):
        url = str(request.url)
        if url.endswith("/upload/v1beta/files"):
            return httpx.Response(200, headers={"x-goog-upload-url": "https://up.test/session"})
        if url.startswith("https://up.test"):
            self.lines = [json.loads(line) for line in request.content.decode().splitlines()]
            return httpx.Response(200, json={"file": {"name": "files/in"}})
        if url.endswith(":batchGenerateContent"):
            self.creates += 1
            return httpx.Response(200, json={"name": "batches/1"})
        if url.endswith("/v1beta/batches/1"):
            return httpx.Response(200, json={"metadata": {"state": self.state}, "response": {"responsesFile": "files/out"}})
        if "/download/" in url:
            ok = {"key": self.lines[0]["key"], "response": {
                "candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": png()}}]}}],
                "usageMetadata": {"candidatesTokenCount": 1120, "promptTokenCount": 100}}}
            bad = {"key": self.lines[1]["key"], "error": {"message": "blocked"}}
            return httpx.Response(200, content=(json.dumps(ok) + "\n" + json.dumps(bad)).encode())
        return httpx.Response(404)


class TestBatch(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        chat = "a" * 12
        async with async_session_maker() as db:
            project = Project(name="Test")
            db.add(project)
            await db.flush()
            ids = []
            for _ in range(2):
                track = Track(project_id=project.id)
                db.add(track)
                await db.flush()
                node = Node(kind="workflow", node_type="native.google_image", step_index=1, track_id=track.id,
                            params={"prompt": "a cat", "model": "gemini-nano-banana-3", "batch": True})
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

        fake = FakeGoogle()
        real = httpx.AsyncClient
        with patch.object(google_batch.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake))), \
                patch.object(google_nodes, "api_key", AsyncMock(return_value="k")):
            await google_batch.tick()  # submits
            self.assertEqual(len(fake.lines), 2)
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
            self.assertEqual(len((await db.scalars(select(Asset))).all()), 1)
            self.assertEqual((await db.scalar(select(GoogleBatch))).state, "done")
            self.assertEqual((await db.scalars(select(GoogleCharge))).all(), [])
            # one real half-price picture is all the allowance paid for
            self.assertAlmostEqual((await db.get(GoogleBudget, chat)).spent, (1120 * 30 + 100 * 1.5) / 1e6 / 2, places=4)


if __name__ == "__main__":
    unittest.main()
