# meeting-api (v2 server)

FastAPI service that receives meeting audio in ~5-minute chunks from recording apps, merges them, transcribes with Mistral **Voxtral**, summarises with a small Mistral model (same prompt as v1), then creates a Notion page and posts one Discord message per meeting.

## API

All `/v1` endpoints require `Authorization: Bearer <MEETING_API_TOKEN>`.

| Method | Path | Notes |
|---|---|---|
| `GET` | `/health` | `ok`, `disk_ok`, and which settings are configured (never the values) |
| `POST` | `/v1/meetings` | `client_meeting_id` (idempotent re-send), `source` (mac / iphone / test), `started_at`, `title?`, `channel_layout` (`mono` / `dual`) |
| `PUT` | `/v1/meetings/{id}/chunks/{seq}` | m4a body + `X-Content-SHA256`; same chunk again → 200 `duplicate`, different content → 409, bad hash → 422, low disk → 507 |
| `POST` | `/v1/meetings/{id}/complete` | `chunk_count`; missing chunks → 409 with the `missing` list |
| `GET` | `/v1/meetings/{id}` | `receiving / processing / done / failed`, received / missing chunks, Notion URL |
| `POST` | `/v1/meetings/{id}/retry` | resumes a failed meeting; finished steps are not redone |

## Processing

- One background worker, one meeting at a time. Uploads stream to disk (an earlier version ran out of memory on a 49 MB recording).
- Consecutive chunks are merged with `ffmpeg -c copy` into batches of ≤ 25 minutes before transcription. Speaker numbers are only consistent inside one batch, and the transcript says so.
- Each step's result is cached, so `retry` continues where it failed.
- Raw audio is deleted 24 h after success; below 1.5 GB free disk the API refuses uploads and notifies Discord.
- Logs contain only the meeting code, step and error category — never transcript text, summaries, URLs or keys.

## Run locally (no real services needed for tests)

```sh
cd server
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests              # 13 tests; external services are faked
cp ../.env.example .env                           # fill in your own values to talk to real services
.venv/bin/python scripts/check_config.py          # shows configured / not configured, never values
.venv/bin/python -m meeting_api.app               # 127.0.0.1:8787
.venv/bin/python scripts/simulate_client.py --audio "<an m4a outside the repo>" --repeat 2
```

`scripts/fake_services.py` stands in for Mistral / Notion / Discord during local end-to-end runs.

## Deploy (outline)

systemd unit in [`deploy/meeting-api.service`](deploy/meeting-api.service) (dedicated system user, `MemoryMax=400M`, `ProtectSystem=strict`, idle I/O priority so it can't starve other services on a small VPS), behind Caddy using [`deploy/Caddyfile.snippet`](deploy/Caddyfile.snippet). Code is deployed from a git checkout of `main` only; nothing is edited on the server.
