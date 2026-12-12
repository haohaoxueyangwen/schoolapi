"""Shared, proxy-free local connection for setup, diagnostics and DSH checks."""
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parent
SERVER = ROOT / "server" if (ROOT / "server/service.py").is_file() else ROOT.parents[1] / "proxies/genai2api"


def local_store():
    if not (SERVER / "auth/local_store.py").is_file():
        raise ValueError("SchoolAPI backend not found")
    if str(SERVER) not in sys.path:
        sys.path.insert(0, str(SERVER))
    from auth import local_store as store
    return store


def api_root(value):
    return value.rstrip("/").removesuffix("/v1")


class BridgeClient:
    """Resolve the saved key only for a local, identified SchoolAPI instance."""

    def __init__(self, url, key=None):
        self.root = api_root(url)
        parsed = urlsplit(self.root)
        if (parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
                or parsed.scheme not in ("http", "https") or not parsed.hostname):
            raise ValueError("Invalid SchoolAPI URL")
        local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if not key and (not local or parsed.path):
            raise ValueError("Automatic credentials require the local SchoolAPI endpoint")
        self.session = requests.Session()
        if local:
            self.session.trust_env = False
        self.key = key

    def __enter__(self):
        try:
            self.live = self.request("GET", "/health", timeout=4)
            if self.live.get("service") != "SchoolAPI" or self.live.get("status") != "ok":
                raise ValueError("Port occupied by another service or incompatible bridge")
            self.key = self.key or os.environ.get("SCHOOLAPI_LOCAL_KEY") or local_store().local_key()
            self.session.headers["Authorization"] = "Bearer " + self.key
            return self
        except Exception:
            self.session.close()
            raise

    def __exit__(self, *exc):
        self.session.close()

    def request(self, method, path, timeout=30, **kwargs):
        response = self.session.request(method, self.root + path, timeout=timeout,
                                        allow_redirects=False, **kwargs)
        if 300 <= response.status_code < 400:
            raise ValueError("Unexpected redirect from the local gateway")
        if not response.ok:
            try:
                detail = response.json()
                code = detail.get("error", {}).get("code") or detail.get("status")
            except (ValueError, AttributeError):
                code = None
            raise ValueError(f"HTTP {response.status_code}: {code or 'request failed'}")
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object from SchoolAPI")
        return data

    def models(self):
        catalog = self.request("GET", "/v1/models")
        if catalog.get("stale"):
            raise ValueError("School model catalog is stale. Existing configuration preserved.")
        models = [row for row in catalog["data"] if isinstance(row, dict)
                  and isinstance(row.get("id"), str) and row["id"] and "image" not in row["id"].lower()]
        if not models:
            raise ValueError("School catalog has no chat models")
        return models
