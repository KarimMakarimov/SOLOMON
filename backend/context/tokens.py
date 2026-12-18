"""Exact token accounting through the model server (roadmap 5.1, TD-04).

``POST /apply-template`` renders messages and tool declarations with the
GGUF's own chat template (special tokens included) and ``POST /tokenize``
tokenizes the result with the model's own vocabulary. In the 2026-12-18
assessment this count equalled the server's ``usage.prompt_tokens`` in all
eight runs (GPT-OSS-20B, Qwen3.5-4B/9B, thinking on and off), so SOLOMON
needs no tokenizer of its own and no character heuristics.

``context_info()`` reads the effective per-slot context from ``GET /props``.
All calls send llama-server's per-start key (TD-25). A server that cannot be
reached raises ``MODEL_UNAVAILABLE``: the model could not answer either.
"""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from llm.errors import ErrorCode, LLMError


@dataclass(frozen=True)
class ContextInfo:
    """What the running model server offers one request."""

    n_ctx: int  # tokens per slot (prompt + answer)
    slots: int | None
    model_id: str  # loaded GGUF file name
    template_sha256: str


class TokenCounter(Protocol):
    def context_info(self) -> ContextInfo: ...

    def count_prompt(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int: ...

    def count_text(self, text: str) -> int: ...


class LlamaServerTokenCounter:
    """Token counts from llama-server; text counts are cached per model."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: Callable[[], str | None] = lambda: None,
        template_kwargs: dict[str, Any] | None = None,
        timeout_s: float = 15.0,
        cache_size: int = 4096,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        # base_url may be the OpenAI base (".../v1"); the endpoints live at the root.
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self._api_key = api_key
        self._template_kwargs = dict(template_kwargs or {})
        self._timeout_s = timeout_s
        self._open = opener
        self._lock = threading.Lock()
        self._info: ContextInfo | None = None
        self._cache: OrderedDict[str, int] = OrderedDict()
        self._cache_size = cache_size

    # ---------------------------------------------------------------- HTTP

    def _call(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        headers = {"Content-Type": "application/json"}
        key = self._api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers,
            method="POST" if payload is not None else "GET",
        )
        try:
            with self._open(request, timeout=self._timeout_s) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            code = ErrorCode.MODEL_UNAVAILABLE if error.code == 503 else ErrorCode.MODEL_ERROR
            raise LLMError(code, cause=f"{path}: HTTP {error.code}") from error
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise LLMError(ErrorCode.MODEL_UNAVAILABLE, cause=f"{path}: {error}") from error
        except ValueError as error:
            raise LLMError(ErrorCode.MODEL_ERROR, cause=f"{path}: invalid JSON") from error

    # ---------------------------------------------------------------- API

    def context_info(self, refresh: bool = False) -> ContextInfo:
        with self._lock:
            if self._info is not None and not refresh:
                return self._info
        props = self._call("/props")
        settings = props.get("default_generation_settings") or {}
        n_ctx = settings.get("n_ctx") or props.get("n_ctx")
        if not isinstance(n_ctx, int) or n_ctx <= 0:
            raise LLMError(ErrorCode.MODEL_ERROR, cause="/props has no n_ctx")
        model_id = str(props.get("model_path") or props.get("model_alias") or "").rsplit("/", 1)[-1]
        template = props.get("chat_template") or ""
        info = ContextInfo(
            n_ctx=n_ctx,
            slots=props.get("total_slots"),
            model_id=model_id,
            template_sha256=hashlib.sha256(template.encode()).hexdigest(),
        )
        with self._lock:
            if self._info is not None and self._info.model_id != info.model_id:
                self._cache.clear()  # another model: cached counts are void
            self._info = info
        return info

    def render(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> str:
        payload: dict[str, Any] = {"messages": messages}
        if tools:
            payload["tools"] = tools
        if self._template_kwargs:
            payload["chat_template_kwargs"] = self._template_kwargs
        prompt = self._call("/apply-template", payload).get("prompt")
        if not isinstance(prompt, str):
            raise LLMError(ErrorCode.MODEL_ERROR, cause="/apply-template returned no prompt")
        return prompt

    def _tokenize(self, text: str, *, special: bool) -> int:
        tokens = self._call("/tokenize", {"content": text, "add_special": special, "parse_special": special})
        tokens = tokens.get("tokens") if isinstance(tokens, dict) else None
        if not isinstance(tokens, list):
            raise LLMError(ErrorCode.MODEL_ERROR, cause="/tokenize returned no tokens")
        return len(tokens)

    def count_prompt(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int:
        """Exact prompt tokens of this request, chat template included."""

        return self._tokenize(self.render(messages, tools), special=True)

    def count_text(self, text: str) -> int:
        """Tokens of plain text (no template, no special tokens); cached."""

        if not text:
            return 0
        key = hashlib.sha256(text.encode()).hexdigest()
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        count = self._tokenize(text, special=False)
        with self._lock:
            self._cache[key] = count
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return count
