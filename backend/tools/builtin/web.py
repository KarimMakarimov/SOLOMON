"""Web research tools (roadmap 6.6): offered only when ``SOLOMON_INTERNET=on``.

Each call sends data off the machine (a search query or a URL), so the tools
are medium risk and need the user's approval under the default policy. They
only read: nothing is posted, downloaded to disk or executed.
"""

from __future__ import annotations

from typing import Any

from internet.research import InternetEngine
from internet.safe_fetch import FetchRefused
from tools.spec import RiskLevel, ToolSpec, ToolUnavailable

NETWORK_CODES = {"TIMEOUT", "NETWORK", "DNS_FAILED", "TLS_ERROR"}
PERMISSIONS = frozenset({"network.read"})


def _call(action):
    try:
        return action()
    except FetchRefused as refused:
        if refused.code in NETWORK_CODES:
            raise ToolUnavailable(f"{refused.code}: {refused.message}", network=True) from None
        raise ValueError(f"{refused.code}: {refused.message}") from None


def _text(arguments: dict[str, Any], name: str, limit: int) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")
    return value.strip()[:limit]


def web_tools(engine: InternetEngine) -> list[ToolSpec]:
    def web_search(arguments: dict[str, Any]) -> dict[str, Any]:
        query = _text(arguments, "query", 300)
        return _call(lambda: engine.search(query, int(arguments.get("max_results", 5))))

    def read_web_page(arguments: dict[str, Any]) -> dict[str, Any]:
        url = _text(arguments, "url", 2048)
        question = str(arguments.get("question") or "")[:300]
        return _call(lambda: engine.read(url, question))

    def research_web(arguments: dict[str, Any]) -> dict[str, Any]:
        question = _text(arguments, "question", 300)
        return _call(lambda: engine.research(question, int(arguments.get("max_sources", 3))))

    common = dict(risk_level=RiskLevel.MEDIUM, permissions=PERMISSIONS, idempotent=True, timeout_s=90.0)
    return [
        ToolSpec(
            name="research_web",
            description=("Find current information on the internet: searches, reads the best pages and returns "
                         "excerpts with their sources, dates and citation links. Use it for facts that may have "
                         "changed or that you are not sure of. Cite the returned links in the answer."),
            input_schema={"type": "object", "additionalProperties": False, "required": ["question"],
                          "properties": {"question": {"type": "string", "minLength": 2, "maxLength": 300,
                                                      "description": "What to find out, as a short question."},
                                         "max_sources": {"type": "integer", "minimum": 1, "maximum": 5}}},
            handler=research_web, capability="research", produces=frozenset({"sources"}), **common),
        ToolSpec(
            name="web_search",
            description="Search the internet and list matching pages (title, link, snippet). Snippets are previews.",
            input_schema={"type": "object", "additionalProperties": False, "required": ["query"],
                          "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 300},
                                         "max_results": {"type": "integer", "minimum": 1, "maximum": 10}}},
            handler=web_search, capability="research.search", produces=frozenset({"url"}), **common),
        ToolSpec(
            name="read_web_page",
            description=("Read one public web page and return its text, title, dates and a citation link. "
                         "Give a question to get the most relevant parts of a long page."),
            input_schema={"type": "object", "additionalProperties": False, "required": ["url"],
                          "properties": {"url": {"type": "string", "minLength": 8, "maxLength": 2048},
                                         "question": {"type": "string", "maxLength": 300}}},
            handler=read_web_page, capability="research.read", **common),
    ]
