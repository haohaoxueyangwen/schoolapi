"""Serialize requests in arrival order."""
from collections import deque
from threading import Condition
from time import monotonic


class SerialRequestQueue:
    def __init__(self, max_waiters=16):
        self.max_waiters = max_waiters
        self._condition = Condition()
        self._tickets = deque()
        self._busy = False

    def acquire(self, cancelled, timeout=240):
        deadline = monotonic() + timeout
        ticket = object()
        granted = False
        with self._condition:
            if len(self._tickets) >= self.max_waiters:
                raise TimeoutError("School request queue is full")
            self._tickets.append(ticket)
            try:
                while self._busy or self._tickets[0] is not ticket:
                    if cancelled.is_set():
                        return False
                    if monotonic() >= deadline:
                        raise TimeoutError("School request queue deadline exceeded")
                    self._condition.wait(.2)
                if cancelled.is_set():
                    return False
                self._tickets.popleft()
                self._busy = granted = True
                return True
            finally:
                if not granted:
                    self._tickets.remove(ticket)
                    self._condition.notify_all()

    def release(self):
        with self._condition:
            if not self._busy:
                raise RuntimeError("Cannot release an idle school request queue")
            self._busy = False
            self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            return {"busy": self._busy, "queued": len(self._tickets)}

    def locked(self):
        return self.snapshot()["busy"]
