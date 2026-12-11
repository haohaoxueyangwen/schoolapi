from __future__ import annotations

import uuid
import json
import os
import re
import tempfile
from pathlib import Path
from threading import Lock

_CURRENT_CHAT_GROUP_ID: str | None = None
_TRANSLATION_CHAT_GROUP_ID: str | None = None
_GROUP_LOCK = Lock()
TRANSLATION_DIALOG_FILE = Path(os.environ.get("GENAI_DIALOG_FILE", str(Path.home() / ".claude/genai-dialogs.json"))).expanduser()


def _save_translation_dialog(group_id: str) -> None:
    path = TRANSLATION_DIALOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".genai-dialogs-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "translation": {"chat_group_id": group_id,
                       "name": "翻译专用 · DeepSeek Flash", "model": "deepseek-pro", "thinking": False}},
                      handle, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_translation_dialog() -> str | None:
    if not TRANSLATION_DIALOG_FILE.exists():
        return None
    try:
        record = json.loads(TRANSLATION_DIALOG_FILE.read_text(encoding="utf-8-sig"))
        group_id = record["translation"]["chat_group_id"]
        if record.get("version") != 1 or not isinstance(group_id, str) or not re.fullmatch(r"CG[0-9a-f]{22}", group_id):
            raise ValueError("Invalid conversation ID")
        return group_id
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError("Saved translation conversation is unreadable; reset the translation conversation to repair it") from error


def new_chat_group_id(scope: str = "default") -> str:
    """Return the current persistent chatGroupId, creating one if needed.

    Previously generated a new ID per request, which created a new dialog
    on the GenAI web interface for every HTTP request. Now reuses a single
    ID per proxy process lifetime to avoid dialog spam on the web UI.
    """
    global _CURRENT_CHAT_GROUP_ID, _TRANSLATION_CHAT_GROUP_ID
    with _GROUP_LOCK:
        if scope == "translation":
            if _TRANSLATION_CHAT_GROUP_ID is None:
                _TRANSLATION_CHAT_GROUP_ID = _load_translation_dialog()
                if _TRANSLATION_CHAT_GROUP_ID is None:
                    group_id = f"CG{uuid.uuid4().hex[:22]}"
                    _save_translation_dialog(group_id)
                    _TRANSLATION_CHAT_GROUP_ID = group_id
            return _TRANSLATION_CHAT_GROUP_ID
        if _CURRENT_CHAT_GROUP_ID is None:
            _CURRENT_CHAT_GROUP_ID = f"CG{uuid.uuid4().hex[:22]}"
        return _CURRENT_CHAT_GROUP_ID


def reset_chat_group_id(scope: str = "default") -> str:
    """Force a new chatGroupId, starting a fresh dialog on the web UI."""
    global _CURRENT_CHAT_GROUP_ID, _TRANSLATION_CHAT_GROUP_ID
    with _GROUP_LOCK:
        if scope == "translation":
            group_id = f"CG{uuid.uuid4().hex[:22]}"
            _save_translation_dialog(group_id)
            _TRANSLATION_CHAT_GROUP_ID = group_id
            return _TRANSLATION_CHAT_GROUP_ID
        _CURRENT_CHAT_GROUP_ID = f"CG{uuid.uuid4().hex[:22]}"
        return _CURRENT_CHAT_GROUP_ID
