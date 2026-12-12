"""Exercise the real DSH automatic compactor against a local school mock."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from werkzeug.serving import make_server

from app import create_app
from auth.token_manager import TokenManager
from config import Config
from provider import anthropic, genai


@pytest.mark.parametrize("protocol", ["anthropic", "responses"])
def test_real_dsh_compacts_long_history_and_continues(tmp_path, monkeypatch, protocol):
    sdk = pytest.importorskip("deepseek_harness")
    received = []
    summaries = []
    marker = "TEST_KEEP_731"
    passage = "这是用于检查上下文统计的测试资料。" * 220

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(body)
            wire = json.dumps({"messages": body["messages"], "chatInfo": body["chatInfo"]}, ensure_ascii=False)
            if body["chatInfo"].startswith(("You are performing a CONTEXT CHECKPOINT COMPACTION",
                                              "You are now acting as a compaction engine")):
                summaries.append(body)
                assert marker in wire
                text = "压缩摘要：用户任务标记 " + marker + "；已完成前面的资料阅读，继续处理下一条资料。"
            else:
                text = "已记录 " + marker + "。" + "上下文用于验收。" * 80
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}) + "\n\n").encode())

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    transport = genai if protocol == "responses" else anthropic
    monkeypatch.setattr(transport, "GENAI_URL", f"http://127.0.0.1:{upstream.server_port}/chat")
    proxy = make_server("127.0.0.1", 0, create_app(Config(TokenManager("e30.e30.signature"), request_interval=0)), threaded=True)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    patch = tmp_path / "compaction.patch.yml"
    config_patch = """- id: llm-deepseek
  config:
    defaultContextWindow: 32768
    maxTokens: 1024
"""
    provider = "deepseek-official"
    model = "DeepSeek-V4.1-Flash"
    if protocol == "responses":
        provider = "school-web"
        config_patch = f"""- insert:
    - id: llm-pi-ai
      name: '@deepseek-ai/dsh-llm-pi-ai'
      config:
        providers:
          school-web:
            api: openai-responses
            apiKeyEnv: SCHOOLAPI_COMPACTION_TEST_KEY
            baseURL: http://127.0.0.1:{proxy.server_port}/v1
            models:
              - id: {model}
                name: School test model
                contextWindow: 32768
                maxTokens: 1024
                input: [text]
"""
    patch.write_text(config_patch + """- id: compaction-basic
  config:
    thresholdRatio: 0.65
    headroomTokens: 4096
    retainRatio: 0.1
    maxTokens: 1024
""", encoding="utf-8")
    try:
        with sdk.DeepSeekHarness(provider=provider, model=model, max_tokens=1024,
                profile="sdk-minimal", cwd=str(tmp_path), dsh_home=str(tmp_path / "home"),
                patches=(str(patch),), base_url=f"http://127.0.0.1:{proxy.server_port}", api_key="test",
                env={"SCHOOLAPI_COMPACTION_TEST_KEY": "test"},
                initialize_timeout_seconds=90, request_timeout_seconds=60) as harness:
            timer = threading.Timer(60, harness.close)
            timer.daemon = True
            timer.start()
            try:
                session = harness.start_session()
                for number in range(8):
                    result = session.run(f"资料批次 {number}，保留任务标记 {marker}。" + passage)
                    assert marker in result.final_response
            finally:
                timer.cancel()
        assert summaries, "The real automatic compactor never called the summarizer"
        assert any("压缩摘要" in json.dumps(body["messages"], ensure_ascii=False) for body in received), "The summary was not used in a later request"
        if protocol == "responses":
            ordinary = [body for body in received if body["chatInfo"].startswith("资料批次 ")]
            index = next(i for i, body in enumerate(ordinary) if any(
                message["role"] == "user" and "压缩摘要：用户任务标记" in message["content"]
                for message in body["messages"]
            ))
            assert index > 0
            before, after = ordinary[index - 1:index + 1]
            assert before["chatGroupId"] != after["chatGroupId"]
            before_history = json.dumps(before["messages"], ensure_ascii=False)
            after_history = json.dumps(after["messages"], ensure_ascii=False)
            assert "资料批次 0" in before_history and "资料批次 0" not in after_history
            # The earlier request's current turn would join the next request's
            # history even without its assistant reply. Compare at that boundary.
            assert passage in before["chatInfo"]
            assert len(after_history) < len(before_history) + len(passage)
        events = [json.loads(line) for path in (tmp_path / "home/sessions").rglob("*.jsonl")
                  for line in path.read_text(encoding="utf-8").splitlines()]
        assert any(event["type"] == "compaction/summary" for event in events)
    finally:
        proxy.shutdown()
        upstream.shutdown()
        proxy.server_close()
        upstream.server_close()
