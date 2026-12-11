"""Transparent token estimates when the school omits trustworthy usage."""
import json
import math
import re
import time

HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def estimate_text(text):
    if not text:
        return 0
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    han = len(HAN.findall(text))
    rest = HAN.sub("", text)
    return han + math.ceil(len(rest.encode("utf-8")) / 3)


def estimate_messages(messages):
    return 3 + sum(4 + estimate_text(message) for message in messages)


def _reported(usage, *keys):
    for key in keys:
        value = (usage or {}).get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def make_usage(messages, text="", reasoning="", reported=None):
    estimated_input = estimate_messages(messages)
    estimated_output = estimate_text(text) + estimate_text(reasoning)
    prompt = _reported(reported, "prompt_tokens", "input_tokens")
    output = _reported(reported, "completion_tokens", "output_tokens")
    input_estimated = prompt is None or (prompt == 0 and estimated_input > 0)
    output_estimated = output is None or (output == 0 and estimated_output > 0)
    prompt = estimated_input if input_estimated else prompt
    output = estimated_output if output_estimated else output
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output}, {
        "input_source": "estimated" if input_estimated else "upstream",
        "output_source": "estimated" if output_estimated else "upstream",
        "is_estimate": input_estimated or output_estimated,
    }


def record_usage(config, model, usage, source):
    if hasattr(config, "context_usage"):
        config.context_usage[model] = {**usage, **source, "updated_at": time.time()}
