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
