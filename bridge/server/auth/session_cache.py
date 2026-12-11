import json
import os
import tempfile
from pathlib import Path


SESSION_FILE = Path.home() / ".claude" / "genai-session.json"


def load_session(account: str, path: Path = SESSION_FILE) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("account") == account and isinstance(data.get("token"), str):
            return data["token"]
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_session(account: str, token: str, path: Path = SESSION_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".genai-session-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"account": account, "token": token}, handle)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
