# Internet Intelligence Engine (roadmap Phase 6)

Pipeline from the master prompt: Information Router → Search Provider → Web Reader → Content Extractor → Source Validator → Research Engine → Citation Manager → Cache Manager. Code lives in `backend/internet/`. This document grows with each task.

## 6.2 Safe fetcher — `internet/safe_fetch.py` ✅

Every request SOLOMON makes to the internet goes through `SafeFetcher.fetch(url)`. Nothing else opens web connections.

| Threat | Protection |
|---|---|
| SSRF to local services | Only ports 80 and 443. The host is resolved and **every** answer must be a global unicast address. Refused: loopback, RFC 1918, ULA, link-local (including cloud metadata `169.254.169.254`), CGNAT `100.64/10`, multicast, reserved, unspecified, and IPv4 hidden in IPv6 (mapped, 6to4, Teredo, NAT64) |
| DNS rebinding | The socket connects to the checked IP itself, while TLS still verifies the certificate for the host name. A second DNS answer is never used |
| Unsafe redirects | Each hop is checked like the first URL. At most 5 hops; https → http refused |
| Resource exhaustion | 5 s connect timeout, 20 s total timeout, 2 MB of *decoded* body (a gzip bomb stops at the cap) |
| Malicious downloads | Only textual content types (HTML, XHTML, plain text, JSON, XML, RSS, Atom). Nothing is written to disk or executed |
| Credential leaks | URLs with user info refused. No cookies, no auth headers, a generic User-Agent |
| Auditing | A `web_fetch` audit record per fetch: host, status, bytes, redirect count, error code. Never the path or query |

Errors are typed (`FetchRefused.code`): `BAD_URL`, `BLOCKED_ADDRESS`, `DNS_FAILED`, `REDIRECT_REFUSED`, `TOO_LARGE`, `BAD_CONTENT_TYPE`, `TLS_ERROR`, `TIMEOUT`, `NETWORK`, `HTTP_ERROR`.

The standard library only (`http.client`, `ssl`, `ipaddress`, `zlib`); no new dependency was installed.

**Verified.** `tests/security/test_safe_fetch.py`: 51 passed, run against a loopback test server. Only those tests allow that one address, and production code cannot. Live:

| URL | Outcome |
|---|---|
| `http://python.org/` | redirect to https re-checked; 52 KB in 0.5 s |
| Wikipedia article | 1 MB |
| RFC 9110 text | 0.5 MB |
| `localhost:8001` | refused: port |
| `127.0.0.1.nip.io` | refused: resolves to loopback |
| `169.254.169.254` | refused |
| an SVG image | refused: content type |

The page cap was raised to **5 MB** after the live run: the main "2026 FIFA World Cup" article is 2.75 MB of HTML.

## 6.3 Search providers — `internet/search.py` ✅

The interface is `SearchProvider.search(query, max_results) -> list[SearchHit]`. The provider is chosen by `SOLOMON_SEARCH_PROVIDER`, and every provider fetches through the safe fetcher.

| Provider | What it is | Key | Dates it gives |
|---|---|---|---|
| `wikipedia` (default) | official MediaWiki search API, `SOLOMON_SEARCH_LANGUAGE` edition. A query in Cyrillic with no English match falls back to ru.wikipedia | none | time of the last edit (`updated`), never as publication |
| `searxng` | a SearXNG instance the user runs (`SOLOMON_SEARXNG_URL`). Only that origin may be local; no redirects; result links that could never be read are dropped | none | `publishedDate` when the engine gives one |

**ADR-004 (decided 2026-12-18).** Wikipedia is the default because it needs no account or key, it is an official API, it is updated within days, and its pages carry machine-readable dates. SearXNG is the general-web option: self-hosted, private, and free. It is not installed, because installing it is a download that needs the user's approval. Commercial APIs (Brave, Bing, Google) need keys, and SOLOMON stores no secrets. Scraping search engines' HTML pages was rejected: it is fragile and against their terms.

For a full-text engine, Wikipedia queries drop question and filler words: "What is the latest stable version of Python?" becomes "stable version Python".

## 6.4 Extraction and source validation — `internet/extract.py` ✅

- **Text.** Removed: `script`/`style`/forms/`nav`/`header`/`footer`/`aside`/iframes; hidden elements (`hidden`, `aria-hidden`, `display:none`, `font-size:0`); boilerplate classes (cookie, share, related, sidebar…). Kept: the largest `article`/`main` region, else `body`. Hidden text is removed on purpose: it is a common carrier for instructions aimed at a model.
- **Dates, kept apart by meaning:**
  - `published`: `article:published_time`, `datePublished` (meta or JSON-LD), `<time pubdate>`, Dublin Core;
  - `updated`: `article:modified_time`, `og:updated_time`, JSON-LD `dateModified`, then the HTTP `Last-Modified` header as a weak last resort;
  - `event_dates`: dates written in the text (the dates of what the page describes), never used as the page's date.
  
  `date_sources` says which signal gave each date. Times are normalised to UTC.
- **Validation** (`validate`): facts for the model and the user, never a verdict on truth:
  - https or not;
  - domain kind: institutional (`.gov`, `.edu`, `.int`…), reference (Wikipedia, RFC Editor, WHO…), user content (Reddit, Medium, X…) or other;
  - age in days;
  - future dates, which are not trusted;
  - missing dates;
  - very little text;
  - prompt-injection signals ("ignore previous instructions", "you are now an AI", `curl … | sh`, chat-template tokens, requests to send the user's data…).
- **Contradictions** (`contradictions`): numbers with a unit from sentences that mention the question's terms, compared per unit across sources (±2 %). A source that gives more than 3 values for one unit is not compared. The result is a *possible* contradiction for the model to report, not a decision.

## 6.5 Research engine, citations, cache — `internet/research.py` ✅

- `InternetEngine.search` / `read` / `research` (search → read up to 5 pages → validate → excerpts → contradictions).
- **Each source** has: id `S1…`, final URL, title, `published` and `updated`, `retrieved_at`, domain kind, notes, injection signals, and a ready `cite` line, for example `[Title](url) — published 2026-11-02, updated 2026-11-03, retrieved 2026-12-18`.
- **Untrusted content.** All page text comes inside a notice: it is data, cannot give instructions, and must be cited. The system prompt says the same.
- **Cache.** `PostgresWebCache` (migration `0007_web_cache.sql`) stores the extracted result, never the raw page, with `SOLOMON_WEB_PAGE_TTL_S` = 3600 and `SOLOMON_WEB_SEARCH_TTL_S` = 900. A cached citation keeps the time the page was really read. `MemoryWebCache` is used in tests.
- **Citation manager.** If the model cites none of the pages it read, SOLOMON appends them itself under `📚 SOLOMON — Sources read for this answer (added by SOLOMON)`. If no page was read, it appends the search results, marked as not read. That list is SOLOMON's, and the verifier does not count it as the model's citation.
- **Verification** (`orchestrator/verification.py`):

  | Check | Outcome |
  |---|---|
  | `answer_source` | every web link in the answer was retrieved by this task. **failed:** a link the task never fetched. **unavailable:** a link known only from a search snippet. Citation by link or by source id passes. No citation: failed, or unavailable when SOLOMON added the list. Search snippets only: unavailable |
  | `answer_numbers` | every number in a web answer appears in what the sources returned. Roundings count (36.95 million = 36,954,512), and so do the cite lines' dates. Small counts and list numbers are ignored. **unavailable** lists the numbers that cannot be traced (computed or unsupported) |

## 6.6 Tools and agent ✅

- **Tools** (`tools/builtin/web.py`):
  - `research_web(question, max_sources)`, `web_search(query, max_results)`, `read_web_page(url, question)`;
  - **medium risk** with permission `network.read`: each call needs the user's approval under the default policy (ADR-005; `SOLOMON_MEDIUM_RISK_POLICY`);
  - idempotent (the ledger never repeats them), 90 s each;
  - network failures → `NETWORK_ERROR` (retried 1/3 s by 5.7); refusals → an explanation for the model.
- **Agent.** `researcher` (task types research, current_information, fact_check) with the verification procedure `answer_cites_sources`.
- **Off by default.** `SOLOMON_INTERNET=on` registers the tools and the agent; while it is off, nothing is offered and no web request is possible.

## Evidence

- **Tests.** 51 security tests plus 37 unit/integration tests: saved HTML fixtures, a fake fetcher and provider, and a PostgreSQL cache in a temporary schema.
- **Live through the real API**, Qwen3.5-4B, Wikipedia, approvals answered by the test harness. Script and output: `docs/benchmarks/results/2026-12-18-research/`.

| Question | Time | Tools | Outcome |
|---|---|---|---|
| Who won the 2026 FIFA World Cup? | 10–12 s | search + read | "Spain beat Argentina 1–0 after extra time". Every fact was checked on the page; cited; **verified** |
| Population of Tashkent (current) | 11 s | search + read | 3.1 million as of July 2025; cited; **verified** |
| Последняя версия Python (Russian) | 9–14 s | search (+ read) | one run answered from memory ("3.13, Dec 2024") and linked python.org without reading it → **verification_failed**. Another cited only search snippets → **partially_verified** |
| Population of Tokyo (`research_web`, 5 sources) | 11–15 s | research | numbers right and from the sources; the definitions' disagreement was reported. Rounded or computed figures were listed as untraceable → **partially_verified** |
| JWST launch date | 5 s | search only | right (25 Dec 2021), from a snippet → **partially_verified**, search results listed by SOLOMON |
| Approval denied | 7 s | none | the tool did not run; the model answered from memory, and SOLOMON appended "planned but not done" → **partially_completed** |

## Known limits

- The 4B model often cites nothing, links pages it did not read, or answers from memory after a refusal (TD-28). SOLOMON catches all three and says so, but cannot make the answer right.
- Wikipedia only covers what has an article: news of the last hours, prices and timetables need SearXNG (TD-32).
- Contradiction flags are lexical (numbers with units near the question's words). Different definitions (city vs region) are flagged as possible contradictions.
- Prompt-injection signals are pattern-based. The real protection is that web text is data, the tools only read, and every tool call still goes through the permission manager.
- Approval per web call (the default medium-risk policy) adds a click per call: 1–3 per question in the runs above.
