"""Default page fetcher: headless Chromium via Playwright (ARCHITECTURE.md §3.3).

Never logs in, solves CAPTCHAs or bypasses paywalls; robots.txt is checked first.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from playwright.sync_api import Browser, Error as PlaywrightError, sync_playwright

from ..config import CrawlConfig
from .extract import html_to_text, pick_subpages
from .robots import RobotsCache


@dataclass
class FetchedPage:
    url: str
    final_url: str
    text: str


@dataclass
class FetchOutcome:
    pages: list[FetchedPage]
    status: str  # ok | skipped_access_restricted | skipped_unreachable
    note: str = ""


class PlaywrightFetcher:
    def __init__(self, cfg: CrawlConfig):
        self.cfg = cfg
        self.robots = RobotsCache(cfg.user_agent)
        self._pw = None
        self._browser: Browser | None = None

    def __enter__(self):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        return self

    def __exit__(self, *exc):
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def _get(self, page, url: str) -> tuple[str, str, list[tuple[str, str]]]:
        last: Exception | None = None
        for attempt in range(2):  # spec §18.1: website timeout -> retry, then skip
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=self.cfg.page_timeout_ms)
                if resp is not None and resp.status >= 400:
                    raise PlaywrightError(f"HTTP {resp.status}")
                page.wait_for_timeout(1000)  # let client-side content render
                html = page.content()
                links = page.eval_on_selector_all(
                    "a[href]", "els => els.map(e => [e.getAttribute('href'), (e.innerText || '').slice(0, 80)])"
                )
                return page.url, html, [(h, t) for h, t in links if h]
            except PlaywrightError as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise last  # type: ignore[misc]

    def fetch_company(self, url: str) -> FetchOutcome:
        if not self.robots.allowed(url):
            return FetchOutcome([], "skipped_access_restricted", "robots.txt disallows home page")
        assert self._browser is not None
        context = self._browser.new_context(user_agent=self.cfg.user_agent)
        page = context.new_page()
        pages: list[FetchedPage] = []
        try:
            try:
                final_url, html, links = self._get(page, url)
            except PlaywrightError as e:
                return FetchOutcome([], "skipped_unreachable", str(e)[:200])
            pages.append(FetchedPage(url, final_url, html_to_text(html, self.cfg.max_chars_per_page)))
            for sub in pick_subpages(final_url, links, self.cfg.max_pages_per_company - 1):
                if not self.robots.allowed(sub):
                    continue
                time.sleep(self.cfg.per_domain_delay_s)
                try:
                    f_url, f_html, _ = self._get(page, sub)
                except PlaywrightError:
                    continue
                pages.append(FetchedPage(sub, f_url, html_to_text(f_html, self.cfg.max_chars_per_page)))
        finally:
            context.close()
        pages = [p for p in pages if p.text.strip()]
        if not pages:
            return FetchOutcome([], "skipped_unreachable", "no extractable text")
        return FetchOutcome(pages, "ok")
