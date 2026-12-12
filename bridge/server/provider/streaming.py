import json
import queue
import threading
import time
import logging

from provider.diagnostics import mark

import requests

logger = logging.getLogger(__name__)
_state = threading.local()


def current_lane():
    return getattr(_state, "lane", "chat")


def is_cancelled():
    return getattr(_state, "cancelled", None) is not None and _state.cancelled.is_set()


def time_left():
    return getattr(_state, "deadline", float("inf")) - time.monotonic()



class UpstreamIdleTimeout(requests.exceptions.Timeout):
    """The connection stayed open without producing model output."""


def iter_genai_lines(response, idle_timeout_seconds=60):
    """Compatibility adapter for clients which consume encoded SSE lines."""
    for event in iter_genai_events(response, idle_timeout_seconds):
        yield ("data: " + json.dumps(event)).encode("utf-8")


def iter_genai_events(response, idle_timeout_seconds=60):
    """Stop at protocol completion, even when the server keeps HTTP open."""
    last_output_at = time.monotonic()
    try:
        # requests yields each HTTP chunk immediately. A non-chunked response
        # needs small reads or it can block until the requested size is filled.
        transfer = getattr(response, "headers", {}).get("Transfer-Encoding", "")
        size = 4096 if "chunked" in transfer.lower() else 1
        for line in response.iter_lines(chunk_size=size):
            if time.monotonic() - last_output_at > idle_timeout_seconds:
                raise UpstreamIdleTimeout(f"School model produced no output for {idle_timeout_seconds:g} seconds; try another model")
            if not line:
                continue
            text = line.decode("utf-8") if isinstance(line, bytes) else line
            text = text.strip()
            if not text or text.startswith((":", "event:", "retry:", "id:")):
                continue
            if text.startswith("data:"):
                text = text[5:].strip()
            if text == "[DONE]":
                yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}
                return
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise requests.ConnectionError("Malformed school stream event") from exc
            if not isinstance(data, dict):
                raise requests.ConnectionError("Unexpected school stream event type")
            if any(choice.get("delta", {}).get("content") or choice.get("delta", {}).get("reasoning_content") or choice.get("delta", {}).get("reasoning")
                   for choice in data.get("choices", [])):
                last_output_at = time.monotonic()
            yield data
            if any(choice.get("finish_reason") is not None for choice in data.get("choices", [])):
                return
            if data.get("success") is False or data.get("code") in (400, 401, 403, 404, 500):
                return
        raise requests.exceptions.ConnectionError("Upstream stream ended without a completion marker")
    except requests.exceptions.RequestException as error:
        if isinstance(error, UpstreamIdleTimeout):
            raise
        if isinstance(error, requests.exceptions.Timeout) or "read timed out" in str(error).lower():
            raise UpstreamIdleTimeout("School model connection timed out; try another model") from error
        raise
    finally:
        response.close()


def stream_with_keepalive(source, config, heartbeat, heartbeat_seconds=10, *, translation=False, responses=False, objects=False):
    """Serialize each conversation's requests and keep buffered replies alive."""
    request_queue = config.translation_lock if translation else config.upstream_lock
    events = queue.Queue(maxsize=16)
    cancelled = threading.Event()

    def publish(value):
        while not cancelled.is_set():
            try:
                events.put(value, timeout=0.2)
                return
            except queue.Full:
                continue

    def produce():
        acquired = False
        queued_at = time.monotonic()
        _state.lane = "translation" if translation else "chat"
        _state.cancelled = cancelled
        _state.deadline = queued_at + (70 if translation else 840)
        config.diagnostics.begin(_state.lane)
        try:
            try:
                acquired = request_queue.acquire(cancelled, timeout=12 if translation else 240)
            except TimeoutError as error:
                mark(result="queue_timeout")
                reason = {"code": "queue_timeout", "message": str(error)}
                if responses:
                    data = {"type": "response.failed", "sequence_number": 0,
                            "response": {"object": "response", "status": "failed", "error": reason, "output": []}}
                    publish(("chunk", "event: response.failed\ndata: " + json.dumps(data) + "\n\n"))
                else:
                    data = {"error": reason, "choices": [{"finish_reason": "error", "delta": {}}]}
                    publish(("chunk", data if objects else "data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n"))
                return
            if not acquired or cancelled.is_set():
                return
            mark("admitted")
            logger.info("upstream queue_wait_ms=%d lane=%s", round((time.monotonic() - queued_at) * 1000),
                        "translation" if translation else "chat")
            for chunk in source:
                if cancelled.is_set():
                    return
                publish(("chunk", chunk))
        except Exception as error:
            mark(result="worker_error")
            publish(("error", error))
        finally:
            try:
                source.close()
            finally:
                # Deliver the completed reply now; the rate-limit cooldown only
                # delays the next upstream request, not this response.
                config.diagnostics.finish(cancelled.is_set())
                publish(("done", None))
                if acquired:
                    try:
                        if config.request_interval:
                            time.sleep(config.request_interval)
                    finally:
                        request_queue.release()

    threading.Thread(target=produce, daemon=True, name="genai-upstream").start()
    try:
        while True:
            try:
                kind, value = events.get(timeout=heartbeat_seconds)
            except queue.Empty:
                yield heartbeat
                continue
            if kind == "done":
                return
            if kind == "error":
                raise value
            yield value
    finally:
        cancelled.set()
