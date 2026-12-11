import json
import queue
import threading
import time
import logging

import requests

logger = logging.getLogger(__name__)


class UpstreamIdleTimeout(requests.exceptions.Timeout):
    """The connection stayed open without producing model output."""


def iter_genai_lines(response, idle_timeout_seconds=60):
    """Stop at protocol completion, even when the server keeps HTTP open."""
    last_output_at = time.monotonic()
    try:
        for line in response.iter_lines(chunk_size=1):
            if time.monotonic() - last_output_at > idle_timeout_seconds:
                raise UpstreamIdleTimeout(f"School model produced no output for {idle_timeout_seconds:g} seconds; try another model")
            if not line:
                continue
            text = line.decode("utf-8") if isinstance(line, bytes) else line
            text = text.strip()
            if text.startswith("data:"):
                text = text[5:].strip()
            if text == "[DONE]":
                yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
                return
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if any(choice.get("delta", {}).get("content") or choice.get("delta", {}).get("reasoning_content") or choice.get("delta", {}).get("reasoning")
                   for choice in data.get("choices", [])):
                last_output_at = time.monotonic()
            yield ("data: " + json.dumps(data)).encode("utf-8")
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


def stream_with_keepalive(source, config, heartbeat, heartbeat_seconds=10):
    """Serialize model requests while keeping buffered tool responses alive."""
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
        try:
            acquired = config.upstream_lock.acquire(cancelled)
            if not acquired or cancelled.is_set():
                return
            logger.info("upstream queue_wait_ms=%d", round((time.monotonic() - queued_at) * 1000))
            for chunk in source:
                if cancelled.is_set():
                    return
                publish(("chunk", chunk))
        except Exception as error:
            publish(("error", error))
        finally:
            try:
                source.close()
            finally:
                # Deliver the completed reply now; the rate-limit cooldown only
                # delays the next upstream request, not this response.
                publish(("done", None))
                if acquired:
                    try:
                        if config.request_interval:
                            time.sleep(config.request_interval)
                    finally:
                        config.upstream_lock.release()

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
