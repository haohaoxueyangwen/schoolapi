import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import pytest

from app import create_app
from config import Config, ModelInfo, model_registry
from genai_types import new_chat_group_id
from provider import genai
from tests.test_thinking import Reply, Token
import genai_types


@pytest.mark.parametrize("stream", [False, True])
def test_translation_forces_deepseek_off_and_keeps_general_defaults(monkeypatch, stream):
    catalog = {name: ModelInfo(name, name, "xinference", 8192, None, True)
               for name in ("deepseek-pro", "Kimi-k3")}
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: catalog)
    requests = []

    def post(*args, **kwargs):
        requests.append(kwargs["json"])
        return Reply("译文")

    monkeypatch.setattr(genai.requests, "post", post)
    client = create_app(Config(Token(), request_interval=0)).test_client()
    response = client.post("/translation/v1/chat/completions", json={
        "model": "Kimi-k3", "thinking": True, "stream": stream,
        "messages": [{"role": "user", "content": "Translate this sentence"}],
    })
    assert response.status_code == 200
    assert "deepseek-pro" in response.get_data(as_text=True)
    assert requests[0]["thinking"] is False and requests[0]["aiType"] == "deepseek-pro"
    assert requests[0]["chatGroupId"] == new_chat_group_id("translation")
    assert requests[0]["chatGroupId"] != new_chat_group_id()
    response = client.post("/v1/chat/completions", json={
        "model": "Kimi-k3", "stream": False, "messages": [{"role": "user", "content": "General agent"}],
    })
    assert response.status_code == 200
    assert requests[1]["thinking"] is True and requests[1]["aiType"] == "Kimi-k3"
    assert requests[1]["chatGroupId"] == new_chat_group_id()
    models = client.get("/translation/v1/models").json["data"]
    assert len(models) == 1 and models[0]["id"] == "deepseek-pro" and not models[0]["thinking_default"]


def test_translation_reset_is_separate_and_requires_local_key():
    client = create_app(Config(Token(), api_key="private-local-key")).test_client()
    previous = new_chat_group_id("translation")
    normal = new_chat_group_id()
    assert client.post("/translation/reset").status_code == 401
    assert new_chat_group_id("translation") == previous
    response = client.post("/translation/reset", headers={"x-api-key": "private-local-key"})
    assert response.status_code == 200
    assert response.json["chat_group_id"] != previous
    assert new_chat_group_id() == normal
    assert client.get("/translation/session").status_code == 401
    saved = client.get("/translation/session", headers={"x-api-key": "private-local-key"}).json
    assert saved["chat_group_id"] == response.json["chat_group_id"]
    assert saved["persisted"] and saved["thinking"] is False


def test_translation_rejects_tools_before_upstream_request(monkeypatch):
    monkeypatch.setattr(genai.requests, "post", lambda *args, **kwargs: pytest.fail("No tools in translation"))
    client = create_app(Config(Token())).test_client()
    assert client.post("/translation/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "text"}], "tools": [{"type": "function"}],
    }).status_code == 400


def test_translation_conversation_survives_an_independent_process():
    group_id = new_chat_group_id("translation")
    result = subprocess.run([sys.executable, "-c", "from genai_types import new_chat_group_id; print(new_chat_group_id('translation'))"],
                            env={**os.environ, "GENAI_DIALOG_FILE": str(genai_types.TRANSLATION_DIALOG_FILE),
                                 "PYTHONPATH": str(Path(genai_types.__file__).parent)},
                            capture_output=True, text=True, check=True, timeout=10)
    assert result.stdout.strip() == group_id
    record = json.loads(genai_types.TRANSLATION_DIALOG_FILE.read_text(encoding="utf-8"))
    assert record["translation"]["chat_group_id"] == group_id
    assert "token" not in record and "password" not in record


def test_bad_saved_translation_dialog_is_not_silently_replaced(monkeypatch):
    genai_types.TRANSLATION_DIALOG_FILE.write_text("broken record", encoding="utf-8")
    with pytest.raises(ValueError, match="Saved translation conversation"):
        new_chat_group_id("translation")
    assert genai_types.TRANSLATION_DIALOG_FILE.read_text() == "broken record"
    fresh = genai_types.reset_chat_group_id("translation")
    monkeypatch.setattr(genai_types, "_TRANSLATION_CHAT_GROUP_ID", None)
    assert new_chat_group_id("translation") == fresh


def test_reply_is_delivered_before_cooldown_but_next_request_stays_serialized(monkeypatch):
    from provider.streaming import stream_with_keepalive
    cooldown_started = threading.Event()
    release_cooldown = threading.Event()
    first_done = threading.Event()
    second_entered = threading.Event()
    second_done = threading.Event()
    config = Config(None, request_interval=1)

    def cooldown(seconds):
        assert seconds == 1
        cooldown_started.set()
        release_cooldown.wait(3)

    monkeypatch.setattr("provider.streaming.time.sleep", cooldown)
    def first():
        yield "first reply"

    def second():
        second_entered.set()
        yield "second reply"

    def drain(source, expected, done):
        try:
            assert list(stream_with_keepalive(source, config, "ping")) == [expected]
        finally:
            done.set()

    one = threading.Thread(target=drain, args=(first(), "first reply", first_done), daemon=True)
    two = threading.Thread(target=drain, args=(second(), "second reply", second_done), daemon=True)
    try:
        one.start()
        assert cooldown_started.wait(1)
        assert first_done.wait(1), "Completed reply still waits for the next-request cooldown"
        two.start()
        assert not second_entered.wait(.05), "Next request bypassed the shared upstream lock"
        release_cooldown.set()
        assert second_done.wait(2) and second_entered.is_set()
    finally:
        release_cooldown.set()
        one.join(2)
        if two.ident is not None:
            two.join(2)


@pytest.mark.parametrize("stream", [False, True])
def test_selections_have_their_own_serial_queue(monkeypatch, stream):
    config = Config(Token(), request_interval=0)
    app = create_app(config)
    chat_started = threading.Event()
    translation_started = threading.Event()
    release_chat = threading.Event()
    release_translation = threading.Event()
    requests = []

    def post(*args, **kwargs):
        payload = kwargs["json"]
        requests.append(payload)
        if payload["chatInfo"] == "active chat":
            chat_started.set()
            assert release_chat.wait(5)
        if payload["chatInfo"] == "selection A":
            translation_started.set()
            assert release_translation.wait(5)
        return Reply("completed")

    monkeypatch.setattr(genai.requests, "post", post)

    def translate(content):
        reply = app.test_client().post("/translation/v1/chat/completions", json={
            "stream": stream, "messages": [{"role": "user", "content": content}],
        }, buffered=True)
        assert reply.status_code == 200 and "completed" in reply.get_data(as_text=True)

    with ThreadPoolExecutor(max_workers=3) as pool:
        active = pool.submit(app.test_client().post, "/v1/responses",
                             json={"model": "DeepSeek-V4.1-Flash", "input": "active chat"})
        try:
            assert chat_started.wait(2)
            first = pool.submit(translate, "selection A")
            assert translation_started.wait(2)
            second = pool.submit(translate, "selection B")
            deadline = monotonic() + 2
            while not config.translation_lock.snapshot()["queued"] and monotonic() < deadline:
                release_translation.wait(0.01)
            assert app.test_client().get("/health").json["request_queue"] == {"busy": True, "queued": 1}
            assert [item["chatInfo"] for item in requests] == ["active chat", "selection A"]
            release_translation.set()
            first.result(timeout=2)
            second.result(timeout=2)
            assert not active.done()
        finally:
            release_chat.set()
            release_translation.set()
        assert active.result(timeout=2).status_code == 200
    assert [item["chatInfo"] for item in requests] == ["active chat", "selection A", "selection B"]
    assert requests[0]["chatGroupId"] != requests[1]["chatGroupId"] == requests[2]["chatGroupId"]
