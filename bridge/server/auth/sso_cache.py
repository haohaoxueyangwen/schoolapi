"""Keep only the school's SSO cookies, separately from its model access token."""
import json
import os
from pathlib import Path
import tempfile
import time

from requests.cookies import create_cookie

SSO_FILE = Path.home() / ".claude" / "genai-sso.json"
SCHOOL_HOSTS = {"ids.shanghaitech.edu.cn", "genai.shanghaitech.edu.cn", "shanghaitech.edu.cn"}


def _school_cookie(cookie):
    return (isinstance(cookie, dict)
            and cookie.get("domain", "").lstrip(".") in SCHOOL_HOSTS
            and isinstance(cookie.get("name"), str) and bool(cookie["name"])
            and isinstance(cookie.get("value"), str)
            and isinstance(cookie.get("path", "/"), str)
            and isinstance(cookie.get("expires", -1), (int, float))
            and (cookie.get("expires", -1) <= 0 or cookie["expires"] > time.time()))


def save_sso(account, cookies, path=None):
    if not account:
        return
    path = Path(path or SSO_FILE)
    cookies = [{key: cookie[key] for key in ("name", "value", "domain", "path", "expires", "secure") if key in cookie}
               for cookie in cookies if _school_cookie(cookie)]
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".genai-sso-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"account": account, "cookies": cookies}, handle)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_sso(account, jar, path=None):
    try:
        data = json.loads(Path(path or SSO_FILE).read_text(encoding="utf-8"))
        if data.get("account") != account:
            return
        for cookie in data.get("cookies", []):
            if _school_cookie(cookie):
                expiry = cookie.get("expires", -1)
                jar.set_cookie(create_cookie(cookie["name"], cookie["value"], domain=cookie["domain"],
                                             path=cookie.get("path", "/"), secure=bool(cookie.get("secure", True)),
                                             expires=int(expiry) if expiry > 0 else None))
    except (OSError, ValueError, TypeError, AttributeError):
        return


def save_requests_sso(account, jar):
    save_sso(account, [{"name": c.name, "value": c.value, "domain": c.domain,
                        "path": c.path, "expires": c.expires or -1, "secure": c.secure} for c in jar])
