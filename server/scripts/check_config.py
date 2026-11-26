"""檢查設定是否齊全、Notion／Mistral 是否可連線。只印「已設定／未設定」與狀態碼，不印任何值。"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from meeting_api.config import load_settings  # noqa: E402
from meeting_api.external import ExternalError, Notion  # noqa: E402

s = load_settings()
for name, val in [("MEETING_API_TOKEN", s.api_token), ("MISTRAL_API_KEY", s.mistral_api_key),
                  ("NOTION_TOKEN", s.notion_token), ("NOTION_DATABASE_ID", s.notion_database_id),
                  ("DISCORD_WEBHOOK_URL", s.discord_webhook_url)]:
    print(f"{name:20s} {'已設定' if val else '未設定'}")
if s.api_token and len(s.api_token) < 32:
    print("⚠️ MEETING_API_TOKEN 太短，請用 openssl rand -hex 32 產生")

if s.mistral_api_key:
    r = httpx.get(f"{s.mistral_base}/v1/models", headers={"Authorization": f"Bearer {s.mistral_api_key}"}, timeout=20)
    ids = {m.get("id") for m in r.json().get("data", [])} if r.status_code == 200 else set()
    print("Mistral：", r.status_code, "| ASR 模型", "可用" if s.asr_model in ids else "未列出",
          "| 摘要模型", "可用" if s.llm_model in ids else "未列出")
if s.notion_token and s.notion_database_id:
    n = Notion(s)
    try:
        db = httpx.get(f"{n.base}/databases/{s.notion_database_id}", headers=n._h(), timeout=20)
        db.raise_for_status()
        props = db.json()["properties"]
        need = {"摘要": "rich_text", "日期": "date", "會議參與者": "rich_text"}
        bad = [k for k, t in need.items() if props.get(k, {}).get("type") != t]
        print("Notion：資料庫可存取", "| 欄位齊全" if not bad else f"| 缺少或型別不符：{bad}")
    except httpx.HTTPStatusError as e:
        print("Notion：", e.response.status_code, "（404 通常是資料庫尚未加入此 connection）")
    except ExternalError as e:
        print("Notion：", e)
