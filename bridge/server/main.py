import argparse
import logging
import math
import os
import sys
from pathlib import Path

from auth.cas_login import LoginError
from auth.token_manager import FileTokenManager, TokenExpiredError, TokenManager
from auth.credentials import prompt_and_save_token
from config import Config, model_registry
from app import create_app
from auth.local_store import local_key, migrate, read_secret
from auth.sso_cache import SSO_FILE
from auth.session_cache import SESSION_FILE

parser = argparse.ArgumentParser(description='GenAI Flask API Server')
parser.add_argument('--token', type=str, default=None,
                    help='JWT token (eyJ...) or student_id@password for auto-login (or set GENAI_TOKEN)')
parser.add_argument('--host', type=str, default=os.environ.get("HOST", "127.0.0.1"),
                    help='Flask server host (default: 127.0.0.1)')
parser.add_argument('--port', type=int, default=5000,
                    help='Flask server port (default: 5000)')
parser.add_argument('--debug', action='store_true',
                    help='Enable debug logging')
parser.add_argument('--token-file', default=None, help='Local login file (or GENAI_TOKEN_FILE)')
parser.add_argument('--setup-token', action='store_true', help='Enter and save login credentials before starting')
parser.add_argument('--login-window', action='store_true', help='Use a graphical account@password input window')
parser.add_argument('--account', help='Preselect the school account and prompt for its password only')
parser.add_argument('--save-token-only', action='store_true', help='Enter and save login credentials, then exit')
parser.add_argument('--check-login', action='store_true', help='Validate saved login and list available model IDs, then exit')
parser.add_argument('--relogin', action='store_true', help='Open the school login page for manual login, save its renewed session, then exit')
parser.add_argument('--interval', type=float, default=1.0, help='Seconds between upstream requests in each queue (default: 1)')
parser.add_argument('--no-thinking', action='store_true', help='Disable deep thinking by default (enabled for supported school models)')
parser.add_argument('--context-window', type=int, default=524288, help='Local working budget in tokens; not a verified school hard limit (default: 524288)')
parser.add_argument('--api-key', type=str, default=None,
                    help='API key for client authentication (or set API_KEY env var)')
parser.add_argument('--api-format', type=str, default=None,
                    choices=['openai', 'anthropic', 'both'],
                    help='API format: openai, anthropic, or both (default: API_FORMAT env var or openai)')
args = parser.parse_args()
token_file = Path(args.token_file or os.environ.get("GENAI_TOKEN_FILE", "~/.claude/genai-token.txt")).expanduser()
token_input = args.token or os.environ.get("GENAI_TOKEN")
if not math.isfinite(args.interval) or args.interval < 0:
    parser.error("--interval must be a finite non-negative number")
if args.context_window < 32768:
    parser.error("--context-window must be at least 32768 tokens")
if args.setup_token or args.save_token_only or (not token_input and not token_file.exists() and (sys.stdin.isatty() or args.login_window)):
    try:
        prompt_and_save_token(token_file, graphical=args.login_window, account=args.account)
    except (ValueError, TokenExpiredError, EOFError, KeyboardInterrupt) as error:
        parser.exit(1, f"Login setup stopped: {error}\n")
    if args.save_token_only:
        parser.exit(0)
    token_input = None
if not token_input and not token_file.exists():
    parser.error("Login required. Run update-login.bat or main.py --save-token-only.")

logging.basicConfig(
    level=logging.DEBUG if args.debug else logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

if not token_input:
    # Avoid changing an operator-managed external file in place.
    managed = [SESSION_FILE, SSO_FILE]
    if token_file == Path.home() / ".claude" / "genai-token.txt":
        managed.append(token_file)
    migrate(managed)
if args.relogin:
    try:
        from auth.browser_login import login_in_browser
        from auth.session_cache import save_session
        manager = TokenManager(token_input or read_secret(token_file).strip())
        if not manager.account:
            parser.error("Re-login requires saved account@password credentials. Run update-login.bat first.")
        print("Complete the school login in the opened Edge window. The renewed session will be saved automatically.", flush=True)
        renewed = login_in_browser(account=manager.account, manual=True)
        save_session(manager.account, renewed)
        parser.exit(0, "School login renewed. You can retry the failed request in DSH.\n")
    except (LoginError, OSError, ValueError) as error:
        parser.exit(1, f"School re-login stopped: {error}\n")

try:
    token_manager = (TokenManager(token_input, allow_browser_login=args.login_window) if token_input
                     else FileTokenManager(token_file, allow_browser_login=args.login_window))
    if args.check_login:
        token_manager.initial_login()
        token_manager.get_token()
except (LoginError, TokenExpiredError, ValueError) as e:
    logger.error("Failed to initialize token: %s", e)
    if args.login_window:
        from tkinter import messagebox
        messagebox.showerror("SchoolAPI 登录失败", f"登录失败：{e}\n请运行 update-login.bat 重新输入账号@密码。")
    sys.exit(1)

config = Config(
    token_manager=token_manager,
    host=args.host,
    port=args.port,
    api_key=args.api_key or os.environ.get("SCHOOLAPI_LOCAL_KEY") or local_key(),
    debug=args.debug,
    api_format=args.api_format or os.environ.get("API_FORMAT", "openai"),
    request_interval=args.interval,
    default_thinking=not args.no_thinking,
    context_window=args.context_window,
)

if args.check_login:
    try:
        models = model_registry.get_models(token_manager.get_token(), _config=config)
        if not models:
            parser.exit(1, "No model list returned. Check campus network access and saved login.\n")
        for info in models.values():
            print(f"{info.id}\t{info.name}")
    except (LoginError, TokenExpiredError) as error:
        parser.exit(1, f"Login check failed: {error}\n")
    parser.exit(0)

app = create_app(config)

if __name__ == '__main__':
    if config.api_format == "anthropic":
        api_format_name = "Anthropic (/v1/messages)"
    elif config.api_format == "openai":
        api_format_name = "OpenAI Responses + Chat Completions"
    else:
        api_format_name = "OpenAI + Anthropic"
    logger.info("Starting GenAI proxy on %s:%d", config.host, config.port)
    logger.info("API Format: %s, Auth: %s, Token mode: %s",
                api_format_name, "enabled" if config.api_key else "disabled",
                "managed" if not token_input else "explicit")
    app.run(host=config.host, port=config.port, debug=False)
