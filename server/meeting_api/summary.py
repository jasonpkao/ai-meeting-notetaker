"""摘要 prompt（沿用 v1 n8n「LLM 整理會議記錄」）與 Notion／Discord 排版。"""
from __future__ import annotations

import re
from typing import Any

SYSTEM_PROMPT = (
    "你是會議記錄整理助手。以下是一份會議逐字稿，請只根據逐字稿內容整理，不要自己延伸或猜測。"
    "請一律使用繁體中文（台灣用語）撰寫，英文專有名詞保留原文。\n\n"
    "只輸出一個 JSON 物件，不要輸出任何其他文字，欄位如下：\n"
    "{\n"
    "  \"title\": \"本場會議的主旨，8 到 20 個字，具體點出這場會議在談什麼，不要包含日期，"
    "不要用「會議」「會議記錄」這類空泛的字當標題\",\n"
    "  \"summary\": \"一段話摘要（2 到 4 句）\",\n"
    "  \"discussion_points\": [\"討論重點，每項一句話\"],\n"
    "  \"decisions\": [\"決議事項，每項一句話\"],\n"
    "  \"action_items\": [{\"task\": \"待辦事項\", \"owner\": \"負責人；逐字稿沒提到就填「未指定」\"}],\n"
    "  \"open_questions\": [\"未解決的問題，每項一句話\"],\n"
    "  \"participants\": [\"逐字稿中有明確提到姓名的與會者\"]\n"
    "}\n\n"
    "所有欄位都必須出現。沒有內容的陣列請給空陣列 []。participants 只放逐字稿明確提到的人名，沒有就給 []，"
    "不要猜測。所有字串內容都不要使用 Markdown 符號（例如 # * ` 或開頭的 - ）。\n\n"
    "逐字稿可能會用「說話者1：」「說話者2：」標示不同的說話者。若有標示，待辦事項的負責人只有在逐字稿明確能對應到"
    "姓名時才使用姓名（例如該說話者自稱或被他人點名），否則請寫「說話者1」這樣的標記；不要猜測姓名與說話者的對應。"
)
# v2 新增：說明時間戳、雙聲道標記與分段編號（v1 沒有這些格式）
SYSTEM_PROMPT_V2_NOTE = (
    "\n\n逐字稿每行開頭的 [時:分:秒] 是時間戳，不是內容。「我」是錄音者本人，「對方1」「對方2」是線上會議的其他與會者。"
    "若出現「── … 起（說話者編號重新計算）──」，表示之後的說話者編號與之前無對應關係，不要把前後同編號視為同一人。"
)


def _clean(v: Any) -> str:
    if isinstance(v, dict):
        v = " ".join(str(x) for x in v.values())
    s = re.sub(r"[*#`]", "", str("" if v is None else v))
    s = re.sub(r"^\s*[-•]\s+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _list(a: Any) -> list[str]:
    return [x for x in (_clean(i) for i in (a if isinstance(a, list) else [])) if x]


def normalize(data: dict[str, Any]) -> dict[str, Any]:
    actions = []
    for a in data.get("action_items") if isinstance(data.get("action_items"), list) else []:
        task = _clean(a.get("task") if isinstance(a, dict) else a)
        if task:
            owner = _clean(a.get("owner")) if isinstance(a, dict) else ""
            actions.append({"task": task, "owner": owner or "未指定"})
    return {"title": _clean(data.get("title"))[:40], "summary": _clean(data.get("summary")) or "（無）",
            "discussion_points": _list(data.get("discussion_points")), "decisions": _list(data.get("decisions")),
            "action_items": actions, "open_questions": _list(data.get("open_questions")),
            "participants": _list(data.get("participants"))}


def safe_title(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:?"<>|]', " ", _clean(s))).strip()


def fmt_duration(ms: int) -> str:
    m = round(ms / 60000)
    return f"{m // 60} 小時 {m % 60} 分" if m >= 60 else f"{m} 分"


def _numbered(items: list[str]) -> list[str]:
    return [f"{i}. {t}" for i, t in enumerate(items, 1)] or ["（無）"]


def summary_text(s: dict[str, Any], participants: str) -> str:
    """Notion「摘要」屬性用的純文字（與 v1 格式相近）。"""
    acts = [f"▫️ {a['task']}（負責人：{a['owner']}）" for a in s["action_items"]] or ["（無）"]
    parts = ["📝 摘要", s["summary"], "", "💬 討論重點", *_numbered(s["discussion_points"]), "",
             "✅ 決議事項", *_numbered(s["decisions"]), "", "📌 待辦事項與負責人", *acts, "",
             "❓ 未解決的問題", *_numbered(s["open_questions"]), "", "👥 與會者", participants]
    return "\n".join(parts)


def discord_message(m: dict[str, Any], s: dict[str, Any], *, topic: str, when: str, duration_ms: int,
                    warnings: list[str], notion_url: str | None) -> str:
    """每場一則、≤2000 字。待辦編號供「派工 1,3」使用；超長時依序縮減討論重點、摘要。"""
    head = [f"📋 **{m['code']}｜{topic}**",
            f"📅 {when}｜⏱ {fmt_duration(duration_ms)}｜{'Mac' if m['source'] == 'mac' else 'iPhone'}"]
    head += [f"⚠️ {w}" for w in warnings]
    acts = [f"{i}. {a['task']}（{a['owner']}）" for i, a in enumerate(s["action_items"], 1)] or ["（無）"]
    tail = [f"🔗 Notion：{notion_url}" if notion_url else "🔗 Notion：（建立失敗，請看伺服器狀態）",
            "回覆本則：`派工`／`派工 1,3`／`存 wiki`"]

    def build(summary: str, decisions: list[str], points: list[str]) -> str:
        body = ["", "📝 " + summary, "", "✅ 決議", *(decisions or ["（無）"]), "", "📌 待辦", *acts]
        if points:
            body[2:2] = ["", "💬 重點", *points]
        return "\n".join(head + body + [""] + tail)

    dec = _numbered(s["decisions"]) if s["decisions"] else []
    pts = _numbered(s["discussion_points"])[:6] if s["discussion_points"] else []
    for summary, points in ((s["summary"], pts), (s["summary"], pts[:3]), (s["summary"], []),
                            (s["summary"][:300] + "…", [])):
        msg = build(summary, dec, points)
        if len(msg) <= 2000:
            return msg
    # 仍過長：截斷決議，但保留待辦編號與 Notion 連結
    msg = build(s["summary"][:200] + "…", [d[:80] for d in dec[:5]], [])
    if len(msg) <= 2000:
        return msg
    keep = "\n".join(tail)
    return msg[: 2000 - len(keep) - 20] + "\n…（完整內容見 Notion）\n" + keep


# ---- Notion blocks ----

def _rt(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": text[i:i + 1900]}} for i in range(0, len(text), 1900)][:100] \
        or [{"type": "text", "text": {"content": ""}}]


def _block(kind: str, text: str) -> dict[str, Any]:
    return {"object": "block", "type": kind, kind: {"rich_text": _rt(text)}}


def notion_summary_blocks(meta_line: str, s: dict[str, Any], warnings: list[str]) -> list[dict[str, Any]]:
    blocks = [_block("paragraph", meta_line)]
    blocks += [_block("callout", f"⚠️ {w}") for w in warnings]
    blocks += [_block("heading_2", "摘要"), _block("paragraph", s["summary"])]
    for title, items in (("討論重點", s["discussion_points"]), ("決議事項", s["decisions"]),
                         ("未解決的問題", s["open_questions"])):
        blocks.append(_block("heading_2", title))
        blocks += [_block("numbered_list_item", t) for t in items] or [_block("paragraph", "（無）")]
    blocks.append(_block("heading_2", "待辦事項"))
    blocks += [{"object": "block", "type": "to_do",
                "to_do": {"rich_text": _rt(f"{a['task']}（負責人：{a['owner']}）"), "checked": False}}
               for a in s["action_items"]] or [_block("paragraph", "（無）")]
    return blocks


def notion_transcript_blocks(text: str) -> list[dict[str, Any]]:
    """每行一個 paragraph；單行超過 1900 字時拆成多個 rich_text。"""
    return [_block("paragraph", line) for line in text.split("\n") if line.strip()]


def transcript_toggle() -> dict[str, Any]:
    return {"object": "block", "type": "toggle",
            "toggle": {"rich_text": _rt("逐字稿（點開展開）")}}
