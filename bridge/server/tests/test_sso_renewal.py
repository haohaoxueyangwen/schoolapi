import json
from auth.local_store import read_secret
import time
import pytest
import requests

from auth import cas_login, sso_cache
from auth.cas_login import LoginCredentialsRejected, LoginError
from auth.token_manager import TokenManager

ENTRY = "https://genai.shanghaitech.edu.cn/htk/user/login"
IDS = "https://ids.shanghaitech.edu.cn/authserver/login"
FORM = '''<form id="pwdFromId"><input type="password" name="passwordText">
<input type="hidden" name="execution" value="synthetic-state">
<input type="hidden" id="pwdEncryptSalt" value="0123456789abcdef"></form>'''


class Response:
    def __init__(self, url, status=200, text="", location=None, data=None):
        self.url, self.status_code, self.text = url, status, text
        self.headers = {"Location": location} if location else {}
        self.ok = status < 400
        self.data = data

    def raise_for_status(self):
        assert self.status_code < 400

    def json(self):
        return self.data


def session_for(monkeypatch, responses):
    class Session:
        def __init__(self):
            self.headers = {}
            self.cookies = requests.cookies.RequestsCookieJar()
            self.posts = []
            self.closed = False

        def get(self, url, **kwargs):
            response = responses.pop(0)
            assert response.url == url
            return response

        def post(self, url, **kwargs):
            self.posts.append(kwargs["data"])
            response = responses.pop(0)
            assert response.url == url
            return response

        def close(self):
            self.closed = True

    session = Session()
    monkeypatch.setattr(cas_login.requests, "Session", lambda: session)
    return session


def test_sso_cookie_renews_access_without_submitting_password_or_checking_captcha(monkeypatch):
    sso_cache.save_sso("example", [{"name": "CASTGC", "value": "existing-grant", "domain": "ids.shanghaitech.edu.cn",
                                   "path": "/authserver", "expires": -1, "secure": True}])
    session = session_for(monkeypatch, [Response(ENTRY, 302, location=IDS),
                                      Response(IDS, 302, location="https://genai.shanghaitech.edu.cn/?token=renewed")])
    assert cas_login.login_genai("example", "unused") == "renewed"
    assert session.posts == []
    assert session.cookies.get("CASTGC") == "existing-grant"
    assert session.closed


def test_401_password_rejection_is_read_from_the_actual_ids_error_body(monkeypatch):
    session = session_for(monkeypatch, [Response(ENTRY, 302, location=IDS), Response(IDS, text=FORM),
        Response("https://ids.shanghaitech.edu.cn/authserver/checkNeedCaptcha.htl", data={"isNeed": False}),
        Response(IDS, 401, text='<span id="showErrorTip"><span>您提供的用户名或者密码有误</span></span>')])
    with pytest.raises(LoginCredentialsRejected, match="saved account/password"):
        cas_login.login_genai("example", "unused")
    assert len(session.posts) == 1
    assert session.closed


def test_password_login_saves_new_sso_cookies(monkeypatch):
    session = session_for(monkeypatch, [Response(ENTRY, 302, location=IDS), Response(IDS, text=FORM),
        Response("https://ids.shanghaitech.edu.cn/authserver/checkNeedCaptcha.htl", data={"isNeed": False}),
        Response(IDS, 302, location="https://genai.shanghaitech.edu.cn/?token=fresh")])
    session.cookies.set("CASTGC", "new-grant", domain="ids.shanghaitech.edu.cn", path="/authserver", secure=True)
    assert cas_login.login_genai("example", "unused") == "fresh"
    saved = json.loads(read_secret(sso_cache.SSO_FILE))
    assert saved["account"] == "example"
    assert saved["cookies"][0]["path"] == "/authserver"


def test_external_redirect_cannot_receive_school_cookies_or_supply_a_token(monkeypatch):
    session = session_for(monkeypatch, [Response(ENTRY, 302, location="https://example.org/?token=untrusted")])
    with pytest.raises(LoginError, match="outside"):
        cas_login.login_genai("example", "unused")
    assert session.closed


def test_sso_cache_keeps_cookie_path_and_filters_expired_foreign_and_other_accounts():
    base = {"name": "CASTGC", "value": "grant", "domain": "ids.shanghaitech.edu.cn",
            "path": "/authserver", "expires": -1, "secure": True}
    sso_cache.save_sso("example", [base, {**base, "name": "expired", "expires": time.time() - 1},
                                   {**base, "domain": "example.org"}])
    jar = requests.cookies.RequestsCookieJar()
    sso_cache.load_sso("other-account", jar)
    assert not jar
    sso_cache.load_sso("example", jar)
    assert len(jar) == 1
    cookie = list(jar)[0]
    assert (cookie.path, cookie.secure, cookie.expires) == ("/authserver", True, None)


def test_duplicate_rejected_requests_share_one_renewal(monkeypatch):
    manager = TokenManager("example@unused")
    manager._jwt = "old-token"
    saved = ["old-token"]
    attempts = []
    monkeypatch.setattr("auth.token_manager.load_session", lambda account: saved[0])
    monkeypatch.setattr("auth.token_manager.save_session", lambda account, token: saved.__setitem__(0, token))

    def renew(*args):
        attempts.append(1)
        return f"renewed-{len(attempts)}"

    monkeypatch.setattr("auth.token_manager.login_genai", renew)
    assert manager.force_refresh("old-token") == "renewed-1"
    assert manager.force_refresh("old-token") == "renewed-1"
    assert len(attempts) == 1
    assert manager.force_refresh("renewed-1") == "renewed-2"


def test_password_rejection_is_not_repeated_and_new_manual_session_recovers_immediately(monkeypatch):
    manager = TokenManager("example@unused")
    manager._jwt = "old-token"
    saved = ["old-token"]
    attempts = []
    monkeypatch.setattr("auth.token_manager.load_session", lambda account: saved[0])

    def rejected(*args):
        attempts.append(1)
        raise LoginCredentialsRejected("saved password rejected")

    monkeypatch.setattr("auth.token_manager.login_genai", rejected)
    for _ in range(3):
        with pytest.raises(LoginCredentialsRejected):
            manager.force_refresh("old-token")
    assert len(attempts) == 1
    saved[0] = "manually-renewed"
    assert manager.force_refresh("old-token") == "manually-renewed"
