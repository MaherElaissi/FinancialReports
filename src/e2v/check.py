"""`python -m e2v.pipeline check`: can the job reach NotebookLM, Gemini and YouTube?

Each check makes one small real request with the same credentials the job uses, so a
signed-out NotebookLM, an exhausted Gemini quota or an expired YouTube token shows up here
instead of halfway through a run. Nothing is created or uploaded.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable
from pathlib import Path

from . import llm, youtube

log = logging.getLogger(__name__)


def check_notebooklm(cfg) -> str:
    """Signed in (runs `notebooklm login` if the sign-in expired), and the usage meter answers."""
    from .videogen_notebooklm import ensure_signed_in, get_usage

    reason = ensure_signed_in(cfg.video)
    if reason:
        raise RuntimeError(reason)
    u = get_usage(cfg.video)
    room = "enough for a report" if u.used_percent < float(cfg.video.get("max_usage_percent", 30)) \
        else "a report waits for the reset"
    return (f"signed in; five-hour usage {u.used_percent:.0f}% (resets {u.resets_at:%a %H:%M}), "
            f"weekly {u.weekly_used_percent:.0f}%: {room}")


def check_gemini(cfg) -> str:
    """API key valid and quota left for a Google Search grounded request (news links)."""
    from google.genai import types

    client = llm._client()
    try:
        resp = client.models.generate_content(
            model=cfg.llm.model,
            contents="What is the TSX ticker symbol of Royal Bank of Canada? Answer with the ticker only.",
            config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
        )
    except Exception as grounded_exc:
        # Tell "bad key / no quota at all" apart from "only search grounding is out of quota".
        try:
            client.models.generate_content(model=cfg.llm.model, contents="Reply with OK.")
        except Exception:
            raise RuntimeError(_api_error(grounded_exc)) from None
        raise RuntimeError("the key works without search, but the search-grounded request "
                           f"failed (news links, IR discovery): {_api_error(grounded_exc)}") from None
    answer = (resp.text or "").strip().splitlines()[0][:40] if resp.text else "(empty answer)"
    return f"model {cfg.llm.model} with search grounding answered: {answer}"


def _api_error(exc: Exception) -> str:
    """google-genai errors carry code / status / message; show those, not the raw JSON."""
    code, status, message = (getattr(exc, k, None) for k in ("code", "status", "message"))
    if not message:
        return str(exc)
    hint = " (quota used up: add billing or wait for the limit to reset)" if code == 429 else ""
    return f"{code} {status}{hint}: {' '.join(str(message).split())}"


def check_youtube(cfg) -> str:
    """Token valid (refreshed if needed) and it is for youtube.channel_name."""
    svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets), cfg.path(cfg.youtube.token_file))
    cid, title = youtube.channel(svc)
    expected = (cfg.youtube.get("channel_name") or "").strip()
    if expected and title.strip().casefold() != expected.casefold():
        raise RuntimeError(f"token is for channel '{title}', not '{expected}': "
                           f"run python -m e2v.pipeline auth-youtube")
    return f"channel '{title}' ({cid})"


CHECKS: list[tuple[str, Callable, str]] = [
    ("NotebookLM", check_notebooklm, "notebooklm login, then notebooklm auth check --test"),
    ("Gemini", check_gemini, "check GEMINI_API_KEY in .env and the key's quota at "
                             "https://aistudio.google.com"),
    ("YouTube", check_youtube, "python -m e2v.pipeline auth-youtube"),
]


def results_file(cfg) -> Path:
    """Where the latest results are kept for the dashboard: data/checks.json."""
    return cfg.path(cfg.storage.state_db).parent / "checks.json"


def check_all(cfg, only: list[str] | None = None) -> list[dict]:
    """Run the checks: one {name, ok, detail, fix} per service. Saves them for the dashboard."""
    out = []
    for name, fn, fix in CHECKS:
        if only and name.lower() not in only:
            continue
        try:
            out.append({"name": name, "ok": True, "detail": fn(cfg), "fix": ""})
        except Exception as exc:  # noqa: BLE001 - report every failure, keep checking the others
            log.debug("%s check failed", name, exc_info=True)
            msg = " ".join(str(exc).split())[:300] or type(exc).__name__
            out.append({"name": name, "ok": False, "detail": msg, "fix": fix})
    save_results(cfg, out)
    return out


def save_results(cfg, results: list[dict]) -> None:
    """Merge into data/checks.json, so `check youtube` keeps the others' last results."""
    path = results_file(cfg)
    now = dt.datetime.now().isoformat(timespec="seconds")
    saved = load_results(cfg)
    for r in results:
        saved[r["name"]] = {**r, "at": now}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(saved, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("Could not save the check results: %s", exc)


def load_results(cfg) -> dict[str, dict]:
    """Last saved result per service name ({} if never checked)."""
    try:
        return json.loads(results_file(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def run_checks(cfg, only: list[str] | None = None) -> int:
    """Print one line per service; return 0 if all passed, 1 otherwise."""
    results = check_all(cfg, only)
    for r in results:
        if r["ok"]:
            print(f"OK    {r['name']:10} {r['detail']}")
        else:
            print(f"FAIL  {r['name']:10} {r['detail']}\n      fix: {r['fix']}")
    from . import dashboard

    dashboard.write(cfg)
    return 0 if all(r["ok"] for r in results) else 1
