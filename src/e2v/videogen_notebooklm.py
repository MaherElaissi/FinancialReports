"""Generate the videos with NotebookLM (Gemini Notebook) via the unofficial notebooklm-py.

Resumable: give it the notebook and video task IDs of an earlier, interrupted run and it
reuses the notebook (adding only missing sources), waits for videos that are still being
generated, downloads finished ones, and only starts the videos that never started or failed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)
NOTEBOOK_URL = "https://notebooklm.google.com/notebook/{id}"

FACTS_PROMPT = (
    "From the sources only, list the key facts of this quarterly report as short bullet points: "
    "reporting period, revenue, net income, adjusted and reported EPS (and vs. consensus if "
    "mentioned), year-over-year changes, segment highlights, dividend changes, guidance or "
    "outlook, and notable risks. Include the numbers with units and currency."
)


@dataclass
class VideoResult:
    notebook_id: str
    videos: dict[str, Path] = field(default_factory=dict)   # format -> mp4
    facts: str = ""
    errors: list[str] = field(default_factory=list)          # formats that did not finish


RETRY_WAITS = (20, 60)   # seconds before asking again for a video NotebookLM's server failed on
SHORT_MAX_SECONDS = 180  # YouTube Shorts are at most 3 minutes; explainers run 5-10


def _video_kind(art) -> str | None:
    """'SHORT' or 'LONG' (explainer / brief) from a finished video's length; None if unknown."""
    dur = getattr(art, "duration_seconds", None)
    if not dur:
        return None
    return "SHORT" if dur <= SHORT_MAX_SECONDS else "LONG"


def _fits(fmt: str, kind: str | None) -> bool:
    return kind is not None and (kind == "SHORT") == (fmt == "SHORT")


async def _notebook(client, title: str, notebook_id: str | None, on_save, on_status):
    if notebook_id:
        nb = await client.notebooks.get_or_none(notebook_id)
        if nb:
            log.info("Reusing notebook %s", NOTEBOOK_URL.format(id=nb.id))
            on_status(notebook_url=NOTEBOOK_URL.format(id=nb.id))
            return nb.id
        log.warning("Notebook %s no longer exists - creating a new one", notebook_id)
    else:
        # Not saved here (state reset, crash right after creating it): reuse the report's
        # notebook if NotebookLM already has one with this exact title.
        same = [nb for nb in await client.notebooks.list() if (nb.title or "").strip() == title.strip()]
        if same:
            nb = same[0]
            url = NOTEBOOK_URL.format(id=nb.id)
            log.info("Found existing notebook %s -> %s, reusing it", title, url)
            on_save(notebook_id=nb.id)
            on_status(notebook=title, notebook_url=url)
            return nb.id
    nb = await client.notebooks.create(title)
    on_save(notebook_id=nb.id, tasks={})  # tasks of a lost notebook are gone too
    url = NOTEBOOK_URL.format(id=nb.id)
    log.info("Notebook created: %s -> %s", title, url)
    on_status(notebook=title, notebook_url=url)
    return nb.id


async def _add_sources(client, nb_id: str, pdfs: list[Path], urls: list[str], on_status) -> None:
    """Add the PDFs and URLs the notebook does not have yet, then wait until all are ready."""
    existing = await client.sources.list(nb_id)
    have_titles = {(s.title or "").lower() for s in existing}
    have_urls = {(s.url or "").rstrip("/") for s in existing}
    ids = [s.id for s in existing if not s.is_error]
    for pdf in pdfs:
        if pdf.name.lower() in have_titles or pdf.stem.lower() in have_titles:
            continue
        try:
            ids.append((await client.sources.add_file(nb_id, pdf)).id)
        except Exception as exc:  # noqa: BLE001 - one bad PDF must not kill the run
            log.warning("Could not add %s: %s", pdf.name, exc)
    for url in urls:
        if url.rstrip("/") in have_urls:
            continue
        try:
            ids.append((await client.sources.add_url(nb_id, url)).id)
        except Exception as exc:  # noqa: BLE001 - a bad news link must not kill the run
            log.warning("Could not add URL %s: %s", url, exc)
    on_status(sources_uploaded=f"{len(ids)}/{len(pdfs) + len(urls)}")
    if not ids:
        raise RuntimeError("No sources could be added to the notebook")
    await client.sources.wait_for_sources(nb_id, ids, timeout=900)


async def _adopt_existing(client, nb_id: str, missing: list[str], tasks: dict[str, str],
                          on_save) -> bool:
    """Give each missing format a video the notebook already has: a finished one of the right
    length first, otherwise one still being generated. Updates `tasks` in place.
    False when the notebook's videos could not be listed."""
    try:
        videos = await client.artifacts.list_video(nb_id)
    except Exception as exc:  # noqa: BLE001 - can't look: generate as before
        log.warning("Could not list the notebook's videos: %s", exc)
        return False
    free = [v for v in videos if v.id not in tasks.values() and not v.is_failed]
    done = [v for v in free if v.is_completed]
    running = [v for v in free if not v.is_completed]
    adopted = False
    for fmt in missing:
        match = next((v for v in done if _fits(fmt, _video_kind(v))), None) or \
            (running[0] if running else None)
        if not match:
            continue
        (done if match in done else running).remove(match)
        tasks[fmt] = match.id
        adopted = True
        log.info("NotebookLM already has a %s video for this report (%s, %s): using it instead "
                 "of generating another", fmt, match.title, match.status_str)
    if adopted:
        on_save(tasks=tasks)
    return True


async def _request_video(client, nb_id: str, fmt: str, tasks: dict[str, str], on_save, **options):
    """Ask NotebookLM for a video, again after RETRY_WAITS when its server or the network fails.

    A failed request may still have started the video, so the notebook is checked before asking
    again: returns None when the video turned up there (it is then in `tasks`). When the
    notebook can't be checked the error is raised, rather than risking a second video.
    """
    from notebooklm.exceptions import NetworkError, ServerError

    for wait in (*RETRY_WAITS, None):
        try:
            return await client.artifacts.generate_video(nb_id, **options)
        except (ServerError, NetworkError) as exc:
            if wait is None:
                raise
            log.warning("Starting the %s video failed (%s): trying again in %d s", fmt, exc, wait)
            await asyncio.sleep(wait)
            if not await _adopt_existing(client, nb_id, [fmt], tasks, on_save):
                raise
            if fmt in tasks:
                return None


async def _match_lengths(client, nb_id: str, waiting: dict[str, str], finals, tasks, on_save
                         ) -> dict[str, str]:
    """Videos taken over while still generating had no known length: now that they are done,
    swap them if the Short ended up under the explainer's name or the other way round."""
    if len(waiting) < 2:
        return waiting
    try:
        kinds = {v.id: _video_kind(v) for v in await client.artifacts.list_video(nb_id)}
    except Exception:  # noqa: BLE001
        return waiting
    fmts = list(waiting)
    ok = [not isinstance(f, BaseException) and f.is_complete for f in finals]
    wrong = [i for i, fmt in enumerate(fmts)
             if ok[i] and kinds.get(waiting[fmt]) and not _fits(fmt, kinds.get(waiting[fmt]))]
    if len(wrong) == 2:
        a, b = (fmts[i] for i in wrong)
        log.info("Swapping %s and %s: their lengths show they were the other way round", a, b)
        waiting[a], waiting[b] = waiting[b], waiting[a]
        tasks[a], tasks[b] = waiting[a], waiting[b]
        on_save(tasks=tasks)
    return waiting


async def _generate(title: str, pdfs: list[Path], urls: list[str], prompt: str, formats: list[str],
                    style: str, language: str, timeout: int, out_dir: Path,
                    profile: str | None, notebook_id: str | None, tasks: dict[str, str],
                    want_facts: bool, on_status, on_save, on_started=lambda fmt: None
                    ) -> VideoResult:
    from notebooklm import NotebookLMClient, VideoFormat, VideoStyle

    kwargs = {"profile": profile} if profile else {}
    tasks = dict(tasks)
    async with NotebookLMClient.from_storage(**kwargs) as client:
        nb_id = await _notebook(client, title, notebook_id, on_save, on_status)
        if nb_id != notebook_id:
            tasks = {}
        result = VideoResult(notebook_id=nb_id)
        todo = [f for f in formats if not (out_dir / f"{f.lower()}.mp4").exists()]
        for fmt in formats:
            if fmt not in todo:
                result.videos[fmt] = out_dir / f"{fmt.lower()}.mp4"
                on_status(**{f"{fmt.lower()}_status": "done"})

        # Videos started by an earlier run: keep the ones that are running or finished.
        for fmt in list(tasks):
            if fmt not in todo:
                continue
            status = await client.artifacts.poll_status(nb_id, tasks[fmt])
            if status.is_complete or status.is_in_progress or status.is_pending:
                log.info("Resuming %s video, task %s (%s)", fmt, tasks[fmt], status.status)
            else:
                log.info("Earlier %s video task %s is %s - starting it again", fmt, tasks[fmt],
                         status.status)
                del tasks[fmt]

        # Videos already in the notebook that this run doesn't know about (made by an earlier
        # run whose task ID was lost, or by hand): use them instead of generating new ones.
        if [f for f in todo if f not in tasks]:
            await _adopt_existing(client, nb_id, [f for f in todo if f not in tasks], tasks,
                                  on_save)

        if [f for f in todo if f not in tasks] or want_facts:
            await _add_sources(client, nb_id, pdfs, urls, on_status)
        if want_facts:
            try:
                result.facts = (await client.chat.ask(nb_id, FACTS_PROMPT)).answer
            except Exception as exc:  # noqa: BLE001
                log.warning("Facts extraction failed: %s", exc)

        # One format failing (e.g. Short quota) must not lose the other video.
        for fmt in todo:
            if fmt in tasks:
                continue
            col = f"{fmt.lower()}_status"
            try:
                status = await _request_video(
                    client, nb_id, fmt, tasks, on_save, instructions=prompt,
                    video_format=VideoFormat[fmt], video_style=VideoStyle[style],
                    language=language)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{fmt} video could not be started: {exc}")
                on_status(**{col: f"failed: {exc}"})
                continue
            if status is None:  # the request failed but the video was started
                on_started(fmt)
                on_status(**{col: "generating"})
                continue
            if status.is_failed or status.is_rate_limited:
                result.errors.append(
                    f"NotebookLM refused {fmt} generation (quota/rate limit?): {status.error}")
                on_status(**{col: f"refused: {status.error}"})
                continue
            tasks[fmt] = status.task_id
            on_save(tasks=tasks)  # saved before waiting, so a crash resumes this video
            on_started(fmt)
            on_status(**{col: "generating"})
            log.info("Started %s video, task %s", fmt, status.task_id)

        waiting = {fmt: tid for fmt, tid in tasks.items() if fmt in todo}
        finals = await asyncio.gather(*(
            client.artifacts.wait_for_completion(nb_id, tid, timeout=timeout)
            for tid in waiting.values()), return_exceptions=True)
        waiting = await _match_lengths(client, nb_id, waiting, finals, tasks, on_save)
        for (fmt, tid), final in zip(waiting.items(), finals):
            col = f"{fmt.lower()}_status"
            if isinstance(final, BaseException) or not final.is_complete:
                err = final if isinstance(final, BaseException) else final.error
                result.errors.append(f"{fmt} video generation did not complete: {err}")
                # The task ID stays saved: next run resumes it if it is still running,
                # or starts the video again if NotebookLM reports it failed.
                on_status(**{col: f"failed: {err}"})
                continue
            path = out_dir / f"{fmt.lower()}.mp4"
            await client.artifacts.download_video(nb_id, str(path), artifact_id=tid)
            result.videos[fmt] = path
            on_status(**{col: "done"})
            log.info("Downloaded %s -> %s", fmt, path)
        for err in result.errors:
            log.error(err)
        return result


@dataclass
class Usage:
    used_percent: float          # five-hour window: the one a day's videos run into
    weekly_used_percent: float
    resets_at: dt.datetime       # local time the five-hour window resets
    video_cost_percent: float    # NotebookLM's estimate for the formats asked for
    sufficient: bool             # NotebookLM says it has quota for each of them


async def _usage(profile: str | None, formats: list[str]) -> Usage:
    from notebooklm import NotebookLMClient
    from notebooklm.types import UsageActionKind, UsageWindowKind

    kinds = {"EXPLAINER": UsageActionKind.VIDEO_OVERVIEW, "BRIEF": UsageActionKind.VIDEO_OVERVIEW,
             "SHORT": UsageActionKind.SHORTS_VIDEO}
    kwargs = {"profile": profile} if profile else {}
    async with NotebookLMClient.from_storage(**kwargs) as client:
        summary = await client.settings.get_usage()
    if not summary.available:
        raise RuntimeError(f"NotebookLM usage meter not available ({summary.status})")
    windows = {w.kind: w for w in summary.windows}
    actions = {a.kind: a for a in summary.actions}
    wanted = [actions[kinds[f]] for f in formats if kinds.get(f) in actions]
    five = windows[UsageWindowKind.FIVE_HOUR]
    return Usage(used_percent=five.used_percent,
                 weekly_used_percent=windows[UsageWindowKind.WEEKLY].used_percent,
                 resets_at=five.resets_at.astimezone().replace(tzinfo=None),
                 video_cost_percent=sum(a.estimated_cost_percent or 0 for a in wanted),
                 sufficient=all(a.has_sufficient_quota for a in wanted))


def get_usage(vcfg, formats: list[str] | None = None) -> Usage:
    """Current NotebookLM usage (the meter `notebooklm usage` shows)."""
    return asyncio.run(_usage(vcfg.get("notebooklm_profile"), list(formats or vcfg.formats)))


def generate_videos(title, pdfs, urls, prompt, vcfg, out_dir: Path, formats: list[str] | None = None,
                    notebook_id: str | None = None, tasks: dict[str, str] | None = None,
                    want_facts: bool = True, on_status=lambda **fields: None,
                    on_save=lambda **ids: None, on_started=lambda fmt: None) -> VideoResult:
    """Make the `formats` videos (default: video.formats) as out_dir/<format>.mp4.

    `on_status(**fields)` gets report_status columns as each step finishes.
    `on_save(notebook_id=..., tasks={format: task_id})` gets the IDs needed to resume.
    `on_started(format)` is called when NotebookLM starts a new video (not for one reused).
    """
    return asyncio.run(_generate(
        title, [p for p in pdfs if p.exists()], urls, prompt, list(formats or vcfg.formats),
        vcfg.get("style", "AUTO_SELECT"),
        vcfg.get("language", "en"), int(vcfg.get("timeout_seconds", 3600)), out_dir,
        vcfg.get("notebooklm_profile"), notebook_id, tasks or {}, want_facts, on_status, on_save,
        on_started))


def is_signed_out(exc: BaseException) -> bool:
    """True when NotebookLM refused because the saved sign-in expired (not quota, not network)."""
    from notebooklm.exceptions import AuthError

    while exc is not None:
        if isinstance(exc, AuthError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def login(vcfg, timeout: int | None = None) -> bool:
    """Run `notebooklm login`: it opens a browser window, waits up to `timeout` seconds for the
    Google sign-in and saves it. True if it says it saved one."""
    import shutil
    import subprocess
    import sys

    exe = Path(sys.executable).with_name("notebooklm.exe" if sys.platform == "win32" else "notebooklm")
    cmd = [str(exe) if exe.exists() else (shutil.which("notebooklm") or "notebooklm")]
    if vcfg.get("notebooklm_profile"):
        cmd += ["--profile", vcfg.get("notebooklm_profile")]
    timeout = int(timeout or vcfg.get("login_timeout_seconds", 300))
    cmd += ["login", "--browser-timeout", str(timeout)]
    log.warning("NotebookLM is signed out: running `%s`. Sign in to the Google account in the "
                "browser window that opens (%d min).", " ".join(cmd[1:]), timeout // 60)
    try:
        done = subprocess.run(cmd, timeout=timeout + 60, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("notebooklm login did not finish: %s", exc)
        return False
    out = " ".join((done.stdout + " " + done.stderr).split())
    if done.returncode != 0:
        log.error("notebooklm login failed (exit %s): %s", done.returncode, out[-400:])
        return False
    log.info("notebooklm login finished: %s", out[-200:])
    return True


def ensure_signed_in(vcfg, allow_login: bool = True) -> str | None:
    """None if NotebookLM accepts the saved sign-in (after `notebooklm login` if it had
    expired and allow_login); otherwise why not. Other errors (network, usage meter) are not
    sign-in problems: they return None and the caller carries on as before."""
    try:
        get_usage(vcfg)
        return None
    except Exception as exc:  # noqa: BLE001
        if not is_signed_out(exc):
            return None
    if not allow_login or not vcfg.get("login_when_signed_out", True):
        return "NotebookLM is signed out: run notebooklm login"
    if login(vcfg):
        try:
            get_usage(vcfg)
            log.info("NotebookLM sign-in restored")
            return None
        except Exception as exc:  # noqa: BLE001
            if not is_signed_out(exc):
                return None
    return "NotebookLM is signed out and nobody signed in: run notebooklm login"
