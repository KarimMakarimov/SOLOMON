"""Secret redaction (roadmap 3.5): every fake secret must disappear, ordinary data must not."""

from __future__ import annotations

import json

import pytest

from security.redaction import MAX_ITEMS, REDACTED, is_sensitive_key, redact, redact_text


pytestmark = [pytest.mark.security, pytest.mark.unit]

# Fake secrets in the formats the redactor knows. None of them is real.
FAKE_SECRETS = {
    "anthropic": "sk-ant-api03-" + "Ab1_" * 12,
    "openai": "sk-proj-" + "Zx9" * 10,
    "github": "ghp_" + "a1B2c3D4e5" * 4,
    "github_pat": "github_pat_" + "11AAAAAA" * 4,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "slack": "xoxb-123456789012-abcdefABCDEF",
    "google": "AIza" + "S" * 35,
    "huggingface": "hf_" + "q" * 34,
    "gitlab": "glpat-" + "x" * 20,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
}
PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAfakefakefake\nZmFrZWtleQ==\n"
    "-----END RSA PRIVATE KEY-----"
)


@pytest.mark.parametrize("kind", sorted(FAKE_SECRETS))
def test_known_formats_are_redacted_in_text(kind):
    secret = FAKE_SECRETS[kind]
    text = f"use {secret} for the request"
    assert redact_text(text) == f"use {REDACTED} for the request"


def test_private_key_block_is_redacted():
    out = redact_text(f"key:\n{PRIVATE_KEY}\nend")
    assert "fakefake" not in out and "BEGIN" not in out
    assert out.endswith("\nend")


def test_unterminated_private_key_is_redacted_to_the_end():
    assert redact_text("x -----BEGIN PRIVATE KEY-----\nabcdef") == f"x {REDACTED}"


@pytest.mark.parametrize("text, expected", [
    ("Authorization: Bearer abcDEF123456789", f"Authorization: {REDACTED} {REDACTED}"),
    ("curl -H 'Basic dXNlcjpwYXNzd29yZA=='", f"curl -H 'Basic {REDACTED}'"),
    ("https://bob:s3cr3t-pw@example.org/repo.git", f"https://bob:{REDACTED}@example.org/repo.git"),
    ("postgres://app:pa55@db:5432/x", f"postgres://app:{REDACTED}@db:5432/x"),
    ("password=hunter2&next=1", f"password={REDACTED}&next=1"),
    ("DB_PASSWORD: hunter2", f"DB_PASSWORD: {REDACTED}"),
    ('{"password": "correct horse battery", "n": 1}', f'{{"password": "{REDACTED}", "n": 1}}'),
    ("api-key = 'a b c'", f"api-key = '{REDACTED}'"),
    ('"client_secret":"x\\"y"', f'"client_secret":"{REDACTED}"'),
    ("?access_token=abc123&page=2", f"?access_token={REDACTED}&page=2"),
    ("card 4111 1111 1111 1111 expires", f"card {REDACTED} expires"),
    ("card 4111-1111-1111-1111", f"card {REDACTED}"),
    ("5500005555555559", REDACTED),
])
def test_secret_shapes_in_text(text, expected):
    assert redact_text(text) == expected


@pytest.mark.parametrize("text", [
    "The area is 12 square units.",
    "Order 4111 1111 1111 1112 is not a valid card number",
    "Phone +7 912 345 67 89",
    "version 1.2.3.4.5.6.7.8.9.10.11.12.13",
    "Use the token bucket algorithm",
    "sk-short",
    "Total: 1234567890123 rows",  # not Luhn-valid
    "Basic usage of formulas",
    "authorize the request",
])
def test_ordinary_text_is_kept(text):
    assert redact_text(text) == text


@pytest.mark.parametrize("key", [
    "password", "Password", "db_password", "PASSWD", "passphrase", "secret", "client_secret",
    "token", "access_token", "refreshToken", "api_key", "API-KEY", "apiKey", "x-api-key",
    "aws_access_key_id", "private_key", "Authorization", "cookie", "set-cookie", "credentials",
    "session_id", "pwd", "pin", "cvv", "ssn", "otp", "auth", "key", "signature",
])
def test_sensitive_keys(key):
    assert is_sensitive_key(key)


@pytest.mark.parametrize("key", ["text", "width", "values", "filename", "sheet", "author", "keys", "monkey_count", "title"])
def test_ordinary_keys(key):
    assert not is_sensitive_key(key)


def test_nested_structures_are_redacted_by_key_and_value():
    value = {
        "sheet": "Data",
        "credentials": {"user": "bob", "password": "hunter2"},
        "rows": [["note", f"token {FAKE_SECRETS['github']}"], [1, 2.5, True, None]],
        "headers": {"Authorization": "Bearer abc", "Accept": "json"},
        "api_key": "",
        "pin": 1234,
    }
    out = redact(value)
    assert out == {
        "sheet": "Data",
        "credentials": REDACTED,
        "rows": [["note", f"token {REDACTED}"], [1, 2.5, True, None]],
        "headers": {"Authorization": REDACTED, "Accept": "json"},
        "api_key": "",
        "pin": REDACTED,
    }
    dumped = json.dumps(out)
    assert "hunter2" not in dumped and FAKE_SECRETS["github"] not in dumped


def test_card_number_as_integer_is_redacted():
    assert redact({"n": 4111111111111111}) == {"n": REDACTED}
    assert redact({"n": 4111111111111112}) == {"n": 4111111111111112}
    assert redact({"n": 12}) == {"n": 12}


def test_truncation_happens_after_redaction():
    secret = FAKE_SECRETS["anthropic"]
    text = "x" * 190 + " " + secret + " tail"
    out = redact(text, max_string=200)
    assert secret[:5] not in out[190:]
    assert REDACTED[:9] in out
    assert out.endswith("chars)")


def test_secret_cut_by_truncation_does_not_leak_a_prefix():
    secret = FAKE_SECRETS["openai"]
    text = "y" * 195 + " " + secret
    out = redact(text, max_string=200)
    assert "sk-pr" not in out


def test_long_values_are_bounded():
    out = redact({"text": "a" * 1000, "values": list(range(200)), **{f"k{i}": i for i in range(60)}})
    assert out["text"].startswith("a" * 200) and out["text"].endswith("(+800 chars)")
    assert len(out["values"]) == MAX_ITEMS + 1 and out["values"][-1] == "…(+150 items)"
    assert len(out) == MAX_ITEMS + 1 and "…" in out


def test_deep_nesting_is_cut():
    value: dict = {}
    current = value
    for _ in range(20):
        current["n"] = {}
        current = current["n"]
    assert "nested too deep" in json.dumps(redact(value))


def test_secrets_in_keys_are_redacted():
    out = redact({f"note {FAKE_SECRETS['aws']}": 1})
    assert FAKE_SECRETS["aws"] not in json.dumps(out)


def test_non_json_values_become_strings():
    class Thing:
        def __str__(self):
            return "password=hunter2"

    assert redact({"x": Thing(), "t": (1, 2), "s": {3}}) == {
        "x": f"password={REDACTED}",
        "t": [1, 2],
        "s": [3],
    }
