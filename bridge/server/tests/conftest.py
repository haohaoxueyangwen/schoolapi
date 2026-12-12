import pytest
import genai_types

from config import ModelInfo, model_registry


@pytest.fixture(autouse=True)
def isolate_saved_dialogs(monkeypatch, tmp_path):
    monkeypatch.setattr("auth.sso_cache.SSO_FILE", tmp_path / "sso.json")
    monkeypatch.setattr(genai_types, "TRANSLATION_DIALOG_FILE", tmp_path / "dialogs.json")
    monkeypatch.setattr(genai_types, "_CURRENT_CHAT_GROUP_ID", None)
    monkeypatch.setattr(genai_types, "_TRANSLATION_CHAT_GROUP_ID", None)


@pytest.fixture(autouse=True)
def isolate_model_discovery(monkeypatch):
    models = {
        name: ModelInfo(name, name, "xinference", 8192, None)
        for name in ("GPT-5.5", "MiniMax-M1", "DeepSeek-V4.1-Flash", "deepseek-pro")
    }
    monkeypatch.setattr(model_registry, "get_models", lambda *args, **kwargs: models)
