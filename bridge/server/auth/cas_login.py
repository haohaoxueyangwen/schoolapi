import base64
import logging
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from auth.sso_cache import load_sso, save_requests_sso

logger = logging.getLogger(__name__)

GENAI_BASE_URL = "https://genai.shanghaitech.edu.cn"
IDS_BASE_URL = "https://ids.shanghaitech.edu.cn"


class LoginError(Exception):
    pass


class LoginChallengeRequired(LoginError):
    pass


class LoginCredentialsRejected(LoginError):
    pass


def encrypt_password(password: str, salt: str) -> str:
    prefix = b"Nu1L" * 16
    combined = prefix + password.encode()
    iv = b"Nu1LNu1LNu1LNu1L"
    key = salt.encode()
    padded = pad(combined, AES.block_size)
    cipher = AES.new(key, AES.MODE_CBC, iv)
    encrypted = cipher.encrypt(padded)
    return base64.b64encode(encrypted).decode()


def _collect_data(html: str, name: str, end_tag: str = "/>") -> str:
    if name == "pwdEncryptSalt":
        start = html.find(f'id="{name}"')
    else:
        start = html.find(f'name="{name}"')
    if start == -1:
        return ""
    end = html.find(end_tag, start)
    raw = html[start:end]
    val_start = raw.find('value="') + 7
    val_end = raw.find('"', val_start)
    return raw[val_start:val_end]


def _get_service_url(html: str) -> str | None:
    m = re.search(r'var service = \["(.*?)"', html)
    return m.group(1) if m else None


class _LoginForms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.current = {"id": attributes.get("id"), "inputs": []}
            self.forms.append(self.current)
        elif tag == "input" and self.current is not None:
            self.current["inputs"].append(attributes)

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


def _password_form(html: str) -> tuple[dict, str]:
    parser = _LoginForms()
    parser.feed(html)
    for form in sorted(parser.forms, key=lambda form: form["id"] != "pwdFromId"):
        inputs = form["inputs"]
        if form["id"] == "pwdFromId" or any(item.get("type") == "password" for item in inputs):
            fields = {item["name"]: item.get("value", "") for item in inputs
                      if item.get("type") == "hidden" and item.get("name")}
            salt = next((item.get("value", "") for item in inputs
                         if item.get("id") == "pwdEncryptSalt"), "")
            return fields, salt or _collect_data(html, "pwdEncryptSalt")
    raise LoginError("IDS password login form was not found")


def _callback_token(url):
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.hostname == "genai.shanghaitech.edu.cn":
        return parse_qs(parsed.query).get("token", [None])[0]
    return None


def _follow_redirects(session, response):
    for _ in range(12):
        token = _callback_token(response.url)
        if token:
            return token, response
        if not 300 <= response.status_code < 400:
            return None, response
        target = urljoin(response.url, response.headers.get("Location", ""))
        parsed = urlsplit(target)
        if parsed.scheme != "https" or parsed.hostname not in ("ids.shanghaitech.edu.cn", "genai.shanghaitech.edu.cn"):
            raise LoginError("School login redirected outside the expected school hosts")
        token = _callback_token(target)
        if token:
            return token, response
        response = session.get(target, allow_redirects=False, timeout=30)
    raise LoginError("School login exceeded its redirect limit")


def _login_session(session, student_id, password):
    response = session.get(f"{GENAI_BASE_URL}/htk/user/login", allow_redirects=False, timeout=30)
    response.raise_for_status()
    token, ids_resp = _follow_redirects(session, response)
    if token:
        logger.info("Renewed GenAI access using the saved school SSO session")
        return token
    if urlsplit(ids_resp.url).hostname == "genai.shanghaitech.edu.cn":
        service_url = _get_service_url(ids_resp.text)
        if not service_url:
            raise LoginError("Failed to determine IDS service URL from GenAI login page")
        response = session.get(f"{IDS_BASE_URL}/authserver/login?service={service_url}", allow_redirects=False, timeout=30)
        token, ids_resp = _follow_redirects(session, response)
        if token:
            return token
    ids_resp.raise_for_status()
    ids_html = ids_resp.text

    challenge = session.get(f"{IDS_BASE_URL}/authserver/checkNeedCaptcha.htl",
                            params={"username": student_id}, timeout=30)
    try:
        challenge_data = challenge.json() if challenge.ok else {}
    except ValueError:
        challenge_data = {}
    if challenge_data.get("isNeed"):
        raise LoginChallengeRequired("学校要求完成登录验证码，请在打开的学校网页中完成验证。")

    # Step 3: Parse hidden form fields
    form_data, salt = _password_form(ids_html)

    if not salt:
        raise LoginError("Failed to get pwdEncryptSalt from IDS login page")
    if not form_data.get("execution"):
        raise LoginError("Failed to get execution from IDS login page")

    # Step 4: Encrypt password & POST
    encrypted_pwd = encrypt_password(password, salt)

    form_data.update({
        "username": student_id,
        "password": encrypted_pwd,
        "cllt": "userNameLogin",
        "dllt": form_data.get("dllt") or "generalLogin",
        "_eventId": "submit",
        "rmShown": "1",
    })

    logger.info("Submitting IDS password login form")
    post_resp = session.post(
        ids_resp.url,
        data=form_data,
        allow_redirects=False,
        timeout=30,
        headers={"Origin": IDS_BASE_URL, "Referer": ids_resp.url},
    )

    token, post_resp = _follow_redirects(session, post_resp)
    if token:
        logger.info("Login successful, token obtained")
        return token
    # IDS uses HTTP 401 for rejected passwords; its body still explains why.
    body = post_resp.text
    if any(kw in body for kw in ("验证码错误", "验证码不正确", "captchaError")):
        raise LoginChallengeRequired("学校要求完成登录验证码，请完成一次网页登录。")
    if any(kw in body for kw in ("用户名或者密码有误", "用户名或密码", "incorrectPassword", "authError")):
        raise LoginCredentialsRejected("School rejected the saved account/password. Update the saved login; repeated attempts are paused.")
    raise LoginError("Login flow completed but failed to extract token")


def login_genai(student_id: str, password: str) -> str:
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    })
    load_sso(student_id, session.cookies)
    try:
        token = _login_session(session, student_id, password)
        save_requests_sso(student_id, session.cookies)
        return token
    finally:
        session.close()
