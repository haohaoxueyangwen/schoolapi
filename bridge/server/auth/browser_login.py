import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from auth.cas_login import GENAI_BASE_URL, LoginError


def login_in_browser(account: str, password: str) -> str:
    """Let the user finish the school CAPTCHA, then capture the normal login callback."""
    token = None

    def capture(request):
        nonlocal token
        url = urlsplit(request.url)
        if url.scheme == "https" and url.hostname == "genai.shanghaitech.edu.cn":
            found = parse_qs(url.query).get("token")
            if found:
                token = found[0]

    profile = Path.home() / ".claude" / "genai-browser"
    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                str(profile), channel="msedge", headless=False, chromium_sandbox=True,
            )
        except Exception as error:
            raise LoginError("无法打开 Microsoft Edge 完成学校验证码登录。") from error
        try:
            context.on("request", capture)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(GENAI_BASE_URL + "/htk/user/login", wait_until="domcontentloaded", timeout=60000)
            if token:
                return token
            if urlsplit(page.url).hostname != "ids.shanghaitech.edu.cn":
                raise LoginError("学校登录未跳转到统一认证页面，请检查网络后重试。")
            # Fill the school's password form. The user submits its CAPTCHA normally.
            link = page.locator("#userNameLogin_a")
            if link.count():
                link.click()
            form = page.locator("#pwdFromId")
            form.wait_for(state="visible", timeout=30000)
            username = form.locator('input[name="username"]')
            secret = form.locator('input[type="password"]')
            username.fill(account)
            secret.fill(password)
            deadline = time.monotonic() + 300
            while not token and time.monotonic() < deadline:
                if page.is_closed():
                    raise LoginError("网页登录已关闭，请重新启动服务完成验证码。")
                page.wait_for_timeout(250)
            if not token:
                raise LoginError("等待学校网页登录超时，请重新启动服务完成验证码。")
            return token
        finally:
            context.close()
