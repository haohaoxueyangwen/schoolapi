import base64
import json
from auth.local_store import read_secret
import time
from types import SimpleNamespace

import pytest

from app import create_app
from auth.cas_login import LoginError
from auth.token_manager import TokenExpiredError, TokenManager
from config import Config


def token(expiry, signature="signature"):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"e30.{payload}.{signature}"


@pytest.mark.parametrize("error", [LoginError("login callback unavailable"), TokenExpiredError("expired")])
def test_school_login_failure_is_not_reported_as_an_invalid_local_key(error):
    class UnavailableSession:
        def get_token(self):
            raise error

    client = create_app(Config(UnavailableSession(), api_key="local-test-key")).test_client()
    denied = client.get("/v1/models", headers={"Authorization": "Bearer wrong-key"})
    assert denied.status_code == 401
    assert denied.json["error"]["code"] == "invalid_api_key"
    upstream = client.get("/v1/models", headers={"Authorization": "Bearer local-test-key"})
    assert upstream.status_code == 503
    assert upstream.json["error"]["code"] != "invalid_api_key"
    assert "--relogin" in upstream.json["error"]["message"]


def test_running_server_adopts_a_session_renewed_by_the_login_window(monkeypatch):
    old = token(time.time() + 3600, "old")
    renewed = token(time.time() + 3600, "renewed")
    manager = TokenManager("example@unused")
    manager._jwt = old
    monkeypatch.setattr("auth.token_manager.load_session", lambda account: renewed)

    def unexpected_login(*args):
        raise AssertionError("A newly saved session must not cause another password login")

    monkeypatch.setattr("auth.token_manager.login_genai", unexpected_login)
    assert manager.force_refresh() == renewed
    assert manager.get_token() == renewed


@pytest.mark.parametrize("saved", ["same", "expired"])
def test_refresh_does_not_reuse_the_rejected_or_expired_session(monkeypatch, saved):
    old = token(time.time() + 3600, "old")
    renewed = token(time.time() + 3600, "renewed")
    manager = TokenManager("example@unused")
    manager._jwt = old
    monkeypatch.setattr("auth.token_manager.load_session", lambda account: old if saved == "same" else token(1))
    monkeypatch.setattr("auth.token_manager.login_genai", lambda *args: renewed)
    stored = []
    monkeypatch.setattr("auth.token_manager.save_session", lambda *args: stored.append(args))
    assert manager.force_refresh() == renewed
    assert stored == [("example", renewed)]


def test_manual_login_waits_for_the_user_without_operating_the_login_form(monkeypatch):
    from auth import browser_login

    class Page:
        url = "https://ids.shanghaitech.edu.cn/authserver/login"

        def goto(self, *args, **kwargs):
            pass

        def locator(self, *args):
            raise AssertionError("Manual recovery must leave the login form to the user")

        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            context.capture(SimpleNamespace(url="https://genai.shanghaitech.edu.cn/?token=renewed-session"))

    class BrowserContext:
        pages = [Page()]
        closed = False

        def cookies(self):
            return [{"name": "CASTGC", "value": "grant", "domain": "ids.shanghaitech.edu.cn",
                     "path": "/authserver", "expires": -1, "secure": True}]

        def on(self, event, capture):
            self.capture = capture

        def close(self):
            self.closed = True

    context = BrowserContext()

    class Playwright:
        chromium = SimpleNamespace(launch_persistent_context=lambda *args, **kwargs: context)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(browser_login, "sync_playwright", Playwright)
    assert browser_login.login_in_browser(account="example", manual=True) == "renewed-session"
    assert context.closed
    from auth.sso_cache import SSO_FILE
    saved = json.loads(read_secret(SSO_FILE))
    assert saved["account"] == "example"
    assert saved["cookies"][0]["name"] == "CASTGC"
