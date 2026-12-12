import base64
import json
import threading
import time

import pytest
import requests

from app import create_app
from auth.credentials import prompt_and_save_token
from auth.token_manager import FileTokenManager, TokenExpiredError, TokenManager
from config import Config, ModelInfo, model_registry
from provider import genai
from provider.streaming import iter_genai_lines, stream_with_keepalive, UpstreamIdleTimeout


def token(expiry):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"e30.{payload}.signature"


class TerminalResponse:
    status_code = 200
    text = ""

    def __init__(self, lines):
        self.lines = lines
        self.closed = False

    def iter_lines(self, **kwargs):
        yield from self.lines
        raise AssertionError("Read past the protocol completion marker")

    def close(self):
        self.closed = True


@pytest.mark.parametrize("lines", [
    [b'data: {"choices":[{"delta":{"content":"done"},"finish_reason":"stop"}]}'],
    [b"data: [DONE]"],
])
def test_completion_does_not_wait_for_http_close(lines):
    response = TerminalResponse(lines)
    assert len(list(iter_genai_lines(response))) == 1
    assert response.closed


def test_dropped_stream_is_an_error():
    response = TerminalResponse([])
    response.iter_lines = lambda **kwargs: iter([])
    with pytest.raises(requests.exceptions.ConnectionError):
        list(iter_genai_lines(response))
    assert response.closed


def test_upstream_heartbeats_cannot_occupy_the_queue_forever(monkeypatch):
    ticks = iter([0, 10, 61])
    monkeypatch.setattr("provider.streaming.time.monotonic", lambda: next(ticks))
    response = TerminalResponse([b": ping", b": ping"])
    with pytest.raises(UpstreamIdleTimeout):
        list(iter_genai_lines(response))
    assert response.closed


def test_socket_read_timeout_is_not_retried_as_a_transient_disconnect():
    response = TerminalResponse([])

    def timed_out(**kwargs):
        raise requests.exceptions.ConnectionError("Read timed out")
        yield

    response.iter_lines = timed_out
    with pytest.raises(UpstreamIdleTimeout):
        list(iter_genai_lines(response))
    assert response.closed


@pytest.mark.parametrize("failures, expected_attempts, completed", [
    ([requests.exceptions.ConnectTimeout], 2, True),
    ([requests.exceptions.ConnectTimeout, requests.exceptions.ConnectTimeout], 2, False),
    ([requests.exceptions.ReadTimeout], 1, False),
    ([requests.exceptions.ConnectionError], 1, False),
])
def test_responses_only_retries_connection_timeout_once(monkeypatch, failures, expected_attempts, completed):
    posted = []

    def post(*args, **kwargs):
        posted.append(kwargs["json"])
        if len(posted) <= len(failures):
            raise failures[len(posted) - 1]("Read timed out")
        return TerminalResponse([b'data: {"choices":[{"delta":{"content":"connected"},"finish_reason":"stop"}]}'])

    monkeypatch.setattr(genai.requests, "post", post)
    monkeypatch.setattr(genai.time, "sleep", lambda _: None)
    config = Config(TokenManager(token(time.time() + 3600)), request_interval=0)
    response = create_app(config).test_client().post("/v1/responses", json={
        "model": "DeepSeek-V4.1-Flash", "input": "Synthetic message", "prompt_cache_key": "stable-session", "stream": True,
    })
    events = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")]
    assert len(posted) == expected_attempts
    assert all(body == posted[0] for body in posted)
    assert events[-1]["type"] == ("response.completed" if completed else "response.failed")
    if completed:
        assert events[-1]["response"]["output"][0]["content"][0]["text"] == "connected"


@pytest.mark.parametrize("thinking, seconds", [(True, 180), (False, 60)])
def test_school_read_timeout_reports_phase_and_compaction_hint(monkeypatch, thinking, seconds):
    model = ModelInfo("school-test", "School test", "xinference", 8192, None, supports_thinking=True)
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: {model.id: model})
    posted = []

    def post(*args, **kwargs):
        posted.append(kwargs["timeout"])
        raise requests.exceptions.ReadTimeout("private transport detail")

    monkeypatch.setattr(genai.requests, "post", post)
    config = Config(TokenManager(token(time.time() + 3600)), request_interval=0)
    response = create_app(config).test_client().post("/v1/responses", json={
        "model": model.id, "input": "x" * 400001, "stream": True, "thinking": thinking,
    })
    events = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")]
    assert posted == [(15, seconds)]
    assert events[-1]["type"] == "response.failed"
    message = events[-1]["response"]["error"]["message"]
    assert f"did not start responding for {model.id} within {seconds}s" in message
    assert "timed out" in message and "/compact" in message and "private transport detail" not in message


def test_stream_timeout_preserves_partial_output_without_replay(monkeypatch):
    posted = []
    upstream = TerminalResponse([])

    def timed_out(**kwargs):
        yield b'data: {"choices":[{"delta":{"content":"partial"}}]}'
        raise requests.exceptions.ConnectionError("Read timed out")

    def post(*args, **kwargs):
        posted.append(kwargs["json"])
        upstream.iter_lines = timed_out
        return upstream

    monkeypatch.setattr(genai.requests, "post", post)
    config = Config(TokenManager(token(time.time() + 3600)), request_interval=0)
    response = create_app(config).test_client().post("/v1/responses", json={
        "model": "DeepSeek-V4.1-Flash", "input": "Synthetic message", "stream": True,
    })
    events = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")]
    assert len(posted) == 1 and upstream.closed
    assert events[-1]["type"] == "response.failed"
    failed = events[-1]["response"]
    assert "stopped sending output" in failed["error"]["message"]
    assert failed["output"][0]["content"][0]["text"] == "partial"
    assert failed["output"][0]["status"] == "incomplete"


def test_failed_model_releases_the_serial_queue():
    config = Config(None, request_interval=0)

    def unavailable():
        raise UpstreamIdleTimeout("no output")
        yield

    with pytest.raises(UpstreamIdleTimeout):
        list(stream_with_keepalive(unavailable(), config, "ping"))
    assert list(stream_with_keepalive(iter_source(), config, "ping")) == ["working model"]


def iter_source():
    yield "working model"


def test_model_discovery_includes_school_display_names():
    client = create_app(Config(TokenManager("e30.e30.signature"))).test_client()
    model = client.get("/v1/models").json["data"][0]
    assert model["name"] == model["id"]
    assert model["max_tokens"] == 8192


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("recovers", [True, False])
def test_empty_completed_reply_recovers_or_reports_error(monkeypatch, protocol, recovers):
    from provider import anthropic
    module = genai if protocol == "openai" else anthropic
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        text = "recovered" if recovers and len(attempts) == 2 else ""
        return TerminalResponse([("data: " + json.dumps({"choices": [
            {"delta": {"content": text}, "finish_reason": "stop"}
        ]})).encode()])

    monkeypatch.setattr(module.requests, "post", post)
    client = create_app(Config(TokenManager(token(time.time() + 3600)), request_interval=0)).test_client()
    path = "/v1/chat/completions" if protocol == "openai" else "/v1/messages"
    response = client.post(path, json={"model": "DeepSeek-V4.1-Flash", "stream": True,
                                      "messages": [{"role": "user", "content": "test"}]})
    data = response.get_data(as_text=True)
    if protocol == "openai":
        assert len(attempts) == 1
        assert "empty response" in data and "recovered" not in data
        return
    assert len(attempts) == (2 if recovers else 3)
    assert ("recovered" in data) == recovers
    if not recovers:
        assert "empty response after 3 attempts" in data


def test_saved_credentials_reload_after_expiry(tmp_path):
    path = tmp_path / "login.txt"
    path.write_text(token(time.time() - 100), encoding="utf-8")
    manager = FileTokenManager(path)
    with pytest.raises(TokenExpiredError):
        manager.get_token()
    renewed = token(time.time() + 3600)
    path.write_text(renewed, encoding="utf-8")
    assert manager.get_token() == renewed


def test_password_with_dots_is_recognized_as_credentials():
    assert TokenManager("example@a.b.c").mode == "credential"


def test_login_prompt_saves_callback_token_without_echo(tmp_path, monkeypatch, capsys):
    value = token(time.time() + 3600)
    monkeypatch.setattr("auth.credentials.getpass.getpass", lambda prompt: "https://genai.shanghaitech.edu.cn/?token=" + value)
    path = tmp_path / "credentials" / "login.txt"
    prompt_and_save_token(path)
    from auth.local_store import read_secret
    import os
    assert read_secret(path).strip() == value
    if os.name == "nt":
        assert value not in path.read_text()
    assert value not in capsys.readouterr().out


def test_health_and_invalid_local_key_do_not_trigger_school_login(tmp_path):
    app = create_app(Config(FileTokenManager(tmp_path / "missing.txt"), api_key="local-key"))
    client = app.test_client()
    assert client.get("/health").status_code == 200
    for path in ("/v1/messages", "/messages", "/reset"):
        response = client.post(path, json={"messages": []})
        assert response.status_code == 401
        assert response.json["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("envelope", ["xml", "json"])
def test_openai_terminal_chunk_preserves_tool_arguments(monkeypatch, envelope):
    reply = '<tool_call>{"name":"pwsh","arguments":{"command":"Get-Random -Minimum 100000 -Maximum 1000000"}}</tool_call>'
    if envelope == "json":
        reply = reply.removeprefix("<tool_call>").removesuffix("</tool_call>")
    response = TerminalResponse([
        ("data: " + json.dumps({"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]})).encode()
    ])
    monkeypatch.setattr(genai.requests, "post", lambda *args, **kwargs: response)
    config = Config(TokenManager(token(time.time() + 3600)), request_interval=0)
    chunks = list(genai.stream_genai_response_with_tools("test", [{"role": "user", "content": "test"}],
                                                       "DeepSeek-V4.1-Flash", 2048, config, {"pwsh"}))
    events = [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith("data: ") and "[DONE]" not in chunk]
    call = next(event["choices"][0]["delta"]["tool_calls"][0] for event in events
                if "tool_calls" in event["choices"][0]["delta"])
    assert json.loads(call["function"]["arguments"])["command"].startswith("Get-Random")
    assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_no_declared_operations_cannot_produce_an_executable_request():
    from tools.parsing import extract_tool_calls
    text = '{"name":"pwsh","arguments":{"command":"Get-Location"}}'
    assert extract_tool_calls(text, allowed_tool_names=set()) == (None, text)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_progress_and_fragmented_file_action_are_delivered_as_an_action(monkeypatch, protocol):
    from provider import anthropic
    module = genai if protocol == "openai" else anthropic
    text = '我先读取文件。' + json.dumps({"name": "read", "arguments": {"file_path": "D:\\vault\\笔记.md"}}, ensure_ascii=False)
    posts = []

    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        pieces = [text[index:index + 2] for index in range(0, len(text), 2)]
        return TerminalResponse([
            ("data: " + json.dumps({"choices": [{"delta": {"content": piece}, "finish_reason": None}]})).encode()
            for piece in pieces
        ] + [b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'])

    monkeypatch.setattr(module.requests, "post", post)
    client = create_app(Config(TokenManager(token(time.time() + 3600)), request_interval=0)).test_client()
    operation = {"name": "read", "description": "Read a file", "parameters": {"type": "object"}}
    body = {"model": "DeepSeek-V4.1-Flash", "stream": False,
            "messages": [{"role": "user", "content": "读取本机知识库"}]}
    if protocol == "openai":
        body["tools"] = [{"type": "function", "function": operation}]
        result = client.post("/v1/chat/completions", json=body).json
        assert result["choices"][0]["finish_reason"] == "tool_calls"
        action = result["choices"][0]["message"]["tool_calls"][0]
        assert json.loads(action["function"]["arguments"])["file_path"] == "D:\\vault\\笔记.md"
    else:
        body["tools"] = [{"name": "read", "description": "Read a file", "input_schema": {"type": "object"}}]
        result = client.post("/v1/messages", json=body).json
        assert result["stop_reason"] == "tool_use"
        action = next(block for block in result["content"] if block["type"] == "tool_use")
        assert action["input"]["file_path"] == "D:\\vault\\笔记.md"
    assert len(posts) == 1  # No synthetic user follow-up or extra generation.


def test_truncated_tool_request_never_becomes_an_action(monkeypatch):
    response = TerminalResponse([
        b'data: {"choices":[{"delta":{"content":"<tool_call>{"},"finish_reason":"length"}]}'
    ])
    monkeypatch.setattr(genai.requests, "post", lambda *args, **kwargs: response)
    config = Config(TokenManager(token(time.time() + 3600)), request_interval=0)
    chunks = list(genai.stream_genai_response_with_tools("test", [{"role": "user", "content": "test"}],
                                                       "DeepSeek-V4.1-Flash", 2048, config, {"pwsh"}))
    assert '"finish_reason": "error"' in "".join(chunks)
    assert '"finish_reason": "tool_calls"' not in "".join(chunks)


def test_waiting_stream_sends_heartbeats():
    ready = threading.Event()
    config = Config(None, request_interval=0)

    def source():
        ready.wait(2)
        yield "reply"

    stream = stream_with_keepalive(source(), config, ": ping\n\n", heartbeat_seconds=0.01)
    assert next(stream) == ": ping\n\n"
    ready.set()
    assert list(stream) == ["reply"]


def test_streams_are_serialized():
    entered = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    config = Config(None, request_interval=0)

    def first_source():
        entered.set()
        release.wait(2)
        yield "first"

    def second_source():
        second_entered.set()
        yield "second"

    first = stream_with_keepalive(first_source(), config, "ping", 0.01)
    assert next(first) == "ping"
    assert entered.is_set()
    second = stream_with_keepalive(second_source(), config, "ping", 0.01)
    assert next(second) == "ping"
    assert not second_entered.is_set()
    release.set()
    assert list(first) == ["first"]
    assert list(second) == ["second"]
