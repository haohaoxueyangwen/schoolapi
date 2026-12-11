"""Match the school's web client: history in messages, current input in chatInfo."""
from tools.prompts import normalize_message_content


def split_current_turn(messages):
    normalized = [normalize_message_content(message) for message in messages]
    if not normalized or normalized[-1].get("role") != "user":
        raise ValueError("School web API requires a final user or tool-result message; assistant prefill is unsupported")
    current = normalized[-1]["content"]
    if not current.strip():
        raise ValueError("Current school web input is empty")
    return normalized[:-1], current
