"""Message origin tracking across deliver(), post_message(), drain_queue(), PC tasks,
DevProfile.auto_decide(), Codex refused steers, and soft_compact digests."""
import asyncio
import base64
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import providers  # noqa: E402
import runner  # noqa: E402
import soft_compact  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def make_chat(tmp: Path, cid: str, kind: str = "dev", **meta_extra) -> runner.Chat:
    d = tmp / cid
    d.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": cid,
        "kind": kind,
        "provider": "claude",
        "requested_model": "sonnet",
        "status": "idle",
        "title": f"Chat {cid}",
        "created_at": 1.0,
        "updated_at": 1.0,
        **meta_extra,
    }
    (d / "meta.json").write_text(json.dumps(meta))
    with patch.object(runner, "CHATS_DIR", tmp):
        return runner.Chat(cid)


class MessageOriginTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_deliver_preserves_origin_when_injected(self):
        async def go():
            chat = make_chat(self.tmp, "c1", status="running")
            chat.proc = object()
            real_prov = runner.provider_of(chat)
            with patch.object(real_prov, "inject", AsyncMock(return_value=True)) as mock_inject:
                await runner.deliver(chat, "done", origin="other_agent", from_chat="pc1", from_chat_title="PC task")
                await runner.deliver(chat, "free", origin="system")
            events = chat.events_after(0)
            self.assertEqual(events[0]["origin"], "other_agent")
            self.assertEqual(events[0]["from_chat"], "pc1")
            self.assertEqual(events[0]["from_chat_title"], "PC task")
            self.assertTrue(events[0]["injected"])
            self.assertEqual(events[1]["origin"], "system")
            self.assertNotIn("from_chat", events[1])
            mock_inject.assert_any_await(
                chat, chat.proc, "done",
                {"origin": "other_agent", "from_chat": "pc1", "from_chat_title": "PC task"},
            )
            mock_inject.assert_any_await(chat, chat.proc, "free", {"origin": "system"})

        run(go())

    def test_deliver_preserves_origin_when_queued_and_drained(self):
        async def go():
            chat = make_chat(self.tmp, "c2", status="idle")
            with patch.object(runner, "run_turn", AsyncMock()):
                await runner.deliver(chat, "result text", origin="other_agent", from_chat="pc9", from_chat_title="Blender plugin")
                await chat.task
            ev = [e for e in chat.events_after(0) if e["type"] == "user"][0]
            self.assertEqual(ev["origin"], "other_agent")
            self.assertEqual(ev["from_chat"], "pc9")
            self.assertEqual(ev["from_chat_title"], "Blender plugin")
            self.assertEqual(chat.turn_origin, "other_agent")

            chat2 = make_chat(self.tmp, "c3", status="idle")
            with patch.object(runner, "run_turn", AsyncMock()):
                await runner.deliver(chat2, "[runner] free now", origin="system")
                await chat2.task
            ev2 = [e for e in chat2.events_after(0) if e["type"] == "user"][0]
            self.assertEqual(ev2["origin"], "system")
            self.assertEqual(chat2.turn_origin, "system")

        run(go())

    def test_post_message_origin_immediate_inject_and_queue(self):
        async def go():
            chat = make_chat(self.tmp, "c4", status="idle")
            original = f'Original task\nfinish_task(task_id="{chat.id}", asset_ids=[...])'
            await chat.emit({"type": "user", "text": original, "origin": "system"})

            async def post(payload):
                req = SimpleNamespace(path_params={"chat_id": chat.id}, json=AsyncMock(return_value=payload))
                return json.loads((await runner.post_message(req)).body)

            with patch.dict(runner.chats, {chat.id: chat}, clear=True), \
                 patch.object(runner, "run_turn", AsyncMock()):
                # Immediate start with explicit origin="system"
                await post({"text": "[orchestrator] Node n1 finished: done.", "origin": "system"})
                await chat.task
                user_events = [e for e in chat.events_after(0) if e["type"] == "user"]
                self.assertEqual(user_events[-1]["origin"], "system")

                # Inject while running with origin="other_agent"
                chat.meta["status"] = "running"
                chat.proc = object()
                real_prov = runner.provider_of(chat)
                with patch.object(real_prov, "inject", AsyncMock(return_value=True)):
                    await post({"text": "hi from peer", "origin": "other_agent", "from_chat": "peer1", "from_chat_title": "Peer"})
                user_events = [e for e in chat.events_after(0) if e["type"] == "user"]
                self.assertEqual(user_events[-1]["origin"], "other_agent")
                self.assertEqual(user_events[-1]["from_chat"], "peer1")
                self.assertEqual(user_events[-1]["from_chat_title"], "Peer")

                # task_update defaults to origin="system" when queued
                await post({"text": original + "\nUpdated", "task_update": True})
                self.assertEqual(chat.meta["queue"][-1]["origin"], "system")

        run(go())

    def test_drain_queue_origin_precedence(self):
        async def go():
            cases = [
                (
                    [{"id": "1", "text": "sys1", "images": [], "files": [], "origin": "system"},
                     {"id": "2", "text": "sys2", "images": [], "files": [], "origin": "system"}],
                    "system", None, None,
                ),
                (
                    [{"id": "1", "text": "sys", "images": [], "files": [], "origin": "system"},
                     {"id": "2", "text": "peer", "images": [], "files": [], "origin": "other_agent",
                      "from_chat": "p1", "from_chat_title": "Task A"}],
                    "other_agent", "p1", "Task A",
                ),
                (
                    [{"id": "1", "text": "p1", "images": [], "files": [], "origin": "other_agent",
                      "from_chat": "a1", "from_chat_title": "Task A"},
                     {"id": "2", "text": "p2", "images": [], "files": [], "origin": "other_agent",
                      "from_chat": "a2", "from_chat_title": "Task B"}],
                    "other_agent", None, None,
                ),
                (
                    [{"id": "1", "text": "peer", "images": [], "files": [], "origin": "other_agent",
                      "from_chat": "a1", "from_chat_title": "Task A"},
                     {"id": "2", "text": "me", "images": [], "files": []}],
                    "person", None, None,
                ),
            ]
            for idx, (queue, exp_origin, exp_fc, exp_title) in enumerate(cases):
                chat = make_chat(self.tmp, f"dq{idx}", queue=queue)
                with patch.object(runner, "start_turn", AsyncMock()) as st:
                    await runner.drain_queue(chat)
                    st.assert_awaited_once()
                    kw = st.call_args.kwargs
                    self.assertEqual(kw["origin"], exp_origin)
                    self.assertEqual(kw["from_chat"], exp_fc)
                    self.assertEqual(kw["from_chat_title"], exp_title)

        run(go())

    def test_create_pc_task_and_result_tag_other_agent(self):
        async def go():
            asker = make_chat(self.tmp, "dev1", kind="dev", provider="claude", requested_model="sonnet", title="Main Dev")
            root = self.tmp / "plugin"
            root.mkdir()
            (root / "a.txt").write_text("old")
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("a.txt", b"old")
            pc = {"device_id": "d1", "name": "MyPC", "folder": str(self.tmp), "inbox": str(self.tmp)}
            body = {
                "from_chat": asker.id,
                "root": str(root),
                "brief": "fix a",
                "name": "Plugin Task",
                "pc": pc,
                "zip": base64.b64encode(zbuf.getvalue()).decode(),
            }
            with patch.object(runner, "CHATS_DIR", self.tmp), \
                 patch.dict(runner.chats, {asker.id: asker}, clear=True), \
                 patch.object(runner, "start_turn", AsyncMock()) as st:
                resp = await runner.create_pc_task(SimpleNamespace(json=AsyncMock(return_value=body)))
                self.assertEqual(resp.status_code, 201)
                task_id = json.loads(resp.body)["id"]
                kw = st.call_args.kwargs
                self.assertEqual(kw["origin"], "other_agent")
                self.assertEqual(kw["from_chat"], asker.id)
                self.assertEqual(kw["from_chat_title"], "Main Dev")

                # pc_task_result delivers back to asker as other_agent
                task_chat = runner.chats[task_id]
                out_zip = io.BytesIO()
                with zipfile.ZipFile(out_zip, "w") as zf:
                    zf.writestr("a.txt", b"new")
                with patch.object(runner, "_pc_chat", return_value=task_chat), \
                     patch.object(runner, "deliver", AsyncMock()) as mock_deliver:
                    res = await runner.pc_task_result(SimpleNamespace(json=AsyncMock(return_value={
                        "zip": base64.b64encode(out_zip.getvalue()).decode(),
                        "deleted": [],
                        "report": "fixed",
                    })))
                    self.assertEqual(res.status_code, 200)
                    mock_deliver.assert_awaited_once()
                    d_kw = mock_deliver.call_args.kwargs
                    self.assertEqual(d_kw["origin"], "other_agent")
                    self.assertEqual(d_kw["from_chat"], task_chat.id)
                    self.assertEqual(d_kw["from_chat_title"], task_chat.meta["title"])

        run(go())

    def test_dev_profile_auto_decide_allows_other_agent_only_denies_agent(self):
        profile = runner.DevProfile()
        chat = make_chat(self.tmp, "dev2")
        chat.turn_origin = "other_agent"
        self.assertIsNone(profile.auto_decide(chat, {}))
        chat.turn_origin = "system"
        self.assertIsNone(profile.auto_decide(chat, {}))
        chat.turn_origin = "agent"
        self.assertEqual(profile.auto_decide(chat, {}), "deny_unattended")

    def test_codex_refused_steer_preserves_origin_meta(self):
        p = providers.CodexProvider()
        chat = make_chat(self.tmp, "cx1", session_id="T1")
        chat.turn_state = {"turn_id": "turn-1"}
        proc = SimpleNamespace(stdin=SimpleNamespace(written=[], is_closing=lambda: False, drain=AsyncMock(),
                                                     write=lambda b: proc.stdin.written.append(json.loads(b))))
        meta = {"origin": "other_agent", "from_chat": "pc7", "from_chat_title": "PC Job"}
        run(p.inject(chat, proc, "hello peer", meta))
        rpc_id = proc.stdin.written[0]["id"]
        run(p.on_event(chat, proc, {"id": rpc_id, "error": {"message": "turn ended"}}, None))
        queued = chat.meta["queue"][0]
        self.assertEqual(queued["text"], "hello peer")
        self.assertEqual(queued["origin"], "other_agent")
        self.assertEqual(queued["from_chat"], "pc7")
        self.assertEqual(queued["from_chat_title"], "PC Job")

    def test_soft_compact_labels_and_keeps_finish_task_prompt(self):
        events = [
            {"type": "user", "origin": "system", "text": 'Task: build\nfinish_task(task_id="abc", asset_ids=[...])'},
            {"type": "user", "origin": "system", "text": "[orchestrator] Node n1 finished: done."},
            {"type": "user", "origin": "other_agent", "text": "Result from PC task"},
            {"type": "user", "text": "User reply"},
            {"type": "text", "text": "Assistant reply"},
        ]
        digest = soft_compact.build_digest(events)
        self.assertIn("System (first message): Task: build", digest)
        self.assertNotIn("Node n1 finished", digest)
        self.assertIn("Other agent: Result from PC task", digest)
        self.assertIn("Person: User reply", digest)
        self.assertIn("Agent: Assistant reply", digest)

        dropped = soft_compact.build_digest(
            [{"type": "user", "text": "hi"}, {"type": "text", "text": "ok"}, {"type": "user", "origin": "other_agent", "text": "LAST"}],
            drop_last_user=True,
        )
        self.assertNotIn("LAST", dropped)


if __name__ == "__main__":
    unittest.main()
