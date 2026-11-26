"""把各批轉錄結果依實際時間合併成一份逐字稿。

- mono：每批內 diarize，說話者編號只在同一批內一致；多批時插入分隔行說明。
- dual：me 音軌標「我」，them 音軌 diarize 後標「對方1／對方2…」，依時間交錯合併。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

GAP_NOTE_MS = 5000


@dataclass
class Batch:
    track: str
    offset_ms: int      # 此批相對會議開始的時間
    duration_ms: int
    seqs: list[int]


def _speaker(seg: dict[str, Any]) -> Any:
    for k in ("speaker_id", "speaker", "speaker_label"):
        if seg.get(k) is not None:
            return seg[k]
    return None


def _join(a: str, b: str) -> str:
    sep = " " if re.search(r"[A-Za-z0-9.,!?;:]$", a) and re.match(r"[A-Za-z0-9]", b) else ""
    return a + sep + b


def fmt_ts(ms: int) -> str:
    s = max(ms, 0) // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def merge(layout: str, batches: list[tuple[Batch, dict[str, Any]]],
          gaps: list[tuple[int, int]] | None = None) -> dict[str, Any]:
    """回傳 {paragraphs: [{t_ms, speaker, text}], text, speaker_count, batch_count}。"""
    lines: list[dict[str, Any]] = []
    names: set[str] = set()      # dual：全場一致的名稱
    per_batch_max = 0             # mono：每批說話者數取最大值
    mono_batches = [b for b, _ in batches if b.track == "mix"]
    for batch, resp in batches:
        segs = resp.get("segments") or []
        if not segs and (resp.get("text") or "").strip():
            segs = [{"start": 0, "text": resp["text"]}]
        label: dict[str, str] = {}
        for seg in segs:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            if batch.track == "me":
                name = "我"
            else:
                sid = _speaker(seg)
                key = "?" if sid is None else str(sid)
                if key not in label:
                    prefix = "對方" if batch.track == "them" else "說話者"
                    label[key] = "未識別" if key == "?" else f"{prefix}{len([k for k in label if k != '?']) + 1}"
                name = label[key]
            if name != "未識別":
                names.add(name)
            lines.append({"t_ms": batch.offset_ms + int(float(seg.get("start") or 0) * 1000),
                          "speaker": name, "text": text, "batch": batch.offset_ms})
        if batch.track == "mix":
            per_batch_max = max(per_batch_max, len([k for k in label if k != "?"]))
    for start, length in gaps or []:
        lines.append({"t_ms": start, "speaker": None, "text": f"（錄音中斷約 {round(length / 1000)} 秒）",
                      "batch": None})
    lines.sort(key=lambda x: x["t_ms"])

    paragraphs: list[dict[str, Any]] = []
    multi = len(mono_batches) > 1
    current_batch = None
    for ln in lines:
        if multi and ln["batch"] is not None and ln["batch"] != current_batch:
            current_batch = ln["batch"]
            if paragraphs:
                paragraphs.append({"t_ms": ln["t_ms"], "speaker": None,
                                   "text": f"── {fmt_ts(current_batch)} 起（說話者編號重新計算）──"})
        last = paragraphs[-1] if paragraphs else None
        if last and ln["speaker"] and last["speaker"] == ln["speaker"]:
            last["text"] = _join(last["text"], ln["text"])
        else:
            paragraphs.append({"t_ms": ln["t_ms"], "speaker": ln["speaker"], "text": ln["text"]})

    text = "\n".join(f"[{fmt_ts(p['t_ms'])}] {p['speaker']}：{p['text']}" if p["speaker"] else p["text"]
                     for p in paragraphs)
    count = per_batch_max if layout == "mono" else len(names)
    return {"paragraphs": paragraphs, "text": text, "speaker_count": count, "batch_count": len(batches)}
