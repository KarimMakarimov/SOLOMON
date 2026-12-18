"""Search providers (roadmap 6.3, ADR-004).

A provider turns a query into a ranked list of :class:`SearchHit`. Providers are
replaceable: the active one is chosen by ``SOLOMON_SEARCH_PROVIDER`` and built
by :func:`build_provider`. Every provider fetches through :class:`SafeFetcher`
so the SSRF rules apply to search back ends too.

Providers:

- ``wikipedia``: the official MediaWiki search API. No key, public. It gives
  encyclopaedic, frequently updated pages, with the time of the last edit.
- ``searxng``: a SearXNG instance the user runs (``SOLOMON_SEARXNG_URL``),
  a metasearch engine for the general web. It is the only address that may be
  on the local machine: exactly that origin is allowed, nothing else.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from typing import Protocol
from urllib.parse import urlencode, urlsplit

from internet.safe_fetch import FetchLimits, FetchRefused, SafeFetcher, check_url, is_public_address

MAX_RESULTS = 10


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str
    provider: str
    # Roadmap 6.2: dates are kept apart by meaning. Search back ends report at
    # most a publication or a last-updated time, never an event date.
    published: str | None = None
    updated: str | None = None

    def as_dict(self) -> dict:
        return {key: value for key, value in asdict(self).items() if value is not None}


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, max_results: int = 5) -> list[SearchHit]: ...


def _clean_query(query: str) -> str:
    query = " ".join(str(query).split())
    if not query:
        raise FetchRefused("BAD_QUERY", "The search query is empty.")
    return query[:300]


def _strip_markup(text: str) -> str:
    from lxml import html as lxml_html

    if not text or "<" not in text:
        return " ".join((text or "").split())
    try:
        return " ".join(lxml_html.fromstring(f"<div>{text}</div>").text_content().split())
    except Exception:  # noqa: BLE001 — a snippet that is not markup stays as text
        return " ".join(text.split())


QUESTION_WORDS = {"what", "which", "who", "whom", "whose", "when", "where", "why", "how", "is", "are", "was",
                  "were", "the", "a", "an", "of", "in", "on", "for", "to", "do", "does", "did", "tell", "me",
                  "please", "find", "current", "currently", "latest", "today", "now", "this", "year", "about",
                  "and", "or", "can", "you", "it", "its", "there", "many", "much"}


def keywords(query: str) -> str:
    """A full-text engine matches words, not questions: drop question and filler words (keep the rest)."""

    words = [w for w in re.findall(r"[\w.+#-]+", query) if w.lower() not in QUESTION_WORDS]
    return " ".join(words) if words else query


class WikipediaSearch:
    name = "wikipedia"

    def __init__(self, fetcher: SafeFetcher, language: str = "en") -> None:
        if not language.isalpha() or len(language) > 12:
            raise ValueError("Wikipedia language must be a code such as en or ru.")
        self.fetcher = fetcher
        self.base = f"https://{language.lower()}.wikipedia.org"

    def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        hits = self._search(self.base, query, max_results)
        if not hits and self.base == "https://en.wikipedia.org" and re.search(r"[а-яё]", query, re.I):
            hits = self._search("https://ru.wikipedia.org", query, max_results)  # a Russian query, no English match
        return hits

    def _search(self, base: str, query: str, max_results: int) -> list[SearchHit]:
        params = {"action": "query", "list": "search", "srsearch": keywords(_clean_query(query)), "format": "json",
                  "srlimit": max(1, min(max_results, MAX_RESULTS)), "srprop": "snippet|timestamp", "utf8": 1}
        page = self.fetcher.fetch(f"{base}/w/api.php?{urlencode(params)}")
        try:
            items = json.loads(page.text)["query"]["search"]
        except (ValueError, KeyError, TypeError):
            raise FetchRefused("BAD_RESPONSE", "Wikipedia returned an unexpected answer.") from None
        hits = []
        for item in items:
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            slug = title.replace(" ", "_")
            hits.append(SearchHit(title=title, url=f"{base}/wiki/{_quote_path(slug)}",
                                  snippet=_strip_markup(str(item.get("snippet", "")))[:300], provider=self.name,
                                  updated=item.get("timestamp")))  # time of the last edit, not publication
        return hits


class SearxngSearch:
    name = "searxng"

    def __init__(self, base_url: str, limits: FetchLimits = FetchLimits(), *, resolver=None) -> None:
        parts = urlsplit(base_url.rstrip("/"))
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("SOLOMON_SEARXNG_URL must be an http(s) address without credentials.")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        self.base = f"{parts.scheme}://{parts.netloc}{parts.path}"
        self.origin = (parts.hostname.lower(), port)
        # Only the configured instance may be private; every result page is still fetched with the public-only rule.
        kwargs = {"resolver": resolver} if resolver else {}
        self.fetcher = SafeFetcher(FetchLimits(limits.max_bytes, limits.connect_timeout_s, limits.total_timeout_s,
                                               0, tuple(sorted({*limits.ports, port}))),
                                   address_allowed=self._instance_address, **kwargs)

    def _instance_address(self, address: str) -> bool:
        return is_public_address(address) or _is_local(address)

    def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        url = f"{self.base}/search?{urlencode({'q': _clean_query(query), 'format': 'json'})}"
        target = check_url(url, self.fetcher.limits)
        if (target.host, target.port) != self.origin:
            raise FetchRefused("BLOCKED_ADDRESS", "Only the configured SearXNG instance may be asked.")
        page = self.fetcher.fetch(url)
        try:
            items = json.loads(page.text)["results"]
        except (ValueError, KeyError, TypeError):
            raise FetchRefused("BAD_RESPONSE", "SearXNG returned an unexpected answer (is JSON output enabled?).") from None
        hits = []
        for item in items[: max(1, min(max_results, MAX_RESULTS))]:
            link = str(item.get("url", ""))
            try:
                check_url(link)
            except FetchRefused:
                continue  # a result that could never be read is not offered
            hits.append(SearchHit(title=_strip_markup(str(item.get("title", "")))[:200] or link, url=link,
                                  snippet=_strip_markup(str(item.get("content", "")))[:300], provider=self.name,
                                  published=item.get("publishedDate") or None))
        return hits


def _is_local(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _quote_path(text: str) -> str:
    from urllib.parse import quote

    return quote(text, safe="_()-.,'!:")


PROVIDERS = ("wikipedia", "searxng")


def build_provider(name: str, fetcher: SafeFetcher, *, searxng_url: str = "", language: str = "en") -> SearchProvider:
    if name == "wikipedia":
        return WikipediaSearch(fetcher, language)
    if name == "searxng":
        if not searxng_url:
            raise ValueError("SOLOMON_SEARCH_PROVIDER=searxng needs SOLOMON_SEARXNG_URL.")
        return SearxngSearch(searxng_url, fetcher.limits)
    raise ValueError(f"Unknown search provider {name!r}; known: {', '.join(PROVIDERS)}.")
