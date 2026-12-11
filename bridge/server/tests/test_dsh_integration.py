"""An actual DSH shell run through schoolapi, with a local GenAI backend."""

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from app import create_app
from auth.token_manager import TokenManager
from config import Config
from provider import anthropic


@pytest.mark.skipif(os.name != "nt", reason="Exercises the Windows pwsh tool")
def test_dsh_executes_and_returns_result_through_the_automatic_bridge(tmp_path, monkeypatch):
    sdk = pytest.importorskip("deepseek_harness")
    requests_received = []

    class GenAIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests_received.append(body)
            assert "<tools>" not in json.dumps(body["messages"])
            assert "<tool_call>" not in json.dumps(body["messages"])
            if len(requests_received) == 1:
                text = '{"name":"pwsh","arguments":{"description":"Generate one six digit random number","command":"Get-Random -Minimum 100000 -Maximum 1000000"}}'
            else:
                match = re.search(r"(?<!\d)\d{6}(?!\d)", body["chatInfo"])
                text = "Generated " + match[0] if match else "The shell did not return a number."
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            # Include the last JSON fragment in the terminal event and keep HTTP alive.
            for content, reason in [(text[:6], None), (text[6:], "stop")]:
                data = {"choices": [{"delta": {"content": content}, "finish_reason": reason}]}
                self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
                self.wfile.flush()

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), GenAIHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    monkeypatch.setattr(anthropic, "GENAI_URL", f"http://127.0.0.1:{upstream.server_port}/chat")
    app = create_app(Config(TokenManager("e30.e30.signature"), api_key="test-local-key", request_interval=0))
    proxy = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    patch = next(parent / "dsh-check.patch.yml" for parent in Path(__file__).resolve().parents
                 if (parent / "dsh-check.patch.yml").is_file())
    try:
        with sdk.DeepSeekHarness(
            provider="deepseek-official", model="DeepSeek-V4.1-Flash", max_tokens=2048,
            profile="sdk-minimal", cwd=str(workspace), dsh_home=str(tmp_path / "dsh-home"),
            patches=(str(patch),), base_url=f"http://127.0.0.1:{proxy.server_port}",
            api_key="test-local-key", initialize_timeout_seconds=90, request_timeout_seconds=60,
        ) as harness:
            deadline = threading.Timer(45, harness.close)
            deadline.daemon = True
            deadline.start()
            try:
                result = harness.run("Run PowerShell once to generate a six-digit random number and report its actual output.")
            finally:
                deadline.cancel()
        assert len(requests_received) == 2
        assert requests_received[0]["chatGroupId"] == requests_received[1]["chatGroupId"]
        assert requests_received[1]["aiType"] == "DeepSeek-V4.1-Flash"
        number = re.search(r"(?<!\d)\d{6}(?!\d)", requests_received[1]["chatInfo"])[0]
        assert result.final_response == "Generated " + number
    finally:
        proxy.shutdown()
        upstream.shutdown()
        proxy.server_close()
        upstream.server_close()


def test_dsh_executes_native_read_batch_and_returns_actual_file_contents(tmp_path, monkeypatch):
    """Exercise the formerly unparsed Kimi frame with the actual DSH file tool."""
    from tests.test_batch_protocol import native_frame
    from tests.test_thinking import Reply
    sdk = pytest.importorskip("deepseek_harness")
    workspace = tmp_path / "notes"
    workspace.mkdir()
    files = [workspace / "one.md", workspace / "two.md"]
    markers = ["FIRST_NOTE_57413", "SECOND_NOTE_82946"]
    for path, marker in zip(files, markers):
        path.write_text("# Local note\n" + marker + "\n", encoding="utf-8")
    calls = [("read", {"file_path": str(path), "offset": 1, "limit": 20}) for path in files]
    posted = []

    def post(*args, **kwargs):
        body = kwargs["json"]
        posted.append(body)
        if len(posted) == 1:
            return Reply(native_frame(calls))
        assert len(posted) == 2, "No supplemental model turn is allowed"
        assert all(marker in body["chatInfo"] for marker in markers)
        assert all(marker not in json.dumps(body["messages"]) for marker in markers)
        return Reply("READ_OK " + " ".join(markers))

    monkeypatch.setattr(anthropic.requests, "post", post)
    app = create_app(Config(TokenManager("e30.e30.signature"), api_key="test-local-key", request_interval=0))
    proxy = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    patch = tmp_path / "read-only.patch.yml"
    patch.write_text("""- id: session-log-deepseek
  config:
    enabled: false
- id: persistent-pwsh
  disabled: true
- id: persistent-bash
  disabled: true
- id: tool-fs
  config:
    read: true
    readImage: false
    write: false
    edit: false
    applyPatch: false
""", encoding="utf-8")
    try:
        with sdk.DeepSeekHarness(
            provider="deepseek-official", model="DeepSeek-V4.1-Flash", max_tokens=2048,
            profile="sdk-minimal", cwd=str(workspace), dsh_home=str(tmp_path / "dsh-home"),
            patches=(str(patch),), base_url=f"http://127.0.0.1:{proxy.server_port}",
            api_key="test-local-key", initialize_timeout_seconds=90, request_timeout_seconds=60,
        ) as harness:
            deadline = threading.Timer(45, harness.close)
            deadline.daemon = True
            deadline.start()
            try:
                result = harness.run("Read both local Markdown files and report their contents.")
            finally:
                deadline.cancel()
        assert len(posted) == 2
        assert result.final_response == "READ_OK " + " ".join(markers)
        assert [path.read_text(encoding="utf-8") for path in files] == ["# Local note\n" + m + "\n" for m in markers]
    finally:
        proxy.shutdown()
        proxy.server_close()
