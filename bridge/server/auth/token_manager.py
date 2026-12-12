import base64
import json
import logging
from hashlib import sha256
from auth.local_store import decode
import re
import threading
import time
from pathlib import Path

from auth.cas_login import LoginChallengeRequired, LoginCredentialsRejected, LoginError, login_genai
from auth.session_cache import load_session, save_session

logger = logging.getLogger(__name__)


class TokenExpiredError(Exception):
    pass


class TokenManager:
    def __init__(self, token_input: str, allow_browser_login: bool = False):
        self._lock = threading.Lock()
        self._jwt: str | None = None
        self._allow_browser_login = allow_browser_login
        self._login_error = None
        self._retry_after = 0

        # JWT format: 3 dot-separated segments
        if re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token_input):
            self._mode = "static"
            self._jwt = token_input
            self._student_id = None
            self._password = None
            logger.info("Token mode: static JWT")
        else:
            # credential format: student_id@password (split on first @)
            parts = token_input.split("@", 1)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError(
                    "Invalid --token format. Use a JWT token (eyJ...) or student_id@password"
                )
            self._mode = "credential"
            self._student_id = parts[0]
            self._password = parts[1]
            logger.info("Token mode: credential")

    def _login(self) -> str:
        if self._login_error is not None and time.monotonic() < self._retry_after:
            raise self._login_error
        try:
            try:
                token = login_genai(self._student_id, self._password)
            except LoginChallengeRequired:
                if not self._allow_browser_login:
                    raise
                from auth.browser_login import login_in_browser
                token = login_in_browser(self._student_id, self._password)
        except LoginError as error:
            self._login_error = error
            self._retry_after = time.monotonic() + (300 if isinstance(error, LoginCredentialsRejected) else 60)
            raise
        self._login_error = None
        self._retry_after = 0
        save_session(self._student_id, token)
        return token

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def account(self) -> str | None:
        return self._student_id

    def _decode_exp(self, token: str) -> float | None:
        try:
            payload = token.split(".")[1]
            # Fix base64 padding
            padding = 4 - len(payload) % 4
            if padding != 4:
                payload += "=" * padding
            decoded = base64.urlsafe_b64decode(payload)
            data = json.loads(decoded)
            return data.get("exp")
        except Exception:
            return None

    def _is_expired(self, token: str, margin: int = 60) -> bool:
        exp = self._decode_exp(token)
        if exp is None:
            return False  # Can't determine, assume valid
        return time.time() >= (exp - margin)

    def get_token(self) -> str:
        with self._lock:
            if self._mode == "static":
                if self._jwt and self._is_expired(self._jwt):
                    raise TokenExpiredError(
                        "Static JWT has expired. Please provide a new token."
                    )
                return self._jwt

            # Credential mode: auto-refresh if expired or no token yet
            if self._jwt is None or self._is_expired(self._jwt):
                cached = load_session(self._student_id)
                if cached and not self._is_expired(cached):
                    self._jwt = cached
                    return self._jwt
                logger.info("Token expired or missing, refreshing login...")
                self._jwt = self._login()
                logger.info("Token refreshed successfully")

            return self._jwt

    def force_refresh(self, rejected_token: str | None = None) -> str | None:
        with self._lock:
            if self._mode == "static":
                return None
            if rejected_token and self._jwt and self._jwt != rejected_token and not self._is_expired(self._jwt):
                return self._jwt
            # A separate login window can renew the saved school session while
            # this server is running. Prefer that new session over another CAS
            # password submission, especially when the school requires a CAPTCHA.
            cached = load_session(self._student_id)
            if cached and cached != self._jwt and not self._is_expired(cached):
                self._jwt = cached
                logger.info("Reloaded renewed school session")
                return self._jwt
            logger.info("Force refreshing token via CAS login...")
            self._jwt = self._login()
            logger.info("Token force-refreshed successfully")
            return self._jwt

    def initial_login(self) -> None:
        """For credential mode, perform login at startup to fail fast."""
        if self._mode == "credential":
            self.get_token()


class FileTokenManager:
    """Reload locally saved credentials before each request, including renewals."""

    def __init__(self, path: str | Path, allow_browser_login: bool = False):
        self.path = Path(path).expanduser()
        self._lock = threading.Lock()
        self._fingerprint = None
        self._manager = None
        self._allow_browser_login = allow_browser_login

    def _load(self) -> TokenManager:
        try:
            # Timestamps can be identical after two fast same-length Windows writes.
            # Compare the small encrypted file, decrypt it only on a change.
            data = self.path.read_bytes()
            fingerprint = sha256(data).digest()
            if self._manager is not None and self._fingerprint == fingerprint:
                return self._manager
            value = decode(data.decode("utf-8-sig")).strip()
        except (OSError, ValueError) as error:
            raise TokenExpiredError("Login file is unavailable. Run update-login.bat.") from error
        try:
            manager = TokenManager(value, allow_browser_login=self._allow_browser_login)
        except ValueError as error:
            raise TokenExpiredError("Login file is invalid. Run update-login.bat.") from error
        self._manager = manager
        self._fingerprint = fingerprint
        return self._manager

    @property
    def mode(self) -> str:
        with self._lock:
            return self._load().mode

    def get_token(self) -> str:
        with self._lock:
            return self._load().get_token()

    def force_refresh(self, rejected_token: str | None = None) -> str | None:
        with self._lock:
            return self._load().force_refresh(rejected_token)

    def initial_login(self) -> None:
        self.get_token()
