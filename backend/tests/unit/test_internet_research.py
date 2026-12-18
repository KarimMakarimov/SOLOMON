"""Search providers, research engine, citations, cache and web tools (roadmap 6.3, 6.5, 6.6)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from internet.research import UNTRUSTED_NOTICE, InternetEngine, MemoryWebCache, cite_line, excerpt
from internet.safe_fetch import FetchLimits, FetchRefused, FetchResult
from internet.search import SearchHit, SearxngSearch, WikipediaSearch, build_provider
from tools.builtin.web import web_tools
from tools.spec import RiskLevel, ToolUnavailable

pytestmark = pytest.mark.unit
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "web"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages
        self.limits = FetchLimits()
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        answer = self.pages.get(url) if not callable(self.pages) else self.pages(url)
        if isinstance(answer, FetchRefused):
            raise answer
        if answer is None:
            raise FetchRefused("HTTP_ERROR", "404")
        body, kind = answer if isinstance(answer, tuple) else (answer, "text/html")
        return FetchResult(url=url, status=200, content_type=kind, charset="utf-8", text=body, size=len(body))


WIKI_ANSWER = json.dumps({"query": {"search": [
    {"title": "Python (programming language)", "snippet": "<span class=\"searchmatch\">Python</span> is a language",
     "timestamp": "2026-12-17T21:04:11Z"},
    {"title": "Monty Python", "snippet": "comedy", "timestamp": "2026-12-01T00:00:00Z"}]}})


def test_wikipedia_provider_uses_the_official_api_and_reports_the_last_edit():
    fetcher = FakeFetcher(lambda url: (WIKI_ANSWER, "application/json"))
    hits = WikipediaSearch(fetcher, "en").search("  python   language ", 2)
    query = parse_qs(urlsplit(fetcher.calls[0]).query)
    assert fetcher.calls[0].startswith("https://en.wikipedia.org/w/api.php?")
    assert query["srsearch"] == ["python language"]  # already keywords and query["srlimit"] == ["2"]
    assert hits[0] == SearchHit("Python (programming language)",
                                "https://en.wikipedia.org/wiki/Python_(programming_language)",
                                "Python is a language", "wikipedia", updated="2026-12-17T21:04:11Z")
    assert hits[0].published is None  # an edit time is not a publication date


def test_providers_are_chosen_by_configuration():
    fetcher = FakeFetcher({})
    assert build_provider("wikipedia", fetcher, language="ru").base == "https://ru.wikipedia.org"
    assert build_provider("searxng", fetcher, searxng_url="http://127.0.0.1:8888").name == "searxng"
    with pytest.raises(ValueError):
        build_provider("searxng", fetcher)
    with pytest.raises(ValueError):
        build_provider("google-scraper", fetcher)
    with pytest.raises(ValueError):
        WikipediaSearch(fetcher, "en.evil.example/")


def test_searxng_may_be_local_but_only_that_instance_and_unreadable_results_are_dropped():
    provider = SearxngSearch("http://127.0.0.1:8888", resolver=lambda host, port: ["127.0.0.1"])
    assert provider.fetcher.address_allowed("127.0.0.1") and not provider.fetcher.address_allowed("10.0.0.1")
    assert provider.fetcher.limits.max_redirects == 0  # the instance cannot redirect elsewhere
    body = json.dumps({"results": [{"url": "https://a.example/x", "title": "A", "content": "aa",
                                    "publishedDate": "2026-12-10T00:00:00"},
                                   {"url": "file:///etc/passwd", "title": "bad"}]})
    provider.fetcher.fetch = lambda url: FetchResult(url, 200, "application/json", "utf-8", body, len(body))
    hits = provider.search("news")
    assert [(h.url, h.published) for h in hits] == [("https://a.example/x", "2026-12-10T00:00:00")]
    with pytest.raises(ValueError):
        SearxngSearch("http://user:pw@127.0.0.1:8888")


class FakeProvider:
    name = "fake"

    def __init__(self, urls):
        self.urls = urls
        self.calls = 0

    def search(self, query, max_results=5):
        self.calls += 1
        return [SearchHit(f"Hit {i}", url, "snippet", "fake") for i, url in enumerate(self.urls[:max_results])]


def engine(pages, urls, cache=None):
    provider = FakeProvider(urls)
    return InternetEngine(provider, FakeFetcher(pages), cache or MemoryWebCache(), now=lambda: NOW), provider


PAGES = {"https://news.example.com/bridge": (FIXTURES / "news_article.html").read_text(),
         "https://reports.example.org/r": (FIXTURES / "jsonld_page.html").read_text(),
         "https://down.example/": FetchRefused("TIMEOUT", "slow")}


def test_research_reads_validates_cites_and_flags_disagreement():
    eng, _ = engine(PAGES, ["https://down.example/", "https://news.example.com/bridge",
                            "https://reports.example.org/r"])
    result = eng.research("How long is the new bridge?", max_sources=2)
    assert result["notice"] == UNTRUSTED_NOTICE and result["retrieved_at"] == "2026-12-18T12:00:00Z"
    assert result["unreadable"] == [{"url": "https://down.example/", "code": "TIMEOUT", "reason": "slow"}]
    first, second = result["sources"]
    assert (first["id"], first["published"], first["updated"]) == ("S1", "2026-11-02T07:30:00Z", "2026-11-03T12:00:00Z")
    assert first["cite"] == ("[City council approves new bridge](https://news.example.com/bridge) — published "
                             "2026-11-02, updated 2026-11-03, retrieved 2026-12-18")
    assert "1,200 m long" in first["excerpt"] and "evil.example" not in first["excerpt"]
    assert second["injection_signals"] and "treated as data only" in " ".join(second["notes"])
    assert result["possible_contradictions"][0]["unit"] == "m"
    assert "report the disagreement" in result["instructions_for_answer"]


def test_pages_and_searches_are_cached_with_their_original_retrieval_time():
    clock = [1000.0]
    cache = MemoryWebCache(clock=lambda: clock[0])
    eng, provider = engine(PAGES, ["https://news.example.com/bridge"], cache)
    first = eng.read("https://news.example.com/bridge", "bridge cost")
    eng.now = lambda: datetime(2026, 12, 18, 12, 30, tzinfo=timezone.utc)
    again = eng.read("https://news.example.com/bridge", "bridge cost")
    assert (first["cached"], again["cached"]) == (False, True) and eng.fetcher.calls.count(
        "https://news.example.com/bridge") == 1
    assert again["source"]["retrieved_at"] == "2026-12-18T12:00:00Z"  # when it was really read
    eng.search("bridge"), eng.search("BRIDGE ")
    assert provider.calls == 1
    clock[0] += 3601  # past the page TTL
    assert eng.read("https://news.example.com/bridge")["cached"] is False


def test_the_memory_cache_returns_copies_and_honours_ttl_zero():
    cache = MemoryWebCache()
    cache.put("k", {"a": [1]}, 60)
    cache.get("k")["a"].append(2)
    assert cache.get("k") == {"a": [1]}
    cache.put("off", {"x": 1}, 0)
    assert cache.get("off") is None


def test_excerpt_prefers_relevant_paragraphs_in_page_order():
    text = "\n".join(["Intro paragraph about the city and its long history of trade." ,
                      "The bridge will cost 85 million euros according to the planning office.",
                      "Weather today is sunny with light wind from the north and mild temperatures.",
                      "Bridge construction starts in March and the bridge opens two years later."])
    chosen = excerpt(text, "bridge cost", limit=200)
    assert chosen.startswith("The bridge will cost") and "Weather" not in chosen


def test_cite_line_without_dates():
    assert cite_line({"title": "T", "url": "https://t.example/", "retrieved_at": "2026-12-18T00:00:00Z"}) == \
        "[T](https://t.example/) — retrieved 2026-12-18"


def test_web_tools_are_medium_risk_idempotent_reads_with_typed_errors():
    eng, _ = engine(PAGES, ["https://news.example.com/bridge"])
    tools = {spec.name: spec for spec in web_tools(eng)}
    assert set(tools) == {"research_web", "web_search", "read_web_page"}
    assert all(s.risk_level is RiskLevel.MEDIUM and s.idempotent and s.permissions == {"network.read"}
               for s in tools.values())
    read = tools["read_web_page"].handler
    assert read({"url": "https://news.example.com/bridge"})["source"]["id"] == "S1"
    with pytest.raises(ToolUnavailable):
        read({"url": "https://down.example/"})  # a network failure: retryable
    with pytest.raises(ValueError, match="HTTP_ERROR"):
        read({"url": "https://missing.example/"})  # a refusal: explained to the model
    with pytest.raises(ValueError):
        tools["web_search"].handler({"query": "   "})


def test_the_registry_offers_web_tools_and_the_researcher_only_when_the_internet_is_on():
    from orchestrator.agents import AgentRegistry, builtin_agents
    from tools import build_default_registry

    off = build_default_registry()
    assert not {"research_web", "web_search", "read_web_page"} & set(off.names())
    AgentRegistry(builtin_agents(internet=False), off.specs())
    eng, _ = engine(PAGES, [])
    on = build_default_registry(eng)
    registry = AgentRegistry(builtin_agents(internet=True), on.specs())
    assert registry.ungranted == [] and "researcher" in [a.id for a in builtin_agents(internet=True)]


def record(tool, payload, ok=True, rid="e1"):
    return SimpleNamespace(tool=tool, status="completed", ok=ok, id=rid, deduplicated_from=None,
                           result={"ok": ok, "result": payload}, arguments_preview="")


def test_answers_must_cite_retrieved_sources():
    from orchestrator.verification import Verdict, verify

    executions = [record("research_web", {"sources": [{"url": "https://news.example.com/bridge",
                                                       "excerpt": "The bridge will be 1,200 m long."}]}, rid="r1"),
                  record("web_search", {"results": [{"url": "https://only-searched.example/a"}]}, rid="s1")]

    def check(answer):
        report = verify(plan_steps=[], executions=executions, answer=answer)
        return report.verdict, [(c.kind, c.status) for c in report.checks if c.kind == "answer_source"]  # numbers too

    assert check("The bridge is 1,200 m long ([source](https://news.example.com/bridge/)).") == (
        Verdict.VERIFIED, [("answer_source", "passed")])
    assert check("The bridge is 1,200 m long.")[0] is Verdict.VERIFICATION_FAILED  # no citation
    assert check("See https://news.example.com/bridge and https://made-up.example/x")[0] is Verdict.VERIFICATION_FAILED
    assert check("See https://news.example.com/bridge and https://only-searched.example/a")[0] is \
        Verdict.PARTIALLY_VERIFIED
    assert verify(plan_steps=[], executions=[], answer="https://anything.example").checks == []


def test_solomon_lists_the_pages_read_when_the_model_cites_none():
    from orchestrator.verification import Verdict, citation_footer, verify

    cite = "[Tashkent - Wikipedia](https://en.wikipedia.org/wiki/Tashkent) — updated 2026-12-15, retrieved 2026-12-18"
    executions = [record("read_web_page", {"source": {"url": "https://en.wikipedia.org/wiki/Tashkent", "cite": cite},
                                           "content": "a population of more than 3.1 million people"})]
    answer = "Население Ташкента — около 3,1 млн человек."
    footer = citation_footer(executions, answer, "Население Ташкента?")
    assert footer == ("\n\n📚 SOLOMON — Источники, прочитанные для этого ответа (добавлено SOLOMON):\n- " + cite)
    report = verify(plan_steps=[], executions=executions, answer=answer + footer)
    assert report.verdict is Verdict.VERIFICATION_UNAVAILABLE or report.verdict is Verdict.PARTIALLY_VERIFIED
    assert [(c.status, c.detail) for c in report.checks] == [
        ("unavailable", "the model cited no source; SOLOMON listed the pages read"),
        ("passed", "every number in the answer appears in the sources read")]  # 3,1 млн = 3.1 million
    assert report.task_status == "partially_completed"  # SOLOMON's list is not the model's citation
    cited = "About 3.1 million ([Tashkent](https://en.wikipedia.org/wiki/Tashkent))."
    assert citation_footer(executions, cited) == ""
    assert citation_footer([], answer) == ""


def test_links_keep_balanced_parentheses():
    from orchestrator.verification import links_in

    text = ("See [Python](https://en.wikipedia.org/wiki/Python_(programming_language)) and "
            "https://example.com/a. Also (https://example.org/b), **https://x.example/c**")
    assert links_in(text) == ["https://en.wikipedia.org/wiki/Python_(programming_language)",
                              "https://example.com/a", "https://example.org/b", "https://x.example/c"]


def test_numbers_in_a_web_answer_must_come_from_the_sources():
    from orchestrator.verification import unbacked_numbers, verify

    executions = [record("research_web", {"sources": [{
        "url": "https://en.wikipedia.org/wiki/Tokyo", "title": "Tokyo",
        "excerpt": "The population was 14,195,730 in 2025; the area is 2,194 km2 and density 6,470.3 per km2."}]})]
    answer = ("Tokyo had 14 195 730 people in 2025 (about 11.5% of Japan), on 2194 km2; density 6470,3. "
              "1. See [Tokyo](https://en.wikipedia.org/wiki/Tokyo) 3 times.")
    assert unbacked_numbers(executions, answer) == ["11.5"]
    report = verify(plan_steps=[], executions=executions, answer=answer)
    numbers = [c for c in report.checks if c.kind == "answer_numbers"][0]
    assert numbers.status == "unavailable" and "11.5" in numbers.detail
    assert report.task_status == "partially_completed"
    clean = verify(plan_steps=[], executions=executions,
                   answer="14,195,730 people ([Tokyo](https://en.wikipedia.org/wiki/Tokyo)).")
    assert clean.verdict.value == "verified"


def test_search_only_answers_and_source_ids():
    from orchestrator.verification import citation_footer, verify

    search = record("web_search", {"retrieved_at": "2026-12-18T10:00:00Z", "results": [
        {"url": "https://en.wikipedia.org/wiki/JWST", "title": "JWST", "snippet": "launched on 25 December 2021"}]})
    report = verify(plan_steps=[], executions=[search], answer="It launched on December 25, 2021.")
    assert [(c.target, c.status) for c in report.checks] == [("citations", "unavailable"), ("numbers", "passed")]
    assert report.task_status == "partially_completed"
    footer = citation_footer([search], "It launched on December 25, 2021.")
    assert "search result, retrieved 2026-12-18" in footer and "pages were not read" in footer
    research = record("research_web", {"sources": [{"id": "S1", "url": "https://t.example/", "excerpt": "14,195,730"}]},
                      rid="r9")
    by_id = verify(plan_steps=[], executions=[research], answer="14,195,730 people [S1].")
    assert by_id.verdict.value == "verified" and by_id.checks[0].evidence == ["r9"]
    assert citation_footer([research], "14,195,730 people [S1].") == ""


def test_a_russian_query_falls_back_to_the_russian_wikipedia():
    calls = []

    def pages(url):
        calls.append(url)
        found = [] if url.startswith("https://en.") else [{"title": "Python", "snippet": "язык", "timestamp": "x"}]
        return json.dumps({"query": {"search": found}}), "application/json"

    hits = WikipediaSearch(FakeFetcher(pages)).search("последняя версия Python")
    assert [h.url for h in hits] == ["https://ru.wikipedia.org/wiki/Python"] and len(calls) == 2


def test_roundings_and_retrieval_dates_are_backed_but_other_numbers_are_not():
    from orchestrator.verification import unbacked_numbers

    research = record("research_web", {"retrieved_at": "2026-12-18T10:00:00Z", "sources": [{
        "id": "S1", "url": "https://t.example/", "excerpt": "36,954,512 people; 14,195,730 in the wards",
        "cite": "[T](https://t.example/) — retrieved 2026-12-18"}]})
    answer = "About 36.95 million (37 million) and 14.2 million; retrieved 2026-12-18. Not 36.8 or 15.1 million."
    assert unbacked_numbers([research], answer) == ["36.8", "15.1"]
