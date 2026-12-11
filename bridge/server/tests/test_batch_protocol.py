import copy
import json
import threading
import time

import pytest

from app import create_app
from config import Config
from provider import genai
from provider.request_queue import SerialRequestQueue
from tests.test_thinking import Reply, Token
from tools.native_frames import ToolProtocolError
from tools.parsing import extract_tool_calls


def native_frame(calls):
    text = '<|open|>tools<|sep|>'
    for index, (name, arguments) in enumerate(calls, 1):
        text += f'<|open|>call tool="{name}" index="{index}"<|sep|>'
        for key, value in arguments.items():
            kind = 'string' if isinstance(value, str) else 'number' if type(value) in (int, float) else 'object'
            raw = value if isinstance(value, str) else json.dumps(value)
            text += f'<|open|>argument key="{key}" type="{kind}"<|sep|>{raw}<|close|>argument<|sep|>'
        text += '<|close|>call<|sep|>'
    return text + '<|close|>tools<|sep|><|close|>message<|sep|>'


def test_actual_native_frame_shape_preserves_seven_read_operations():
    expected = [("read", {"file_path": rf"C:\vault\笔记{i}.md", "offset": 1, "limit": 2000}) for i in range(7)]
    calls, remaining = extract_tool_calls(native_frame(expected), {"read"})
    assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls] == expected
    assert len({c["id"] for c in calls}) == 7 and remaining is None


@pytest.mark.parametrize("mutation", ["incomplete", "prose", "undeclared", "bad-number"])
def test_ambiguous_native_frames_never_execute_a_partial_batch(mutation):
    frame = native_frame([("read", {"file_path": "C:/vault/one.md", "offset": 1})])
    if mutation == "incomplete": frame = frame.replace('<|close|>tools', '')
    elif mutation == "prose": frame = 'Here is an example: ' + frame
    elif mutation == "undeclared": frame = frame.replace('tool="read"', 'tool="write"')
    else: frame = frame.replace('<|sep|>1<|close|>argument', '<|sep|>not-a-number<|close|>argument')
    with pytest.raises(ToolProtocolError):
        extract_tool_calls(frame, {"read"})


def test_duplicate_agent_creation_is_collapsed_but_repeated_reads_are_not():
    text = '\n'.join([json.dumps({"name": "subagent", "arguments": {"name": "batch-2b", "prompt": "read only"}})] * 4)
    calls, _ = extract_tool_calls(text, {"subagent"})
    assert len(calls) == 1
    read = json.dumps({"name": "read", "arguments": {"file_path": "C:/vault/one.md"}})
    assert len(extract_tool_calls(read + '\n' + read, {"read"})[0]) == 2
    conflicting = text + '\n' + json.dumps({"name": "subagent", "arguments": {"name": "batch-2b", "prompt": "different"}})
    with pytest.raises(ToolProtocolError): extract_tool_calls(conflicting, {"subagent"})


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_web_payload_moves_complete_current_turn_out_of_history(monkeypatch, protocol):
    posted = []
    def post(*args, **kwargs):
        posted.append(kwargs["json"])
        return Reply("OK")
    monkeypatch.setattr(genai.requests, "post", post)
    current = "这是当前完整输入。" * 100 + "END_OF_CURRENT_793"
    history = [{"role": "user", "content": "past"}, {"role": "assistant", "content": "received"}]
    body = {"model": "DeepSeek-V4.1-Flash", "stream": False, "messages": history + [{"role": "user", "content": current}]}
    original = copy.deepcopy(body)
    client = create_app(Config(Token(), request_interval=0)).test_client()
    path = "/v1/messages" if protocol == "anthropic" else "/v1/chat/completions"
    assert client.post(path, json=body).status_code == 200
    assert posted[0]["chatInfo"] == current
    assert posted[0]["messages"] == history
    assert body == original and len(posted) == 1


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("valid", [True, False])
def test_native_frame_is_a_tool_call_or_explicit_protocol_error(monkeypatch, protocol, valid):
    frame = native_frame([("read", {"file_path": "C:/vault/one.md", "offset": 1})])
    if not valid: frame = frame.replace('<|close|>call', '')
    posts = []
    class Chunks(Reply):
        def iter_lines(self, **kwargs):
            for i in range(0, len(frame), 2):
                yield ('data: ' + json.dumps({"choices": [{"delta": {"content": frame[i:i+2]}, "finish_reason": None}]})).encode()
            yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        return Chunks(frame)
    monkeypatch.setattr(genai.requests, "post", post)
    body = {"model": "DeepSeek-V4.1-Flash", "stream": False, "messages": [{"role": "user", "content": "Read the local note"}]}
    definition = {"name": "read", "description": "Read file"}
    if protocol == "anthropic":
        body["tools"] = [{**definition, "input_schema": {"type": "object"}}]
    else:
        body["tools"] = [{"type": "function", "function": {**definition, "parameters": {"type": "object"}}}]
    client = create_app(Config(Token(), request_interval=0)).test_client()
    response = client.post('/v1/messages' if protocol == 'anthropic' else '/v1/chat/completions', json=body)
    if valid:
        assert response.status_code == 200
        data = response.json
        assert data.get("stop_reason", data.get("choices", [{}])[0].get("finish_reason")) in ("tool_use", "tool_calls")
    else:
        assert response.status_code == 502
    assert len(posts) == 1, "A protocol failure must not inject a supplemental question"


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        if time.monotonic() > deadline: raise AssertionError("Timed out waiting for test queue")
        threading.Event().wait(.005)


def test_eight_waiting_requests_enter_in_fifo_order():
    queue = SerialRequestQueue()
    stop = threading.Event()
    assert queue.acquire(stop)
    order = []
    threads = []
    def run(index):
        if queue.acquire(stop):
            try: order.append(index)
            finally: queue.release()
    try:
        for index in range(8):
            thread = threading.Thread(target=run, args=(index,), daemon=True)
            threads.append(thread);thread.start()
            wait_for(lambda: queue.snapshot()["queued"] == index + 1)
        assert not order and queue.snapshot() == {"busy": True, "queued": 8}
        queue.release()
        for thread in threads: thread.join(2)
        assert order == list(range(8)) and queue.snapshot() == {"busy": False, "queued": 0}
    finally:
        stop.set()
        for thread in threads: thread.join(2)


def test_cancelled_waiter_does_not_block_following_requests():
    queue = SerialRequestQueue();hold = threading.Event()
    assert queue.acquire(hold)
    cancel = threading.Event();result = []
    worker = threading.Thread(target=lambda: result.append(queue.acquire(cancel)), daemon=True)
    worker.start();wait_for(lambda: queue.snapshot()["queued"] == 1)
    cancel.set();worker.join(2)
    assert result == [False] and queue.snapshot()["queued"] == 0
    queue.release()
    assert queue.acquire(hold);queue.release()
