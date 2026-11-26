"""本機離線測試用：假的 Mistral／Notion／Discord（只記錄呼叫次數與大小，不保存內容）。

  .venv/bin/python scripts/fake_services.py   # 127.0.0.1:8799
"""
from __future__ import annotations

import uvicorn
from fastapi import FastAPI, Request, UploadFile, Form

app = FastAPI()
stats = {"asr": [], "chat": 0, "pages": 0, "blocks": 0, "discord": []}


@app.post("/v1/audio/transcriptions")
async def asr(file: UploadFile, diarize: str = Form("false")):
    size = len(await file.read())
    stats["asr"].append(size)
    segs = [{"start": i * 30.0, "end": i * 30.0 + 25, "text": f"假逐字稿第{i}句", "speaker_id": i % 2}
            for i in range(max(1, size // 240000))]
    return {"text": "x", "segments": segs}


@app.post("/v1/chat/completions")
async def chat():
    stats["chat"] += 1
    return {"choices": [{"message": {"content": '{"title":"離線測試","summary":"假摘要","discussion_points":[],'
                                                '"decisions":[],"action_items":[{"task":"假待辦","owner":"未指定"}],'
                                                '"open_questions":[],"participants":[]}'}}]}


@app.get("/notion/databases/{db}")
async def db(db: str):
    return {"properties": {"名稱": {"type": "title"}, "摘要": {"type": "rich_text"}, "日期": {"type": "date"},
                           "會議參與者": {"type": "rich_text"}}}


@app.post("/notion/pages")
async def page():
    stats["pages"] += 1
    return {"id": f"p{stats['pages']}", "url": f"https://notion.invalid/p{stats['pages']}"}


@app.patch("/notion/blocks/{bid}/children")
async def children(bid: str, request: Request):
    n = len((await request.json())["children"])
    stats["blocks"] += n
    return {"results": [{"id": f"b{stats['blocks']}"}]}


@app.post("/discord")
async def discord(request: Request):
    stats["discord"].append(len((await request.json())["content"]))
    return {"id": str(len(stats["discord"]))}


@app.get("/stats")
async def get_stats():
    return stats


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8799, log_level="warning")
