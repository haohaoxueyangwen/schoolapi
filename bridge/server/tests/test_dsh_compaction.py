"""Exercise the real DSH automatic compactor against a local school mock."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from werkzeug.serving import make_server

from app import create_app
from auth.token_manager import TokenManager
from config import Config
from provider import anthropic


def test_real_dsh_compacts_long_history_and_continues(tmp_path, monkeypatch):
    sdk = pytest.importorskip("deepseek_harness")
    received = []
    summaries = []
    marker = "TEST_KEEP_731"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(body)
            wire = json.dumps({"messages": body["messages"], "chatInfo": body["chatInfo"]}, ensure_ascii=False)
            if not body["chatInfo"].startswith("资料批次 "):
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
    monkeypatch.setattr(anthropic, "GENAI_URL", f"http://127.0.0.1:{upstream.server_port}/chat")
    proxy = make_server("127.0.0.1", 0, create_app(Config(TokenManager("e30.e30.signature"), request_interval=0)), threaded=True)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    patch = tmp_path / "compaction.patch.yml"
    patch.write_text("""- id: llm-deepseek
  config:
    defaultContextWindow: 32768
    maxTokens: 1024
- id: compaction-basic
  config:
    thresholdRatio: 0.65
    headroomTokens: 4096
    retainRatio: 0.1
    maxTokens: 1024
""", encoding="utf-8")
    try:
        with sdk.DeepSeekHarness(provider="deepseek-official", model="DeepSeek-V4.1-Flash", max_tokens=1024,
                profile="sdk-minimal", cwd=str(tmp_path), dsh_home=str(tmp_path / "home"),
                patches=(str(patch),), base_url=f"http://127.0.0.1:{proxy.server_port}", api_key="test",
                initialize_timeout_seconds=90, request_timeout_seconds=60) as harness:
            timer = threading.Timer(60, harness.close)
            timer.daemon = True
            timer.start()
            try:
                session = harness.start_session()
                for number in range(8):
                    result = session.run(f"资料批次 {number}，保留任务标记 {marker}。" + "这是用于检查上下文统计的测试资料。" * 220)
                    assert marker in result.final_response
            finally:
                timer.cancel()
        assert summaries, "The real automatic compactor never called the summarizer"
        assert any("压缩摘要" in json.dumps(body["messages"], ensure_ascii=False) for body in received), "The summary was not used in a later request"
        events = [json.loads(line) for path in (tmp_path / "home/sessions").rglob("*.jsonl")
                  for line in path.read_text(encoding="utf-8").splitlines()]
        assert any(event["type"] == "compaction/summary" for event in events)
    finally:
        proxy.shutdown()
        upstream.shutdown()
        proxy.server_close()
        upstream.server_close()
