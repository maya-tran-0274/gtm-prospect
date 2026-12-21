"""robots.txt compliance (spec: respect public website access restrictions)."""

from __future__ import annotations

from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx


class RobotsCache:
    def __init__(self, user_agent: str):
        self.user_agent = user_agent
        self._parsers: dict[str, RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        parts = urlparse(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._parsers:
            self._parsers[origin] = self._load(origin)
        parser = self._parsers[origin]
        return True if parser is None else parser.can_fetch(self.user_agent, url)

    def _load(self, origin: str) -> RobotFileParser | None:
        try:
            r = httpx.get(
                f"{origin}/robots.txt", timeout=10, follow_redirects=True, headers={"User-Agent": self.user_agent}
            )
        except httpx.HTTPError:
            return None  # unreachable robots.txt: treat as no restrictions
        if r.status_code in (401, 403):
            rp = RobotFileParser()
            rp.disallow_all = True
            return rp
        if r.status_code >= 400:
            return None
        rp = RobotFileParser()
        rp.parse(r.text.splitlines())
        return rp
