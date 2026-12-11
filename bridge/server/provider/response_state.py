"""Bounded process-local Responses history; never saves user content to disk."""
import copy
import json
import time
from collections import OrderedDict
from threading import Lock


class ResponseStore:
    def __init__(self, capacity=64, ttl=3600, max_bytes=32 * 1024 * 1024):
        self.capacity, self.ttl, self.max_bytes = capacity, ttl, max_bytes
        self._records = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    def _remove(self, key):
        record = self._records.pop(key)
        self._bytes -= record[1]
        return record[2]

    def _expire(self):
        now = time.monotonic()
        for key in list(self._records):
            if now - self._records[key][0] >= self.ttl:
                self._remove(key)

    def put(self, response, history, chat_group_id=None):
        record = {"response": response, "history": history}
        if chat_group_id is not None:
            record["chat_group_id"] = chat_group_id
        size = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        if size > self.max_bytes:
            raise ValueError("Response history exceeds the local storage budget; use store:false and replay input")
        with self._lock:
            self._expire()
            key = response["id"]
            if key in self._records:
                self._remove(key)
            while self._records and (len(self._records) >= self.capacity or self._bytes + size > self.max_bytes):
                self._remove(next(iter(self._records)))
            self._records[key] = (time.monotonic(), size, copy.deepcopy(record))
            self._bytes += size

    def get(self, key):
        with self._lock:
            self._expire()
            if key not in self._records:
                raise KeyError(key)
            return copy.deepcopy(self._records[key][2])

    def delete(self, key):
        with self._lock:
            self._expire()
            if key not in self._records:
                raise KeyError(key)
            self._remove(key)
