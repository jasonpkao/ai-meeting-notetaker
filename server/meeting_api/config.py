"""設定：一律從環境變數（systemd EnvironmentFile 或本機 server/.env）讀取。

金鑰只在這裡讀入，不寫進 log、例外訊息或資料庫。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """極簡 .env 讀取（不覆蓋已存在的環境變數），避免多裝套件。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Settings:
    api_token: str = ""
    mistral_api_key: str = ""
    notion_token: str = ""
    notion_database_id: str = ""
    discord_webhook_url: str = field(default="", repr=False)
    data_dir: Path = Path("./data")
    mistral_base: str = "https://api.mistral.ai"
    notion_base: str = "https://api.notion.com/v1"
    asr_model: str = "voxtral-mini-latest"
    llm_model: str = "ministral-14b-latest"
    # 連續段落合併成一批再轉錄（秒）；說話者標記在同一批內才一致。需 ffmpeg，否則逐段轉錄。
    batch_seconds: int = 25 * 60
    max_chunk_bytes: int = 50 * 1024 * 1024
    min_free_bytes: int = int(1.5 * 1024 ** 3)
    audio_retention_hours: int = 24
    short_recording_seconds: int = 60
    timezone: str = "Asia/Taipei"

    def __repr__(self) -> str:  # 避免整個物件被印出時洩漏金鑰
        return f"Settings(data_dir={self.data_dir!s}, asr={self.asr_model}, llm={self.llm_model})"


def load_settings(env_file: Path | None = None) -> Settings:
    if env_file is None:
        env_file = Path(os.environ.get("MEETING_API_ENV_FILE", Path(__file__).resolve().parent.parent / ".env"))
    _load_dotenv(env_file)
    _load_dotenv(Path(__file__).resolve().parent.parent / "settings.public.env")
    e = os.environ.get
    return Settings(
        api_token=e("MEETING_API_TOKEN", ""),
        mistral_api_key=e("MISTRAL_API_KEY", ""),
        notion_token=e("NOTION_TOKEN", ""),
        notion_database_id=e("NOTION_DATABASE_ID", ""),
        discord_webhook_url=e("DISCORD_WEBHOOK_URL", ""),
        data_dir=Path(e("MEETING_DATA_DIR", "./data")).resolve(),
        mistral_base=e("MISTRAL_BASE", "https://api.mistral.ai"),
        notion_base=e("NOTION_BASE", "https://api.notion.com/v1"),
        asr_model=e("ASR_MODEL", "voxtral-mini-latest"),
        llm_model=e("LLM_MODEL", "ministral-14b-latest"),
        batch_seconds=int(e("BATCH_SECONDS", str(25 * 60))),
        max_chunk_bytes=int(e("MAX_CHUNK_BYTES", str(50 * 1024 * 1024))),
        min_free_bytes=int(e("MIN_FREE_BYTES", str(int(1.5 * 1024 ** 3)))),
        audio_retention_hours=int(e("AUDIO_RETENTION_HOURS", "24")),
        short_recording_seconds=int(e("SHORT_RECORDING_SECONDS", "60")),
    )
