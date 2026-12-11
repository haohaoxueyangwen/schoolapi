import json

import pytest

from app import create_app
from config import Config, ModelInfo, model_registry
from provider import genai


class Token:
    mode = "static"

    def get_token(self):
        return "local-test-token"


class Reply:
    status_code = 200
    text = ""

    def __init__(self, content):
        self.content = content

    def iter_lines(self, **kwargs):
        for delta in ({"reasoning_content": "upstream explanation"}, {"content": self.content}):
            yield ("data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": None}]})).encode()
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'

    def close(self):
        pass


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tools", [False, True])
def test_default_thinking_preserves_real_reasoning_and_operations(monkeypatch, protocol, stream, tools):
    info = ModelInfo("test-model", "Test", "xinference", 8192, None, supports_thinking=True)
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: {info.id: info})
    posted = []

    def post(*args, **kwargs):
        posted.append(kwargs["json"])
        content = '{"name":"read","arguments":{"file_path":"C:/notes/entry.md"}}' if tools else "finished"
        return Reply(content)

    monkeypatch.setattr(genai.requests, "post", post)
    body = {"model": info.id, "stream": stream, "messages": [{"role": "user", "content": "test"}]}
    if tools:
        function = {"name": "read", "description": "Read file"}
        body["tools"] = ([{"type": "function", "function": {**function, "parameters": {"type": "object"}}}]
                         if protocol == "openai" else [{**function, "input_schema": {"type": "object"}}])
    path = "/v1/chat/completions" if protocol == "openai" else "/v1/messages"
    response = create_app(Config(Token(), request_interval=0)).test_client().post(path, json=body)
    text = response.get_data(as_text=True)
    assert response.status_code == 200
    assert len(posted) == 1 and posted[0]["thinking"] is True
    assert "tools" not in posted[0]
    assert "upstream explanation" in text
    from provider.usage import estimate_messages
    if stream:
        events = [json.loads(line[6:]) for line in text.splitlines()
                  if line.startswith("data: ") and line[6:] != "[DONE]"]
        sample = next(e for e in reversed(events) if e.get("usage"))
        usage = sample["usage"]
    else:
        usage = response.json["usage"]
    effective = posted[0]["messages"] + [{"role": "user", "content": posted[0]["chatInfo"]}]
    assert usage.get("prompt_tokens", usage.get("input_tokens")) == estimate_messages(effective)
    assert usage.get("completion_tokens", usage.get("output_tokens")) > 0
    if tools:
        assert "tool_calls" in text if protocol == "openai" else "tool_use" in text
        assert "C:/notes/entry.md" in text
    else:
        assert "finished" in text
    if protocol == "anthropic" and stream:
        events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
        starts = [e for e in events if e.get("type") == "content_block_start"]
        assert [e["index"] for e in starts] == [0, 1]
        assert starts[0]["content_block"]["type"] == "thinking"
        assert starts[1]["content_block"]["type"] == ("tool_use" if tools else "text")


@pytest.mark.parametrize("protocol,override", [
    ("openai", {"thinking": False}), ("openai", {"reasoning_effort": "none"}),
    ("anthropic", {"thinking": {"type": "disabled"}}),
])
@pytest.mark.parametrize("supported", [True, False])
def test_explicit_off_and_unsupported_models(monkeypatch, protocol, override, supported):
    info = ModelInfo("test-model", "Test", "xinference", 8192, None, supported)
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: {info.id: info})
    posted = []

    def post(*args, **kwargs):
        posted.append(kwargs["json"])
        return Reply("finished")

    monkeypatch.setattr(genai.requests, "post", post)
    path = "/v1/chat/completions" if protocol == "openai" else "/v1/messages"
    response = create_app(Config(Token(), request_interval=0)).test_client().post(path, json={
        "model": info.id, "stream": False, "messages": [{"role": "user", "content": "test"}], **override,
    })
    assert response.status_code == 200
    assert posted[0].get("thinking") is False if supported else "thinking" not in posted[0]


def test_model_discovery_carries_school_switch(monkeypatch):
    info = ModelInfo("test-model", "Test", "xinference", 8192, None, True)
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: {info.id: info})
    model = create_app(Config(Token())).test_client().get("/v1/models").json["data"][0]
    assert model["supports_thinking"] and model["thinking_default"]
