"""Tests for quota-limit detection, reset timestamp parsing across all 3 CLIs
(Claude Code, Codex, Antigravity), and runner auto-resume orchestration."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import providers
import quota_resume
import runner


class QuotaDetectionAndParsingTests(unittest.TestCase):
    def test_claude_codex_agy_real_messages_detected(self):
        # Real Claude message from events.jsonl
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "claude", "You've hit your 5-hour limit · resets 11pm (UTC)"
            )
        )
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "claude", "You've hit your session limit · resets 3:45pm (UTC)"
            )
        )
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "claude", "You've hit your weekly limit · resets Oct 23, 9am (UTC)"
            )
        )
        self.assertTrue(
            quota_resume.is_quota_limit_error("claude", "Claude AI usage limit reached|1796269800")
        )

        # Real Codex message (with curly apostrophe ’) from events.jsonl
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "codex",
                "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 1:52 AM.",
            )
        )

        # Real Antigravity messages from events.jsonl / screenshots
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "agy",
                "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 85h11m52s.",
            )
        )
        self.assertTrue(
            quota_resume.is_quota_limit_error(
                "agy",
                "Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 149h52m9s.",
            )
        )

    def test_permanent_billing_and_unrelated_errors_excluded(self):
        # Permanent billing / missing credits from Claude CLI
        self.assertFalse(
            quota_resume.is_quota_limit_error(
                "claude",
                "Fable 5.2 requires usage credits. Switch to another model, or manage usage credits at https://claude.ai/settings/usage",
            )
        )
        self.assertFalse(
            quota_resume.is_quota_limit_error("claude", "You've hit your monthly spend limit.")
        )
        self.assertFalse(
            quota_resume.is_quota_limit_error("claude", "You're out of usage credits. Switch to another model")
        )
        self.assertFalse(
            quota_resume.is_quota_limit_error("claude", "Credit balance too low · Add funds")
        )
        self.assertFalse(
            quota_resume.is_quota_limit_error(
                "codex", "You exceeded your current quota, please check your plan and billing details."
            )
        )
        # Non-quota errors
        self.assertFalse(quota_resume.is_quota_limit_error("claude", "exit code 1"))
        self.assertFalse(quota_resume.is_quota_limit_error("agy", "FAILED_PRECONDITION (code 400): The message size exceeds 30.000MB limit."))
        self.assertFalse(quota_resume.is_quota_limit_error("claude", "MCP server not connected: comfy-orchestrator"))

    def test_parse_agy_relative_reset(self):
        now_ts = 1796261800.0
        ts, exact = quota_resume.parse_reset_from_text(
            "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 85h11m52s.",
            now_ts=now_ts,
        )
        self.assertTrue(exact)
        self.assertEqual(ts, now_ts + 85 * 3600 + 11 * 60 + 52)

    def test_parse_codex_wall_clock_and_same_minute_edge(self):
        # Server in UTC: 2026-12-03 01:36:40 UTC -> "try again at 1:52 AM" = 01:52:00 UTC same day
        now_ts = datetime(2026, 12, 3, 1, 36, 40, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 12, 3, 1, 52, 0, tzinfo=timezone.utc).timestamp()
        ts, exact = quota_resume.parse_reset_from_text(
            "You’ve hit your usage limit. Upgrade to Pro, or try again at 1:52 AM.",
            now_ts=now_ts,
        )
        self.assertFalse(exact)
        self.assertEqual(ts, expected)

        # Edge case: error arrives at 01:52:10 saying "try again at 1:52 AM" -> must NOT jump +24h!
        same_min_now = datetime(2026, 12, 3, 1, 52, 10, tzinfo=timezone.utc).timestamp()
        ts2, _ = quota_resume.parse_reset_from_text("try again at 1:52 AM.", now_ts=same_min_now)
        self.assertEqual(ts2, expected)

        # Explicit date: "try again at Dec 8th, 2026 2:15 PM"
        ts3, _ = quota_resume.parse_reset_from_text(
            "You've hit your usage limit. Try again at Dec 8th, 2026 2:15 PM.",
            now_ts=now_ts,
        )
        self.assertEqual(ts3, datetime(2026, 12, 8, 14, 15, 0, tzinfo=timezone.utc).timestamp())

    def test_parse_claude_timezone_and_rollover(self):
        # 2026-12-03 23:30 UTC -> "resets 3am (UTC)" = 2026-12-04 03:00 UTC
        now_ts = datetime(2026, 12, 3, 23, 30, 0, tzinfo=timezone.utc).timestamp()
        ts, exact = quota_resume.parse_reset_from_text(
            "You've hit your 5-hour limit · resets 3am (UTC)",
            now_ts=now_ts,
        )
        self.assertFalse(exact)
        self.assertEqual(ts, datetime(2026, 12, 4, 3, 0, 0, tzinfo=timezone.utc).timestamp())

        # Explicit timezone: Europe/Kyiv (UTC+2 in December)
        ts_kyiv, _ = quota_resume.parse_reset_from_text(
            "You've hit your session limit · resets 5:30am (Europe/Kyiv)",
            now_ts=now_ts,
        )
        self.assertEqual(ts_kyiv, datetime(2026, 12, 4, 3, 30, 0, tzinfo=timezone.utc).timestamp())

    def test_limits_store_exact_epoch_and_multi_window_max(self):
        now_ts = 1796261800.0
        # Both 5h and 7d exhausted -> must wait for the 7d one, not wake up into a still-blocked weekly cap!
        limits_both = {
            "codex": {
                "status": "rejected",
                "windows": [
                    {"id": "five_hour", "utilization": 1.0, "resets_at": now_ts + 900},
                    {"id": "seven_day", "utilization": 1.0, "resets_at": now_ts + 86400},
                ],
            }
        }
        resume_at = quota_resume.resolve_quota_resume_at(
            "codex", "gpt-6.1-sol", "You've hit your usage limit. Try again at 1:52 AM.",
            limits_data=limits_both, now_ts=now_ts,
        )
        self.assertEqual(resume_at, now_ts + 86400 + quota_resume.EXACT_RESET_BUFFER_S)

        # Agy pool isolation: 3p-weekly at 1.0 does NOT affect Gemini Flash, only Claude/GPT in Agy
        pools = runner.handoff_config.limits.get("pools")
        agy_limits = {
            "agy": {
                "status": "rejected",
                "windows": [
                    {"id": "gemini-5h", "group": "Gemini Models", "utilization": 0.2, "resets_at": now_ts + 500},
                    {"id": "3p-weekly", "group": "Claude and GPT models", "utilization": 1.0, "resets_at": now_ts + 50000},
                ],
            }
        }
        self.assertIsNone(
            quota_resume.exhausted_window_reset("agy", "gemini-3.8-flash", agy_limits, pools=pools, now_ts=now_ts)
        )
        self.assertEqual(
            quota_resume.exhausted_window_reset("agy", "claude-sonnet-5-5-medium", agy_limits, pools=pools, now_ts=now_ts),
            now_ts + 50000,
        )


class ClaudeErrorNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_api_error_emits_error_and_marks_failed(self):
        prov = providers.ClaudeProvider()
        chat = MagicMock()
        chat.meta = {"provider": "claude", "requested_model": "sonnet", "model": "claude-sonnet-5-5"}
        chat.turn_state = {}
        emitted = []

        async def fake_emit(ev):
            emitted.append(ev)

        chat.emit = fake_emit
        proc = MagicMock()
        await prov.on_event(
            chat, proc,
            {
                "type": "assistant",
                "isApiErrorMessage": True,
                "message": {"content": [{"type": "text", "text": "You've hit your 5-hour limit · resets 11pm (UTC)"}]},
            },
            lambda *_: None,
        )
        await prov.on_event(
            chat, proc,
            {"type": "result", "is_error": True, "subtype": "success", "modelUsage": {}},
            lambda *_: None,
        )
        self.assertTrue(chat.turn_state.get("failed"))
        err_events = [e for e in emitted if e["type"] == "error"]
        self.assertEqual(len(err_events), 1)
        self.assertIn("resets 11pm", err_events[0]["text"])


class RunnerQuotaAutoResumeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_chats_dir = runner.CHATS_DIR
        self.old_chats = dict(runner.chats)
        runner.CHATS_DIR = Path(self.tmp.name)
        runner.chats.clear()

    async def asyncTearDown(self):
        for t in list(runner._quota_timers.values()):
            t.cancel()
        runner._quota_timers.clear()
        runner.chats.clear()
        runner.chats.update(self.old_chats)
        runner.CHATS_DIR = self.old_chats_dir
        self.tmp.cleanup()

    def _make_chat(self, auto_resume: bool = True, status: str = "error", reset_at: float | None = None) -> runner.Chat:
        cid = "aabbccddeeff"
        d = runner.CHATS_DIR / cid
        d.mkdir(parents=True, exist_ok=True)
        meta = {
            "id": cid,
            "kind": "project",
            "title": "Overnight task",
            "provider": "codex",
            "requested_model": "gpt-6.1-sol",
            "session_id": "sess-1",
            "session_started": True,
            "status": status,
            "auto_resume_on_reset": auto_resume,
            "created_at": 1000.0,
            "updated_at": 1000.0,
        }
        if reset_at is not None:
            meta["quota_reset_at"] = reset_at
        (d / "meta.json").write_text(json.dumps(meta))
        chat = runner.Chat(cid)
        runner.chats[cid] = chat
        return chat

    async def test_pc_clock_and_account_are_independent_of_server(self):
        chat = self._make_chat()
        chat.meta["kind"] = "pc"
        request = MagicMock()
        request.json = AsyncMock(return_value={"seq": 1, "utc_offset_minutes": 120})
        run = MagicMock(chat_id=chat.id)
        with patch.object(runner, "_pc_run", return_value=run), patch.dict(runner.pc_link.procs, {run.id: MagicMock()}):
            await runner.pc_output(request)
        now = datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc).timestamp()
        error = "You've hit your usage limit. Try again at 9:05 PM."
        server = {"codex": {"windows": [{"id": "five_hour", "utilization": 1, "resets_at": now + 7200}]}}
        with patch.object(runner.limits, "data", server), patch.object(quota_resume.time, "time", return_value=now):
            self.assertEqual(await runner.prepare_quota_resume(chat, error), now + 300 + 65)
        chat.meta.pop("quota_reset_at")
        (chat.dir / "events.jsonl").write_text(json.dumps({"type": "error", "ts": now, "text": error}))
        runner._backfill_quota_reset_at(chat)
        self.assertEqual(chat.meta["quota_reset_at"], now + 300 + 65)

    def test_pc_midnight_and_explicit_timezone(self):
        now = datetime(2026, 12, 31, 21, 59, tzinfo=timezone.utc).timestamp()
        parse = quota_resume.parse_reset_from_text
        self.assertEqual(parse("try again at 12:05 AM", now, utc_offset_minutes=120), (now + 360, False))
        self.assertEqual(parse("resets 10:05pm (UTC)", now, utc_offset_minutes=120), (now + 360, False))
        self.assertEqual(parse("resets in 6m", now, utc_offset_minutes=-300), (now + 360, True))

    async def test_multi_reset_overnight_keeps_checkbox_on_and_sends_english_prompt(self):
        # Simulates hitting a limit at midnight AND again at 5 AM: auto_resume_on_reset
        # stays True after firing so subsequent resets also resume automatically.
        chat = self._make_chat(auto_resume=True, status="error", reset_at=runner.now() - 5)
        started_turns = []

        async def fake_start_turn(c, text, names, saved, *, origin="person"):
            c.meta.pop("quota_reset_at", None)
            c.meta["status"] = "running"
            started_turns.append((text, origin, bool(c.meta.get("auto_resume_on_reset"))))

        with patch.object(runner, "start_turn", side_effect=fake_start_turn):
            runner.arm_quota_resume(chat)
            self.assertIn(chat.id, runner._quota_timers)
            await asyncio.wait_for(runner._quota_timers[chat.id], timeout=3.0)

            self.assertEqual(len(started_turns), 1)
            self.assertEqual(started_turns[0][0], quota_resume.QUOTA_RESUME_PROMPT)
            self.assertEqual(started_turns[0][1], "system")
            # Checkbox remains True for the next 5 AM limit!
            self.assertTrue(chat.meta.get("auto_resume_on_reset"))

            # Hit a second quota limit later in the night:
            chat.meta["status"] = "error"
            chat.meta["quota_reset_at"] = runner.now() - 1
            runner.arm_quota_resume(chat)
            await asyncio.wait_for(runner._quota_timers[chat.id], timeout=3.0)
            self.assertEqual(len(started_turns), 2)

    async def test_unchecking_cancels_scheduled_resume(self):
        chat = self._make_chat(auto_resume=True, status="error", reset_at=runner.now() + 3600)
        runner.arm_quota_resume(chat)
        self.assertIn(chat.id, runner._quota_timers)
        task = runner._quota_timers[chat.id]

        req = MagicMock()
        req.path_params = {"chat_id": chat.id}
        req.json = AsyncMock(return_value={"auto_resume_on_reset": False})
        res = await runner.update_chat(req)
        self.assertEqual(res.status_code, 200)
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled() or task.done())
        self.assertNotIn(chat.id, runner._quota_timers)
        self.assertFalse(chat.meta["auto_resume_on_reset"])

    async def test_node_task_revision_waits_with_existing_chat(self):
        chat = self._make_chat(reset_at=runner.now() - 1)
        original = f'Original task\nfinish_task(task_id="{chat.id}", asset_ids=[...])'
        await chat.emit({"type": "user", "text": original})
        req = MagicMock()
        req.path_params = {"chat_id": chat.id}

        async def send(text):
            req.json = AsyncMock(return_value={"text": text, "task_update": True})
            return json.loads((await runner.post_message(req)).body)

        with patch.object(runner, "start_turn", new_callable=AsyncMock) as start:
            self.assertFalse((await send(original))["task_updated"])
            self.assertTrue((await send(original + "\nFirst revision"))["task_updated"])
            latest = original + "\nLatest revision"
            self.assertTrue((await send(latest))["task_updated"])
            self.assertFalse((await send(latest))["task_updated"])
            start.assert_not_awaited()
            self.assertEqual(len(chat.meta["queue"]), 1)
            runner.arm_quota_resume(chat)
            await asyncio.wait_for(runner._quota_timers[chat.id], timeout=3)
            start.assert_awaited_once()
            target, prompt, *_ = start.await_args.args
            self.assertIs(target, chat)
            self.assertIn(latest, prompt)
            self.assertNotIn("First revision", prompt)


if __name__ == "__main__":
    unittest.main()
