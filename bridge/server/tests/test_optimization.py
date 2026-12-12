"""Regression tests for stream parsing, local diagnostics and request isolation."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app import create_app
from auth import token_manager
from config import Config
from provider import genai, usage
from provider.streaming import iter_genai_events
from provider.diagnostics import RequestLog
from tests.test_bridge_regressions import TerminalResponse, token
from tests.test_thinking import Reply, Token


def test_diagnostics_require_local_key_but_never_attempt_renewal():
    client = create_app(Config(None, api_key="local")).test_client()
    for path in ("/diagnostics", "/context"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"x-api-key":"local"}).status_code == 200


def test_timing_excludes_input_and_output_and_tracks_active(monkeypatch):
    started, release = Event(), Event()
    def answer(*args, **kw):
        started.set()
        assert release.wait(3)
        return Reply("private reply")
    monkeypatch.setattr(genai.requests, "post", answer)
    cfg = Config(Token(), request_interval=0)
    app = create_app(cfg)
    with ThreadPoolExecutor(max_workers=1) as pool:
        call = pool.submit(app.test_client().post, "/v1/responses", json={
            "model":"deepseek-pro", "input":"private input", "prompt_cache_key":"private conversation"})
        try:
            assert started.wait(2)
            info = app.test_client().get("/diagnostics").json
            assert info["active"][0]["phase"] == "submitted"
        finally:
            release.set()
        assert call.result().status_code == 200
    info = app.test_client().get("/diagnostics").json
    assert not info["active"] and "private" not in json.dumps(info)
    record = info["recent"][0]
    assert record["result"] == "completed" and record["lane"] == "chat"
    assert record["admitted_ms"] <= record["headers_ms"] <= record["first_text_ms"] <= record["elapsed_ms"]
    assert info["cache"]["entries"] == 1


def test_bounded_failure_trace(monkeypatch):
    monkeypatch.setattr(genai.requests, "post", lambda *a, **k: Reply(""))
    cfg = Config(Token(), request_interval=0, diagnostics=RequestLog(2))
    client = create_app(cfg).test_client()
    for i in range(3):
        reply = client.post("/translation/v1/chat/completions", json={"messages":[{"role":"user","content":"example"}]})
        assert reply.status_code == 502 and reply.json["error"]["code"] == "reasoning_only"
    records = client.get("/diagnostics").json["recent"]
    assert len(records) == 2
    assert all(r["lane"] == "translation" and r["result"] == "reasoning_only" for r in records)


def test_malformed_event_cannot_be_skipped_between_tool_fragments(monkeypatch):
    response = TerminalResponse([b'data: {"choices":[{"delta":{"content":"part"}}]}',
                                 b'data: {broken', b'data: [DONE]'])
    monkeypatch.setattr(genai.requests, "post", lambda *a, **k: response)
    client = create_app(Config(Token(), request_interval=0)).test_client()
    reply = client.post("/v1/responses",json={"model":"deepseek-pro","input":"test","stream":True,
        "tools":[{"type":"function","name":"read","parameters":{"type":"object"}}]})
    data = reply.get_data(as_text=True)
    assert "response.failed" in data and "response.function_call" not in data
    assert response.closed


def test_stream_heartbeats_and_chunked_encoding():
    reply = TerminalResponse([b':ping', b'event: message', b'data: {"usage":{"prompt_tokens":3}}', b'data: [DONE]'])
    reply.headers = {"Transfer-Encoding":"chunked"}
    assert len(list(iter_genai_events(reply))) == 2 and reply.closed


@pytest.mark.parametrize("source", ["中英文 mixed test 123", "🍊🍊xyz", "z" * 999, "文" * 500])
def test_utf8_estimator_preserves_old_count(source):
    import re
    pattern = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
    assert usage.estimate_text(source) == len(pattern.findall(source)) + (len(pattern.sub("", source).encode()) + 2) // 3


def test_reported_usage_skips_full_history_estimation(monkeypatch):
    monkeypatch.setattr(usage, "estimate_messages", lambda *a: pytest.fail("Rescanned history"))
    counts, source = usage.make_usage([], reported={"input_tokens":11,"output_tokens":3})
    assert counts["total_tokens"] == 14 and not source["is_estimate"]


def test_decrypt_once_and_detect_same_size_replacement(monkeypatch, tmp_path):
    path = tmp_path / "credentials"
    calls = []
    def decode(value):
        calls.append(value)
        return value
    monkeypatch.setattr(token_manager, "decode", decode)
    path.write_text(token(2100000000))
    m = token_manager.FileTokenManager(path)
    a = m.get_token()
    assert m.get_token() == a and len(calls) == 1
    path.write_text(token(2100000001))
    assert m.get_token() != a and len(calls) == 2


def test_renewal_never_replays_partial_stream(monkeypatch):
    calls = []
    def submit(*a, **kw):
        calls.append(1)
        return TerminalResponse([b'data: {"choices":[{"delta":{"content":"half"}}]}',
                                 b'data: {"success":false,"code":401}'])
    monkeypatch.setattr(genai.requests,"post",submit)
    app = create_app(Config(Token(),request_interval=0))
    r = app.test_client().post("/v1/responses",json={"model":"deepseek-pro","input":"example"})
    assert r.status_code == 502 and r.json["error"]["code"] == "login_failed" and len(calls) == 1
