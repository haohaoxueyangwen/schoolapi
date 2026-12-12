"""Transparent token estimates when the school omits trustworthy usage."""
import json
import time



def estimate_text(text):
    if not text:
        return 0
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    # Each CJK character contributes exactly three UTF-8 bytes.
    return (len(text.encode("utf-8")) + 2) // 3


def estimate_messages(messages):
    return 3 + sum(4 + estimate_text(message) for message in messages)


def _reported(usage, *keys):
    for key in keys:
        value = (usage or {}).get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def make_usage(messages, text="", reasoning="", reported=None):
    prompt = _reported(reported, "prompt_tokens", "input_tokens")
    output = _reported(reported, "completion_tokens", "output_tokens")
    input_estimated = not prompt
    output_estimated = output is None or (output == 0 and bool(text or reasoning))
    if input_estimated:
        prompt = estimate_messages(messages)
    if output_estimated:
        output = estimate_text(text) + estimate_text(reasoning)
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output}, {
        "input_source": "estimated" if input_estimated else "upstream",
        "output_source": "estimated" if output_estimated else "upstream",
        "is_estimate": input_estimated or output_estimated,
    }


def session_hash(group):
    import hashlib
    return hashlib.sha256((group or "default").encode()).hexdigest()[:16]


def record_usage(config, model, usage, source, group=None, lane="chat", thinking=None):
    if not hasattr(config, "context_usage"):
        return
    label = session_hash(group)
    record = {**usage, **source, "updated_at": time.time(), "model": model,
              "lane": lane, "session": label, "thinking": thinking}
    with config.usage_guard:
        key = f"{lane}/{model}/{label}"
        config.session_usage.pop(key, None)
        config.session_usage[key] = record
        if lane == "chat":
            config.context_usage[model] = record
        while len(config.session_usage) > 256:
            config.session_usage.pop(next(iter(config.session_usage)))


def compaction_policy(model, budget):
    from auth.local_store import HOME
    try:
        settings = json.loads((HOME / "policies.json").read_text(encoding="utf-8")).get(model)
        ratio = float(settings["thresholdRatio"])
        reserve = int(settings.get("headroomTokens", 16384)) + int(settings.get("maxTokens", 8192))
        retain = float(settings.get("retainRatio", .2))
        if not 0 < ratio <= 1 or not 0 <= retain < 1 or not 0 <= reserve < budget:
            raise ValueError
        source = "dsh_last_sync"
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        ratio, reserve, retain, source = .7, 24576, .2, "bridge_default"
    return {"recommended_compaction_tokens": int(min(budget * ratio, budget - reserve)),
            "recommended_compaction_ratio": ratio, "retain_ratio": retain, "policy_source": source}
