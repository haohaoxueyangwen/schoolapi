"""Bounded, process-local request timings. Never retain input, output, keys or paths."""
from collections import deque
from threading import Lock, local
import time

_state = local()


class RequestLog:
    def __init__(self, capacity=50):
        self._lock = Lock()
        self._active = {}
        self._recent = deque(maxlen=capacity)

    def begin(self, lane):
        now = time.monotonic()
        rec = {"lane": lane, "started_at": int(time.time()), "phase": "queued", "result": "running"}
        with self._lock:
            self._active[id(rec)] = (now, rec)
        _state.trace = self, now, rec

    def mark(self, start, rec, phase, values):
        with self._lock:
            if phase:
                rec["phase"] = phase
                rec.setdefault(phase + "_ms", round((time.monotonic() - start) * 1000))
            rec.update(values)

    def finish(self, cancelled):
        _, start, rec = _state.trace
        with self._lock:
            self._active.pop(id(rec))
            if rec["result"] == "running":
                rec["result"] = "cancelled" if cancelled else "completed"
            rec["elapsed_ms"] = round((time.monotonic() - start) * 1000)
            self._recent.appendleft(rec)
        del _state.trace

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            return {"active": [dict(r, elapsed_ms=round((now - t) * 1000))
                               for t, r in self._active.values()],
                    "recent": [r.copy() for r in self._recent]}


def mark(phase=None, **values):
    trace = getattr(_state, "trace", None)
    if trace:
        log, start, rec = trace
        log.mark(start, rec, phase, values)
