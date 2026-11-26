from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meeting_api import summary as fmt
from meeting_api.app import create_app
from meeting_api.config import Settings
from meeting_api.external import ExternalError
from meeting_api.transcript import Batch, merge

TOKEN = "test-token"
H = {"Authorization": f"Bearer {TOKEN}"}


class FakeMistral:
    def __init__(self):
        self.asr_calls: list[tuple[str, bool]] = []
        self.chat_calls = 0

    def transcribe(self, audio: Path, diarize: bool):
        self.asr_calls.append((audio.name, diarize))
        return {"text": "x", "segments": [
            {"start": 0.0, "end": 2.0, "text": f"段落 {audio.name}", "speaker_id": 0},
            {"start": 3.0, "end": 5.0, "text": "回應", "speaker_id": 1}]}

    def chat_json(self, system: str, user: str):
        self.chat_calls += 1
        return {"title": "測試會議主旨", "summary": "這是摘要。", "discussion_points": ["重點一"],
                "decisions": ["決議一"], "action_items": [{"task": "寫報告", "owner": "Alice"}, "打電話"],
                "open_questions": [], "participants": ["Alice"]}


class FakeNotion:
    def __init__(self, fail_times: int = 0):
        self.pages: list[dict] = []
        self.appended: dict[str, list] = {}
        self.fail_times = fail_times

    def title_property(self):
        return "名稱"

    def create_page(self, properties, children):
        if self.fail_times:
            self.fail_times -= 1
            raise ExternalError("notion", "http", 400)
        self.pages.append({"properties": properties, "children": children})
        return {"id": f"page-{len(self.pages)}", "url": f"https://notion.so/page-{len(self.pages)}"}

    def append_children(self, block_id, children):
        assert len(children) <= 100
        self.appended.setdefault(block_id, []).extend(children)
        return {"results": [{"id": f"blk-{block_id}-{len(self.appended[block_id])}"}]}


class FakeDiscord:
    def __init__(self):
        self.messages: list[str] = []

    def send(self, content: str):
        assert len(content) <= 2000
        self.messages.append(content)
        return str(len(self.messages))


@pytest.fixture
def env(tmp_path):
    s = Settings(api_token=TOKEN, data_dir=tmp_path / "data", min_free_bytes=0)
    fakes = FakeMistral(), FakeNotion(), FakeDiscord()
    app = create_app(s, mistral=fakes[0], notion=fakes[1], discord=fakes[2], start_worker=False)
    with TestClient(app) as c:
        yield c, app, fakes


def new_meeting(c, layout="mono", cid="client-0001", started="2026-10-27T01:00:00Z"):
    r = c.post("/v1/meetings", headers=H, json={"client_meeting_id": cid, "source": "test",
                                                "started_at": started, "channel_layout": layout})
    assert r.status_code in (200, 201), r.text
    return r.json()


def put(c, mid, seq, data: bytes, track="mix", dur=300_000, **extra):
    params = {"track": track, "duration_ms": dur, **extra}
    return c.put(f"/v1/meetings/{mid}/chunks/{seq}", headers={**H, "X-Content-SHA256": hashlib.sha256(data).hexdigest()},
                 params=params, content=data)


def run_worker(app):
    m = app.state.store.next_for_processing()
    assert m
    app.state.worker.process(m)


def test_auth_required(env):
    c, _, _ = env
    assert c.post("/v1/meetings", json={}).status_code == 401
    assert c.get("/health").json()["ok"]


def test_create_idempotent_and_code(env):
    c, _, _ = env
    a = new_meeting(c)
    b = new_meeting(c)
    assert a["id"] == b["id"] and a["code"] == "M-20261027-1"
    assert new_meeting(c, cid="client-0002")["code"] == "M-20261027-2"


def test_chunks_duplicate_conflict_sha(env):
    c, _, _ = env
    m = new_meeting(c)
    assert put(c, m["id"], 1, b"bbb").status_code == 201  # 亂序
    assert put(c, m["id"], 0, b"aaa").status_code == 201
    assert put(c, m["id"], 0, b"aaa").json()["status"] == "duplicate"
    assert put(c, m["id"], 0, b"zzz").status_code == 409
    bad = c.put(f"/v1/meetings/{m['id']}/chunks/2", headers={**H, "X-Content-SHA256": "0" * 64}, content=b"ccc")
    assert bad.status_code == 422
    assert not list((Path(c.app.state.store.data_dir) / "tmp").iterdir())


def test_complete_reports_missing_without_fake_success(env):
    c, app, (_, notion, discord) = env
    m = new_meeting(c)
    put(c, m["id"], 0, b"a")
    put(c, m["id"], 2, b"c")
    r = c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 3})
    assert r.status_code == 409 and r.json()["missing"] == [1]
    assert c.get(f"/v1/meetings/{m['id']}", headers=H).json()["status"] == "receiving"
    assert app.state.store.next_for_processing() is None and not notion.pages and not discord.messages
    put(c, m["id"], 1, b"b")  # 續傳後完成
    assert c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 3}).status_code == 202


def test_full_flow_and_outputs(env, monkeypatch):
    c, app, (mistral, notion, discord) = env
    monkeypatch.setattr("meeting_api.audio.have_ffmpeg", lambda: False)  # 假資料不是真音訊，逐段轉錄
    m = new_meeting(c)
    for i in range(3):
        put(c, m["id"], i, bytes([i]) * 10)
    c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 3})
    run_worker(app)
    got = c.get(f"/v1/meetings/{m['id']}", headers=H).json()
    assert got["status"] == "done" and got["notion_url"] == "https://notion.so/page-1"
    assert len(notion.pages) == 1 and mistral.chat_calls == 1 and len(mistral.asr_calls) == 3
    props = notion.pages[0]["properties"]
    assert props["名稱"]["title"][0]["text"]["content"] == "2026-10-27_測試會議主旨"
    assert props["日期"]["date"]["start"] == "2026-10-27"
    assert len(discord.messages) == 1
    msg = discord.messages[0]
    assert "M-20261027-1" in msg and "1. 寫報告（Alice）" in msg and "2. 打電話（未指定）" in msg
    assert "notion.so/page-1" in msg and "⚠️" not in msg
    toggle_children = next(iter(notion.appended.values()))
    assert any("[00:00:00]" in b["paragraph"]["rich_text"][0]["text"]["content"]
               for blocks in notion.appended.values() for b in blocks if b["type"] == "paragraph")
    assert toggle_children


def test_retry_resumes_without_duplicates(env, tmp_path):
    c, app, (mistral, notion, discord) = env
    notion.fail_times = 1
    m = new_meeting(c)
    put(c, m["id"], 0, b"a")
    c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 1})
    run_worker(app)
    got = c.get(f"/v1/meetings/{m['id']}", headers=H).json()
    assert got["status"] == "failed" and got["error"] == "notion:notion:http:400"
    assert discord.messages and "處理失敗" in discord.messages[-1]
    assert c.post(f"/v1/meetings/{m['id']}/retry", headers=H).status_code == 202
    run_worker(app)
    assert c.get(f"/v1/meetings/{m['id']}", headers=H).json()["status"] == "done"
    assert len(mistral.asr_calls) == 1 and mistral.chat_calls == 1 and len(notion.pages) == 1


def test_short_recording_and_allowed_gap_warns(env):
    c, app, (_, _, discord) = env
    m = new_meeting(c)
    put(c, m["id"], 0, b"a", dur=14_000)
    put(c, m["id"], 2, b"c", dur=14_000)
    r = c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 3, "allow_gaps": True})
    assert r.status_code == 202
    run_worker(app)
    msg = discord.messages[-1]
    assert "錄音可能中斷：只有 28 秒" in msg and "缺少第 1 段" in msg


def test_disk_guard(env):
    c, app, (_, _, discord) = env
    m = new_meeting(c)
    app.state.worker.s.min_free_bytes = 10 ** 18  # 與 app 共用同一 Settings
    r = put(c, m["id"], 0, b"a")
    assert r.status_code == 507 and "磁碟" in discord.messages[-1]
    app.state.worker.s.min_free_bytes = 0


def test_dual_merge_me_and_them():
    me = (Batch("me", 0, 10_000, [0]), {"segments": [{"start": 1, "text": "我先說"}, {"start": 6, "text": "好"}]})
    them = (Batch("them", 0, 10_000, [0]), {"segments": [{"start": 3, "text": "你好", "speaker_id": "A"},
                                                         {"start": 8, "text": "再見", "speaker_id": "B"}]})
    t = merge("dual", [me, them])
    assert [p["speaker"] for p in t["paragraphs"]] == ["我", "對方1", "我", "對方2"]
    assert t["speaker_count"] == 3


def test_mono_multi_batch_marks_renumbering_and_gap():
    b1 = (Batch("mix", 0, 60_000, [0]), {"segments": [{"start": 1, "text": "甲", "speaker_id": 0}]})
    b2 = (Batch("mix", 120_000, 60_000, [1]), {"segments": [{"start": 1, "text": "乙", "speaker_id": 5}]})
    t = merge("mono", [b1, b2], gaps=[(60_000, 60_000)])
    assert "說話者編號重新計算" in t["text"] and "錄音中斷約 60 秒" in t["text"]
    assert t["speaker_count"] == 1


def test_discord_message_fits_2000():
    s = fmt.normalize({"summary": "長" * 3000, "discussion_points": ["點" * 300] * 20,
                       "decisions": ["決" * 300] * 20,
                       "action_items": [{"task": f"任務{i}" + "做" * 50, "owner": "某人"} for i in range(30)]})
    msg = fmt.discord_message({"code": "M-1", "source": "mac"}, s, topic="t", when="2026-10-27 09:00",
                              duration_ms=3_600_000, warnings=["x"], notion_url="https://notion.so/p")
    assert len(msg) <= 2000 and "https://notion.so/p" in msg


def test_notion_blocks_respect_limits():
    blocks = fmt.notion_transcript_blocks("字" * 5000 + "\n第二行")
    assert len(blocks) == 2
    assert all(len(r["text"]["content"]) <= 1900 for r in blocks[0]["paragraph"]["rich_text"])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要 ffmpeg")
def test_batches_concat_real_audio(env, tmp_path):
    c, app, (mistral, _, _) = env
    m = new_meeting(c)
    for i in range(3):
        f = tmp_path / f"{i}.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={300 + i * 100}:duration=2",
                        "-ac", "1", "-c:a", "aac", "-b:a", "64k", str(f)], check=True)
        if i == 0:  # 第 0 段不給 duration_ms，由 ffprobe 補
            data = f.read_bytes()
            c.put(f"/v1/meetings/{m['id']}/chunks/0", content=data,
                  headers={**H, "X-Content-SHA256": hashlib.sha256(data).hexdigest()})
        else:
            put(c, m["id"], i, f.read_bytes(), dur=2_000)
    c.post(f"/v1/meetings/{m['id']}/complete", headers=H, json={"chunk_count": 3})
    run_worker(app)
    assert len(mistral.asr_calls) == 1 and mistral.asr_calls[0][0].startswith("batch-mix-00000")
    assert not list(app.state.store.work_dir(m["id"]).glob("*.m4a"))  # 暫存批次音訊已刪
