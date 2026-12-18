"""Token accounting against the running llama-server (roadmap 5.1).

Skipped unless the model server of the settings answers. Checks the three
facts the Context Manager relies on:

* ``/apply-template`` + ``/tokenize`` equals the server's own
  ``usage.prompt_tokens`` for a request with tools and template switches;
* an oversized prompt is refused with the structured
  ``exceed_context_size_error`` that ``llm.errors.overflow_details`` reads;
* ``/tokenize`` answers while a generation is running (counting never needs
  a model slot).
"""

from __future__ import annotations

import threading
import time

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_llm]


@pytest.fixture(scope="module")
def live():
    from openai import OpenAI

    from context import LlamaServerTokenCounter
    from llm.errors import LLMError
    from llm.profiles import profile_for
    from security.secret_file import read_secret_file
    from settings import get_settings

    settings = get_settings()
    key = read_secret_file(settings.llama_api_key_file)
    profile = profile_for(settings.model_path)
    counter = LlamaServerTokenCounter(settings.model_base_url, api_key=lambda: key,
                                      template_kwargs=profile.chat_template_kwargs)
    try:
        info = counter.context_info()
    except LLMError as error:
        pytest.skip(f"llama-server not available: {error.cause}")
    client = OpenAI(base_url=settings.model_base_url, api_key=key or "no-key", max_retries=0, timeout=300)
    return {"counter": counter, "client": client, "profile": profile, "info": info}


TOOLS = [{"type": "function", "function": {
    "name": "calculate_area", "description": "Area of a rectangle.",
    "parameters": {"type": "object", "properties": {"width": {"type": "number"}, "height": {"type": "number"}},
                   "required": ["width", "height"]}}}]


def test_count_equals_the_servers_prompt_tokens(live):
    messages = [{"role": "system", "content": "You are SOLOMON. Be brief."},
                {"role": "user", "content": "Сколько будет площадь прямоугольника 3 на 4? Answer in one word."}]
    counted = live["counter"].count_prompt(messages, TOOLS)

    response = live["client"].chat.completions.create(
        model="local-model", messages=messages, tools=TOOLS, max_tokens=64, temperature=0,
        extra_body=live["profile"].extra_body() or None,
    )

    assert response.usage.prompt_tokens == counted


def test_oversized_prompt_is_a_structured_overflow(live):
    import openai

    from llm.errors import ErrorCode, classify, overflow_details

    n_ctx = live["info"].n_ctx
    text = "word " * (n_ctx + 500)
    with pytest.raises(openai.BadRequestError) as raised:
        live["client"].chat.completions.create(model="local-model", max_tokens=8,
                                               messages=[{"role": "user", "content": text}],
                                               extra_body=live["profile"].extra_body() or None)
    details = overflow_details(raised.value)
    assert details is not None and details["n_ctx"] == n_ctx and details["n_prompt_tokens"] > n_ctx
    assert classify(raised.value).code is ErrorCode.CONTEXT_OVERFLOW


def test_tokenize_answers_during_generation(live):
    done = threading.Event()

    def generate():
        try:
            live["client"].chat.completions.create(
                model="local-model", max_tokens=400, temperature=0.7,
                messages=[{"role": "user", "content": "Write a long story about a lighthouse."}],
                extra_body=live["profile"].extra_body() or None)
        finally:
            done.set()

    worker = threading.Thread(target=generate)
    worker.start()
    time.sleep(1.0)
    started = time.monotonic()
    count = live["counter"].count_text(f"a fresh text {time.time()}")
    elapsed = time.monotonic() - started
    generating = not done.is_set()
    worker.join(timeout=120)

    assert count > 0
    assert generating, "generation finished before the count; the check proved nothing"
    assert elapsed < 2.0, f"/tokenize waited {elapsed:.1f}s for the generation"
