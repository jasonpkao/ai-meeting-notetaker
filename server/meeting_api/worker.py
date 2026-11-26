"""單一背景 worker：一次處理一場會議。每一步的結果都寫入 work/，重試時從中斷處接續。

log 只記會議代號、步驟與錯誤分類，不記逐字稿、摘要或網址。
"""
from __future__ import annotations

import logging
import shutil
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from . import audio, summary as fmt
from .config import Settings
from .external import Discord, ExternalError, Mistral, Notion
from .store import LAYOUT_TRACKS, Store, now_iso, parse_iso
from .transcript import GAP_NOTE_MS, Batch, merge

log = logging.getLogger("meeting_api.worker")


def plan_timeline(meeting: dict[str, Any], chunks: list[dict[str, Any]]) -> tuple[dict[int, int], list[tuple[int, int]], int]:
    """回傳 (seq → 相對開始毫秒, 空白區間[(start, length)], 總長毫秒)。

    有 started_at 就用實際時間；否則接續前一段結尾（來電中斷等情況需客戶端提供 started_at）。
    """
    t0 = parse_iso(meeting["started_at"])
    per_seq: dict[int, dict[str, Any]] = {}
    for c in chunks:
        per_seq.setdefault(c["seq"], c)
    offsets: dict[int, int] = {}
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for seq in sorted(per_seq):
        c = per_seq[seq]
        start = cursor
        if c["started_at"]:
            start = max(0, int((parse_iso(c["started_at"]) - t0).total_seconds() * 1000))
        if start - cursor > GAP_NOTE_MS:
            gaps.append((cursor, start - cursor))
        offsets[seq] = start
        cursor = start + int(c["duration_ms"] or 0)
    return offsets, gaps, cursor


def plan_batches(meeting: dict[str, Any], chunks: list[dict[str, Any]], offsets: dict[int, int],
                 batch_ms: int, can_concat: bool) -> list[Batch]:
    batches: list[Batch] = []
    for track in LAYOUT_TRACKS[meeting["channel_layout"]]:
        cur: Batch | None = None
        for c in sorted((c for c in chunks if c["track"] == track), key=lambda c: c["seq"]):
            off, dur = offsets[c["seq"]], int(c["duration_ms"] or 0)
            contiguous = cur is not None and cur.seqs[-1] == c["seq"] - 1 and \
                abs(off - (cur.offset_ms + cur.duration_ms)) <= GAP_NOTE_MS
            if can_concat and contiguous and cur.duration_ms + dur <= batch_ms:  # type: ignore[union-attr]
                cur.seqs.append(c["seq"])  # type: ignore[union-attr]
                cur.duration_ms = off + dur - cur.offset_ms  # type: ignore[union-attr]
            else:
                cur = Batch(track=track, offset_ms=off, duration_ms=dur, seqs=[c["seq"]])
                batches.append(cur)
    return batches


class Worker:
    def __init__(self, settings: Settings, store: Store, mistral: Mistral, notion: Notion, discord: Discord):
        self.s, self.store, self.mistral, self.notion, self.discord = settings, store, mistral, notion, discord
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="meeting-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.wake.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.cleanup()
                m = self.store.next_for_processing()
                if m:
                    self.process(m)
                    continue
            except Exception:  # noqa: BLE001 — worker 不能因單一錯誤停掉
                log.exception("worker loop error")
            self.wake.wait(30)
            self.wake.clear()

    # ---- 主流程 ----
    def process(self, m: dict[str, Any]) -> None:
        stage = "prepare"
        try:
            log.info("processing %s", m["code"])
            chunks = self.store.chunks(m["id"])
            for c in chunks:
                if not c["duration_ms"]:
                    d = audio.probe_duration_ms(self.store.chunk_path(m["id"], c["seq"], c["track"]))
                    c["duration_ms"] = d or 0
                    if d:
                        self.store.set_chunk_duration(m["id"], c["seq"], c["track"], d)
            offsets, gaps, total_ms = plan_timeline(m, chunks)
            batches = plan_batches(m, chunks, offsets, self.s.batch_seconds * 1000, audio.have_ffmpeg())

            stage = "transcribe"
            results = [(b, self._transcribe(m, b)) for b in batches]
            transcript = merge(m["channel_layout"], results, gaps)
            if not transcript["text"].strip():
                raise RuntimeError("empty_transcript")
            self.store.write_json(m["id"], "transcript.json", transcript)

            stage = "summarize"
            s = self.store.read_json(m["id"], "summary.json")
            if s is None:
                s = fmt.normalize(self.mistral.chat_json(fmt.SYSTEM_PROMPT + fmt.SYSTEM_PROMPT_V2_NOTE,
                                                         transcript["text"]))
                self.store.write_json(m["id"], "summary.json", s)

            warnings = self._warnings(m, total_ms, gaps)
            topic = fmt.safe_title(m["title"] or "")[:60] or s["title"] or "會議記錄"
            start_local = parse_iso(m["started_at"]).astimezone(self.store.tz)
            participants = "、".join(s["participants"]) or "未提及"
            if transcript["speaker_count"]:
                participants += f"（偵測到 {transcript['speaker_count']} 位說話者）"

            stage = "notion"
            self._notion(m, s, transcript, topic, start_local, total_ms, warnings, participants)
            m = self.store.get_meeting(m["id"])  # type: ignore[assignment]

            stage = "discord"
            if not m["discord_message_id"]:
                msg = fmt.discord_message(m, s, topic=topic, when=start_local.strftime("%Y-%m-%d %H:%M"),
                                          duration_ms=total_ms, warnings=warnings, notion_url=m["notion_url"])
                self.store.update_meeting(m["id"], discord_message_id=self.discord.send(msg) or "skipped")

            self.store.update_meeting(m["id"], status="done", error=None, done_at=now_iso())
            log.info("done %s", m["code"])
        except (ExternalError, RuntimeError) as e:
            self._fail(m, stage, str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("unexpected error in %s stage %s", m["code"], stage)
            self._fail(m, stage, type(e).__name__)

    def _transcribe(self, m: dict[str, Any], b: Batch) -> dict[str, Any]:
        name = f"asr-{b.track}-{b.seqs[0]:05d}-{b.seqs[-1]:05d}.json"
        cached = self.store.read_json(m["id"], name)
        if cached is not None:
            return cached
        parts = [self.store.chunk_path(m["id"], seq, b.track) for seq in b.seqs]
        src = parts[0]
        if len(parts) > 1:
            src = self.store.work_dir(m["id"]) / f"batch-{b.track}-{b.seqs[0]:05d}.m4a"
            audio.concat(parts, src)
        try:
            log.info("transcribe %s %s seq %d-%d", m["code"], b.track, b.seqs[0], b.seqs[-1])
            resp = self.mistral.transcribe(src, diarize=b.track != "me")
        finally:
            if src not in parts:
                src.unlink(missing_ok=True)
        keep = {"text": resp.get("text", ""), "segments": [
            {k: seg.get(k) for k in ("start", "end", "text", "speaker_id", "speaker", "speaker_label")}
            for seg in resp.get("segments") or []]}
        self.store.write_json(m["id"], name, keep)
        return keep

    def _warnings(self, m: dict[str, Any], total_ms: int, gaps: list[tuple[int, int]]) -> list[str]:
        w = []
        if total_ms < self.s.short_recording_seconds * 1000:
            w.append(f"錄音可能中斷：只有 {round(total_ms / 1000)} 秒")
        if m["chunk_count"] is not None:
            missing = self.store.missing_seqs(m, m["chunk_count"])
            if missing:
                w.append(f"錄音可能中斷：缺少第 {', '.join(str(x) for x in missing[:10])} 段")
        if gaps:
            w.append(f"錄音中有 {len(gaps)} 處空白（共約 {round(sum(g[1] for g in gaps) / 60000)} 分）")
        return w

    def _notion(self, m, s, transcript, topic, start_local, total_ms, warnings, participants) -> None:
        if not m["notion_page_id"]:
            props = {
                self.notion.title_property(): {"title": [{"text": {"content": f"{start_local:%Y-%m-%d}_{topic}"}}]},
                "摘要": {"rich_text": [{"text": {"content": fmt.summary_text(s, participants)[:1900]}}]},
                "日期": {"date": {"start": start_local.strftime("%Y-%m-%d")}},
                "會議參與者": {"rich_text": [{"text": {"content": participants[:1900]}}]},
            }
            meta = (f"{m['code']}｜{start_local:%Y-%m-%d %H:%M}｜{fmt.fmt_duration(total_ms)}｜"
                    f"{'Mac' if m['source'] == 'mac' else 'iPhone'}")
            page = self.notion.create_page(props, fmt.notion_summary_blocks(meta, s, warnings))
            self.store.update_meeting(m["id"], notion_page_id=page["id"], notion_url=page.get("url"))
            m = self.store.get_meeting(m["id"])
        prog = self.store.read_json(m["id"], "notion.json") or {}
        if not prog.get("toggle_id"):
            res = self.notion.append_children(m["notion_page_id"], [fmt.transcript_toggle()])
            prog = {"toggle_id": res["results"][0]["id"], "appended": 0}
            self.store.write_json(m["id"], "notion.json", prog)
        blocks = fmt.notion_transcript_blocks(transcript["text"])
        while prog["appended"] < len(blocks):
            batch = blocks[prog["appended"]:prog["appended"] + 100]
            self.notion.append_children(prog["toggle_id"], batch)
            prog["appended"] += len(batch)
            self.store.write_json(m["id"], "notion.json", prog)

    def _fail(self, m: dict[str, Any], stage: str, error: str) -> None:
        log.warning("failed %s stage=%s error=%s", m["code"], stage, error)
        self.store.update_meeting(m["id"], status="failed", error=f"{stage}:{error}")
        try:
            self.discord.send(f"❌ **{m['code']}** 處理失敗（{stage}：{error}）。修正後可呼叫 retry 重試，"
                              "已完成的步驟不會重做。")
        except ExternalError as e:
            log.warning("discord failure notice not sent: %s", e)

    def cleanup(self) -> None:
        """刪除處理成功超過保留期限的原始音訊（逐字稿保留）。"""
        before = (datetime.now(timezone.utc) - timedelta(hours=self.s.audio_retention_hours)).isoformat()
        for m in self.store.audio_expired(before):
            shutil.rmtree(self.store.audio_dir(m["id"]), ignore_errors=True)
            self.store.update_meeting(m["id"], audio_deleted=1)
            log.info("audio deleted %s", m["code"])
