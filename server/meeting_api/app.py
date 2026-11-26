"""meeting-api：分段接收會議錄音，交給背景 worker 處理。"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import Settings, load_settings
from .external import Discord, ExternalError, Mistral, Notion
from .store import LAYOUT_TRACKS, Store, parse_iso
from .worker import Worker

log = logging.getLogger("meeting_api")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class CreateMeeting(BaseModel):
    client_meeting_id: str = Field(min_length=8, max_length=64)
    source: Literal["mac", "iphone", "test"]
    started_at: str
    title: Optional[str] = Field(default=None, max_length=200)
    channel_layout: Literal["mono", "dual"] = "mono"


class CompleteMeeting(BaseModel):
    chunk_count: int = Field(ge=1, le=10000)
    ended_at: Optional[str] = None
    allow_gaps: bool = False  # 客戶端確定某些段落已遺失時才設 true；結果會標示「錄音可能中斷」


def public(m: dict[str, Any], store: Store) -> dict[str, Any]:
    out = {k: m[k] for k in ("id", "client_meeting_id", "code", "source", "channel_layout", "title",
                             "started_at", "ended_at", "chunk_count", "status", "error", "notion_url")}
    out["received"] = sorted({c["seq"] for c in store.chunks(m["id"])})
    out["missing"] = store.missing_seqs(m, m["chunk_count"]) if m["chunk_count"] else []
    return out


def create_app(settings: Settings | None = None, *, mistral: Mistral | None = None, notion: Notion | None = None,
               discord: Discord | None = None, start_worker: bool = True) -> FastAPI:
    s = settings or load_settings()
    if not s.api_token:
        raise RuntimeError("MEETING_API_TOKEN 未設定")
    store = Store(s.data_dir, s.timezone)
    worker = Worker(s, store, mistral or Mistral(s), notion or Notion(s), discord or Discord(s))
    disk_alert = {"at": 0.0}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if start_worker:
            worker.start()
        yield
        if start_worker:
            worker.stop()

    app = FastAPI(title="meeting-api", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.worker = store, worker

    def auth(authorization: str = Header(default="")) -> None:
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        if not hmac.compare_digest(token.encode(), s.api_token.encode()):
            raise HTTPException(401, "unauthorized")

    def meeting_or_404(meeting_id: str) -> dict[str, Any]:
        m = store.get_meeting(meeting_id)
        if not m:
            raise HTTPException(404, "meeting not found")
        return m

    @app.get("/health")
    def health() -> dict[str, Any]:
        free = shutil.disk_usage(s.data_dir).free
        return {"ok": True, "disk_ok": free >= s.min_free_bytes, "discord_configured": bool(s.discord_webhook_url),
                "notion_configured": bool(s.notion_token and s.notion_database_id)}

    @app.post("/v1/meetings", dependencies=[Depends(auth)])
    def create(body: CreateMeeting) -> JSONResponse:
        try:
            parse_iso(body.started_at)
        except ValueError:
            raise HTTPException(422, "started_at 必須是 ISO 8601") from None
        m, created = store.create_meeting(body.client_meeting_id, body.source, body.started_at, body.title,
                                          body.channel_layout)
        return JSONResponse(public(m, store), status_code=201 if created else 200)

    @app.get("/v1/meetings/{meeting_id}", dependencies=[Depends(auth)])
    def get(meeting_id: str) -> dict[str, Any]:
        return public(meeting_or_404(meeting_id), store)

    @app.put("/v1/meetings/{meeting_id}/chunks/{seq}", dependencies=[Depends(auth)])
    async def put_chunk(meeting_id: str, seq: int, request: Request,
                        x_content_sha256: str = Header(...),
                        track: str = Query("mix"),
                        started_at: Optional[str] = Query(None),
                        duration_ms: Optional[int] = Query(None, ge=0)) -> JSONResponse:
        m = meeting_or_404(meeting_id)
        want = x_content_sha256.lower()
        if not SHA_RE.match(want) or not 0 <= seq < 10000:
            raise HTTPException(422, "invalid sha256 or seq")
        if track not in LAYOUT_TRACKS[m["channel_layout"]]:
            raise HTTPException(422, f"track 必須是 {'/'.join(LAYOUT_TRACKS[m['channel_layout']])}")
        if started_at:
            try:
                started_at = parse_iso(started_at).isoformat()
            except ValueError:
                raise HTTPException(422, "started_at 必須是 ISO 8601") from None
        existing = store.get_chunk(meeting_id, seq, track)
        if existing:
            if existing["sha256"] == want:
                return JSONResponse({"seq": seq, "track": track, "status": "duplicate"})
            raise HTTPException(409, "此段已上傳不同內容")
        if m["status"] != "receiving":
            raise HTTPException(409, f"會議狀態為 {m['status']}，不再接收音訊")
        if shutil.disk_usage(s.data_dir).free < s.min_free_bytes:
            if time.time() - disk_alert["at"] > 3600:
                disk_alert["at"] = time.time()
                try:
                    worker.discord.send("⚠️ meeting-api 磁碟空間不足，暫停接收錄音；App 會保留在本機並稍後重傳。")
                except ExternalError:
                    pass
            raise HTTPException(507, "伺服器磁碟空間不足，請稍後重傳")

        tmp = s.data_dir / "tmp" / f"{uuid.uuid4().hex}.part"
        h, size = hashlib.sha256(), 0
        try:
            with tmp.open("wb") as f:  # 串流寫入，不把整段讀進記憶體
                async for block in request.stream():
                    size += len(block)
                    if size > s.max_chunk_bytes:
                        raise HTTPException(413, "chunk 太大")
                    h.update(block)
                    f.write(block)
            if size == 0:
                raise HTTPException(422, "空的音訊")
            if h.hexdigest() != want:
                raise HTTPException(422, "SHA256 不符，請重傳")
            dest = store.chunk_path(meeting_id, seq, track)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        try:
            store.add_chunk(meeting_id, seq, track, want, size, started_at, duration_ms)
        except Exception:  # 並行重送同一段：以先寫入者為準
            if not store.get_chunk(meeting_id, seq, track):
                raise
        return JSONResponse({"seq": seq, "track": track, "status": "stored", "size": size}, status_code=201)

    @app.post("/v1/meetings/{meeting_id}/complete", dependencies=[Depends(auth)])
    def complete(meeting_id: str, body: CompleteMeeting) -> JSONResponse:
        m = meeting_or_404(meeting_id)
        if m["status"] != "receiving":
            return JSONResponse(public(m, store))  # 重送 complete：冪等
        missing = store.missing_seqs(m, body.chunk_count)
        extra = [c["seq"] for c in store.chunks(meeting_id) if c["seq"] >= body.chunk_count]
        if extra:
            raise HTTPException(422, f"收到超出 chunk_count 的段落：{sorted(set(extra))[:10]}")
        if missing and not body.allow_gaps:
            return JSONResponse({"status": "receiving", "missing": missing}, status_code=409)
        if len(missing) == body.chunk_count:
            raise HTTPException(422, "沒有任何音訊")
        store.update_meeting(meeting_id, chunk_count=body.chunk_count, ended_at=body.ended_at,
                             allow_gaps=int(body.allow_gaps), status="processing")
        worker.wake.set()
        return JSONResponse(public(store.get_meeting(meeting_id), store), status_code=202)

    @app.post("/v1/meetings/{meeting_id}/retry", dependencies=[Depends(auth)])
    def retry(meeting_id: str) -> JSONResponse:
        m = meeting_or_404(meeting_id)
        if m["status"] != "failed":
            raise HTTPException(409, f"只有 failed 可重試（目前 {m['status']}）")
        store.update_meeting(meeting_id, status="processing", error=None)
        worker.wake.set()
        return JSONResponse(public(store.get_meeting(meeting_id), store), status_code=202)

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host, port = os.environ.get("MEETING_API_HOST", "127.0.0.1"), int(os.environ.get("MEETING_API_PORT", "8787"))
    uvicorn.run(create_app(), host=host, port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()
