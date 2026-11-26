"""ffprobe／ffmpeg 包裝。ffmpeg 以子行程執行、-c copy 串接，不在 Python 內解碼音訊。"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def probe_duration_ms(path: Path) -> int | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        return int(float(out) * 1000)
    except (subprocess.SubprocessError, ValueError):
        return None


def concat(parts: list[Path], out: Path) -> None:
    """把同格式的 m4a 段落無重新編碼串接成一個檔案。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    listing = out.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(out)],
                       capture_output=True, timeout=600, check=True)
    except subprocess.CalledProcessError:
        raise RuntimeError("ffmpeg_concat_failed") from None
    finally:
        listing.unlink(missing_ok=True)
