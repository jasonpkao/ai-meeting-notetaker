"""Mistral、Notion、Discord 用戶端。

錯誤一律轉成 ExternalError（只含服務名稱、HTTP 狀態與分類），
因為 httpx 的原始例外字串會帶網址（Discord webhook 網址本身就是密鑰）與回應內容。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import Settings


class ExternalError(Exception):
    def __init__(self, service: str, kind: str, status: int | None = None):
        self.service, self.kind, self.status = service, kind, status
        super().__init__(f"{service}:{kind}" + (f":{status}" if status else ""))

    @property
    def transient(self) -> bool:
        return self.kind in ("timeout", "network") or self.status in (429, 500, 502, 503, 504)


def _call(service: str, fn: Callable[[], httpx.Response], tries: int = 4) -> httpx.Response:
    delay = 2.0
    for attempt in range(tries):
        try:
            resp = fn()
        except httpx.TimeoutException:
            err = ExternalError(service, "timeout")
        except httpx.HTTPError:
            err = ExternalError(service, "network")
        else:
            if resp.status_code < 400:
                return resp
            err = ExternalError(service, "http", resp.status_code)
            retry_after = resp.headers.get("retry-after")
            if retry_after and retry_after.replace(".", "", 1).isdigit():
                delay = max(delay, min(float(retry_after), 60.0))
        if not err.transient or attempt == tries - 1:
            raise err
        time.sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")


class Mistral:
    def __init__(self, s: Settings, client: httpx.Client | None = None):
        self.s = s
        self.http = client or httpx.Client(timeout=httpx.Timeout(900.0, connect=20.0))

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.s.mistral_api_key}"}

    def transcribe(self, audio: Path, diarize: bool) -> dict[str, Any]:
        def go() -> httpx.Response:
            with audio.open("rb") as f:  # httpx 以串流方式送出檔案，不整段讀進記憶體
                return self.http.post(
                    f"{self.s.mistral_base}/v1/audio/transcriptions", headers=self._auth(),
                    files={"file": (audio.name, f, "audio/mp4")},
                    data={"model": self.s.asr_model, "diarize": "true" if diarize else "false",
                          "timestamp_granularities": "segment"})
        return _call("mistral-asr", go).json()

    def chat_json(self, system: str, user: str) -> dict[str, Any]:
        body = {"model": self.s.llm_model, "temperature": 0.2, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        resp = _call("mistral-llm", lambda: self.http.post(
            f"{self.s.mistral_base}/v1/chat/completions", headers=self._auth(), json=body, timeout=300.0))
        raw = (resp.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        start, end = raw.find("{"), raw.rfind("}")
        try:
            return json.loads(raw[start:end + 1])
        except ValueError:
            raise ExternalError("mistral-llm", "invalid_json") from None


class Notion:
    def __init__(self, s: Settings, client: httpx.Client | None = None):
        self.s = s
        self.base = s.notion_base
        self.http = client or httpx.Client(timeout=60.0)
        self._title_prop: str | None = None

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.s.notion_token}", "Notion-Version": "2022-06-28"}

    def title_property(self) -> str:
        if self._title_prop is None:
            db = _call("notion", lambda: self.http.get(
                f"{self.base}/databases/{self.s.notion_database_id}", headers=self._h())).json()
            self._title_prop = next(k for k, v in db["properties"].items() if v.get("type") == "title")
        return self._title_prop

    def create_page(self, properties: dict[str, Any], children: list[dict[str, Any]]) -> dict[str, Any]:
        body = {"parent": {"database_id": self.s.notion_database_id}, "properties": properties,
                "children": children}
        return _call("notion", lambda: self.http.post(f"{self.base}/pages", headers=self._h(), json=body)).json()

    def append_children(self, block_id: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        return _call("notion", lambda: self.http.patch(
            f"{self.base}/blocks/{block_id}/children", headers=self._h(), json={"children": children})).json()


class Discord:
    def __init__(self, s: Settings, client: httpx.Client | None = None):
        self.s = s
        self.http = client or httpx.Client(timeout=30.0)

    def send(self, content: str) -> str | None:
        if not self.s.discord_webhook_url:  # 本機測試未設 webhook 時略過；/health 會顯示未設定
            return None
        body = {"content": content[:2000], "allowed_mentions": {"parse": []}}
        resp = _call("discord", lambda: self.http.post(
            self.s.discord_webhook_url, params={"wait": "true"}, json=body))
        return str(resp.json().get("id") or "") or None
