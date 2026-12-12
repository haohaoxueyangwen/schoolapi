import logging
import threading
import time
from dataclasses import dataclass, field

import requests

from auth.cas_login import LoginError
from auth.token_manager import TokenExpiredError, TokenManager
from provider.request_queue import SerialRequestQueue
from provider.response_state import ResponseStore
from provider.diagnostics import RequestLog

logger = logging.getLogger(__name__)


@dataclass
class Config:
    token_manager: TokenManager
    host: str = "127.0.0.1"
    port: int = 5000
    api_key: str | None = None
    debug: bool = False
    api_format: str = "both"  # "openai", "anthropic", or "both"
    request_interval: float = 1.0
    default_thinking: bool = True
    context_window: int = 524288
    session_usage: dict = field(default_factory=dict, repr=False)
    usage_guard: threading.RLock = field(default_factory=threading.RLock, repr=False)
    diagnostics: RequestLog = field(default_factory=RequestLog, repr=False)
    context_usage: dict = field(default_factory=dict, repr=False)
    upstream_lock: SerialRequestQueue = field(default_factory=SerialRequestQueue, repr=False)
    response_store: ResponseStore = field(default_factory=ResponseStore, repr=False)
    translation_lock: SerialRequestQueue = field(default_factory=SerialRequestQueue, repr=False)


GENAI_URL = "https://genai.shanghaitech.edu.cn/htk/chat/start/chat"
GENAI_MODELS_URL = "https://genai.shanghaitech.edu.cn/htk/ai/aiModel/list"


@dataclass
class ModelInfo:
    id: str
    name: str
    root_ai_type: str
    max_tokens: int | None
    description: str | None
    supports_thinking: bool = False


class CatalogUnavailable(RuntimeError):
    pass


@dataclass
class ModelRegistry:
    stale: bool = False
    _guard: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _failed_at: float = 0

    _models: dict[str, ModelInfo] = field(default_factory=dict)
    _last_fetched: float = 0
    _cache_ttl: float = 300  # 5 minutes

    def fetch(self, token: str) -> None:
        headers = build_genai_headers(token)
        params = {
            "_t": int(time.time() * 1000),
            "pageNo": 1,
            "pageSize": 999,
            "showStatusList": "2,3",
        }
        try:
            resp = requests.get(GENAI_MODELS_URL, headers=headers, params=params, timeout=10)
            if resp.status_code in (401, 403):
                raise TokenExpiredError("School catalog needs login")
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise CatalogUnavailable("School catalog request failed") from exc
        if not isinstance(data, dict):
            raise CatalogUnavailable("Malformed model catalog")

        if not data.get("success"):
            msg = data.get("message", "Unknown error")
            logger.warning("School model catalog rejected the request")
            raise TokenExpiredError(msg)

        records = data.get("result", {}).get("records", [])
        models: dict[str, ModelInfo] = {}
        for rec in records:
            ai_type = rec.get("aiType")
            if not ai_type:
                continue
            models[ai_type] = ModelInfo(
                id=ai_type,
                name=rec.get("aiName", ai_type),
                root_ai_type=rec.get("rootAiType", "xinference"),
                max_tokens=rec.get("maxToken"),
                description=rec.get("descInfo"),
                supports_thinking=str(rec.get("enableDeepThink", 0)) == "1",
            )

        if not models:
            raise CatalogUnavailable("No school models returned")
        self.stale = False
        self._failed_at = 0
        self._models = models
        self._last_fetched = time.time()
        logger.info("Fetched %d models from GenAI platform", len(models))

    def get_models(self, token: str, *, _config=None) -> dict[str, ModelInfo]:
        with self._guard:
            try:
                if 0 < time.time() - self._failed_at < 5:
                    raise CatalogUnavailable("School catalog temporarily unavailable")
                return self._refresh(token, _config=_config)
            except (CatalogUnavailable, AttributeError, KeyError, TypeError) as exc:
                if time.time() - self._failed_at >= 5:
                    self._failed_at = time.time()
                self.stale = True
                if self._models:
                    return self._models
                raise CatalogUnavailable("School catalog unavailable") from exc

    def _refresh(self, token, *, _config=None):
        if not self._models or (time.time() - self._last_fetched > self._cache_ttl):
            try:
                self.fetch(token)
            except TokenExpiredError:
                if _config and _config.token_manager.mode == "credential":
                    logger.info("Token expired during model fetch, refreshing via CAS...")
                    new_token = _config.token_manager.force_refresh(token)
                    if new_token:
                        self.fetch(new_token)
                    else:
                        raise
                else:
                    raise
        return self._models

    def get_root_ai_type(self, model: str, token: str, *, _config=None) -> str:
        models = self.get_models(token, _config=_config)
        info = models.get(model)
        if info:
            return info.root_ai_type
        return "xinference"


model_registry = ModelRegistry()


def request_thinking(body, config):
    """Client overrides; omission follows the bridge's enabled default."""
    value = body.get("thinking")
    if isinstance(value, bool):
        return value
    if isinstance(value, dict) and value.get("type") in ("enabled", "adaptive", "disabled"):
        return value["type"] != "disabled"
    effort = body.get("reasoning_effort")
    if effort is None and isinstance(body.get("reasoning"), dict):
        effort = body["reasoning"].get("effort")
    if effort is not None:
        return effort not in ("off", "none")
    return getattr(config, "default_thinking", True)


def genai_thinking_options(model, token, config, thinking=None):
    """Use the real web switch only for models advertising it."""
    info = model_registry.get_models(token, _config=config).get(model)
    if not info or not info.supports_thinking:
        return {}
    return {"thinking": getattr(config, "default_thinking", True) if thinking is None else thinking}


def build_genai_headers(token: str, extra_headers: dict | None = None) -> dict:
    headers = {
        "Accept": "*/*, text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Origin": "https://genai.shanghaitech.edu.cn",
        "Referer": "https://genai.shanghaitech.edu.cn/dashboard/analysis",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
        "X-Access-Token": token,
        "tenant-id": "0",
        "sec-ch-ua": '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    if extra_headers:
        headers.update(extra_headers)
    return headers
