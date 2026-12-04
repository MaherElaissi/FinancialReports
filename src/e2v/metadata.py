"""YouTube title / description / tags."""
from __future__ import annotations

import logging
import re

from . import llm
from .calendar_te import EarningsEvent

log = logging.getLogger(__name__)

PROMPT = """You write YouTube metadata for a finance channel covering Canadian (TSX) earnings.
Video type: {kind} ({kind_hint}).
Company: {company} (TSX: {ticker}), fiscal {fiscal}, results released {date}.
Calendar data: EPS actual {eps} vs consensus {eps_c} (prev {eps_p}); revenue actual {rev} vs consensus {rev_c} (prev {rev_p}).
Key facts extracted from the filings:
{facts}

Return JSON: {{"title": str, "description": str, "tags": [str]}}
Rules:
- title <= 90 characters, factual, include company name and ticker, may include the headline number. No clickbait, no emojis, no < or > characters.
- description: 3-6 short paragraphs: what was reported, key numbers, segment/outlook highlights, why it matters. Plain text, no < or > characters, no invented numbers.
- tags: 8-15 relevant tags.
{short_rule}"""


def _sanitize(s: str, limit: int) -> str:
    s = re.sub(r"[<>]", "", s).strip()
    return s[:limit]


def _fallback(event: EarningsEvent, kind: str) -> dict:
    title = f"{event.name} ({event.ticker}) {event.fiscal or ''} Earnings Results Explained".replace("  ", " ")
    if kind == "short":
        title = f"{event.name} {event.fiscal or ''} earnings in 60 seconds #Shorts".replace("  ", " ")
    desc = (f"{event.name} (TSX: {event.ticker}) reported {event.fiscal or 'quarterly'} results on "
            f"{event.date:%B %d, %Y}. EPS: {event.eps_actual or 'n/a'} vs consensus "
            f"{event.eps_consensus or 'n/a'}. Revenue: {event.revenue_actual or 'n/a'} vs consensus "
            f"{event.revenue_consensus or 'n/a'}.")
    return {"title": title, "description": desc, "tags": []}


def build_metadata(event: EarningsEvent, facts: str, kind: str, cfg, sources: list[str]) -> dict:
    ycfg = cfg.youtube
    try:
        meta = llm.generate_json(cfg.llm.model, PROMPT.format(
            kind=kind, kind_hint="vertical YouTube Short, under 60-180s" if kind == "short"
            else "full explainer video",
            company=event.name, ticker=event.ticker, fiscal=event.fiscal, date=event.date,
            eps=event.eps_actual, eps_c=event.eps_consensus, eps_p=event.eps_previous,
            rev=event.revenue_actual, rev_c=event.revenue_consensus, rev_p=event.revenue_previous,
            facts=facts or "(not available)",
            short_rule="- end the title with #Shorts" if kind == "short" else ""))
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM metadata failed, using template: %s", exc)
        meta = _fallback(event, kind)

    title = _sanitize(meta.get("title", ""), 100) or _fallback(event, kind)["title"]
    if kind == "short" and "#shorts" not in title.lower():
        title = _sanitize(title[:91] + " #Shorts", 100)

    src_lines = "\n".join(f"- {s}" for s in sources[:8])
    hashtags = f"#{event.ticker} #TSX #earnings" + (" #Shorts" if kind == "short" else "")
    description = "\n\n".join(filter(None, [
        _sanitize(meta.get("description", ""), 3500),
        f"Sources:\n{src_lines}" if src_lines else "",
        _sanitize(ycfg.get("disclaimer", ""), 600),
        hashtags,
    ]))[:4900]

    tags, total = [], 0
    for t in list(meta.get("tags", [])) + [event.name, event.ticker] + list(ycfg.get("default_tags", [])):
        t = _sanitize(str(t), 60)
        if t and t.lower() not in {x.lower() for x in tags} and total + len(t) + 2 < 480:
            tags.append(t)
            total += len(t) + 2
    return {"title": title, "description": description, "tags": tags}
