import json

import pytest

from app import create_app
from config import Config
from provider import genai
from provider.usage import estimate_text, make_usage
from tests.test_thinking import Reply, Token


def test_estimates_cover_cjk_and_reject_placeholder_zero_usage():
    assert estimate_text("中文汉字") >= 4
    messages = [{"role": "system", "content": "要求" * 100}, {"role": "user", "content": "问题"}]
    usage, source = make_usage(messages, "回答", reported={"prompt_tokens": 0, "completion_tokens": 0})
    assert usage["prompt_tokens"] > 200 and usage["completion_tokens"] >= 2
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert source["input_source"] == "estimated" and source["is_estimate"]


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
def test_real_upstream_usage_is_preserved_when_present_before_completion(monkeypatch, protocol, stream):
    class ReportedReply(Reply):
        def iter_lines(self, **kwargs):
            yield ("data: " + json.dumps({"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}],
                                          "usage": {"prompt_tokens": 1234, "completion_tokens": 88}})).encode()

    monkeypatch.setattr(genai.requests, "post", lambda *args, **kwargs: ReportedReply("OK"))
    client = create_app(Config(Token(), request_interval=0)).test_client()
    path = "/v1/chat/completions" if protocol == "openai" else "/v1/messages"
    response = client.post(path, json={"model": "DeepSeek-V4.1-Flash", "stream": stream,
                                       "messages": [{"role": "user", "content": "test"}]})
    text = response.get_data(as_text=True)
    assert response.status_code == 200
    if stream:
        events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ") and line[6:] != "[DONE]"]
        result = next(e for e in reversed(events) if e.get("schoolapi_usage"))
    else:
        result = response.json
    usage = result["usage"]
    assert usage.get("prompt_tokens", usage.get("input_tokens")) == 1234
    assert usage.get("completion_tokens", usage.get("output_tokens")) == 88
    assert result["schoolapi_usage"]["input_source"] == "upstream"


def test_count_tokens_covers_injected_tools_without_a_generation(monkeypatch):
    monkeypatch.setattr(genai.requests, "post", lambda *a, **k: pytest.fail("Counting must not generate"))
    client = create_app(Config(Token())).test_client()
    body = {"model": "DeepSeek-V4.1-Flash", "system": "系统说明", "messages": [{"role": "user", "content": "你好"}]}
    plain = client.post("/v1/messages/count_tokens", json=body).json
    tools = client.post("/v1/messages/count_tokens", json={**body, "tools": [{"name": "read", "description": "读文件",
                            "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}]}).json
    assert tools["input_tokens"] > plain["input_tokens"] + 100
    assert tools["schoolapi_usage"]["input_source"] == "estimated"
    def broken_conversion(*args, **kwargs):
        raise ValueError("invalid count request")
    monkeypatch.setattr("api.messages.anthropic_messages_to_genai_format", broken_conversion)
    failed = client.post("/v1/messages/count_tokens", json=body)
    assert failed.status_code == 502 and "input_tokens" not in failed.json


def test_context_status_uses_a_declared_budget_and_records_full_request(monkeypatch):
    monkeypatch.setattr(genai.requests, "post", lambda *a, **k: Reply("已读"))
    client = create_app(Config(Token(), request_interval=0)).test_client()
    model = client.get("/v1/models").json["data"][0]
    assert model["context_window"] == 524288
    assert model["context_window_source"] == "local_working_budget_not_verified_school_limit"
    response = client.post("/v1/messages", json={"model": "DeepSeek-V4.1-Flash", "stream": False,
                   "system": "完整系统说明" * 500, "messages": [{"role": "user", "content": "读完了吗"}]})
    assert response.status_code == 200
    status = client.get("/context").json
    assert status["recommended_compaction_tokens"] == 367001
    assert not status["school_hard_limit_verified"]
    assert status["recent_requests"]["DeepSeek-V4.1-Flash"]["prompt_tokens"] > 3000
