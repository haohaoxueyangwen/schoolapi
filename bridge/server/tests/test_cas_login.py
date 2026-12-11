from auth.cas_login import _password_form
from auth import cas_login
from auth.token_manager import TokenManager
import base64
import json
import time
import pytest


def test_password_login_uses_its_own_hidden_fields():
    page = '''
    <form id="loginFromId">
      <input type="hidden" name="execution" value="fido-state">
      <input type="hidden" name="cllt" value="fidoLogin">
    </form>
    <form id="pwdFromId">
      <input type="password" name="passwordText">
      <input type="hidden" name="password" value="">
      <input type="hidden" name="execution" value="password-state">
      <input type="hidden" name="cllt" value="userNameLogin">
      <input type="hidden" id="pwdEncryptSalt" value="0123456789abcdef">
    </form>
    '''
    fields, salt = _password_form(page)
    assert fields["execution"] == "password-state"
    assert fields["cllt"] == "userNameLogin"
    assert "passwordText" not in fields
    assert salt == "0123456789abcdef"


def test_captcha_requirement_prevents_password_submission(monkeypatch):
    class Response:
        status_code = 200
        ok = True
        text = 'var service = ["example"]'
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        url = "https://ids.shanghaitech.edu.cn/authserver/login"

        def json(self):
            return {"isNeed": True}

        def raise_for_status(self):
            pass

    class Session:
        headers = {}
        cookies = cas_login.requests.cookies.RequestsCookieJar()

        def close(self):
            pass

        def get(self, *args, **kwargs):
            return Response()

        def post(self, *args, **kwargs):
            raise AssertionError("Password submitted while a CAPTCHA was required")

    monkeypatch.setattr(cas_login.requests, "Session", Session)
    with pytest.raises(cas_login.LoginChallengeRequired):
        cas_login.login_genai("example", "unused")


def test_valid_cached_session_avoids_password_login(monkeypatch):
    data = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode()).decode().rstrip("=")
    token = f"e30.{data}.signature"
    monkeypatch.setattr("auth.token_manager.load_session", lambda account: token)
    def unexpected_login(*args):
        raise AssertionError("Password login attempted despite a valid cached session")
    monkeypatch.setattr("auth.token_manager.login_genai", unexpected_login)
    assert TokenManager("example@unused").get_token() == token
