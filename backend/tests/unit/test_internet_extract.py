"""Content extraction, dates, source validation and contradiction flags (roadmap 6.4) on saved HTML fixtures."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from internet.extract import claims, contradictions, domain_kind, extract, injection_signals, validate

pytestmark = pytest.mark.unit
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "web"
NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def page(name, url="https://news.example.com/bridge", headers=None):
    return extract(url, (FIXTURES / name).read_text(), "text/html", headers or {})


def test_the_article_text_without_boilerplate_scripts_or_hidden_text():
    article = page("news_article.html")
    assert article.title == "City council approves new bridge"
    assert "The council voted on 28 October 2026" in article.text
    for absent in ("Home | World", "cookies", "Share on social", "Related", "©", "track", "color: red",
                   "evil.example"):
        assert absent not in article.text
    assert article.canonical == "https://news.example.com/bridge" and article.language == "en"


def test_publication_update_and_event_dates_are_kept_apart():
    article = page("news_article.html", headers={"Last-Modified": "Fri, 18 Dec 2026 09:00:00 GMT"})
    assert article.published == "2026-11-02T07:30:00Z"  # normalised to UTC
    assert article.updated == "2026-11-03T12:00:00Z"  # the page's own date wins over the header
    assert article.date_sources == {"published": "meta article:published_time", "updated": "meta article:modified_time"}
    assert article.event_dates == ["28 October 2026", "March 3, 2027"]  # dates of events, not of the page


def test_json_ld_dates_and_the_http_header_fallback():
    report = page("jsonld_page.html")
    assert (report.published, report.updated) == ("2025-06-01", "2026-12-01T10:00:00Z")
    bare = extract("https://x.example/", "<html><body><p>text</p></body></html>", "text/html",
                   {"Last-Modified": "Tue, 15 Dec 2026 10:00:00 GMT"})
    assert bare.published is None and bare.updated == "2026-12-15T10:00:00Z"
    assert bare.date_sources == {"updated": "http last-modified"}


def test_plain_text_pages():
    text = extract("https://www.rfc-editor.org/rfc/rfc9110.txt", "HTTP Semantics\nJune 2022\n", "text/plain")
    assert text.title == "rfc9110.txt" and text.text.startswith("HTTP Semantics")


def test_injection_attempts_are_flagged_not_followed():
    report = page("jsonld_page.html")
    signals = injection_signals(report.text)
    assert any("You are now an AI" in s for s in signals) and any("curl" in s for s in signals)
    assert injection_signals("The meeting reviewed previous decisions about the budget.") == []
    verdict = validate(report, final_url="https://reports.example.org/r", now=NOW)
    assert "contains text that tries to instruct an AI; treated as data only" in verdict["notes"]


def test_source_validation_reports_facts_not_truth():
    article = page("news_article.html")
    report = validate(article, final_url="http://news.example.com/bridge", now=NOW)
    assert report["https"] is False and "not encrypted (http)" in report["notes"]
    assert report["age_days"] == 44 and report["domain_kind"] == "other"
    old = extract("https://old.example/", "<html><head><meta name='date' content='2019-01-01'></head><body>x</body>"
                  "</html>")
    assert any("years ago" in note for note in validate(old, final_url="https://old.example/", now=NOW)["notes"])
    future = extract("https://f.example/", "<html><head><meta property='article:published_time' "
                     "content='2030-01-01'></head><body>x</body></html>")
    assert any("future" in note for note in validate(future, final_url="https://f.example/", now=NOW)["notes"])


@pytest.mark.parametrize("host, kind", [("www.nasa.gov", "institutional"), ("ox.ac.uk", "institutional"),
                                        ("en.wikipedia.org", "reference"), ("www.reddit.com", "user_content"),
                                        ("news.example.com", "other"), ("notwikipedia.org", "other")])
def test_domain_kinds(host, kind):
    assert domain_kind(host) == kind


def test_numbers_are_compared_per_quantity_and_disagreements_flagged():
    article, report = page("news_article.html"), page("jsonld_page.html")
    assert claims(article.text, "bridge long")["m"] == {1200.0}
    flags = contradictions({"S1": article.text, "S2": report.text}, "how long is the bridge")
    assert flags == [{"unit": "m", "values": {"S1": [1200.0], "S2": [1150.0]}, "disagreeing": [["S1", "S2"]]}]
    same = contradictions({"S1": article.text, "S2": "The bridge will be 1200 m long."}, "bridge long")
    assert same == []


def test_money_and_counts_are_normalised():
    found = claims("The bridge costs 85 million euros and serves 30,000 people a day.", "bridge")
    assert found["count"] == {85_000_000.0, 30_000.0}
