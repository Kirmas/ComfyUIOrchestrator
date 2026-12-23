## Dev environment (`backend/.venv` + `backend/.env`, both gitignored)

The dev copy is runnable now: a venv plus a `.env` pointing at
`sqlite+aiosqlite:///./dev.db` (the app supports SQLite as a documented
fallback). Build the schema with `Base.metadata.create_all` rather than
`alembic upgrade head` — the migration chain isn't SQLite-clean (0010 does an
ALTER of constraints, unsupported there). Set `FRONTEND_DIST_DIR` in dev too, or
prod-only routing bugs like the `/mcp` 405 above stay invisible.

Migrations are still validated against the real Postgres with the
`BEGIN … ROLLBACK` technique (`alembic upgrade X:Y --sql`, swap COMMIT for
ROLLBACK, probe the new tables inside the transaction) before any deploy.

`scripts/mcp_smoke_test.py` drives a scratch project end-to-end through the MCP
tools and deletes it afterwards:
`backend/.venv/bin/python scripts/mcp_smoke_test.py http://127.0.0.1:8011 dev-local-token`

## Deploying a change (dev copy → live service)

`deploy/deploy.sh` scripts this (build frontend, sync backend + frontend
into `/opt/comfy-orchestrator`, `pip install`, `alembic upgrade head`,
restart the unit).

**`deploy/deploy.sh backup` takes a snapshot** (pg_dump `-Fc` + media dir +
prod `.env`) into `~/media/comfy-orchestrator-backups/<timestamp>/`, keeping
the last `BACKUP_KEEP` (10), and writes a `RESTORE.txt` next to each. Run it
before anything structural — a migration touching tracks/nodes, or a refactor
of the track ordering: the finished charts in the DB and the generated media
are not reproducible. It self-verifies (`pg_restore --list` must parse the
archive; the media file count is compared against `assets` rows) and fails
loudly rather than leaving a dump nobody checked. `~/media` is a separate
466 GB disk (`/dev/sdb`) — deliberately *not* `/var/backups`, both because
`/var` is its own ~8 GB LV that also holds `/var/lib/postgresql` (growing
snapshots would fill it and take the database down) and because sdb is a
different physical disk from the sda holding the live media and DB.

`root-deploy.sh` syncs `backend/app/`, `backend/alembic/`
(the whole directory, not just `versions/`), and `requirements.txt` — it used
to skip `alembic/` entirely, so a new migration file only ever existed in the
dev copy and `alembic upgrade head` on prod silently had nothing new to
apply; the app then started against a schema missing a column its own
models.py declared (2026-07-17 incident, `nodes.node_type`). If you ever
rewrite this script from scratch, make sure alembic/ is in the sync list. It
shells out to `deploy/root-deploy.sh` via `sudo` for
the privileged half. See `deploy/README.md` for the one-time sudoers setup
that makes that `sudo` call passwordless for `keresh` — once that's in
place, Claude Code can run `deploy/deploy.sh` directly without the user
typing a password each time. Until that setup is done (or on a box where it
hasn't been applied), `sudo` there prompts interactively and Claude Code
(no TTY) can't answer it — hand the script, or the manual steps below, to
the user to run themselves.

Manual equivalent, if you ever need to do it by hand instead of via the script:

```bash
sudo cp -r ~/comfy-orchestrator/backend/app /opt/comfy-orchestrator/backend/
sudo cp -r ~/comfy-orchestrator/backend/requirements.txt /opt/comfy-orchestrator/backend/
sudo chown -R orchestrator:orchestrator /opt/comfy-orchestrator/backend/app /opt/comfy-orchestrator/backend/requirements.txt

# only if requirements.txt changed:
sudo -u orchestrator /opt/comfy-orchestrator/backend/.venv/bin/pip install -r /opt/comfy-orchestrator/backend/requirements.txt

# only if DB models/migrations changed:
cd /opt/comfy-orchestrator/backend && sudo -u orchestrator ./.venv/bin/alembic upgrade head

# only if frontend changed:
cd ~/comfy-orchestrator/frontend && npm ci && npm run build
sudo rm -rf /opt/comfy-orchestrator/frontend/dist
sudo cp -r ~/comfy-orchestrator/frontend/dist /opt/comfy-orchestrator/frontend/
sudo chown -R orchestrator:orchestrator /opt/comfy-orchestrator/frontend/dist

sudo systemctl restart comfy-orchestrator-api
sudo systemctl status comfy-orchestrator-api
```

## Server specifics (don't rediscover these)

- Debian 13 (trixie), single-box deploy: FastAPI/uvicorn serves the API, the WebSocket progress feed, *and* the built frontend (`frontend/dist`) from one process — no nginx/redis/minio, see `deploy/debian-setup.md` for why.
- `backend/.env` (not in git, lives only at `/opt/comfy-orchestrator/backend/.env`): Postgres DB `orchestrator`/user `orchestrator`, password `2505` (home LAN only, intentionally simple). `API_TOKEN` is a random bearer token, not a login — this is single-user, no auth flow.
- `deploy/comfy-orchestrator-api.service` binds `--host 0.0.0.0` on the live unit so it's reachable from other LAN devices at `http://192.168.0.3:8000/`. The checked-in repo copy of that file still says `127.0.0.1` (the doc's conservative default) — if you ever regenerate `/etc/systemd/system/comfy-orchestrator-api.service` from the repo file, reapply the `0.0.0.0` change or LAN access breaks silently.
- `backend/requirements.txt` includes `greenlet` — required internally by SQLAlchemy's async engine even with the `asyncpg` driver. It was missing originally and broke `alembic upgrade head` with `ValueError: the greenlet library is required`. Don't remove it.
- Mid-run job recovery: there's no durable queue (see `recover_orphaned_jobs()` in `backend/app/worker/tasks.py`) — a restart mid-generation leaves jobs needing a manual re-roll. Expected, not a bug to fix reflexively.
