"""Thin Gemini wrapper: grounded web search + JSON generation."""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlparse

import requests

from .config import env

log = logging.getLogger(__name__)
_URL_RE = re.compile(r"https?://[^\s\)\]\"'<>]+")


_CLIENT = None


def _client():
    """One shared client: a temporary `genai.Client()` is closed when garbage-collected,
    which can happen mid-call ("Cannot send a request, as the client has been closed")."""
    global _CLIENT
    if _CLIENT is None:
        from google import genai  # lazy import

        key = env("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set (.env)")
        _CLIENT = genai.Client(api_key=key)
    return _CLIENT


def _resolve(url: str) -> str:
    """Grounding returns vertexaisearch redirect URLs; follow them to the real page."""
    try:
        r = requests.get(url, allow_redirects=True, timeout=15, stream=True,
                         headers={"User-Agent": "Mozilla/5.0"})
        r.close()
        return r.url
    except requests.RequestException:
        return url


def grounded_search(model: str, question: str) -> tuple[str, list[str]]:
    """Ask Gemini with Google Search grounding. Returns (answer_text, source_urls)."""
    from google.genai import types

    resp = _client().models.generate_content(
        model=model,
        contents=question,
        config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
    )
    urls: list[str] = []
    try:
        for chunk in resp.candidates[0].grounding_metadata.grounding_chunks or []:
            if chunk.web and chunk.web.uri:
                urls.append(_resolve(chunk.web.uri))
    except (AttributeError, IndexError, TypeError):
        pass
    return resp.text or "", urls


def find_news_links(model: str, company: str, ticker: str, fiscal: str, date: str,
                    n: int, exclude_domains: list[str]) -> list[str]:
    q = (f"Find recent news articles and analyst commentary about {company} (TSX: {ticker}) "
         f"{fiscal} earnings results released on {date}. Prefer reputable financial news sites "
         f"that are free to read. List the article URLs.")
    text, urls = grounded_search(model, q)
    urls += _URL_RE.findall(text)
    out: list[str] = []
    for u in urls:
        host = urlparse(u).netloc.lower()
        if not host or any(host.endswith(d) for d in exclude_domains):
            continue
        if "vertexaisearch" in host or u in out:
            continue
        out.append(u)
        if len(out) >= n:
            break
    return out


def discover_ir_page(model: str, company: str, ticker: str) -> str | None:
    q = (f"What is the official URL of the investor relations page of {company} "
         f"(TSX: {ticker}) that lists its quarterly results documents (press release, "
         f"report to shareholders, MD&A, financial statements, supplementary PDFs)? "
         f"Answer with the single URL only.")
    text, urls = grounded_search(model, q)
    found = _URL_RE.findall(text) + urls
    return found[0].rstrip(".,") if found else None


def generate_json(model: str, prompt: str) -> dict:
    from google.genai import types

    resp = _client().models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.7),
    )
    return json.loads(resp.text)
