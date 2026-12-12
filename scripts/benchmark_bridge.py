"""Local CPU benchmarks. Synthetic data, no network or school credentials."""
import argparse
import io
import json
import statistics
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--server", type=Path, default=Path(__file__).resolve().parents[1] / "bridge/server")
args = parser.parse_args()
sys.path.insert(0, str(args.server.resolve()))

from provider.response_state import ResponseStore
from provider import streaming
from provider.usage import make_usage


class Stream:
    headers = {"Transfer-Encoding": "chunked"}

    def __init__(self, buf):
        self.buf = buf

    def iter_lines(self, chunk_size):
        # Emulate requests' buffering of network chunks.
        from requests import Response
        response = Response()
        response.raw = io.BytesIO(self.buf)
        yield from response.iter_lines(chunk_size=chunk_size)

    def close(self):
        pass


def measure(label, run, count=7):
    run()
    values = []
    for _ in range(count):
        start = time.perf_counter()
        run()
        values.append((time.perf_counter() - start) * 1000)
    print(f"{label}: {statistics.median(values):.3f} ms (n={count})")


def parse_stream():
    if hasattr(streaming, "iter_genai_events"):
        items = list(streaming.iter_genai_events(Stream(payload)))
    else:
        items = [json.loads(line[5:]) for line in streaming.iter_genai_lines(Stream(payload))]
    assert len(items) == 1001


def store_history():
    store.put({"id": "resp"}, messages)
    assert store.get("resp")["history"] == messages


if __name__ == "__main__":
    payload = b'data: {"choices":[{"delta":{"content":"example"},"finish_reason":null}]}\n\n' * 1000 + b'data: [DONE]\n\n'
    messages = [{"role": "user", "content": "笔记摘要 " * 350} for _ in range(240)]
    store = ResponseStore()
    measure("parse 1000 events", parse_stream)
    measure("cache put + get", store_history)
    measure("reported usage", lambda: make_usage(messages, "ok", reported={"prompt_tokens": 302400, "completion_tokens": 1}))
    measure("estimated usage", lambda: make_usage(messages, "ok"))
