# FinancialReports

Daily pipeline: **earnings calendars → status file (one row per TSX report) → download every quarterly-results PDF + 2 news links → NotebookLM Explainer + Short → upload to YouTube → notify you.** Every run continues each report where the last run stopped.

```
calendar_te.py   parse https://tradingeconomics.com/canada/earnings (plain HTML, no browser needed)
calendar_yahoo.py parse https://ca.finance.yahoo.com/calendar/earnings (Playwright; merged with the above)
selector.py      ":CN" + market cap ($1B+) -> report goes into the status file
collector.py     IR page (data/ir_sources.yaml, auto-discovered if missing) -> every PDF of the report's quarter
edgar.py         SEC EDGAR filings, for TSX companies that also file in the US
sites.py         web requests; refuses sites that forbid automated access (SEDAR+)
llm.py           Gemini + Google Search grounding: news links, IR discovery, JSON metadata
videogen_notebooklm.py  notebook -> sources -> facts -> EXPLAINER + SHORT videos -> MP4
video_tools.py   ffmpeg: make the Short vertical if needed
metadata.py      YouTube title / description / tags from youtube.*_template in config.yaml (+ sources, disclaimer, #Shorts)
youtube.py       resumable upload, AI-content flag, playlist, custom thumbnail
thumbnail.py     thumbnail: company + ticker + headline number (Gemini picks it, Pillow draws it)
notify.py        ntfy / Telegram / email
state.py         SQLite copy of notebook / video task / YouTube IDs, so nothing is created or uploaded twice
report_status.py data/report_status.csv: the job queue, one row per report with its stage
dashboard.py     data/dashboard.html: job run history + status of every report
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
python -m e2v.pipeline calendar      # live: calendars + what the next run would work on
```

## 2. Accounts and keys (one-time)

**Use a dedicated Google account** for NotebookLM. The library is unofficial and uses undocumented APIs.

1. **NotebookLM**: `notebooklm login`, then `notebooklm auth check --test`. Run `notebooklm usage` to see your daily video limits. 1 report = 2 videos.
2. **Gemini API key** (titles, descriptions, news search): create one at https://aistudio.google.com/apikey and put it in `.env` as `GEMINI_API_KEY`. Search grounding has a small cost per request beyond the free allowance.
3. **YouTube upload**
   - In Google Cloud Console, create a project, enable **YouTube Data API v3**, configure the OAuth consent screen (External) and create an OAuth client of type **Desktop app**.
   - Download the JSON to `secrets/client_secret.json`.
   - **Set the consent screen's publishing status to "In production".** In "Testing" mode refresh tokens expire after 7 days and the daily job will break. Unverified is fine for your own channel; you just click through a warning once.
   - Run `python -m e2v.pipeline auth-youtube` and sign in with the channel's account.
4. **Notifications**: easiest is [ntfy](https://ntfy.sh). Install the phone app, subscribe to a random topic name and put the same name in `.env` as `NTFY_TOPIC`. Telegram and email are also supported (`notify.method` in `config.yaml`).
5. **Your prompt**: paste it into `prompts/video_prompt.txt`. `{company}`, `{ticker}`, `{fiscal}` and `{date}` get filled in. The same prompt is used for both videos. If your prompt has literal `{` `}`, double them (`{{` `}}`).

## 3. First runs

### Open the Python environment

In every new PowerShell window, before running any `python -m e2v.pipeline` or `notebooklm` command:

```powershell
cd C:\git\FinancialReports
.venv\Scripts\Activate.ps1           # prompt now starts with (.venv)
$env:PYTHONPATH = "src"
```

If activation fails with "running scripts is disabled", run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once. Type `deactivate` to leave.

### Run the job now

```powershell
python -m e2v.pipeline check                       # can it reach NotebookLM, Gemini and YouTube?
python -m e2v.pipeline sync                        # only updates the queue and shows what the run would do
python -m e2v.pipeline run                         # the job, in this window
```

Or click **Run job now** on the dashboard (see Dashboard below), or start the scheduled task, which runs the same job in the background and logs to `data/logs/<date>_Every5h.log` (no environment needed):

```powershell
Start-ScheduledTask -TaskName 'FinancialReports-Every5h'
Get-Content data\logs\$(Get-Date -Format yyyy-MM-dd)_Every5h.log -Tail 20 -Wait   # follow it; Ctrl+C to stop
```

### Check the connections

`python -m e2v.pipeline check` makes one small real request to each service with the job's own credentials, and creates or uploads nothing:

```
OK    NotebookLM signed in; five-hour usage 62% (resets Tue 14:09), weekly 5%: a report waits for the reset
FAIL  Gemini     429 RESOURCE_EXHAUSTED. ...
      fix: check GEMINI_API_KEY in .env and the key's quota at https://aistudio.google.com
OK    YouTube    channel 'Financial Reports' (UC...)
```

- **NotebookLM**: signed in, plus the five-hour and weekly usage. If the sign-in expired, it runs `notebooklm login` first: a browser window opens, sign in to the NotebookLM Google account there (it waits 5 minutes).
- **Gemini**: a Google Search grounded request, the kind used for news links and IR page discovery. If only that fails, the message says the key itself still works.
- **YouTube**: the token is valid (refreshed if needed) and belongs to `youtube.channel_name`.

Each `FAIL` line says how to fix it. The command exits 1 if anything failed. Check only some services with `check gemini youtube`, and add `-v` (`python -m e2v.pipeline -v check`) to see the requests and full errors. The results are also shown in the dashboard's **Connections** panel, which has a **Check connections** button (see Dashboard below).

### Try one report first

```powershell
python -m e2v.pipeline -v run --ticker NA --date 2026-12-04 --dry-run   # full run, no upload
# check data/runs/2026-12-04_NA/: PDFs, explainer.mp4, short.mp4, *_metadata.json, facts.md
python -m e2v.pipeline run                                              # real run
```

Check `data/ir_sources.yaml`. The seeded bank URLs are **unverified**, so open each once in a browser and fix it if needed. When a report's PDFs are found on an auto-discovered page, that page is saved here with `verified: false`, and next quarter's report starts from it. An entry you set to `verified: true` is never replaced. For a site with a separate page per year, write the year in the link as `{year}` (e.g. `https://eqb.investorroom.com/{year}`).

Two optional settings per company, for sites that block the job or build their page with JavaScript (BMO needs both):

```yaml
BMO:
  name: Bank of Montreal
  ir_url: https://www.bmo.com/main/about-bmo/banking/investor-relations/financial-information
  user_agent: Mozilla/5.0   # sent for the page and the PDF downloads (default: a Chrome one)
  render: true              # open the page in the headless browser instead of a plain request
```

**Which PDFs are used:** every PDF on the IR page for the report's quarter, e.g. for RBC Q4 2026: `2026q4release`, `2026q4speech`, `2026q4slides`, `irdeck2026q4`, `2026q4strategicupdate`, `2026q4pillar3` and, for a Q4, that year's annual report (`ar_2026_e`). The quarter comes from the calendar, or else is the newest one named on the page; if those PDFs are more than 45 days older than the report date, the results are treated as not posted yet. French versions, proxy circulars, AIF and ESG reports are left out. Up to `documents.max_pdfs_per_company` (12). If no link names a quarter, the older keyword ranking is used.

### How a run decides what to do: `data/report_status.csv`

Each run first **syncs** the calendars: every qualifying report from the start of `selection.window` up to `selection.lookahead_days` (7) ahead gets a row. Future ones are `scheduled`. Then it works through every row whose date has come and that isn't finished, **starting at its first unfinished step**:

| stage | meaning | next run does |
|---|---|---|
| `scheduled` | report date still ahead | nothing until the date (today's PM reports wait for the PM run) |
| `pending` | due, not started | everything |
| `documents` | collecting PDFs / news | downloads only the PDFs not in `data/runs/<date>_<ticker>/` yet; once `sources.json` is written this step is skipped |
| `notebook` | notebook / videos in progress | reuses the notebook (adds only missing sources), waits for videos still generating, downloads finished ones, restarts only failed ones |
| `ready` | videos made but not uploaded (e.g. after `--dry-run`) | uploads them |
| `uploading` | upload interrupted | uploads only the video(s) not on YouTube yet |
| `done` / `failed` / `skip` | finished | nothing |

- **NotebookLM quota:** a report only starts new videos when fewer than `selection.max_companies_per_day` (5) reports started today and NotebookLM's five-hour usage (`notebooklm usage`) is under `video.max_usage_percent` (30%); an explainer + Short cost about 70%. A report that already has one of its videos goes first, and its other video only has to fit in the quota that is left; if it doesn't, the finished one is published without it. Otherwise it waits for a later run (`last_error` says why). `max_companies_per_run` (2) also applies. Uploading videos that already exist, or waiting for videos already generating, is not limited. A report only counts toward `max_companies_per_day` once NotebookLM actually starts one of its videos, so a report that fails earlier (e.g. no PDFs found) doesn't use a slot.
- **No duplicate notebooks or videos:** if a report has no saved notebook, the run reuses a NotebookLM notebook with the same title (*Company Q4 2026 Earnings Call*). Before starting a video, it looks in the notebook for one already made or still generating, and uses it instead. A finished video is matched by length (3 min or less = Short).
- **NotebookLM server errors:** when a request to start a video fails (e.g. 502 Bad Gateway), the run checks whether the video was started anyway and otherwise asks again after 20 and 60 seconds. If it still fails, the other video is made and published, and the next run makes the missing one.
- **NotebookLM signed out:** before the first report that needs NotebookLM, a run checks the sign-in. If it expired, the run starts `notebooklm login`, which opens a browser window and waits up to `video.login_timeout_seconds` (300) for you to sign in. If you do, the run carries on. If nobody signs in (e.g. you're away), the reports that need NotebookLM wait for a later run without using an attempt (`last_error`: *waiting: NotebookLM is signed out…*), you get a notification, and the run ends with an error. Reports with videos ready to upload still go ahead. Turn the automatic login off with `video.login_when_signed_out: false`; then sign in yourself with `notebooklm login`.
- When a calendar moves a report to another date (within 30 days), its old row is replaced if no work has started on it. If its notebook or videos already exist, or it is `done` or `skip`, the old row is kept and no new one is added, so a report is not made twice.
- **No report PDFs, no video:** a report whose PDFs can't be found waits instead of getting a video made from news alone. It uses no attempt and no video slot, and every run looks again until `documents.wait_for_pdfs_days` (14) days after the report date; then it becomes `failed`. For a site that blocks the job (e.g. BRP), save the PDFs yourself in `data/runs/<date>_<ticker>/` (create the folder if needed) and the next run uses them.
- **Link that gives no report:** when the saved page has no PDFs for the report, the job searches Google (through Gemini, once a day per report) for the company's results page and then for the PDFs themselves. A PDF from the open search is only used after Gemini has read it and confirmed the company and quarter. If the saved link didn't work you get a notification, and the dashboard shows the company under **Links to update** with what was found, news about the report, Google and Bing News searches, and a box for the new link. **Save link** (dashboard server only) stores it in `data/ir_sources.yaml` as `verified: true`, and the next run uses it.
- **Still no PDFs:** the same daily search then looks on SEC EDGAR, for companies that also file in the US, and, from `documents.press_release_after_days` (2) days after the report date, for the results press release on a newswire or the company's saved site. Both are web pages, so they are printed to PDF, and Gemini must confirm the company and quarter. The alert says which one was used. EDGAR is only searched when `SEC_CONTACT_EMAIL` is set in `.env`: the SEC refuses scripts that don't name a contact address, and it is sent only to sec.gov.
- **SEDAR+ is never visited:** its terms of use forbid robots and automated searches. The job drops links to it, doesn't follow redirects there, and the dashboard doesn't accept it as a results page. Get a report from SEDAR+ in your own browser and save the PDF in `data/runs/<date>_<ticker>/`.
- A failed run adds 1 to `attempts`; the next run continues from the same stage. After `selection.max_attempts` (3) the row becomes `failed`. Retry it with `python -m e2v.pipeline run --ticker TD --date 2026-12-03`, or clear `stage` and `attempts` in the CSV.
- You can add a report by hand: a row with `symbol` (e.g. `RY.TO`), `company` and `earnings_date` is enough. Set `stage` to `skip` to leave one out.
- Close the CSV in Excel while a run is going, or its updates can't be saved. The IDs that prevent duplicate notebooks / uploads are also kept in `data/state.db`.
- `python -m e2v.pipeline sync` only updates the CSV and prints what the next run would do.

### Thumbnails

**Playlist:** each uploaded explainer is added to `youtube.playlist_id` (*Financial Report for TSX Companies*). `youtube.playlist_videos` says which kinds go in (`[explainer]`; add `short` for the Shorts too). A video already in the playlist is not added again. If adding fails, the video stays up and every later run tries again. Set `playlist_id: ""` to turn it off.

After each upload the job sets a custom thumbnail on the video: the company name, the TSX ticker, the period and the report's headline number (for example `$4.13 ADJUSTED EPS +7.3% YoY`). `llm.model` picks that number from `facts.md`. `youtube.thumbnail.image_model` paints a background without any text, and Pillow draws the text, so names and figures are always spelled exactly right. The explainer gets a 1280x720 thumbnail and the Short a 720x1280 one. The files are saved in the run folder (`thumbnail.json`, `*_thumbnail_bg.png`, `*_thumbnail.jpg`).

```powershell
python -m e2v.pipeline thumbnails --dry-run          # only make the images, check data/runs/*/*_thumbnail.jpg
python -m e2v.pipeline thumbnails                    # set them on videos already on YouTube (once each)
python -m e2v.pipeline thumbnails --ticker RY --force  # new headline + background, set again
```

Custom thumbnails need a verified channel. YouTube also accepts only about 10 thumbnails in 24 hours (`uploadRateLimitExceeded`). When it refuses one, the job stops trying, and every later run sets the missing ones again, explainers first. Videos whose thumbnail was set are skipped.

### Dashboard

```powershell
python -m e2v.pipeline dashboard
.\scripts\dashboard.ps1 -CreateShortcut   # once: desktop shortcut "Financial Reports Dashboard"
```

Double-clicking the desktop shortcut starts the dashboard in a minimized window and opens it in the browser. If the dashboard is already running, the shortcut only opens the page. Close that window to stop the dashboard.

`python -m e2v.pipeline dashboard` starts a small local server at http://127.0.0.1:8765/ (this computer only; `--port` to change it, Ctrl+C to stop) and opens it in the browser. The page shows when each job ran, how long it took and what it did with each report (published, waiting for NotebookLM quota, error and retry, ...) with a link to its log, plus every report with its status, PDFs, notebook and YouTube links. The pipeline rewrites the page at the start and end of every run and after each report, and an open tab reloads every minute, so you can watch a run live.

**Connections** at the top shows the last result of the NotebookLM, Gemini and YouTube check. **Check connections** runs it again (about 10 seconds) and reloads the page. Only the server can run it, so the button works on http://127.0.0.1:8765/, not when you open `data/dashboard.html` directly. That file is still rewritten by every run and can be bookmarked without the server. `python -m e2v.pipeline dashboard --file` opens it that way.

**Notifications** in the same panel is the result of the last notification the job sent. If it could not be sent (no topic in `.env`, ntfy refused it, ...), a warning stays at the top of the dashboard until one goes through.

**To use the Check connections button:**

1. Open the Python environment (see *Open the Python environment* above), then start the dashboard:
   ```powershell
   python -m e2v.pipeline dashboard
   ```
2. It prints `Dashboard at http://127.0.0.1:8765/` and opens that page. Click **Check connections** there.
3. Keep that PowerShell window open while you use the button. Closing it or pressing Ctrl+C stops the server.

If the button says *"The button needs the dashboard server"*, you are on the plain file: the address bar shows `file:///C:/git/...` instead of `http://127.0.0.1:8765/`. Start the dashboard as above and use that address. Bookmark `http://127.0.0.1:8765/` (it works whenever `dashboard` is running) rather than the file.

**Run job now** (top right, same dashboard server) starts the job right away, after you confirm. It is the same run as the scheduled task: it works through every due report, may make videos and publish them to YouTube, and respects the NotebookLM limits. It runs in the background, so closing the dashboard doesn't stop it. It logs to `data/logs/<date>_Manual.log` and shows under **Job runs** as `run --label Manual`. While a run is going the button shows *Job running…* and is disabled, and a run started another way still makes the new one do nothing (`skipped`).

## 4. Schedule it

```powershell
.\scripts\register_tasks.ps1    # FinancialReports-Every5h: every 5 hours, from the next full hour
```

Every 5 hours matches NotebookLM's five-hour usage window. Each run continues every unfinished report; today's reports are only taken once released (`selection.release_times`, 07:30 / 17:30). Runs also happen on weekends: then they just finish uploads and retries. The tasks wake the PC from sleep for each run, as long as wake timers are allowed when plugged in (once, in PowerShell: `powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1; powercfg /setactive SCHEME_CURRENT`; use `/setdcvalueindex` too to wake on battery). A run missed while the PC was off starts as soon as it's back, and runs also start on battery. Only one run works at a time (`data/run.lock`); a run that starts while another is going does nothing and shows as `skipped` on the dashboard.

The PC must be on and you must be signed in (a locked screen is fine). Logs are written to `data/logs/<date>_Every5h.log`.

Check the next runs:

```powershell
Get-ScheduledTask -TaskName 'FinancialReports*' | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime, LastRunTime, LastTaskResult
```

**Runs when NotebookLM usage resets.** If a run ends with reports still waiting because NotebookLM's five-hour usage is above `video.max_usage_percent`, it registers a one-time task, `FinancialReports-Retry`, for 5 minutes after the usage resets (`retry_margin_minutes`). That run does the same, so new videos keep coming without you starting anything, until `max_companies_per_day` is reached (the next day's runs continue). It helps when the usage resets before the next 5-hour run. The retry only takes today's reports once they are released (`selection.release_times`, 07:30 / 17:30). It logs to `data/logs/<date>_Retry.log` and shows on the dashboard. Turn it off with `retry_after_usage_reset: false`. `Get-ScheduledTask FinancialReports-Retry | Get-ScheduledTaskInfo` shows when it will run next.

## 5. Move to GCP later

- **Cloud Run Job** from the included `Dockerfile` (it has ffmpeg and Chromium) and **Cloud Scheduler** with a cron trigger every 5 hours (`run --label Every5h`). Set the task timeout to about 2 hours, since NotebookLM videos take 5–30 min each.
- **Secret Manager** for `.env` values, `youtube_token.json` and the NotebookLM auth state. For headless NotebookLM auth, see `notebooklm login --master-token` in the notebooklm-py docs. That token is a full-account credential, which is another reason to use the dedicated account.
- Move `data/state.db` to **Firestore** or a GCS bucket, because the Cloud Run filesystem is temporary.
- YouTube and NotebookLM are separate consumer products. Being on GCP doesn't remove any OAuth step.

## Security checks (GitHub)

The repository is public, so these run for free on every push and pull request to `main`, and every Monday:

| Check | File | Looks for |
|---|---|---|
| **CodeQL** | `.github/workflows/codeql.yml` | code an attacker could abuse (injection, path traversal, SSRF, secrets in logs) in the Python code and the workflows. Results: *Security → Code scanning*. |
| **gitleaks** | `.github/workflows/security.yml` | API keys, tokens and passwords in **any commit** of the history |
| **pip-audit** | `.github/workflows/security.yml` | known vulnerabilities (CVEs) in `requirements.txt` |
| **bandit** | `.github/workflows/security.yml` | risky Python patterns (shell injection, unsafe YAML, SQL built from strings) |
| **Dependabot** | `.github/dependabot.yml` | weekly pull requests for security fixes in Python packages and GitHub Actions |

Secrets never go in the repository: `.env`, `secrets/` (YouTube token), `data/` and the NotebookLM sign-in (`~/.notebooklm`) are ignored by git.

## Known limits and gotchas

- **NotebookLM via notebooklm-py can break** when Google changes its internal API, so pin a working version. If it breaks for long, swap `videogen_notebooklm.py` for a self-built backend (LLM script → slides → Kokoro TTS → ffmpeg) with the same `generate_videos()` signature.
- **Trading Economics**: the parser depends on its HTML (`table#calendar`, `tr.te-tr-3` = High Market Impact). Two requests a day is light, but review their terms. They also sell an official API.
- **Short format**: if NotebookLM's SHORT comes out landscape, `ensure_vertical()` pads it to 1080×1920. Shorts must be ≤ 3 min.
- **Accuracy**: AI can get numbers wrong. Videos are flagged as AI-generated (`containsSyntheticMedia`) and the description carries a disclaimer and source links. Spot-check the first weeks of videos.
- **YouTube monetization**: near-identical automated videos can be refused monetization under the "inauthentic / repetitive content" policy. Vary your prompt and add your own commentary or thumbnails if you plan to monetize.
