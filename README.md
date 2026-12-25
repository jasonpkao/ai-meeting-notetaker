# AI Meeting Notetaker — recording → transcript → summary → Notion

A personal meeting-notes pipeline. I record a meeting on my phone (or, in v2, upload it in chunks), and a few minutes later a Notion page appears with a speaker-labelled transcript, a structured summary, decisions, action items with owners, and open questions.

> **How this was built:** I am not a software engineer by background. I defined the workflow, the summary format, the model choice and the checks; the n8n nodes and the v2 server were built together with AI coding agents. This README focuses on design decisions and trade-offs.

| | v1 (in use) | v2 server (M0 deployed, apps not built yet) |
|---|---|---|
| Runtime | Self-hosted **n8n** on a small VPS | **FastAPI** service on the same VPS, behind Caddy |
| Input | iPhone Shortcut uploads an audio file to an authenticated webhook | Recording apps upload ~5-min chunks with SHA-256 checks |
| Transcription | Mistral `voxtral-mini-latest` with speaker diarization + segment timestamps | same, batched ≤ 25 min |
| Summary | Mistral `ministral-14b-latest`, JSON mode | same prompt |
| Output | Google Drive (transcript + notes) → Notion page → Telegram notification | Notion page + one Discord message per meeting |
| Code | [`n8n/meeting-notetaker-v1.workflow.json`](n8n/meeting-notetaker-v1.workflow.json) | [`server/`](server/) (13 automated tests) |


## Repository scope and handoff

This is the public portfolio and sanitized example repository. Operational records, credentials and real user data are maintained separately in private workspaces. This repository is not an automatically synchronized production mirror.

- Start with this README for purpose, architecture, setup and limitations. Check the relevant Issue and open PR before editing.
- Use Issues for specific goals, owners, acceptance criteria and next steps. A PR records the change, validation evidence, limitations and follow-up.
- When refreshing public examples, record the source version and review date without publishing private repository names, addresses, records or credentials. Use synthetic examples.
- Documentation, code review, deployment and live acceptance are separate milestones. Existing descriptions of live use are historical project reports, not a health check performed by this documentation update.
- Scope review: 2026-12-25. This update changes documentation only; no application tests, deployment or live service validation were performed.

## v1 flow

```mermaid
flowchart TD
    A[iPhone Shortcut<br/>record or pick a file] -->|POST multipart, header auth| B[Webhook]
    B --> C[Config<br/>model names + destination IDs]
    C --> D[Prepare file info<br/>file type, optional recordedAt / title]
    D --> E[Mistral Voxtral<br/>transcribe + diarize]
    E --> F[Format transcript<br/>Speaker 1 / Speaker 2 …, duration, start time]
    F --> G[Google Calendar lookup<br/>optional]
    G --> H[Choose title<br/>manual › calendar › AI]
    H --> I[Mistral LLM<br/>JSON summary]
    I --> J[Parse + format summary]
    J --> K[Drive: upload transcript .txt]
    K --> L[Drive: upload notes .md]
    L --> M[Notion: create page]
    M --> N[Telegram: done]
    X[Error Trigger] --> Y[Telegram: failed at node X]
```

| Node | What it does |
|---|---|
| **Webhook – receive audio** | `POST` with field `audio` (+ optional `recordedAt`, `title`). Protected by a header-auth credential. |
| **Config** | One Code node holding model names and destination IDs, so nothing is scattered across nodes. |
| **Prepare file info** | Normalises the binary field / extension; picks up an optional manual title. |
| **Send to transcription** | Mistral `/v1/audio/transcriptions`, `diarize=true`, segment timestamps, 15-min timeout. |
| **Format transcript** | Merges consecutive segments per speaker into `Speaker N: …` paragraphs; computes duration and recording start time, and records *where* the time came from (Shortcut / file metadata / upload time). |
| **Calendar lookup → Choose title** | Finds the calendar event with the largest time overlap (≥ 40 % and ≥ 2 min, skipping declined events). Optional; failure is ignored. |
| **LLM – meeting notes** | System prompt asks for JSON only: `title, summary, discussion_points[], decisions[], action_items[{task, owner}], open_questions[], participants[]`. Temperature 0.2, `response_format: json_object`. |
| **Extract summary** | Validates the JSON, strips Markdown, builds the Notion/Telegram text, cuts to platform limits. |
| **Drive / Notion / Telegram** | Saves transcript and notes as files, creates a Notion database page (title, summary, date, participants, transcript link), sends a notification. |
| **Error Trigger** | Any failure → Telegram message with the failing node and error message. |

### Prompt design choices

- **Only use the transcript.** "Don't extend or guess." Participants are listed only if a name is explicitly said; otherwise `[]`.
- **Owners are never guessed.** An action item's owner is a name only if the transcript clearly maps a speaker to that name; otherwise `Speaker 1` or "unassigned".
- **Specific titles.** 8–20 characters describing *what* the meeting was about, no dates, no generic "Meeting notes".
- **Traditional Chinese (Taiwan usage)**, English proper nouns kept as-is; no Markdown in values so the same text works in Notion, Telegram and Discord.

## Why Mistral

I looked at **Qwen** and **Mistral** for this pipeline and chose Mistral:

- **Why not Qwen:** I prefer not to send my meeting audio to China-based model providers, and account verification asked for passport details — more than I wanted to hand over for a personal tool.
- **Cost:** Mistral was suggested by an AI assistant when I asked for low-cost options, and my usage fits within the free tier (≈ US$10/month of credit).
- **Separate quota:** it doesn't consume the Claude / OpenAI subscription quota I already use for coding and my assistant team.
- **One provider for both steps:** speech-to-text with speaker diarization (Voxtral) and the summary LLM — one key, one bill.

Trade-off accepted: the free tier only offers the smaller `ministral-14b` model, which may miss nuance in long meetings, so the output is treated as a draft (see below).

## What still needs a human check

| Check | Why |
|---|---|
| **Recording length** vs. the real meeting | iOS stopped the Shortcut's recording when the phone locked: one run received only ~14 s of a meeting and still reported *success*. |
| **Action-item owners** | The model may only use names that are explicit in the transcript; "Speaker 2" must be mapped to a person manually. |
| **Decisions vs. discussion** | A small model can promote an idea to a "decision". |
| **Title and date source** | The notes show whether the title came from manual input, the calendar or the AI, and where the start time came from (file metadata in exported voice memos was unreliable). |
| **Before anything is dispatched** (v2) | The Discord message only proposes; I reply to confirm before any follow-up task is created. |
| **Consent** | Everyone in the meeting should agree to being recorded. |

## Limits

- iPhone Shortcut: recording stops when the screen locks → current workaround is recording with the built-in Voice Memos app and sharing the file to an "upload" Shortcut.
- Shortcut uploads must use a form body (raw body limit 16 MB; multipart up to 200 MB). Longest verified v1 recording: ~29 min / 28 MB.
- Speaker numbers are consistent only within one transcription batch.
- The VPS has under 4 GB RAM, so audio is never read fully into memory (an early attempt ran out of memory on a 49 MB file).
- Recordings and transcripts never go into Git, logs or documentation.

## v2 and next steps

v2 replaces the Shortcut with dedicated apps, because neither a Shortcut nor a web page can keep recording on a locked iPhone.

```mermaid
flowchart LR
    MAC[Mac app — online meetings<br/>system audio + mic, 2 channels] -->|5-min chunks| API
    IOS[iPhone app — in-person<br/>background recording] -->|5-min chunks| API
    API[meeting-api<br/>FastAPI] --> V[Voxtral] --> S[Summary LLM]
    S --> N[Notion page]
    S --> DC[Discord: one message per meeting]
    DC -->|I reply to confirm| T[My AI assistant team<br/>creates follow-up tasks]
```

- **M0 — server (done):** deployed; a real 58-minute meeting processed end-to-end in ~130 s with a peak memory of ~163 MB; v1 regression-tested.
- **M1 — Mac app:** record system audio (other participants) and microphone (me) on separate channels so "me / them" is known without diarization guesswork.
- **M2 — iPhone app:** background recording that survives the lock screen; chunks stored locally and retried, so at most the last chunk can be lost.
- **M3 — hand-off:** after I confirm in Discord, my [AI assistant team](https://github.com/jasonpkao/ai-assistant-team) turns action items into tasks.

Options I ruled out: a meeting bot that joins calls (paid or heavy to self-host, and visible to everyone), platform cloud recording (paid plans and host rights on three platforms), a PWA (iOS also stops recording when locked).

## Setup

1. Import [`n8n/meeting-notetaker-v1.workflow.json`](n8n/meeting-notetaker-v1.workflow.json) into n8n.
2. Create the credentials listed in [`.env.example`](.env.example) in the n8n UI and attach them to the nodes (they were removed from the export).
3. Replace the placeholders in the **Config** node and set your own webhook path.
4. For v2, see [`server/README.md`](server/README.md).

All credentials, credential names/IDs, the webhook path, Notion/Drive IDs and the chat ID were removed from the export.

---

## 中文摘要

自架 n8n 的會議記錄流程：iPhone 捷徑上傳錄音 → Mistral Voxtral 轉錄並區分說話者 → Mistral 小模型以 JSON 格式整理摘要、討論重點、決議、待辦與負責人 → 存 Google Drive、建立 Notion 頁面並以 Telegram 通知。選型時放棄 Qwen（不想使用中國模型商的服務，且註冊需提供護照，要求太多），考量成本選擇 Mistral：參考 AI 建議、我的用量免費版就足夠、不佔用自己的 Claude／OpenAI 額度，且轉錄與摘要同一家。

需要人工檢查：錄音長度（鎖屏會中斷但流程仍顯示成功）、待辦負責人、決議是否被誇大、標題與時間來源。v2 改為 FastAPI 伺服器（已部署並通過 58 分鐘實測），下一步做 Mac／iPhone 錄音 App，並在我於 Discord 確認後交給 AI 助理團隊派工。

我不是工程師出身；流程、格式與選型由我決定，程式與 AI coding agent 協作完成。
