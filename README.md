# FinancialReports

Daily pipeline: **Trading Economics earnings calendar → pick top TSX company → download quarterly-results PDFs + 2 news links → NotebookLM Explainer + Short → upload to YouTube → notify you.**

```
calendar_te.py   parse https://tradingeconomics.com/canada/earnings (plain HTML, no browser needed)
calendar_yahoo.py parse https://ca.finance.yahoo.com/calendar/earnings (Playwright; merged with the above)
selector.py      this month up to today (selection.window) + ":CN" + "High Market Impact" star + market cap -> top N
collector.py     IR page (data/ir_sources.yaml, auto-discovered if missing) -> rank & download PDFs
llm.py           Gemini + Google Search grounding: news links, IR discovery, JSON metadata
videogen_notebooklm.py  notebook -> sources -> facts -> EXPLAINER + SHORT videos -> MP4
video_tools.py   ffmpeg: make the Short vertical if needed
metadata.py      YouTube title / description / tags from youtube.*_template in config.yaml (+ sources, disclaimer, #Shorts)
youtube.py       resumable upload, AI-content flag, optional playlist
notify.py        ntfy / Telegram / email
state.py         SQLite: once a company/quarter is done or failed it is never picked again
report_status.py data/report_status.csv: one row per report (PDFs, notebook link, video + upload status)
pipeline.py      CLI that wires everything together
```

## 1. Install (Windows, local)

```powershell
cd FinancialReports
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
winget install Gyan.FFmpeg          # ffmpeg + ffprobe on PATH
copy .env.example .env               # then fill it in
$env:PYTHONPATH = "src"
pytest -q                            # parser tests (uses a saved copy of the calendar)
python -m e2v.pipeline calendar      # live: shows today's companies and what it would pick
```

## 2. Accounts and keys (one-time)

**Use a dedicated Google account** for NotebookLM. The library is unofficial and uses undocumented APIs.

1. **NotebookLM**: `notebooklm login`, then `notebooklm auth check --test`. Run `notebooklm usage` to see your daily video limits. 1 company/run = 2 videos.
2. **Gemini API key** (titles, descriptions, news search): create one at https://aistudio.google.com/apikey and put it in `.env` as `GEMINI_API_KEY`. Search grounding has a small cost per request beyond the free allowance.
3. **YouTube upload**
   - In Google Cloud Console, create a project, enable **YouTube Data API v3**, configure the OAuth consent screen (External) and create an OAuth client of type **Desktop app**.
   - Download the JSON to `secrets/client_secret.json`.
   - **Set the consent screen's publishing status to "In production".** In "Testing" mode refresh tokens expire after 7 days and the daily job will break. Unverified is fine for your own channel; you just click through a warning once.
   - Run `python -m e2v.pipeline auth-youtube` and sign in with the channel's account.
4. **Notifications**: easiest is [ntfy](https://ntfy.sh). Install the phone app, subscribe to a random topic name and put the same name in `.env` as `NTFY_TOPIC`. Telegram and email are also supported (`notify.method` in `config.yaml`).
5. **Your prompt**: paste it into `prompts/video_prompt.txt`. `{company}`, `{ticker}`, `{fiscal}` and `{date}` get filled in. The same prompt is used for both videos. If your prompt has literal `{` `}`, double them (`{{` `}}`).

## 3. First runs

```powershell
python -m e2v.pipeline -v run --ticker NA --date 2026-12-04 --dry-run   # full run, no upload
# check data/runs/2026-12-04_NA/: PDFs, explainer.mp4, short.mp4, *_metadata.json, facts.md
python -m e2v.pipeline run --session AM                                 # real run
```

Check `data/ir_sources.yaml`. The seeded bank URLs are **unverified**, so open each once in a browser and fix it if needed. Auto-discovered entries get appended with `verified: false`.

A company is saved in `data/state.db` when its run finishes (done or failed) and is not picked again. Dry runs don't count. To retry a failed one: `python -m e2v.pipeline run --ticker TD --date 2026-12-03`. In `calendar` output, `x` marks already-picked companies.

## 4. Schedule it

```powershell
.\scripts\register_tasks.ps1    # weekdays 08:00 (AM releases) and 18:00 (PM releases), local time
```

The PC must be on and logged in. Logs are written to `data/logs/`.

## 5. Move to GCP later

- **Cloud Run Job** from the included `Dockerfile` (it has ffmpeg and Chromium) and **Cloud Scheduler** with 2 cron triggers (`--session AM` / `--session PM`). Set the task timeout to about 2 hours, since NotebookLM videos take 5–30 min each.
- **Secret Manager** for `.env` values, `youtube_token.json` and the NotebookLM auth state. For headless NotebookLM auth, see `notebooklm login --master-token` in the notebooklm-py docs. That token is a full-account credential, which is another reason to use the dedicated account.
- Move `data/state.db` to **Firestore** or a GCS bucket, because the Cloud Run filesystem is temporary.
- YouTube and NotebookLM are separate consumer products. Being on GCP doesn't remove any OAuth step.

## Known limits and gotchas

- **NotebookLM via notebooklm-py can break** when Google changes its internal API, so pin a working version. If it breaks for long, swap `videogen_notebooklm.py` for a self-built backend (LLM script → slides → Kokoro TTS → ffmpeg) with the same `generate_videos()` signature.
- **Trading Economics**: the parser depends on its HTML (`table#calendar`, `tr.te-tr-3` = High Market Impact). Two requests a day is light, but review their terms. They also sell an official API.
- **Short format**: if NotebookLM's SHORT comes out landscape, `ensure_vertical()` pads it to 1080×1920. Shorts must be ≤ 3 min.
- **Accuracy**: AI can get numbers wrong. Videos are flagged as AI-generated (`containsSyntheticMedia`) and the description carries a disclaimer and source links. Spot-check the first weeks of videos.
- **YouTube monetization**: near-identical automated videos can be refused monetization under the "inauthentic / repetitive content" policy. Vary your prompt and add your own commentary or thumbnails if you plan to monetize.
