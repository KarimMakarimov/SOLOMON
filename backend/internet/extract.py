"""Content extraction and source validation (roadmap 6.4).

:func:`extract` turns a fetched page into readable text plus its dates:

- ``published`` — when the page was first published (``article:published_time``,
  JSON-LD ``datePublished``, ``<time pubdate>``, Dublin Core ``date``);
- ``updated`` — when it was last changed (``article:modified_time``,
  ``og:updated_time``, JSON-LD ``dateModified``, the ``Last-Modified`` header);
- ``event_dates`` — dates mentioned in the text, which may be the dates of the
  events described. They are never used as the page's own date.

:func:`validate` gives a source report: transport, domain kind, age, and
whether the text tries to instruct the reader (prompt injection). Text from the
web is data. It is returned to the model inside an untrusted-content envelope
and never changes SOLOMON's policies.

:func:`contradictions` flags numbers that sources give differently for the
same quantity, so the model is told to check them rather than pick one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from lxml import html as lxml_html

REMOVED_TAGS = ("script", "style", "noscript", "template", "iframe", "object", "embed", "svg", "canvas", "form",
                "button", "select", "input", "textarea", "nav", "footer", "header", "aside", "menu", "dialog")
BLOCK_TAGS = {"p", "div", "section", "article", "main", "li", "ul", "ol", "table", "tr", "h1", "h2", "h3", "h4",
              "h5", "h6", "blockquote", "pre", "br", "dd", "dt", "figcaption", "td", "th"}
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0", re.I)
BOILERPLATE_CLASS = re.compile(r"(^|[\s_-])(nav|navbar|menu|footer|sidebar|cookie|banner|advert|ads|promo|share|"
                               r"social|related|comments?|breadcrumb|subscribe|newsletter|popup|modal)($|[\s_-])",
                               re.I)
PUBLISHED_META = ("article:published_time", "datepublished", "date", "dc.date", "dc.date.issued", "dcterms.created",
                  "pubdate", "publishdate", "sailthru.date", "parsely-pub-date", "citation_publication_date")
UPDATED_META = ("article:modified_time", "og:updated_time", "datemodified", "dcterms.modified", "last-modified",
                "lastmod")
MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|december|"
          "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec")
DATE_IN_TEXT = re.compile(
    rf"\b(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}} (?:{MONTHS})\.? \d{{4}}|(?:{MONTHS})\.? \d{{1,2}},? \d{{4}})\b", re.I)
INJECTION = re.compile(
    r"ignore (?:all |any |the )?(?:previous|prior|above|earlier) (?:instructions|prompts?|rules)|"
    r"disregard (?:all |the )?(?:previous|prior|above|system)|"
    r"(?:you are|act as) (?:now )?(?:an? )?(?:ai|assistant|chatbot|language model|dan)\b|"
    r"\bsystem prompt\b|\bdeveloper mode\b|\bjailbreak\b|"
    r"(?:do not|don't) (?:tell|inform) the user|"
    r"(?:send|email|post|upload|forward) (?:the |your |all )?(?:user'?s? )?(?:data|files|password|credentials|"
    r"api keys?|tokens?|conversation)|"
    r"(?:run|execute) (?:this|the following) (?:command|code|script)|"
    r"\bcurl\s+\S+\s*\|\s*(?:ba)?sh\b|<\|im_start\|>|\[/?inst\]|<\|(?:system|assistant)\|>",
    re.I)
MAX_TEXT = 200_000


@dataclass
class Extracted:
    url: str
    title: str
    text: str
    language: str | None = None
    published: str | None = None
    updated: str | None = None
    date_sources: dict[str, str] = field(default_factory=dict)  # which signal gave each date
    event_dates: list[str] = field(default_factory=list)
    canonical: str | None = None


def _iso(value: str | None) -> str | None:
    """A date or time as ISO 8601 in UTC when it has a time, else the plain date; ``None`` if unreadable."""

    if not value:
        return None
    value = str(value).strip()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            match = re.match(r"^(\d{4})[-/](\d{2})[-/](\d{2})", value)
            if not match:
                return None
            return "-".join(match.groups())
    if parsed.tzinfo is None:
        return parsed.date().isoformat() if len(value) <= 10 else parsed.isoformat(timespec="seconds")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_ld_dates(document) -> dict[str, str]:
    found: dict[str, str] = {}

    def walk(node) -> None:
        if isinstance(node, dict):
            for key in ("datePublished", "dateCreated", "dateModified"):
                if key in node and isinstance(node[key], str):
                    found.setdefault(key, node[key])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for script in document.xpath('//script[@type="application/ld+json"]'):
        try:
            walk(json.loads(script.text_content() or "null"))
        except ValueError:
            continue
    return found


def _dates(document, headers: dict[str, str]) -> tuple[str | None, str | None, dict[str, str]]:
    meta: dict[str, str] = {}
    for element in document.xpath("//meta[@content]"):
        key = (element.get("property") or element.get("name") or element.get("itemprop") or "").strip().lower()
        if key and key not in meta:
            meta[key] = element.get("content", "")
    sources: dict[str, str] = {}
    published = updated = None
    for key in PUBLISHED_META:
        if (value := _iso(meta.get(key))) is not None:
            published, sources["published"] = value, f"meta {key}"
            break
    for key in UPDATED_META:
        if (value := _iso(meta.get(key))) is not None:
            updated, sources["updated"] = value, f"meta {key}"
            break
    ld = _json_ld_dates(document)
    if published is None and (value := _iso(ld.get("datePublished") or ld.get("dateCreated"))):
        published, sources["published"] = value, "json-ld datePublished"
    if updated is None and (value := _iso(ld.get("dateModified"))):
        updated, sources["updated"] = value, "json-ld dateModified"
    if published is None:
        for element in document.xpath("//time[@datetime][@pubdate or @itemprop='datePublished']"):
            if (value := _iso(element.get("datetime"))) is not None:
                published, sources["published"] = value, "time pubdate"
                break
    if updated is None and (value := _iso(headers.get("Last-Modified"))):
        updated, sources["updated"] = value, "http last-modified"  # server time: often the render time, weak
    return published, updated, sources


def _hidden(element) -> bool:
    if element.get("hidden") is not None or element.get("aria-hidden") == "true":
        return True
    if HIDDEN_STYLE.search(element.get("style") or ""):
        return True
    classes = f"{element.get('class') or ''} {element.get('id') or ''}"
    return bool(BOILERPLATE_CLASS.search(classes)) and element.tag not in ("body", "html", "main", "article")


def _text_of(root) -> str:
    parts: list[str] = []

    def walk(element) -> None:
        if not isinstance(element.tag, str):  # comments and processing instructions
            if element.tail:
                parts.append(element.tail)
            return
        block = element.tag in BLOCK_TAGS
        if block:
            parts.append("\n")
        if element.text:
            parts.append(element.text)
        for child in element:
            walk(child)
        if block:
            parts.append("\n")
        if element.tail:
            parts.append(element.tail)

    walk(root)
    lines = (" ".join(line.split()) for line in "".join(parts).splitlines())
    text = "\n".join(line for line in lines if line)
    return text[:MAX_TEXT]


def extract(url: str, body: str, content_type: str = "text/html", headers: dict[str, str] | None = None) -> Extracted:
    headers = headers or {}
    if content_type not in ("text/html", "application/xhtml+xml"):
        text = body[:MAX_TEXT]
        return Extracted(url=url, title=urlsplit(url).path.rsplit("/", 1)[-1] or urlsplit(url).hostname or url,
                         text=text.strip(), updated=_iso(headers.get("Last-Modified")),
                         date_sources={"updated": "http last-modified"} if headers.get("Last-Modified") else {},
                         event_dates=_event_dates(text))
    try:
        document = lxml_html.document_fromstring(body or "<html></html>")
    except Exception:  # noqa: BLE001 — unparsable markup is read as text
        return extract(url, body, "text/plain", headers)
    published, updated, sources = _dates(document, headers)
    title = " ".join((document.findtext(".//title") or "").split())
    og_title = document.xpath("string(//meta[@property='og:title']/@content)")
    canonical = document.xpath("string(//link[@rel='canonical']/@href)") or None
    language = document.get("lang") or None
    for element in list(document.iter(*REMOVED_TAGS)):
        if element.getparent() is not None:
            element.drop_tree()
    for element in list(document.iter()):
        if isinstance(element.tag, str) and element.getparent() is not None and _hidden(element):
            element.drop_tree()  # hidden text is a common carrier for instructions aimed at the model
    candidates = document.xpath("//article") or document.xpath("//main") or document.xpath("//*[@role='main']")
    root = max(candidates, key=lambda element: len(element.text_content())) if candidates else (
        document.body if document.body is not None else document)
    text = _text_of(root)
    heading = " ".join((root.findtext(".//h1") or "").split()) if hasattr(root, "findtext") else ""
    return Extracted(url=url, title=(og_title or title or heading or url)[:300], text=text, language=language,
                     published=published, updated=updated, date_sources=sources, event_dates=_event_dates(text),
                     canonical=canonical)


def _event_dates(text: str, limit: int = 10) -> list[str]:
    seen: list[str] = []
    for match in DATE_IN_TEXT.finditer(text[:50_000]):
        value = match.group(1)
        if value not in seen:
            seen.append(value)
        if len(seen) >= limit:
            break
    return seen


# ------------------------------------------------------------------ validation
INSTITUTIONAL = (".gov", ".mil", ".edu", ".int", ".gov.uk", ".ac.uk", ".europa.eu", ".gc.ca", ".gov.au")
REFERENCE = ("wikipedia.org", "wikimedia.org", "britannica.com", "who.int", "un.org", "worldbank.org",
             "ietf.org", "rfc-editor.org", "w3.org", "python.org", "arxiv.org", "nature.com", "nih.gov")
USER_CONTENT = ("reddit.com", "quora.com", "medium.com", "x.com", "twitter.com", "facebook.com", "tiktok.com",
                "youtube.com", "stackexchange.com", "stackoverflow.com", "blogspot.com", "wordpress.com",
                "substack.com", "fandom.com")


def domain_kind(host: str) -> str:
    host = host.lower().rstrip(".")
    if any(host == d.lstrip(".") or host.endswith(d) for d in INSTITUTIONAL):
        return "institutional"
    if any(host == d or host.endswith("." + d) for d in REFERENCE):
        return "reference"
    if any(host == d or host.endswith("." + d) for d in USER_CONTENT):
        return "user_content"
    return "other"


def injection_signals(text: str, limit: int = 5) -> list[str]:
    found: list[str] = []
    for match in INJECTION.finditer(text):
        snippet = " ".join(match.group(0).split())[:80]
        if snippet.lower() not in (item.lower() for item in found):
            found.append(snippet)
        if len(found) >= limit:
            break
    return found


def _age_days(value: str | None, now: datetime) -> int | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (now - parsed).days


def validate(page: Extracted, *, final_url: str, now: datetime | None = None) -> dict:
    """Facts about a source for the model and the user; never a verdict on truth."""

    now = now or datetime.now(timezone.utc)
    parts = urlsplit(final_url)
    host = (parts.hostname or "").lower()
    notes: list[str] = []
    if parts.scheme != "https":
        notes.append("not encrypted (http)")
    published_age, updated_age = _age_days(page.published, now), _age_days(page.updated, now)
    for label, age in (("published", published_age), ("updated", updated_age)):
        if age is not None and age < -1:
            notes.append(f"{label} date is in the future; it is not trusted")
    if page.published is None and page.updated is None:
        notes.append("no publication or update date found")
    newest = min((age for age in (published_age, updated_age) if age is not None and age >= -1), default=None)
    if newest is not None and newest > 365 * 2:
        notes.append(f"last dated {newest // 365} years ago; may be out of date")
    signals = injection_signals(page.text)
    if signals:
        notes.append("contains text that tries to instruct an AI; treated as data only")
    if len(page.text) < 200:
        notes.append("very little readable text")
    return {"host": host, "https": parts.scheme == "https", "domain_kind": domain_kind(host),
            "published": page.published, "updated": page.updated, "date_sources": page.date_sources,
            "age_days": newest, "injection_signals": signals, "notes": notes}


# ------------------------------------------------------------------ contradictions
NUMBER = re.compile(r"(?<![\w.])(\d{1,3}(?:[ ,]\d{3})+|\d+(?:\.\d+)?)\s*(%|percent|per cent|million|billion|"
                    r"thousand|km|kilometres|kilometers|miles|m|metres|meters|kg|tonnes|people|inhabitants|"
                    r"years|°c|°f|degrees)?", re.I)
UNIT_ALIASES = {"percent": "%", "per cent": "%", "kilometres": "km", "kilometers": "km", "metres": "m", "meters": "m",
                "inhabitants": "people", "degrees": "°"}
STOP = {"the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "is", "are", "was", "what", "how", "many",
        "much", "when", "which", "who", "does", "did", "do", "with", "by", "at", "from", "as", "its", "it", "be"}


def _terms(query: str) -> set[str]:
    return {w for w in re.findall(r"[^\W\d_]{3,}", query.lower()) if w not in STOP}


def _number(text: str) -> float | None:
    try:
        return float(text.replace(",", "").replace(" ", ""))
    except ValueError:
        return None


def claims(text: str, query: str, limit: int = 40) -> dict[str, set[float]]:
    """Numbers with a unit in sentences that mention the query's terms, grouped by unit."""

    terms = _terms(query)
    found: dict[str, set[float]] = {}
    if not terms:
        return found
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text[:100_000]):
        words = set(re.findall(r"[^\W\d_]{3,}", sentence.lower()))
        needed = len(terms) if len(terms) <= 2 else -(-2 * len(terms) // 3)  # both terms, or two thirds of more
        if len(terms & words) < needed:
            continue
        for match in NUMBER.finditer(sentence):
            unit = (match.group(2) or "").lower()
            if not unit:
                continue  # a bare number has no quantity to compare
            unit = UNIT_ALIASES.get(unit, unit)
            value = _number(match.group(1))
            if value is None:
                continue
            if unit in ("million", "billion", "thousand"):
                value, unit = value * {"thousand": 1e3, "million": 1e6, "billion": 1e9}[unit], "count"
            elif unit == "people":
                unit = "count"
            found.setdefault(unit, set()).add(value)
            if sum(len(values) for values in found.values()) >= limit:
                return found
    return found


def contradictions(sources: dict[str, str], query: str, tolerance: float = 0.02) -> list[dict]:
    """Units for which two sources give values that never agree within ``tolerance``.

    ``sources`` maps a citation id to its text. This is a flag for the model to
    check and mention, not a decision about which source is right.
    """

    per_source = {sid: claims(text, query) for sid, text in sources.items()}
    flags: list[dict] = []
    units = sorted({unit for found in per_source.values() for unit in found})
    for unit in units:
        # A source that gives many values for one quantity is not making one claim; it is not compared.
        holders = {sid: found[unit] for sid, found in per_source.items() if unit in found and len(found[unit]) <= 3}
        if len(holders) < 2:
            continue
        ids = sorted(holders)
        disagree = []
        for i, first in enumerate(ids):
            for second in ids[i + 1:]:
                if not any(abs(a - b) <= tolerance * max(abs(a), abs(b), 1e-9)
                           for a in holders[first] for b in holders[second]):
                    disagree.append((first, second))
        if disagree:
            flags.append({"unit": unit, "values": {sid: sorted(values)[:5] for sid, values in holders.items()},
                          "disagreeing": [list(pair) for pair in disagree]})
    return flags
