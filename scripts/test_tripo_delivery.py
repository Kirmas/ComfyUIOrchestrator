"""Offline regression tests for budget admission, crash recovery and asset delivery."""
import asyncio
import io
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

scratch = tempfile.TemporaryDirectory()
os.environ.update(DATABASE_URL="sqlite+aiosqlite:///"+scratch.name+"/test.db", MEDIA_DIR=scratch.name+"/media")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import httpx
from PIL import Image
from sqlalchemy import select, update
from app.core import tripo_jobs as studio
from app.core.storage import get_storage
from app.db.base import Base, async_session_maker, engine
from app.db.models import Asset, Node, Project, Track, TripoDelivery


class TestImages(unittest.TestCase):
    def test_multiview_images_node(self):
        from app.core import tripo_nodes
        from app.core.job_backend import AssetInput
        self.assertEqual([f["name"] for f in tripo_nodes.fields("multiview_images")], ["image"])
        args = tripo_nodes.arguments("multiview_images", {"image": AssetInput(asset_id="x", kind="image", mime_type="image/png")})
        self.assertEqual(args, {"image_id": "asset:x"})

    def test_oversized_picture_is_shrunk(self):
        out = io.BytesIO()
        Image.effect_noise((600, 400), 80).convert("RGB").save(out, "PNG")
        data = out.getvalue()
        small = studio.fit_image(data, "image/png", limit=50_000)
        self.assertLessEqual(len(small), 50_000)
        self.assertEqual(Image.open(io.BytesIO(small)).format, "PNG")
        self.assertIs(studio.fit_image(data, "image/png"), data)


class TestDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat = uuid.uuid4().hex[:12]
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_session_maker() as db:
            project = Project(name="Test")
            db.add(project)
            await db.flush()
            track = Track(project_id=project.id)
            db.add(track)
            await db.flush()
            node = Node(kind="asset", node_type="asset.single", step_index=0, track_id=track.id)
            db.add(node)
            await db.commit()
            self.node = node.id
        self.schema = patch.object(studio, "verify", AsyncMock(return_value={"schema":{"type":"object"}}))
        self.schema.start()
        self.addCleanup(self.schema.stop)

    async def asyncTearDown(self):
        await engine.dispose()

    async def test_budget_and_crash_recovery(self):
        async def submit(key):
            return await studio.enqueue(self.chat, "uv_unwrap", {"source_model_id": str(self.node),
                                         "idempotency_key":key}, self.node, self.chat)
        with patch.object(studio, "ask_person", AsyncMock()) as card:
            await studio.set_budget(self.chat, 40, self.chat)
            jobs = await asyncio.gather(submit("one"), submit("one"), submit("two"))
            self.assertEqual(jobs[0]["job_id"],jobs[1]["job_id"])
            self.assertEqual(card.await_count,1)
            self.assertEqual((await studio.budget(self.chat))["remaining"],0)
            card.side_effect = PermissionError("denied")
            with self.assertRaises(PermissionError):
                await submit("over-limit")
            with self.assertRaises(ValueError):
                await studio.enqueue(self.chat,"uv_unwrap",{},self.node,"abcdef123456")

        job_id = uuid.UUID(jobs[0]["job_id"])
        # Connection lost after submission; a fresh worker may only look up that intent.
        with patch.object(studio, "call", AsyncMock(side_effect=TimeoutError)):
            async with async_session_maker() as db:
                with self.assertRaises(TimeoutError):
                    await studio.advance(db, await db.get(TripoDelivery,job_id))
        recovered = {"found": True,"task":{"task_id":"task1","status":"running"}}
        with patch.object(studio, "call", AsyncMock(return_value=recovered)) as lookup:
            async with async_session_maker() as db:
                job=await db.get(TripoDelivery,job_id)
                await studio.advance(db,job)
                await db.commit()
                self.assertEqual(job.state,"polling")
            lookup.assert_awaited_once_with("get_model_task_by_idempotency_key",
                          {"creation_tool":"tripo_uv_unwrap","idempotency_key": str(job_id)})

        content = b"test-delivery-payload"
        async def mock_studio(op,args):
            if op=="get_model_task":
                tid = args["task_id"]
                if tid == "task1":
                    return {"task":{"task_id":"task1","status":"success","model_ids":["model1","model2"]}}
                return {"task":{"task_id":tid,"status":"success","export_id":"exp-"+tid}}
            if op=="export_model":
                self.assertEqual(args["format"],"glb")
                self.assertNotIn("texture_packaging",args)
                self.assertNotIn("fbx_preset",args)
                return {"task":{"task_id":"t-"+args["source_model_id"],"status":"running"}}
            self.assertEqual(op,"get_model_export")
            return {"export":{"download_url":"https://files.example/model.glb"}}
        client = httpx.AsyncClient
        transport=httpx.MockTransport(lambda req:httpx.Response(200,content=content))
        with patch.object(studio, "call", mock_studio), patch.object(studio.httpx, "AsyncClient",lambda **kw:client(transport=transport)):
            async with async_session_maker() as db:
                job=await db.get(TripoDelivery,job_id)
                await studio.advance(db,job)
                self.assertEqual(job.state,"exporting")
                await studio.advance(db,job)
                self.assertEqual(job.state,"exporting")
                await studio.advance(db,job)
                await db.commit()
                self.assertEqual(job.state,"done")
                self.assertEqual(len(job.result["asset_ids"]),2)
                self.assertEqual(job.result["studio_ids"],["model1","model2"])
                # Replay delivery after a simulated crash following the file commit.
                await studio.deliver(db,job,{"exported_models":[{"model_id":"model1","export_id":"exp-t-model1"},{"model_id":"model2","export_id":"exp-t-model2"}]})
                assets=(await db.scalars(select(Asset).where(Asset.node_id==self.node))).all()
                self.assertEqual(len(assets),2)
                self.assertEqual({a.meta["tripo_id"] for a in assets},{"model1","model2"})
                self.assertEqual({a.meta["tripo_export_id"] for a in assets},{"exp-t-model1","exp-t-model2"})
                for asset in assets:
                    self.assertEqual(get_storage().get_object(asset.storage_key),content)

    async def test_read_only_scope_unknown_cost_and_unconfirmed(self):
        with patch.object(studio,"ask_person",AsyncMock()) as card:
            await studio.set_budget(self.chat,300,self.chat)
            card.side_effect=PermissionError()
            args={"idempotency_key":"first","source_model_id":str(self.node)}
            with self.assertRaises(PermissionError):
                await studio.enqueue(self.chat,"uv_unwrap",args,self.node,None)
            with self.assertRaises(PermissionError):
                await studio.enqueue(self.chat,"texture_upscale",args,self.node,self.chat)
            self.assertEqual((await studio.budget(self.chat))["remaining"],300)
            self.assertEqual(card.await_count,3)

    async def test_multiple_views_and_deleted_destination(self):
        views = {"front": "front-id", "back": "back-id"}
        self.assertEqual(studio.outputs({"image_ids": views}),
                         [("image", "front-id", "front"), ("image", "back-id", "back")])
        self.assertEqual(studio.outputs({"motion_id": "motion"}), [("motion", "motion", "")])
        self.assertEqual(studio.outputs({"export_id": "export"}), [("export", "export", "")])
        self.assertEqual(studio.outputs({"retarget_result": {"model_id": "rig", "animation_clip": "walk.fbx"}}),
                         [("clip", "rig", "walk.fbx")])
        result = await studio.enqueue(self.chat, "get_image_asset", {"image_id": str(uuid.uuid4())}, self.node, None)
        async with async_session_maker() as db:
            await db.delete(await db.get(Node, self.node))
            await db.commit()
        client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"result"))
        with patch.object(studio, "call", AsyncMock(return_value={"image": {"download_url": "https://files.example/ref"}})), \
             patch.object(studio.httpx, "AsyncClient", lambda **kw: client(transport=transport)):
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, uuid.UUID(result["job_id"]))
                await studio.advance(db, job)
                await db.commit()
                asset = await db.get(Asset, uuid.UUID(job.result["asset_ids"][0]))
                self.assertIsNone(asset.node_id)
                self.assertEqual(asset.project_id, job.project_id)

    async def test_uncertain_write_never_submits_again(self):
        key = "recover"
        args = {"idempotency_key": key, "source_model_id": str(uuid.uuid4())}
        with patch.object(studio, "ask_person", AsyncMock()):
            result = await studio.enqueue(self.chat, "uv_unwrap", args, self.node, None)
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, uuid.UUID(result["job_id"]))
            job.state = "submitting"
            await db.commit()
            with patch.object(studio, "call", AsyncMock(return_value={"found": False})) as lookup:
                await studio.advance(db, job)
                self.assertEqual(job.state, "uncertain")
                self.assertNotIn(job.state, studio.ACTIVE)
                lookup.assert_awaited_once_with("get_model_task_by_idempotency_key",
                                               {"creation_tool": "tripo_uv_unwrap", "idempotency_key": str(job.id)})

    async def test_grid_workflow_resolves_local_mesh_and_recovers(self):
        async with async_session_maker() as db:
            src = await db.get(Node, self.node)
            mesh = Asset(node_id=src.id, storage_key="mesh", kind="mesh", mime_type="model/fbx", selected=True, meta={"tripo_id":"cached"})
            node = Node(track_id=src.track_id, step_index=1, node_type="native.tripo_uv_unwrap", kind="workflow", inputs=[], params={})
            db.add_all([mesh,node])
            await db.commit()
            nid = node.id
        with patch.object(studio,"ask_person",AsyncMock()) as approve:
            queued = await studio.start_workflow(nid,self.chat,"stable",self.chat)
            replay = await studio.start_workflow(nid,self.chat,"stable",self.chat)
            self.assertEqual(queued["job_id"], replay["job_id"])
            approve.assert_awaited_once()
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, uuid.UUID(queued["job_id"]))
            dest = await db.get(Node, job.node_id)
            self.assertEqual(dest.created_by_node_id, nid)
            with patch.object(studio,"call",AsyncMock(return_value={"model":{}})) as lookup:
                args = await studio.prepare(job,db)
                self.assertEqual(args["source_model_id"], "cached")
                lookup.assert_awaited_once_with("get_model_asset",{"model_id":"cached"})
            node = await db.get(Node,nid)
            await studio.cancel_workflow(db,node)
            self.assertEqual(job.state,"cancelled")

    async def test_expired_mesh_import_is_recovered_before_use(self):
        async with async_session_maker() as db:
            mesh = Asset(node_id=self.node, storage_key="mesh", kind="mesh", mime_type="model/fbx", selected=True, meta={"tripo_id":"old"})
            db.add(mesh)
            await db.commit()
            queued = {"task":{"task_id":"import","status":"running"}}
            done = {"task":{"task_id":"import","status":"success","model_ids":["new"]}}
            with patch.object(studio,"call",AsyncMock(side_effect=[FileNotFoundError(),queued,done])) as calls, patch.object(studio,"upload_local",AsyncMock(return_value="object")) as upload:
                with self.assertRaises(studio.InputPending):
                    await studio.local_model(db,None,str(mesh.id))
                self.assertEqual(await studio.local_model(db,None,str(mesh.id)),"new")
                upload.assert_awaited_once()
                self.assertEqual([x.args[0] for x in calls.await_args_list],["get_model_asset","import_model","get_model_task"])
                self.assertEqual(mesh.meta["tripo_id"],"new")

    def test_hd_and_project_view_order(self):
        from app.core.job_backend import AssetInput
        from app.core.tripo_nodes import arguments
        inputs = {"front":AssetInput("front","image","image/png"),"left":AssetInput("left","image","image/png")}
        args = arguments("high_poly_multiview", dict(inputs, texture=True, pbr=True, ultra=True))
        self.assertEqual(args["right"], "asset:left")
        self.assertFalse(args["quad"])
        self.assertFalse(args["texture"])
        self.assertNotIn("pbr", args)
        self.assertEqual(studio.cost("multiview_to_model",args),45)

    def test_single_image_and_multiview_generators(self):
        from app.core.job_backend import AssetInput
        from app.core import tripo_nodes
        for slug, (family, tool) in tripo_nodes.GENERATORS.items():
            image = AssetInput("ref","image","image/png")
            values = {"image":image} if tool == "image_to_model" else {"front":image,"back":image}
            args = tripo_nodes.arguments(slug, values)
            self.assertEqual(args["family"],family)
            self.assertEqual("image_key" in args,tool == "image_to_model")
            self.assertEqual(studio.cost(tool,args),100 if family == "smart_mesh" else 30)

    def test_model_version_variants(self):
        from app.core.tripo_nodes import arguments
        p1 = arguments("smart_low_poly_image", {"model_version": "P1.0 - Fast", "quad": True, "face_limit": 15000}, with_assets=False)
        self.assertEqual(p1["model_version"], "Nexus-v1.0-20260214")
        self.assertFalse(p1["quad"])
        self.assertEqual(studio.cost("image_to_model", p1), 35)
        with self.assertRaises(ValueError):
            arguments("smart_low_poly_image", {"model_version": "P1.0 - Fast", "quad": False, "face_limit": 22000}, with_assets=False)

        p2_quad = arguments("smart_low_poly_image", {"model_version": "P2.0", "quad": True, "face_limit": 25000}, with_assets=False)
        self.assertEqual(p2_quad["model_version"], "Nexus-v2.0-20260801")
        self.assertEqual(studio.cost("image_to_model", p2_quad), 100)
        with self.assertRaises(ValueError):
            arguments("smart_low_poly_image", {"model_version": "P2.0", "quad": True, "face_limit": 25001}, with_assets=False)

        p2_tri = arguments("smart_low_poly_image", {"model_version": "P2.0", "quad": False, "face_limit": 50000}, with_assets=False)
        self.assertEqual(p2_tri["model_version"], "Nexus-v2.0-20260801")
        self.assertEqual(studio.cost("image_to_model", p2_tri), 100)
        with self.assertRaises(ValueError):
            arguments("smart_low_poly_image", {"model_version": "P2.0", "quad": False, "face_limit": 50001}, with_assets=False)

        h35_min = arguments("high_poly_image", {"model_version": "H3.5", "hd_faces": 500}, with_assets=False)
        self.assertEqual(studio.cost("image_to_model", h35_min), 30)

        h31_min = arguments("high_poly_image", {"model_version": "H3.1", "hd_faces": 500}, with_assets=False)
        self.assertEqual(studio.cost("image_to_model", h31_min), 15)

        h31 = arguments("high_poly_image", {"model_version": "H3.1", "ultra": True, "hd_faces": 2000000}, with_assets=False)
        self.assertEqual(h31["model_version"], "v3.1-20260211")
        self.assertEqual(h31["geometry_quality"], "detailed")
        self.assertEqual(studio.cost("image_to_model", h31), 30)

        h30 = arguments("high_poly_image", {"model_version": "H3.0", "ultra": True, "hd_faces": 1000000}, with_assets=False)
        self.assertEqual(h30["model_version"], "v3.0-20250812")
        self.assertNotIn("geometry_quality", h30)
        self.assertEqual(studio.cost("image_to_model", h30), 15)
        with self.assertRaises(ValueError):
            arguments("high_poly_image", {"model_version": "H3.0", "hd_faces": 19999}, with_assets=False)
        with self.assertRaises(ValueError):
            arguments("high_poly_image", {"model_version": "H3.0", "hd_faces": 1500000}, with_assets=False)

    def test_short_month_reset(self):
        from datetime import datetime, timezone
        from app.core.tripo_account import cycle_start
        self.assertEqual(cycle_start(datetime(2026,3,1,tzinfo=timezone.utc),31).day,28)

    async def test_tripo_account_mcp_tool(self):
        from app.mcp.tools import tripo_account
        with patch("app.core.tripo_account.status", AsyncMock(return_value={"configured": True, "balance": 1234})):
            res = await tripo_account()
            self.assertTrue(res["configured"])
            self.assertEqual(res["balance"], 1234)

    def test_texture_nodes(self):
        from app.core.job_backend import AssetInput
        from app.core import tripo_nodes
        mesh = AssetInput("m1", "mesh", "model/fbx")
        img = AssetInput("i1", "image", "image/png")

        for slug in ("texture_model", "texture_image", "texture_text"):
            self.assertEqual(tripo_nodes.provider_tool(slug), "texture_model")
            defaults = {f["name"]: f["default"] for f in tripo_nodes.fields(slug) if "default" in f}
            self.assertTrue(defaults["delight"])

        img_args = tripo_nodes.arguments("texture_image", {"mesh": mesh, "image": img})
        self.assertEqual(img_args["source_model_id"], "asset:m1")
        self.assertEqual(img_args["image_key"], "asset:i1")
        self.assertTrue(img_args["delight"])
        self.assertEqual(studio.cost("texture_model", img_args), 20)

        txt_args = tripo_nodes.arguments("texture_text", {"mesh": mesh, "prompt_text": "worn brass"})
        self.assertEqual(txt_args["prompt_text"], "worn brass")
        self.assertTrue(txt_args["delight"])
        self.assertEqual(studio.cost("texture_model", txt_args), 20)
        with self.assertRaises(ValueError):
            tripo_nodes.arguments("texture_text", {"mesh": mesh, "prompt_text": "   "})

        with self.assertRaises(ValueError):
            tripo_nodes.arguments("texture_model", {"mesh": mesh, "front": img})

    async def test_workflow_completion_notifies_chat_and_watchers(self):
        from app.core import node_watch
        async with async_session_maker() as db:
            src = await db.get(Node, self.node)
            mesh = Asset(node_id=src.id, storage_key="mesh", kind="mesh", mime_type="model/fbx", selected=True, meta={"tripo_id": "cached"})
            node = Node(track_id=src.track_id, step_index=1, node_type="native.tripo_uv_unwrap", kind="workflow", inputs=[], params={})
            db.add_all([mesh, node])
            await db.commit()
            nid = node.id
        with patch.object(studio, "ask_person", AsyncMock()):
            queued = await studio.start_workflow(nid, self.chat, "notify-done", self.chat)
        self.assertIn("subscribed", queued)
        extra_chat = uuid.uuid4().hex[:12]
        node_watch.watch([str(nid)], extra_chat)
        with patch.object(node_watch, "_api", AsyncMock()) as api:
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, uuid.UUID(queued["job_id"]))
                job.state = "done"
                await studio.sync_workflow(db, job)
        notified = {call.args[1].split("/")[3] for call in api.await_args_list}
        self.assertEqual(notified, {self.chat, extra_chat})
        self.assertEqual(api.await_count, 2)
        self.assertIn(f"Node {nid} finished: done.", api.await_args_list[0].args[2]["text"])

        node_watch.WATCHES.clear()
        with patch.object(studio, "ask_person", AsyncMock()):
            ui_job = await studio.start_workflow(nid, "000000000000", "ui-run", confirmation=20)
        self.assertNotIn("subscribed", ui_job)
        with patch.object(node_watch, "_api", AsyncMock()) as api:
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, uuid.UUID(ui_job["job_id"]))
                job.state = "failed"
                job.detail = "boom"
                await studio.sync_workflow(db, job)
        api.assert_not_called()

    async def test_export_format_selection_and_save_model(self):
        from app.mcp import tools
        async with async_session_maker() as db:
            fbx = Asset(node_id=self.node, storage_key="fbx", kind="mesh", mime_type="model/fbx", selected=True)
            glb = Asset(node_id=self.node, storage_key="glb", kind="mesh", mime_type="model/gltf-binary", selected=False)
            db.add_all([fbx, glb])
            await db.commit()
            fbx_id, glb_id = fbx.id, glb.id

            p2_quad = TripoDelivery(chat_id=self.chat, tool="image_to_model", intent="p2q", node_id=self.node,
                                    project_id=uuid.uuid4(), arguments={"model_version": "Nexus-v2.0-20260801", "quad": True},
                                    state="exporting", result={})
            p2_default = TripoDelivery(chat_id=self.chat, tool="image_to_model", intent="p2d", node_id=self.node,
                                       project_id=uuid.uuid4(), arguments={"model_version": "Nexus-v2.0-20260801"},
                                       state="exporting", result={})
            p2_tri = TripoDelivery(chat_id=self.chat, tool="image_to_model", intent="p2t", node_id=self.node,
                                   project_id=uuid.uuid4(), arguments={"model_version": "Nexus-v2.0-20260801", "quad": False},
                                   state="exporting", result={})
            hd_job = TripoDelivery(chat_id=self.chat, tool="multiview_to_model", intent="hd", node_id=self.node,
                                   project_id=uuid.uuid4(), arguments={"model_version": "v3.5-20261108", "quad": False},
                                   state="exporting", result={})
            uv_fbx = TripoDelivery(chat_id=self.chat, tool="uv_unwrap", intent="uvf", node_id=self.node,
                                   project_id=uuid.uuid4(), arguments={"source_model_id": f"asset:{fbx_id}"},
                                   state="exporting", result={})
            uv_glb = TripoDelivery(chat_id=self.chat, tool="uv_unwrap", intent="uvg", node_id=self.node,
                                   project_id=uuid.uuid4(), arguments={"source_model_id": f"asset:{glb_id}"},
                                   state="exporting", result={})
            self.assertEqual(await studio.export_format(db, p2_quad), "fbx")
            self.assertEqual(await studio.export_format(db, p2_default), "fbx")
            self.assertEqual(await studio.export_format(db, p2_tri), "glb")
            self.assertEqual(await studio.export_format(db, hd_job), "glb")
            self.assertEqual(await studio.export_format(db, uv_fbx), "fbx")
            self.assertEqual(await studio.export_format(db, uv_glb), "glb")

        self.assertEqual(studio.export_args("m1", "fbx", "k1"),
                         {"source_model_id": "m1", "format": "fbx", "idempotency_key": "k1",
                          "fbx_preset": "blender", "texture_packaging": "embedded"})
        self.assertEqual(studio.export_args("m1", "glb", "k1"),
                         {"source_model_id": "m1", "format": "glb", "idempotency_key": "k1"})

        mid = uuid.uuid4()
        with patch.object(tools, "_tripo_chat", return_value=self.chat):
            save_glb = await tools.tripo_save_model(mid, self.node, self.chat)
            save_fbx = await tools.tripo_save_model(mid, self.node, self.chat, format="fbx")
        self.assertNotEqual(save_glb["job_id"], save_fbx["job_id"])

        async def mock_save(op, args):
            if op == "export_model":
                self.assertEqual(args["format"], "fbx")
                self.assertEqual(args["fbx_preset"], "blender")
                self.assertEqual(args["texture_packaging"], "embedded")
                return {"task": {"task_id": "exp-t1", "status": "success", "export_id": "exp-1"}}
            self.assertEqual(op, "get_model_export")
            return {"export": {"download_url": "https://files.example/saved.fbx"}}

        client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"Kaydara FBX Binary  \x00"))
        with patch.object(studio, "call", mock_save), \
             patch.object(studio.httpx, "AsyncClient", lambda **kw: client(transport=transport)):
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, uuid.UUID(save_fbx["job_id"]))
                await studio.advance(db, job)
                await db.commit()
                self.assertEqual(job.state, "done")
                asset = await db.get(Asset, uuid.UUID(job.result["asset_ids"][0]))
                self.assertEqual(asset.meta["tripo_id"], str(mid))
                self.assertEqual(asset.meta["tripo_export_id"], "exp-1")

    async def test_export_crash_recovery_and_cancel(self):
        async with async_session_maker() as db:
            src = await db.get(Node, self.node)
            mesh = Asset(node_id=src.id, storage_key="mesh", kind="mesh", mime_type="model/fbx", selected=True, meta={"tripo_id": "cached"})
            wf = Node(track_id=src.track_id, step_index=1, node_type="native.tripo_uv_unwrap", kind="workflow", inputs=[], params={})
            db.add_all([mesh, wf])
            await db.commit()
            wf_id = wf.id

        with patch.object(studio, "ask_person", AsyncMock()):
            await studio.set_budget(self.chat, 40, self.chat)
            queued = await studio.start_workflow(wf_id, self.chat, "exp-cancel", self.chat)
        self.assertEqual((await studio.budget(self.chat))["remaining"], 20)

        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, uuid.UUID(queued["job_id"]))
            exp_key = str(uuid.uuid5(job.id, "export:m-out"))
            job.state = "exporting"
            job.result = {**job.result, "pending_models": ["m-out"],
                          "exports": {"m-out": {"key": exp_key, "format": "glb", "state": "submitting"}}}
            await db.commit()

            # Unconfirmed export admission -> uncertain without submitting a duplicate export
            with patch.object(studio, "call", AsyncMock(return_value={"found": False})) as lookup:
                await studio.advance(db, job)
                self.assertEqual(job.state, "uncertain")
                lookup.assert_awaited_once_with("get_model_task_by_idempotency_key",
                                                {"creation_tool": "tripo_export_model", "idempotency_key": exp_key})

            # Confirmed export admission -> resumes polling and allows cancel_workflow without budget refund
            job.state = "exporting"
            await db.commit()
            with patch.object(studio, "call", AsyncMock(return_value={"found": True, "task": {"task_id": "exp-live", "status": "running"}})):
                await studio.advance(db, job)
                await db.commit()
                self.assertEqual(job.state, "exporting")
                self.assertEqual(job.result["exports"]["m-out"]["task_id"], "exp-live")

            node = await db.get(Node, wf_id)
            with patch.object(studio, "call", AsyncMock(return_value={})) as cancel_call:
                await studio.cancel_workflow(db, node)
                cancel_call.assert_awaited_once_with("cancel_model_task", {"task_id": "exp-live"})
        self.assertEqual((await studio.budget(self.chat))["remaining"], 20)

    async def test_export_download_403_retries_with_http2(self):
        with patch.object(studio, "ask_person", AsyncMock()):
            res = await studio.enqueue(self.chat, "get_model_export", {"export_id": str(uuid.uuid4())}, self.node, None)
        client = httpx.AsyncClient
        seen_http2 = []
        def client_factory(**kw):
            h2 = bool(kw.get("http2"))
            seen_http2.append(h2)
            return client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=b"glb-bytes") if h2 else httpx.Response(403)
            ))
        with patch.object(studio, "call", AsyncMock(return_value={"export": {"download_url": "https://files.example/a.glb"}})), \
             patch.object(studio.httpx, "AsyncClient", client_factory):
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, uuid.UUID(res["job_id"]))
                await studio.advance(db, job)
                await db.commit()
                self.assertEqual(job.state, "done")
                asset = await db.get(Asset, uuid.UUID(job.result["asset_ids"][0]))
                self.assertEqual(get_storage().get_object(asset.storage_key), b"glb-bytes")
        self.assertEqual(seen_http2, [False, True])

    async def stopped_job(self, status):
        """A workflow whose finished export the file host answers with `status`."""
        async with async_session_maker() as db:
            # The tests share one database: the worker must only find this job.
            await db.execute(update(TripoDelivery).values(state="done"))
            dest = await db.get(Node, self.node)
            wf = Node(track_id=dest.track_id, step_index=1, node_type="native.tripo_uv_unwrap", kind="workflow",
                      inputs=[], params={}, status="running")
            db.add(wf)
            await db.flush()
            dest.created_by_node_id = wf.id
            dest.status = "running"
            track = await db.get(Track, dest.track_id)
            job = TripoDelivery(chat_id="000000000000", tool="uv_unwrap", intent=uuid.uuid4().hex, node_id=dest.id,
                                project_id=track.project_id, arguments={}, estimate=20, state="exporting", next_check=0,
                                result={"workflow_id": str(wf.id), "pending_models": ["m"],
                                        "exports": {"m": {"state": "done", "export_id": "e"}}})
            db.add(job)
            await db.commit()
            self.wf, self.job = wf.id, job.id
        await self.work(status)

    async def work(self, status):
        """Let the real worker loop run until it has nothing due."""
        client, self.requests = httpx.AsyncClient, 0
        def answer(request):
            self.requests += 1
            return httpx.Response(status, content=b"glb-bytes")
        class Idle(Exception):
            pass
        with patch.object(studio, "call", AsyncMock(return_value={"export": {"download_url": "https://files.example/a.glb"}})) as call, \
             patch.object(studio.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer))), \
             patch.object(studio.node_watch, "notify_finished", AsyncMock()), \
             patch.object(studio.asyncio, "sleep", AsyncMock(side_effect=Idle)):
            with self.assertRaises(Idle):
                await studio.worker()
            self.assertTrue(all(c.args[0] == "get_model_export" for c in call.await_args_list))

    async def test_blocked_download_stops_and_can_be_taken_again(self):
        await self.stopped_job(403)
        self.assertEqual(self.requests, 2)  # HTTP/1.1 and HTTP/2, once
        await self.work(403)
        self.assertEqual(self.requests, 0)  # nothing keeps knocking
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, self.job)
            self.assertEqual(job.state, "failed")
            self.assertIn("403", (await db.get(Node, self.wf)).error)
            found = await studio.undelivered(db, self.wf)
            self.assertEqual([job.id for job in found], [self.job])
            with patch.object(studio, "call", AsyncMock(return_value={"export": {"download_url": "https://files.example/a.glb?k=1"}})):
                self.assertEqual(await studio.file_links(found), [{"name": "a.glb", "url": "https://files.example/a.glb?k=1"}])
            await studio.restart_download(db, found[0])
            self.assertEqual(await studio.undelivered(db, self.wf), [])
        await self.work(200)
        async with async_session_maker() as db:
            self.assertEqual((await db.get(TripoDelivery, self.job)).state, "done")
            self.assertEqual((await db.get(Node, self.wf)).status, "done")
            self.assertEqual(await studio.undelivered(db, self.wf), [])

    async def test_other_download_failures_back_off_then_stop(self):
        await self.stopped_job(500)
        for tries in range(1, studio.DOWNLOAD_TRIES + 1):
            async with async_session_maker() as db:
                job = await db.get(TripoDelivery, self.job)
                self.assertEqual(job.result["download_tries"], tries)
                self.assertEqual(job.state, "failed" if tries == studio.DOWNLOAD_TRIES else "downloading")
                job.next_check = 0
                await db.commit()
            if tries < studio.DOWNLOAD_TRIES:
                await self.work(500)

    async def test_cancelled_before_this_change_is_still_available(self):
        await self.stopped_job(500)
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, self.job)
            job.state, job.result = "cancelled", {k: v for k, v in job.result.items() if k != "files"}
            await db.commit()
            self.assertEqual([job.id for job in await studio.undelivered(db, self.wf)], [self.job])

    async def upload(self, name):
        from fastapi import UploadFile
        from app.api.routes.nodes import upload_asset_to_node
        with patch.object(studio.node_watch, "notify_finished", AsyncMock()) as notify:
            async with async_session_maker() as db:
                read = await upload_asset_to_node(self.node, UploadFile(io.BytesIO(b"glTF-bytes"), filename=name),
                                                  kind=None, unnamed=False, db=db)
        return read, notify

    async def test_hand_upload_finishes_the_run(self):
        await self.stopped_job(403)
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, self.job)
            job.result = {**job.result, "exports": {"m": {"state": "done", "export_id": "e", "task_id": "task-1"}}}
            # The same model saved once more in another format: both are offered, one upload settles both.
            twin = TripoDelivery(chat_id="abcdef123456", tool="get_model_asset", intent=uuid.uuid4().hex, node_id=self.node,
                                 project_id=job.project_id, arguments={}, estimate=0, state="cancelled", next_check=0,
                                 result={"pending_models": ["m"], "exports": {"m": {"state": "done", "export_id": "f"}}})
            db.add(twin)
            await db.commit()
            twin_id = twin.id
            async def link(op, args):
                return {"export": {"download_url": "https://files.example/a" + {"e": ".glb", "f": ".fbx"}[args["export_id"]]}}
            with patch.object(studio, "call", link):
                links = await studio.file_links(await studio.undelivered(db, self.wf))
            self.assertEqual(sorted(l["name"] for l in links), ["a.fbx", "a.glb"])
        read, notify = await self.upload("tripo_convert_task-1.glb")
        self.assertEqual(notify.await_args.kwargs["extra_chats"], ("abcdef123456",))
        async with async_session_maker() as db:
            wf, dest = await db.get(Node, self.wf), await db.get(Node, self.node)
            self.assertEqual((wf.status, wf.error, dest.status, dest.error), ("done", None, "done", None))
            assets = (await db.scalars(select(Asset).where(Asset.node_id == self.node))).all()
            self.assertEqual([(a.id, a.meta["tripo_id"]) for a in assets], [(read.id, "m")])
            self.assertEqual({(await db.get(TripoDelivery, j)).state for j in (self.job, twin_id)}, {"done"})
            self.assertEqual(await studio.undelivered(db, self.wf), [])

    async def test_unrecognised_upload_keeps_no_studio_id(self):
        await self.stopped_job(403)
        await self.upload("edited.glb")
        async with async_session_maker() as db:
            asset = await db.scalar(select(Asset).where(Asset.node_id == self.node))
            self.assertNotIn("tripo_id", asset.meta)
            self.assertEqual((await db.get(Node, self.wf)).status, "done")

    async def test_ordinary_upload_is_untouched(self):
        _, notify = await self.upload("photo.glb")
        notify.assert_not_awaited()
        async with async_session_maker() as db:
            self.assertEqual((await db.get(Node, self.node)).status, "done")

    async def test_retry_of_a_separate_save_finishes_the_workflow_cell(self):
        await self.stopped_job(403)
        async with async_session_maker() as db:
            job = await db.get(TripoDelivery, self.job)
            job.result = {k: v for k, v in job.result.items() if k != "workflow_id"}
            await studio.restart_download(db, job)
        await self.work(200)
        async with async_session_maker() as db:
            self.assertEqual((await db.get(Node, self.wf)).status, "done")

if __name__=="__main__":
    unittest.main()
