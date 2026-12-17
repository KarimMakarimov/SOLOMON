"""Secret redaction for audit records and logs (roadmap 3.5).

``redact(value)`` returns a JSON-safe copy of ``value`` in which

* values under sensitive keys (``password``, ``api_key``, ``token``, ...)
  are replaced by ``[REDACTED]``;
* secrets recognised inside strings (private-key blocks, bearer/basic
  credentials, JWTs, well-known API-key formats, passwords in URLs,
  ``key=value`` pairs with sensitive names, Luhn-valid card numbers) are
  replaced by ``[REDACTED]``;
* strings are cut to ``max_string`` characters and long lists/dicts to
  ``max_items`` entries -- always *after* redaction, so a cut can never
  expose part of a secret that a pattern would have caught.

Redaction is best effort: it catches known formats and names, not every
secret a user could type.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"
MAX_STRING = 200
MAX_ITEMS = 50
MAX_DEPTH = 8

# Compared against the key lower-cased with every non-alphanumeric removed.
_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "authorization",
    "cookie",
    "credential",
    "sessionid",
    "signature",
)
_SENSITIVE_KEYS = frozenset({"pwd", "pin", "cvv", "cvc", "ssn", "otp", "auth", "key"})

_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
)

_SECRET_NAME = (
    r"(?i)(\b[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth)"
    r"[\w.-]*[\"']?\s*[:=]\s*)"
)

# Patterns whose first group is kept and the rest replaced.
_PREFIXED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+(?=@)", re.IGNORECASE),
    # name=value / name: value with an unquoted value
    re.compile(_SECRET_NAME + r"(?![\"'])[^\s&,;}\]]+"),
)

# name: "value with spaces" -- the whole quoted value is replaced
_QUOTED_SECRET = re.compile(_SECRET_NAME + r"([\"'])(?:\\.|(?!\2).)*\2")

_CARD_CANDIDATE = re.compile(r"(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d.])")


def is_sensitive_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    if normalized in _SENSITIVE_KEYS:
        return True
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        number = int(char)
        if index % 2 == 1:
            number *= 2
            if number > 9:
                number -= 9
        total += number
    return total % 10 == 0


def _redact_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if 13 <= len(digits) <= 19 and _luhn_valid(digits):
        return REDACTED
    return match.group(0)


def redact_text(text: str) -> str:
    """Replace secrets recognised in ``text``; does not truncate."""

    for pattern in _TEXT_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _QUOTED_SECRET.sub(lambda m: m.group(1) + m.group(2) + REDACTED + m.group(2), text)
    for pattern in _PREFIXED_PATTERNS:
        text = pattern.sub(lambda match: match.group(1) + REDACTED, text)
    return _CARD_CANDIDATE.sub(_redact_card, text)


def truncate(text: str, limit: int = MAX_STRING) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…(+{len(text) - limit} chars)"


def redact(
    value: Any,
    *,
    max_string: int = MAX_STRING,
    max_items: int = MAX_ITEMS,
    _depth: int = 0,
) -> Any:
    """JSON-safe, redacted and size-bounded copy of ``value``."""

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if abs(value) >= 10**12 and _luhn_valid(str(abs(value))) and 13 <= len(str(abs(value))) <= 19:
            return REDACTED
        return value
    if isinstance(value, float):
        return value
    if _depth >= MAX_DEPTH:
        return "…(nested too deep)"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                result["…"] = f"(+{len(value) - max_items} keys)"
                break
            name = truncate(redact_text(str(key)), 64)
            result[name] = REDACTED if is_sensitive_key(key) and item not in (None, "") else redact(
                item, max_string=max_string, max_items=max_items, _depth=_depth + 1
            )
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        result_list = [
            redact(item, max_string=max_string, max_items=max_items, _depth=_depth + 1)
            for item in items[:max_items]
        ]
        if len(items) > max_items:
            result_list.append(f"…(+{len(items) - max_items} items)")
        return result_list
    return truncate(redact_text(str(value)), max_string)
