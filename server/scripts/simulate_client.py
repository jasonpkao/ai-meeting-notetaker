"""模擬 App 上傳：切段 → 亂序／重送／中途中斷後續傳 → complete → 等待結果。

用法（音檔放在 repo 外或已被 .gitignore 排除；輸出不印逐字稿內容）：
  python scripts/simulate_client.py --audio "/path/a.m4a" --repeat 2 --base http://127.0.0.1:8787

切段結果放 --work（預設系統暫存目錄），結束後刪除。token 讀環境變數 MEETING_API_TOKEN 或 server/.env。
"""
from __future__ import annotations

import argparse
import hashlib
import random
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from meeting_api.audio import probe_duration_ms  # noqa: E402
from meeting_api.config import load_settings  # noqa: E402


def make_chunks(audio: Path, repeat: int, seconds: int, work: Path) -> list[Path]:
    """轉成 64 kbps mono AAC（與 App 規格相同），重複 repeat 次後切段。"""
    src = work / "source.m4a"
    inputs: list[str] = []
    for _ in range(repeat):
        inputs += ["-i", str(audio)]
    filt = "".join(f"[{i}:a]" for i in range(repeat)) + f"concat=n={repeat}:v=0:a=1[a]"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *inputs, "-filter_complex", filt, "-map", "[a]",
                    "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", str(src)], check=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-f", "segment",
                    "-segment_time", str(seconds), "-reset_timestamps", "1", "-c", "copy",
                    str(work / "chunk-%05d.m4a")], check=True)
    src.unlink()
    return sorted(work.glob("chunk-*.m4a"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True, type=Path)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--chunk-seconds", type=int, default=300)
    ap.add_argument("--base", default="http://127.0.0.1:8787")
    ap.add_argument("--title", default=None)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--timeout-min", type=int, default=40)
    args = ap.parse_args()

    token = load_settings().api_token
    http = httpx.Client(base_url=args.base, headers={"Authorization": f"Bearer {token}"}, timeout=120)
    work = Path(tempfile.mkdtemp(prefix="meeting-sim-", dir=args.work))
    try:
        chunks = make_chunks(args.audio, args.repeat, args.chunk_seconds, work)
        durs = [probe_duration_ms(p) or 0 for p in chunks]
        print(f"切成 {len(chunks)} 段，共 {sum(durs) / 60000:.1f} 分鐘")
        t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(milliseconds=sum(durs))
        starts, acc = [], 0
        for d in durs:
            starts.append((t0 + timedelta(milliseconds=acc)).isoformat())
            acc += d

        cid = str(uuid.uuid4())
        body = {"client_meeting_id": cid, "source": "test", "started_at": t0.isoformat(),
                "channel_layout": "mono", "title": args.title}
        m = http.post("/v1/meetings", json=body).json()
        assert http.post("/v1/meetings", json=body).json()["id"] == m["id"], "建立會議應冪等"
        mid = m["id"]
        print("會議", m["code"])

        def put(i: int) -> int:
            data = chunks[i].read_bytes()
            r = http.put(f"/v1/meetings/{mid}/chunks/{i}", content=data,
                         params={"track": "mix", "started_at": starts[i], "duration_ms": durs[i]},
                         headers={"X-Content-SHA256": hashlib.sha256(data).hexdigest()})
            return r.status_code

        order = list(range(len(chunks)))
        half = len(order) // 2
        first, rest = order[:half], order[half:]
        random.Random(1).shuffle(first)  # 亂序
        print("上傳前半（亂序）：", [put(i) for i in first])
        print("重送一段：", put(first[0]), "（預期 200 duplicate）")
        r = http.post(f"/v1/meetings/{mid}/complete", json={"chunk_count": len(chunks)})
        print("中斷時 complete：", r.status_code, "缺段數", len(r.json().get("missing", [])), "（預期 409）")
        print("續傳後半：", [put(i) for i in rest])
        r = http.post(f"/v1/meetings/{mid}/complete", json={"chunk_count": len(chunks)})
        print("complete：", r.status_code)

        deadline = time.time() + args.timeout_min * 60
        while time.time() < deadline:
            st = http.get(f"/v1/meetings/{mid}").json()
            if st["status"] in ("done", "failed"):
                print("結果：", st["status"], st.get("error") or "", "Notion 頁面已建立" if st.get("notion_url") else "")
                return 0 if st["status"] == "done" else 1
            time.sleep(10)
        print("逾時，最後狀態：", st["status"])
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
