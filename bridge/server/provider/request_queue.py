"""FIFO admission for one school request, including cancellation while queued."""
from collections import deque
from threading import Condition


class SerialRequestQueue:
    def __init__(self):
        self._condition = Condition()
        self._tickets = deque()
        self._busy = False

    def acquire(self, cancelled):
        ticket = object()
        granted = False
        with self._condition:
            self._tickets.append(ticket)
            try:
                while self._busy or self._tickets[0] is not ticket:
                    if cancelled.is_set():
                        return False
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
