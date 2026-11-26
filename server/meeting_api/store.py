"""SQLite 中繼資料與磁碟檔案配置。音訊、逐字稿只存在 data_dir 底下，不進資料庫。"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    client_meeting_id TEXT UNIQUE NOT NULL,
    code TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    channel_layout TEXT NOT NULL,
    title TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    chunk_count INTEGER,
    allow_gaps INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error TEXT,
    notion_page_id TEXT,
    notion_url TEXT,
    discord_message_id TEXT,
    audio_deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    done_at TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
    meeting_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    track TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    started_at TEXT,
    duration_ms INTEGER,
    received_at TEXT NOT NULL,
    PRIMARY KEY (meeting_id, seq, track)
);
"""

# channel_layout → 每一段必須上傳的音軌
LAYOUT_TRACKS = {"mono": ("mix",), "dual": ("me", "them")}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Store:
    def __init__(self, data_dir: Path, tz: str = "Asia/Taipei"):
        self.data_dir = data_dir
        self.tz = ZoneInfo(tz)
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "meetings").mkdir(exist_ok=True)
        (data_dir / "tmp").mkdir(exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(data_dir / "meetings.sqlite", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    # ---- 路徑 ----
    def meeting_dir(self, meeting_id: str) -> Path:
        return self.data_dir / "meetings" / meeting_id

    def audio_dir(self, meeting_id: str) -> Path:
        return self.meeting_dir(meeting_id) / "audio"

    def chunk_path(self, meeting_id: str, seq: int, track: str) -> Path:
        return self.audio_dir(meeting_id) / f"{seq:05d}-{track}.m4a"

    def work_dir(self, meeting_id: str) -> Path:
        return self.meeting_dir(meeting_id) / "work"

    # ---- meetings ----
    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur

    def _one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM meetings WHERE id=?", (meeting_id,))

    def create_meeting(self, client_meeting_id: str, source: str, started_at: str,
                       title: str | None, channel_layout: str) -> tuple[dict[str, Any], bool]:
        """回傳 (meeting, created)。同一 client_meeting_id 重送時回傳既有資料。"""
        existing = self._one("SELECT * FROM meetings WHERE client_meeting_id=?", (client_meeting_id,))
        if existing:
            return existing, False
        day = parse_iso(started_at).astimezone(self.tz).strftime("%Y%m%d")
        with self._lock:
            n = self._db.execute("SELECT COUNT(*) FROM meetings WHERE code LIKE ?", (f"M-{day}-%",)).fetchone()[0]
            mid, ts = uuid.uuid4().hex, now_iso()
            self._db.execute(
                "INSERT INTO meetings (id, client_meeting_id, code, source, channel_layout, title, started_at,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mid, client_meeting_id, f"M-{day}-{n + 1}", source, channel_layout, title,
                 parse_iso(started_at).isoformat(), "receiving", ts, ts))
            self._db.commit()
        self.audio_dir(mid).mkdir(parents=True, exist_ok=True)
        return self.get_meeting(mid), True  # type: ignore[return-value]

    def update_meeting(self, meeting_id: str, **fields: Any) -> None:
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE meetings SET {cols} WHERE id=?", (*fields.values(), meeting_id))

    def next_for_processing(self) -> dict[str, Any] | None:
        return self._one("SELECT * FROM meetings WHERE status='processing' ORDER BY updated_at LIMIT 1")

    def audio_expired(self, before_iso: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM meetings WHERE status='done' AND audio_deleted=0 AND done_at < ?",
                         (before_iso,))

    # ---- chunks ----
    def get_chunk(self, meeting_id: str, seq: int, track: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM chunks WHERE meeting_id=? AND seq=? AND track=?", (meeting_id, seq, track))

    def add_chunk(self, meeting_id: str, seq: int, track: str, sha256: str, size: int,
                  started_at: str | None, duration_ms: int | None) -> None:
        self._exec("INSERT INTO chunks (meeting_id, seq, track, sha256, size, started_at, duration_ms, received_at)"
                   " VALUES (?,?,?,?,?,?,?,?)",
                   (meeting_id, seq, track, sha256, size, started_at, duration_ms, now_iso()))

    def set_chunk_duration(self, meeting_id: str, seq: int, track: str, duration_ms: int) -> None:
        self._exec("UPDATE chunks SET duration_ms=? WHERE meeting_id=? AND seq=? AND track=?",
                   (duration_ms, meeting_id, seq, track))

    def chunks(self, meeting_id: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM chunks WHERE meeting_id=? ORDER BY seq, track", (meeting_id,))

    def missing_seqs(self, meeting: dict[str, Any], chunk_count: int) -> list[int]:
        have: dict[int, set[str]] = {}
        for c in self.chunks(meeting["id"]):
            have.setdefault(c["seq"], set()).add(c["track"])
        need = set(LAYOUT_TRACKS[meeting["channel_layout"]])
        return [s for s in range(chunk_count) if not need <= have.get(s, set())]

    # ---- 處理結果（逐字稿等存成檔案） ----
    def write_json(self, meeting_id: str, name: str, data: Any) -> None:
        d = self.work_dir(meeting_id)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{name}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(d / name)

    def read_json(self, meeting_id: str, name: str) -> Any | None:
        p = self.work_dir(meeting_id) / name
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
