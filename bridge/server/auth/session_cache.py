import json
from auth.local_store import read_secret, write_secret
from pathlib import Path


SESSION_FILE = Path.home() / ".claude" / "genai-session.json"


def load_session(account: str, path: Path = SESSION_FILE) -> str | None:
    try:
        data = json.loads(read_secret(path))
        if data.get("account") == account and isinstance(data.get("token"), str):
            return data["token"]
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_session(account: str, token: str, path: Path = SESSION_FILE) -> None:
    write_secret(path, json.dumps({"account": account, "token": token}))
