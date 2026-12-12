import json
import threading

import pytest
from flask import request
from werkzeug.serving import make_server

from app import create_app
from config import Config, ModelInfo, model_registry
from genai_types import new_chat_group_id
from provider import genai
from tests.test_responses import MODEL, TOOL
from tests.test_thinking import Reply, Token


@pytest.fixture
def captured(monkeypatch):
    posted = []
    monkeypatch.setattr(genai.requests, "post", lambda *a, **k: posted.append(k["json"]) or Reply("SESSION_OK"))
    return posted


@pytest.mark.parametrize("stream", [False, True])
def test_dsh_session_keys_separate_identical_new_chats_and_keep_existing_chat(captured, stream):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    groups = []
    for key in ("local-A", "local-B", "local-A"):
        response = client.post("/v1/responses", json={"model": MODEL, "input": "Identical first message",
            "prompt_cache_key": key, "store": False, "stream": stream})
        assert response.status_code == 200
        response.get_data()
        groups.append(response.headers["X-SchoolAPI-Chat-Group"])
    assert groups[0] == groups[2] != groups[1]
    assert [p["chatGroupId"] for p in captured] == groups
    assert "local-A" not in json.dumps(captured)


def test_mapping_survives_api_restart_and_old_chat_switching(captured):
    groups = []
    for _ in range(2):
        client = create_app(Config(Token(), request_interval=0)).test_client()
        result = client.post("/v1/responses", json={"model": MODEL, "input": "Continue",
                             "prompt_cache_key": "unchanged-session", "store": False})
        assert result.status_code == 200
        groups.append(result.headers["X-SchoolAPI-Chat-Group"])
    assert groups[0] == groups[1]


def test_previous_response_continues_its_school_conversation_and_rejects_cross_session(captured):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    initial = client.post("/v1/responses", json={"model": MODEL, "input": "One", "prompt_cache_key": "A"})
    response_id = initial.json["id"]
    continued = client.post("/v1/responses", json={"model": MODEL, "input": "Two", "previous_response_id": response_id})
    assert continued.status_code == 200
    assert continued.headers["X-SchoolAPI-Chat-Group"] == initial.headers["X-SchoolAPI-Chat-Group"]
    rejected = client.post("/v1/responses", json={"model": MODEL, "input": "Other", "previous_response_id": response_id,
                                                "prompt_cache_key": "B"})
    assert rejected.status_code == 400 and len(captured) == 2


def test_compacted_dsh_chat_opens_one_fresh_school_group_and_keeps_ownership(captured):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    def submit(content, key="local-chat", **extra):
        return client.post("/v1/responses", json={"model": MODEL, "input": content, "prompt_cache_key": key, **extra})

    older = submit("Initial history")
    checkpoint = {"role": "user", "type": "message", "content":
                  "This is an automatically generated checkpoint condensing an earlier span of the conversation.\n\n"
                  "<compacted-summary>Saved context</compacted-summary>"}
    current = {"role": "user", "type": "message", "content": "Continue"}
    compacted = submit([checkpoint, current])
    replay = submit([checkpoint, current, {**current, "content": "Continue again"}])
    continued = submit("Continue", previous_response_id=compacted.json["id"])
    other = submit("Continue", key="other-chat", previous_response_id=compacted.json["id"])

    assert [result.status_code for result in (older, compacted, replay, continued, other)] == [200, 200, 200, 200, 400]
    original_group, group, replay_group, continued_group = [post["chatGroupId"] for post in captured]
    assert original_group != group
    assert group == replay_group == continued_group


def test_stateless_responses_start_separate_school_conversations(captured):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    for _ in range(2):
        assert client.post("/v1/responses", json={"model": MODEL, "input": "same"}).status_code == 200
    assert captured[0]["chatGroupId"] != captured[1]["chatGroupId"]


@pytest.mark.parametrize("kind", ["header", "metadata"])
def test_chat_and_responses_share_an_explicit_client_session(captured, kind):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    headers = {"X-SchoolAPI-Session-ID": "one-client-session"} if kind == "header" else {}
    extra = {"metadata": {"schoolapi_session_id": "one-client-session"}} if kind == "metadata" else {}
    first = client.post("/v1/responses", headers=headers, json={"model": MODEL, "input": "One", **extra})
    second = client.post("/v1/chat/completions", headers=headers, json={"model": MODEL, "messages": [{"role": "user", "content": "Two"}], **extra})
    assert first.status_code == second.status_code == 200
    assert first.headers["X-SchoolAPI-Chat-Group"] == second.headers["X-SchoolAPI-Chat-Group"]


@pytest.mark.parametrize("extra", [{"prompt_cache_key": ""}, {"prompt_cache_key": 9},
    {"prompt_cache_key": "x" * 257}, {"metadata": {"session_id": ["wrong"]}}, {"metadata": ["wrong"]}, {"metadata": []}])
def test_bad_session_identity_is_rejected_before_generation(captured, extra):
    client = create_app(Config(Token(), request_interval=0)).test_client()
    response = client.post("/v1/responses", json={"model": MODEL, "input": "One", **extra})
    assert response.status_code == 400 and not captured


def test_tool_roundtrip_keeps_its_session_while_another_conversation_runs(monkeypatch):
    posted = []

    def post(*args, **kwargs):
        body = kwargs["json"]
        posted.append(body)
        return Reply("TOOL_DONE" if "operation_results" in body["chatInfo"] else
                     '{"name":"read","arguments":{"file_path":"synthetic.md"}}')

    monkeypatch.setattr(genai.requests, "post", post)
    client = create_app(Config(Token(), request_interval=0)).test_client()
    def first(key):
        return client.post("/v1/responses", json={"model": MODEL, "input": "Read", "tools": [TOOL], "prompt_cache_key": key})
    a, b = first("A"), first("B")
    call = next(item for item in a.json["output"] if item["type"] == "function_call")
    final = client.post("/v1/responses", json={"model": MODEL, "tools": [TOOL], "previous_response_id": a.json["id"],
        "prompt_cache_key": "A", "input": [{"type": "function_call_output", "call_id": call["call_id"], "output": "REAL_RESULT"}]})
    assert a.status_code == b.status_code == final.status_code == 200
    assert posted[0]["chatGroupId"] == posted[2]["chatGroupId"] != posted[1]["chatGroupId"]
    assert "REAL_RESULT" in posted[2]["chatInfo"]


def test_translation_ignores_chat_session_switches_and_keeps_its_dedicated_group(captured, monkeypatch):
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs:
        {"deepseek-pro": ModelInfo("deepseek-pro", "DeepSeek", "xinference", 8192, None, True)})
    client = create_app(Config(Token(), request_interval=0)).test_client()
    for key in ("A", "B"):
        response = client.post("/translation/v1/chat/completions", json={"model": MODEL,
            "messages": [{"role": "user", "content": "Translate"}], "prompt_cache_key": key})
        assert response.status_code == 200
    assert captured[0]["chatGroupId"] == captured[1]["chatGroupId"] == new_chat_group_id("translation")
    assert all(p["thinking"] is False for p in captured)


def test_actual_dsh_new_sessions_and_continuation_route_to_distinct_school_groups(tmp_path, captured):
    sdk = pytest.importorskip("deepseek_harness")
    yaml = pytest.importorskip("ruamel.yaml")
    app = create_app(Config(Token(), api_key="test-session-key", request_interval=0))
    request_keys = []
    @app.before_request
    def capture_identity():
        if request.path == "/v1/responses":
            request_keys.append(request.get_json().get("prompt_cache_key"))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    patch = tmp_path / "responses.patch.yml"
    provider = {"api": "openai-responses", "apiKeyEnv": "SCHOOLAPI_TEST_KEY",
        "baseURL": f"http://127.0.0.1:{server.server_port}/v1", "retryPolicy": {"mode": "normal", "maxRetries": 0},
        "compat": {"supportsDeveloperRole": False, "supportsStrictMode": True, "supportsLongCacheRetention": False},
        "models": [{"id": MODEL, "name": MODEL, "contextWindow": 524288, "maxTokens": 2048, "input": ["text"]}]}
    with patch.open("w", encoding="utf-8") as handle:
        yaml.YAML().dump([{"insert": [{"id": "llm-pi-ai", "name": "@deepseek-ai/dsh-llm-pi-ai",
                                      "config": {"providers": {"school-web": provider}}}]}], handle)
    try:
        with sdk.DeepSeekHarness(provider="school-web", model=MODEL, profile="sdk-minimal", cwd=str(tmp_path),
            dsh_home=str(tmp_path / "home"), patches=(str(patch),), env={"SCHOOLAPI_TEST_KEY": "test-session-key"},
            initialize_timeout_seconds=90, request_timeout_seconds=60) as harness:
            deadline = threading.Timer(60, harness.close)
            deadline.daemon = True
            deadline.start()
            try:
                a, b = harness.start_session(), harness.start_session()
                assert a.run("Reply SESSION_OK. Do not use tools.").final_response == "SESSION_OK"
                assert b.run("Reply SESSION_OK. Do not use tools.").final_response == "SESSION_OK"
                assert a.run("Reply SESSION_OK again. Do not use tools.").final_response == "SESSION_OK"
            finally:
                deadline.cancel()
        assert len(captured) == len(request_keys) == 3
        assert request_keys[0] == request_keys[2] != request_keys[1] and all(request_keys)
        assert captured[0]["chatGroupId"] == captured[2]["chatGroupId"] != captured[1]["chatGroupId"]
    finally:
        server.shutdown()
        server.server_close()
