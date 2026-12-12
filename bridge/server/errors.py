import json
import uuid
from datetime import datetime

from flask import jsonify


def openai_error(message, error_type="invalid_request_error", code=None, status=400):
    """Return an OpenAI-formatted JSON error response."""
    return jsonify({
        "error": {
            "message": message,
            "type": error_type,
            "code": code
        }
    }), status


def make_error_chunk(message, model="unknown", completion_id=None):
    """Generate a streaming error chunk (with finish_reason: 'error') for SSE."""
    cid = completion_id or f"chatcmpl-{uuid.uuid4().hex[:24]}"
    error_chunk = {
        "id": cid,
        "object": "chat.completion.chunk",
        "error": {"code": failure_code(message), "message": message},
        "created": int(datetime.now().timestamp()),
        "model": model,
        "choices": [{
            "index": 0,
            "delta": {"content": f"[Error] {message}"},
            "finish_reason": "error"
        }]
    }
    return f"data: {json.dumps(error_chunk)}\n\ndata: [DONE]\n\n"

def failure_code(message):
    """Preserve the failure phase even after SSE headers have been sent."""
    text = str(message).lower()
    for phrase, code in (
        ("reasoning_only", "reasoning_only"), ("empty response", "empty_response"),
        ("queue", "queue_timeout"), ("connection timed out", "connect_timeout"),
        ("before headers", "connection_interrupted"), ("did not start responding", "headers_timeout"),
        ("did not start generating", "first_output_timeout"), ("stopped sending output", "stream_timeout"),
        ("deadline", "deadline_exceeded"), ("authentication", "login_failed"),
        ("quota", "quota_unavailable"), ("rate limit", "rate_limited"),
        ("generation incomplete", "incomplete_output"), ("tool", "invalid_tool_output"),
        ("function", "invalid_tool_output"), ("interrupted", "stream_interrupted"),
    ):
        if phrase in text:
            return code
    return "upstream_error"
