#!/usr/bin/env python3
"""End-to-end tests for Proxmox host power management (config, test,
night-mode guard, waiting_idle -> countdown -> shutdown, auto-cancel + chat
notice injection, and manual cancel).

Runs completely isolated against a temp .env, in-memory SQLite DB, a fake
local Proxmox HTTP server, and a fake local agent_runner HTTP server.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "backend"))


class FakeProxmoxState:
    def __init__(self) -> None:
        self.expected_auth = "PVEAPIToken=orchestrator@pve!power=super-secret-uuid"
        self.has_power_mgmt = True
        self.node_status_code = 403  # minimal Sys.PowerMgmt-only token
        self.shutdown_calls: list[dict] = []


class FakeRunnerState:
    def __init__(self) -> None:
        self.chats: dict[str, dict] = {}
        self.night: dict = {"accept_reports": False, "busy": False, "queued": 0}
        self.posted_messages: list[tuple[str, dict]] = []


def start_fake_proxmox(state: FakeProxmoxState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            return self.headers.get("Authorization") == state.expected_auth

        def do_GET(self):
            if not self._auth_ok():
                self._send(401, {"data": None})
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api2/json/version":
                self._send(200, {"data": {"version": "8.3.1", "release": "8.3"}})
            elif parsed.path == "/api2/json/access/permissions":
                qs = parse_qs(parsed.query)
                node_path = (qs.get("path") or [""])[0]
                perms = {"Sys.PowerMgmt": 0} if state.has_power_mgmt else {}
                self._send(200, {"data": {node_path: perms}})
            elif parsed.path == "/api2/json/nodes/pve/status":
                self._send(state.node_status_code, {"data": {"uptime": 1234} if state.node_status_code == 200 else None})
            else:
                self._send(404, {"data": None})

        def do_POST(self):
            if not self._auth_ok():
                self._send(401, {"data": None})
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode()
            parsed_body = parse_qs(body)
            state.shutdown_calls.append({"path": self.path, "body": parsed_body, "auth": self.headers.get("Authorization")})
            self._send(200, {"data": "UPID:pve:shutdown"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def start_fake_runner(state: FakeRunnerState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, code: int, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/chats":
                self._send(200, list(state.chats.values()))
            elif self.path == "/night":
                self._send(200, state.night)
            elif self.path.startswith("/chats/"):
                cid = self.path.split("/")[2]
                chat = state.chats.get(cid)
                if chat:
                    self._send(200, chat)
                else:
                    self._send(404, {"detail": "not found"})
            else:
                self._send(404, {"detail": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode() if length else "{}"
            data = json.loads(raw)
            if self.path.startswith("/chats/") and self.path.endswith("/messages"):
                cid = self.path.split("/")[2]
                state.posted_messages.append((cid, data))
                self._send(200, {"ok": True})
            else:
                self._send(404, {"detail": "not found"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


async def run_tests() -> None:
    pve_state = FakeProxmoxState()
    runner_state = FakeRunnerState()
    pve_srv, pve_url = start_fake_proxmox(pve_state)
    runner_srv, runner_url = start_fake_runner(runner_state)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        env_path = tmp_path / ".env"
        db_path = tmp_path / "test.db"
        env_path.write_text(
            f"API_TOKEN=test-token\n"
            f"DATABASE_URL=sqlite+aiosqlite:///{db_path}\n"
            f"MEDIA_DIR={tmp_path / 'media'}\n"
            f"CACHE_DIR={tmp_path / 'cache'}\n"
            f"LOG_DIR={tmp_path / 'logs'}\n"
            f"AGENT_RUNNER_URL={runner_url}\n"
        )
        os.environ["API_TOKEN"] = "test-token"
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["AGENT_RUNNER_URL"] = runner_url
        os.environ["FRONTEND_DIST_DIR"] = ""

        # Point env_file & Settings at the temp .env before loading app.
        from app import config
        from app.core import env_file

        config.Settings.model_config["env_file"] = str(env_path)
        env_file.ENV_PATH = env_path
        config.get_settings.cache_clear()

        from app.db.base import Base, engine
        from app.main import create_app
        from app.core import proxmox_power
        import httpx

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Capture push notifications instead of hitting external push services.
        pushes: list[tuple[str, str]] = []

        async def fake_send_push(title: str, body: str) -> None:
            pushes.append((title, body))

        proxmox_power.power_manager._send_push = fake_send_push  # type: ignore[method-assign]

        app = create_app()
        transport = httpx.ASGITransport(app=app)
        user_headers = {"Authorization": "Bearer test-token"}
        agent_headers = {"Authorization": "Bearer test-token", "X-Actor": "agent"}

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unconfigured
            r = await client.get("/api/system/power", headers=user_headers)
            assert r.status_code == 200, r.text
            assert r.json()["config"]["configured"] is False
            r = await client.post("/api/system/power/shutdown", json={}, headers=user_headers)
            assert r.status_code == 400

            # 2. Agent cannot change config or test credentials
            r = await client.put("/api/system/power/config", json={"url": pve_url}, headers=agent_headers)
            assert r.status_code == 403
            r = await client.post("/api/system/power/test", headers=agent_headers)
            assert r.status_code == 403

            # 3. User configures Proxmox (secret hidden & preserved on partial update)
            r = await client.put(
                "/api/system/power/config",
                json={
                    "url": pve_url,
                    "node": "pve",
                    "token_id": "orchestrator@pve!power",
                    "token_secret": "super-secret-uuid",
                    "verify_ssl": False,
                    "delay_seconds": 60,
                },
                headers=user_headers,
            )
            assert r.status_code == 200, r.text
            cfg = r.json()["config"]
            assert cfg["configured"] is True
            assert cfg["has_token_secret"] is True
            assert "super-secret-uuid" not in r.text

            # Partial update without token_secret preserves secret
            r = await client.put("/api/system/power/config", json={"delay_seconds": 30}, headers=user_headers)
            assert r.status_code == 200
            assert r.json()["config"]["configured"] is True
            assert r.json()["config"]["delay_seconds"] == 30

            # 4. Test connection: OK with minimal Sys.PowerMgmt-only token
            r = await client.post("/api/system/power/test", headers=user_headers)
            assert r.status_code == 200
            assert r.json()["ok"] is True, r.json()
            assert r.json()["has_power_mgmt"] is True

            # Missing Sys.PowerMgmt fails test clearly
            pve_state.has_power_mgmt = False
            r = await client.post("/api/system/power/test", headers=user_headers)
            assert r.json()["ok"] is False
            assert r.json()["has_power_mgmt"] is False
            pve_state.has_power_mgmt = True

            # 5. Night mode blocks agent shutdown
            runner_state.night = {"accept_reports": True, "busy": False, "queued": 0}
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "done", "chat_id": "chat_a"},
                headers=agent_headers,
            )
            assert r.status_code == 403, r.text

            runner_state.night = {"accept_reports": False, "busy": True, "queued": 0}
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "done", "chat_id": "chat_a"},
                headers=agent_headers,
            )
            assert r.status_code == 403

            # Report chat blocked even when night mode is off
            runner_state.night = {"accept_reports": False, "busy": False, "queued": 0}
            runner_state.chats["rep_1"] = {"id": "rep_1", "status": "running", "report": {"summary": "bug"}}
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "done", "chat_id": "rep_1"},
                headers=agent_headers,
            )
            assert r.status_code == 403

            # Immediate shutdown blocked for agents
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "now", "immediate": True},
                headers=agent_headers,
            )
            assert r.status_code == 403

            # 6. Agent schedules shutdown while its own chat is running -> waiting_idle -> countdown -> shutdown
            runner_state.chats = {"chat_a": {"id": "chat_a", "status": "running", "title": "Render"}}
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "Render finished", "chat_id": "chat_a", "delay_seconds": 15},
                headers=agent_headers,
            )
            assert r.status_code == 200, r.text
            st = r.json()["status"]
            assert st["state"] == "waiting_idle", st
            assert "chats:1" in st["active_blockers"]

            # Internal node_watch ping to the baseline chat does NOT cancel waiting_idle
            r = await client.post(
                "/api/agent-chats/chat_a/messages",
                json={"text": "[orchestrator] Node xyz finished: done."},
                headers=user_headers,
            )
            assert r.status_code == 200
            assert proxmox_power.power_manager.state == "waiting_idle"

            # Baseline agent starting a node job during waiting_idle does NOT cancel
            await proxmox_power.power_manager.on_new_node_job("node-baseline", is_agent=True)
            assert proxmox_power.power_manager.state == "waiting_idle"

            # Chat A finishes -> tick transitions to countdown and fires Web Push
            runner_state.chats["chat_a"]["status"] = "idle"
            await proxmox_power.power_manager.tick()
            await asyncio.sleep(0.05)
            assert proxmox_power.power_manager.state == "countdown"
            assert len(pushes) == 1
            assert "15s" in pushes[0][0]
            assert len(pve_state.shutdown_calls) == 0

            # 7. New user message to chat_b during countdown cancels shutdown AND injects notice!
            runner_state.posted_messages.clear()
            r = await client.post(
                "/api/agent-chats/chat_b/messages",
                json={"text": "Please also fix the hands"},
                headers=user_headers,
            )
            assert r.status_code == 200
            assert proxmox_power.power_manager.state == "idle"
            assert len(runner_state.posted_messages) == 1
            cid, msg = runner_state.posted_messages[0]
            assert cid == "chat_b"
            assert "Render finished" in msg["text"]
            assert "schedule_server_shutdown" in msg["text"]
            assert "Please also fix the hands" in msg["text"]

            # 8. New chat becoming active directly in runner during countdown cancels + notifies that chat
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "Overnight batch", "delay_seconds": 20},
                headers=user_headers,
            )
            assert r.json()["status"]["state"] == "countdown"
            runner_state.posted_messages.clear()
            runner_state.chats["chat_handoff"] = {"id": "chat_handoff", "status": "running", "title": "Handoff"}
            await proxmox_power.power_manager.tick()
            assert proxmox_power.power_manager.state == "idle"
            assert any(
                c == "chat_handoff" and "Overnight batch" in m["text"] and "schedule_server_shutdown" in m["text"]
                for c, m in runner_state.posted_messages
            ), runner_state.posted_messages

            # 9. Human starts native.agent_task node -> cancels shutdown and queues notice for task prompt
            runner_state.chats = {}
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "Evening run", "delay_seconds": 20},
                headers=user_headers,
            )
            assert r.json()["status"]["state"] == "countdown"
            await proxmox_power.power_manager.on_new_node_job("node-task-1", is_agent=False, node_type="native.agent_task")
            assert proxmox_power.power_manager.state == "idle"
            notice = proxmox_power.power_manager.pop_pending_task_notice("node-task-1")
            assert notice is not None and "Evening run" in notice and "schedule_server_shutdown" in notice
            assert proxmox_power.power_manager.pop_pending_task_notice("node-task-1") is None

            # 10. Manual cancel prevents Proxmox shutdown
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "Test cancel", "delay_seconds": 10},
                headers=user_headers,
            )
            assert r.json()["status"]["state"] == "countdown"
            r = await client.post("/api/system/power/cancel", json={}, headers=user_headers)
            assert r.status_code == 200
            assert r.json()["status"]["state"] == "idle"
            assert len(pve_state.shutdown_calls) == 0

            # 11. Countdown reaching zero actually triggers Proxmox shutdown!
            r = await client.post(
                "/api/system/power/shutdown",
                json={"reason": "All done", "delay_seconds": 10},
                headers=user_headers,
            )
            assert r.json()["status"]["state"] == "countdown"
            proxmox_power.power_manager.shutdown_at = time.time() - 1
            await proxmox_power.power_manager.tick()
            assert proxmox_power.power_manager.state == "shutting_down"
            assert len(pve_state.shutdown_calls) == 1
            call = pve_state.shutdown_calls[0]
            assert call["path"] == "/api2/json/nodes/pve/status"
            assert call["body"] == {"command": ["shutdown"]}
            assert call["auth"] == pve_state.expected_auth

        await engine.dispose()

    pve_srv.shutdown()
    runner_srv.shutdown()
    print("ALL PROXMOX POWER TESTS PASSED (11/11)")


if __name__ == "__main__":
    asyncio.run(run_tests())
