"""Web requests that never reach sites whose terms forbid automated access."""
from __future__ import annotations

from urllib.parse import urlparse

import requests

# SEDAR+'s terms of use forbid robots, scraping and automated searches, and it answers 403.
OFF_LIMITS = ("sedarplus.ca", "sedarplus.com", "sedar.com")


class OffLimits(requests.RequestException):
    """A request, or a redirect, to a site in OFF_LIMITS: not sent."""

    def __init__(self, url: str):
        super().__init__(f"not requested, the site forbids automated access: {url}")
        self.url = url


def off_limits(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in OFF_LIMITS)


class _Session(requests.Session):
    def get_adapter(self, url, *args, **kwargs):  # called for each redirect too
        if off_limits(url):
            raise OffLimits(url)
        return super().get_adapter(url, *args, **kwargs)


def get(url: str, **kwargs) -> requests.Response:
    with _Session() as s:
        return s.get(url, **kwargs)


def head(url: str, **kwargs) -> requests.Response:
    with _Session() as s:
        return s.head(url, **kwargs)
