"""llm.py: fallback chain, error classes, JSON parsing, request size. No network: requests.post is faked."""
import logging

import pytest
import requests

from scrollsaver import config, llm
from scrollsaver.models import ModelUnavailable, QuotaExhausted

KEYS = {
    "GEMINI_API_KEY": "test-gemini-key-123456",
    "OPENROUTER_API_KEY": "test-openrouter-key-456789",
    "FREELLMAPI_API_KEY": "test-freellm-key-987654",
}
GEMINI_HOST = "generativelanguage.googleapis.com"
OPENROUTER_HOST = "openrouter.ai"
FREE_HOST = "127.0.0.1"


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def gemini_ok(text):
    return FakeResp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def openrouter_ok(text):
    return FakeResp(200, {"choices": [{"message": {"content": text}}]})


class Net:
    """Replies per host. Each host has a list; when it runs out, the host answers 503."""

    def __init__(self):
        self.calls = []
        self.replies = {GEMINI_HOST: [], OPENROUTER_HOST: [], FREE_HOST: []}

    def __call__(self, url, headers=None, json=None, timeout=None, **_):
        self.calls.append({"url": url, "headers": headers or {}, "json": json, "timeout": timeout})
        host = next(h for h in self.replies if h in url)
        queue = self.replies[host]
        if not queue:
            return FakeResp(503)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def hosts(self):
        return [c["url"] for c in self.calls]


@pytest.fixture
def net(monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    fake = Net()
    monkeypatch.setattr(llm.requests, "post", fake)
    return fake


def test_first_gemini_answer_is_returned_with_model_name(net):
    net.replies[GEMINI_HOST] = [gemini_ok('{"items": [{"name": "Remotion"}]}')]
    obj, model = llm.generate_json("prompt", [], system="rules")
    assert obj == {"items": [{"name": "Remotion"}]}
    assert model == "gemini-3.8-flash"
    assert len(net.calls) == 1


def test_key_is_sent_in_header_not_in_url(net):
    net.replies[GEMINI_HOST] = [gemini_ok("{}")]
    llm.generate_json("prompt")
    call = net.calls[0]
    assert call["headers"]["x-goog-api-key"] == KEYS["GEMINI_API_KEY"]
    assert KEYS["GEMINI_API_KEY"] not in call["url"]
    assert call["timeout"] == config.LLM_TIMEOUT
    assert call["json"]["generationConfig"]["responseMimeType"] == "application/json"
    assert "maxOutputTokens" not in call["json"]["generationConfig"]


def test_images_go_as_inline_data_parts_and_system_instruction(net, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8fake")
    net.replies[GEMINI_HOST] = [gemini_ok("{}")]
    llm.generate_json("the prompt", [img], system="the rules")
    body = net.calls[0]["json"]
    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": "the prompt"}
    assert parts[1]["inline_data"]["mime_type"] == "image/jpeg"
    assert parts[1]["inline_data"]["data"] == "/9hmYWtl"  # base64 of the bytes above
    assert body["systemInstruction"] == {"parts": [{"text": "the rules"}]}


def test_503_moves_to_next_gemini_model(net):
    net.replies[GEMINI_HOST] = [FakeResp(503), gemini_ok("{}")]
    _, model = llm.generate_json("prompt")
    assert model == "gemini-3.6-flash"
    assert len(net.calls) == 2


def test_429_then_backup_answers_without_quota_error(net):
    net.replies[GEMINI_HOST] = [FakeResp(429, {"error": {"details": [{"retryDelay": "37s"}]}})] * 4
    net.replies[OPENROUTER_HOST] = [openrouter_ok('{"items": []}')]
    obj, model = llm.generate_json("prompt")
    assert obj == {"items": []}
    assert model == config.OPENROUTER_VISION_MODELS[0]


def test_all_429_raises_quota_exhausted_with_largest_delay(net):
    net.replies[GEMINI_HOST] = [FakeResp(429, {"error": {"details": [{"retryDelay": "37s"}]}})] * 4
    net.replies[OPENROUTER_HOST] = [FakeResp(429, headers={"Retry-After": "120"})] * 3
    net.replies[FREE_HOST] = [FakeResp(429)]
    with pytest.raises(QuotaExhausted) as info:
        llm.generate_json("prompt")
    assert info.value.retry_after == 120


def test_429_without_any_delay_uses_default(net):
    net.replies[GEMINI_HOST] = [FakeResp(429)] * 4
    with pytest.raises(QuotaExhausted) as info:
        llm.generate_json("prompt")
    assert info.value.retry_after == llm.DEFAULT_RETRY_AFTER


def test_mixed_failures_without_429_raise_model_unavailable(net):
    net.replies[GEMINI_HOST] = [FakeResp(500), FakeResp(404), FakeResp(400), FakeResp(503)]
    net.replies[OPENROUTER_HOST] = [FakeResp(503)] * 3
    net.replies[FREE_HOST] = [requests.ConnectionError("refused")]
    with pytest.raises(ModelUnavailable):
        llm.generate_json("prompt")


def test_timeout_moves_on(net):
    net.replies[GEMINI_HOST] = [requests.Timeout("slow")] * 4
    net.replies[OPENROUTER_HOST] = [openrouter_ok('{"items": []}')]
    _, model = llm.generate_json("prompt")
    assert model == config.OPENROUTER_VISION_MODELS[0]


def test_missing_keys_skip_providers_without_calls(net, monkeypatch):
    for name in KEYS:
        monkeypatch.delenv(name)
    with pytest.raises(ModelUnavailable):
        llm.generate_json("prompt")
    assert net.calls == []


def test_bad_json_is_retried_once_then_succeeds(net):
    net.replies[GEMINI_HOST] = [gemini_ok("sorry, no JSON here"), gemini_ok('{"items": []}')]
    obj, model = llm.generate_json("prompt")
    assert obj == {"items": []}
    assert model == "gemini-3.8-flash"
    assert len(net.calls) == 2


def test_two_bad_answers_move_to_next_model(net):
    net.replies[GEMINI_HOST] = [gemini_ok("nope"), gemini_ok("still nope")]
    net.replies[OPENROUTER_HOST] = [openrouter_ok('{"ok": 1}')]
    obj, _ = llm.generate_json("prompt")
    assert obj == {"ok": 1}
    # Model 1 is tried twice (both bad), models 2-4 once each (503).
    assert sum(1 for c in net.calls if GEMINI_HOST in c["url"]) == 5


def test_blocked_or_empty_gemini_answer_is_not_success(net):
    blocked = FakeResp(200, {"promptFeedback": {"blockReason": "SAFETY"}})
    empty = FakeResp(200, {"candidates": [{"content": {"parts": [{"text": "  "}]}}]})
    net.replies[GEMINI_HOST] = [blocked, empty, blocked, empty]
    net.replies[OPENROUTER_HOST] = [openrouter_ok('{"x": 2}')]
    obj, _ = llm.generate_json("prompt")
    assert obj == {"x": 2}


def test_openrouter_200_with_error_body_429_is_quota(net):
    net.replies[GEMINI_HOST] = [FakeResp(503)] * 4
    net.replies[OPENROUTER_HOST] = [FakeResp(200, {"error": {"code": 429, "message": "rate"}})]
    net.replies[FREE_HOST] = [FakeResp(503)]
    with pytest.raises(QuotaExhausted):
        llm.generate_json("prompt")


def test_openrouter_200_with_other_error_body_moves_on(net):
    net.replies[GEMINI_HOST] = [FakeResp(503)] * 4
    net.replies[OPENROUTER_HOST] = [FakeResp(200, {"error": {"code": 502}}), openrouter_ok('{"a": 1}')]
    obj, _ = llm.generate_json("prompt")
    assert obj == {"a": 1}


def test_freellmapi_is_text_only_and_marked(net, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"x")
    net.replies[GEMINI_HOST] = [FakeResp(503)] * 4
    net.replies[OPENROUTER_HOST] = [FakeResp(503)] * 3
    net.replies[FREE_HOST] = [FakeResp(200, {"choices": [{"message": {"content": '{"items": []}'}}]})]
    _, model = llm.generate_json("prompt", [img], system="rules")
    assert model == "freellmapi/auto (text only)"
    body = net.calls[-1]["json"]
    assert body["model"] == "auto"
    assert "image_url" not in str(body)
    assert net.calls[-1]["headers"]["Authorization"] == f"Bearer {KEYS['FREELLMAPI_API_KEY']}"


def test_parse_json_handles_fences_and_prose():
    assert llm.parse_json('Sure!\n```json\n{"a": 1}\n```') == {"a": 1}
    assert llm.parse_json('[{"name": "x"}]') == {"items": [{"name": "x"}]}
    assert llm.parse_json('see note [1] then {"a": 2}') == {"a": 2}


def test_parse_json_rejects_text_without_object():
    with pytest.raises(ValueError):
        llm.parse_json("no json at all")


def test_fit_images_keeps_order_and_budget(monkeypatch):
    monkeypatch.setattr(llm, "MAX_IMAGE_BYTES", 25)
    pics = [("image/jpeg", bytes([i]) * 10) for i in range(5)]
    picked = llm._fit_images(pics)
    assert len(picked) == 2
    assert sum(len(d) for _, d in picked) <= 25
    assert picked[0][1][0] == 0          # first image kept
    assert picked[0] in pics and picked[1] in pics


def test_request_images_are_limited_to_budget(net, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "MAX_IMAGE_BYTES", 25)
    paths = []
    for i in range(5):
        p = tmp_path / f"{i}.png"
        p.write_bytes(bytes([i]) * 10)
        paths.append(p)
    net.replies[GEMINI_HOST] = [gemini_ok("{}")]
    llm.generate_json("prompt", paths)
    parts = net.calls[0]["json"]["contents"][0]["parts"]
    assert len([p for p in parts if "inline_data" in p]) == 2


def test_secrets_never_reach_logs_or_urls(net, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    key = KEYS["GEMINI_API_KEY"]
    net.replies[GEMINI_HOST] = [requests.ConnectionError(f"boom {key}")] * 4
    net.replies[OPENROUTER_HOST] = [requests.ConnectionError(f"boom {KEYS['OPENROUTER_API_KEY']}")] * 3
    net.replies[FREE_HOST] = [requests.ConnectionError("down")]
    with pytest.raises(ModelUnavailable):
        llm.generate_json("prompt")
    assert key not in caplog.text
    assert KEYS["OPENROUTER_API_KEY"] not in caplog.text
    assert all(key not in c["url"] for c in net.calls)


def test_odd_shapes_in_answers_move_on_instead_of_crashing(net):
    net.replies[GEMINI_HOST] = [FakeResp(200, {"candidates": [{"content": "text"}]}),
                                FakeResp(200, {"candidates": [{"content": {"parts": [{"text": None}]}}]}),
                                FakeResp(200, {"candidates": {"not": "a list"}}),
                                FakeResp(200, {"promptFeedback": "odd"})]
    net.replies[OPENROUTER_HOST] = [FakeResp(200, {"choices": [{"message": "oops"}]}),
                                    FakeResp(200, {"choices": {"a": 1}})]
    net.replies[FREE_HOST] = [openrouter_ok('{"ok": 3}')]
    obj, model = llm.generate_json("prompt")
    assert obj == {"ok": 3} and model == "freellmapi/auto (text only)"


def test_deeply_nested_answer_is_not_a_crash():
    with pytest.raises(ValueError):
        llm.parse_json("[" * 5000)


def test_all_images_dropped_is_reported_as_text_only(net, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "MAX_IMAGE_BYTES", 5)
    img = tmp_path / "big.jpg"
    img.write_bytes(b"x" * 10)
    net.replies[GEMINI_HOST] = [gemini_ok('{"items": []}')]
    _, model = llm.generate_json("prompt", [img])
    assert model == "gemini-3.8-flash" + llm.TEXT_ONLY
    assert not any("inline_data" in p for p in net.calls[0]["json"]["contents"][0]["parts"])


class FakeClock:
    """Stands in for time.monotonic. Each network call (see slow_net) moves it forward."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def slow_net(monkeypatch, net):
    clock = FakeClock()
    monkeypatch.setattr(llm.time, "monotonic", clock)
    timeouts = []

    def slow_post(url, headers=None, json=None, timeout=None, **_):
        timeouts.append(timeout)
        clock.now += 300                      # every model call takes 5 minutes
        raise requests.Timeout("slow model")

    monkeypatch.setattr(llm.requests, "post", slow_post)
    return clock, timeouts, net


def test_overall_deadline_ends_the_chain_with_model_unavailable(slow_net):
    clock, timeouts, _ = slow_net
    with pytest.raises(ModelUnavailable):
        llm.generate_json("prompt")
    # Two calls fit in the 6 minute budget. The rest of the chain is never tried.
    assert len(timeouts) == 2
    assert timeouts[0] == config.LLM_TIMEOUT
    assert timeouts[1] <= llm.GENERATE_DEADLINE - 300        # the second call only gets the time left


def test_timed_out_model_is_not_retried(net):
    net.replies[GEMINI_HOST] = [requests.Timeout("slow"), gemini_ok('{"ok": 1}')]
    obj, model = llm.generate_json("prompt")
    first_model_calls = [c for c in net.calls if "gemini-3.8-flash" in c["url"]]
    assert len(first_model_calls) == 1
    assert model == "gemini-3.6-flash" and obj == {"ok": 1}


def test_a_busy_model_is_tried_last_next_time(monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    net = Net()
    net.replies[GEMINI_HOST] = [FakeResp(503), gemini_ok('{"a": 1}'), gemini_ok('{"a": 2}')]
    monkeypatch.setattr(llm.requests, "post", net)
    first, second = config.GEMINI_MODELS[0], config.GEMINI_MODELS[1]
    assert llm.generate_json("x")[1] == second
    assert llm.generate_json("x")[1] == second      # the busy first model is not asked again
    assert sum(first in url for url in net.hosts()) == 1
