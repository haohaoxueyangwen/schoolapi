import json
import logging
import re
import time
import uuid
from contextlib import closing

import requests

from config import (
    GENAI_URL, CatalogUnavailable, LoginError, TokenExpiredError, build_genai_headers,
    genai_thinking_options, model_registry,
)
from context_compress import check_context_size
from genai_types import new_chat_group_id
from tools.parsing import extract_tool_calls
from tools.prompts import flatten_message_content
from provider.diagnostics import mark
from provider.usage import make_usage, record_usage, session_hash
from provider.streaming import UpstreamIdleTimeout, current_lane, is_cancelled, iter_genai_events, time_left
from provider.web_payload import split_current_turn
from tools.native_frames import ToolProtocolError

logger = logging.getLogger(__name__)
TOKEN_PATTERN = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9_]+|[^\s]")
_STANDARD_READ_TIMEOUT = 60
_THINKING_READ_TIMEOUT = 180

# Token expiration keywords from GenAI backend business errors
_TOKEN_EXPIRED_KEYWORDS = ("Token\u5931\u6548", "token\u5931\u6548", "token expired", "\u8bf7\u91cd\u65b0\u767b\u5f55", "\u672a\u767b\u5f55")


def _is_token_expired_error(err_msg: str) -> bool:
    """Check if an error message indicates token expiration."""
    return any(kw in err_msg for kw in _TOKEN_EXPIRED_KEYWORDS)


def convert_messages_to_genai_format(messages):
    chat_info = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            chat_info = flatten_message_content(msg.get("content", ""))
            break
    return chat_info


def extract_content_from_genai(response_data):
    try:
        if "choices" in response_data and len(response_data["choices"]) > 0:
            delta = response_data["choices"][0].get("delta", {})
            content = delta.get("content") or None
            reasoning = delta.get("reasoning_content") or delta.get("reasoning") or None
            return content, reasoning
    except (KeyError, IndexError, TypeError):
        pass
    return None, None


def estimate_text_tokens(text):
    if not text:
        return 0
    return len(TOKEN_PATTERN.findall(text))


class GenerationError(Exception):
    """A safe, user-visible failure with a stable machine-readable code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _school_events(config, payload, token, timeout, hint):
    """One safe connect retry and one explicit login renewal, never replay output."""
    connected_retry = renewed = emitted = False
    model = payload["aiType"]
    for attempt in range(1, 4):
        if is_cancelled():
            return
        remaining = time_left()
        if remaining <= 2:
            raise GenerationError("deadline_exceeded", "Request deadline reached before submission")
        connect = min(10 if current_lane() == "translation" else 15, remaining / 3)
        read = min(timeout, remaining - connect)
        mark("submitted", attempts=attempt)
        try:
            response = requests.post(
                GENAI_URL, headers=build_genai_headers(token), json=payload,
                stream=True, timeout=(connect, read), allow_redirects=False,
            )
        except requests.exceptions.ConnectTimeout as exc:
            if not connected_retry:
                connected_retry = True
                time.sleep(2)
                continue
            raise GenerationError("connect_timeout", "School GenAI connection timed out") from exc
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if isinstance(exc, requests.exceptions.Timeout) or "read timed out" in str(exc).lower():
                raise GenerationError("headers_timeout",
                    f"School GenAI did not start responding for {model} within {read:g}s (read timed out).{hint}") from exc
            raise GenerationError("connection_interrupted",
                                  "School connection interrupted before headers. Delivery unknown.") from exc

        mark("headers", http=response.status_code)
        refresh = response.status_code == 401
        if response.status_code != 200:
            response.close()
            if response.status_code == 429:
                raise GenerationError("rate_limited", "Upstream rate limit exceeded")
            if not refresh:
                raise GenerationError("upstream_error", f"Upstream API error: {response.status_code}")
        else:
            with closing(iter_genai_events(response, idle_timeout_seconds=read)) as events:
                for event in events:
                    if is_cancelled():
                        return
                    if time_left() <= 0:
                        raise GenerationError("deadline_exceeded", "School generation deadline exceeded")
                    code = event.get("code")
                    if event.get("success") is False or code in (400, 401, 403, 404, 429, 500):
                        msg = str(event.get("errMsg") or event.get("message") or "")
                        if code == 401 or _is_token_expired_error(msg):
                            refresh = True
                            break
                        if code == 429:
                            raise GenerationError("rate_limited", "Upstream rate limit exceeded")
                        if "额度" in msg:
                            raise GenerationError("quota_unavailable", "School quota unavailable")
                        raise GenerationError("upstream_error", "School request rejected")
                    choice = (event.get("choices") or [{}])[0]
                    reason = choice.get("finish_reason")
                    if reason is not None and reason != "stop":
                        reason = reason if reason in ("length", "content_filter", "error") else "unsupported"
                        raise GenerationError("incomplete_output",
                                              f"School generation incomplete ({reason}). No tools released.")
                    content, reasoning = extract_content_from_genai(event)
                    if content or reasoning:
                        if not emitted:
                            mark("first_output")
                        emitted = True
                    yield content, reasoning, event.get("usage")
            if not refresh:
                return
        if renewed or emitted or is_cancelled():
            break
        mark("renewing")
        token = config.token_manager.force_refresh(token)
        if not token:
            break
        renewed = True
    raise GenerationError("login_failed", "Upstream authentication failed")


def _payload(messages, model, max_tokens, config, thinking, group, token):
    history, current = split_current_turn(messages)
    payload = {
        "chatInfo": current, "messages": history, "type": "3", "stream": True,
        "chatGroupId": group, "aiType": model, "aiSecType": "1",
        "promptTokens": max(1, len(current) // 4),
        "rootAiType": model_registry.get_root_ai_type(model, token, _config=config),
        "maxToken": max_tokens or 30000,
    }
    payload.update(genai_thinking_options(model, token, config, thinking))
    return payload


def _tool_output(text, allowed, check_calls):
    """Parse only after the complete answer has arrived. Never process reasoning as actions."""
    try:
        calls, remaining = extract_tool_calls(text, allowed_tool_names=allowed)
        if check_calls:
            check_calls(calls or [])
    except (ToolProtocolError, ValueError, TypeError, KeyError) as exc:
        raise GenerationError("invalid_tool_output", "Invalid or incomplete tool batch. No calls released.") from exc
    if not calls and text.lstrip().startswith(("<tool>", "<tool_call", "<function_call")):
        raise GenerationError("invalid_tool_output", "Incomplete tool request. No calls released.")
    return calls or [], (remaining or "").strip() if calls else text


def completion_chunks(messages, model, max_tokens, config, allowed_tool_names=None,
                      thinking=None, chat_group_id=None, check_calls=None):
    """Emit Python objects once. Only the HTTP boundary serializes these to SSE."""
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    group = chat_group_id or new_chat_group_id()
    content_parts, reasoning_parts = [], []
    reported = None

    def chunk(delta, finish=None, **extra):
        return {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}

    try:
        token = config.token_manager.get_token()
        payload = _payload(messages, model, max_tokens, config, thinking, group, token)
        normalized = payload["messages"] + [{"role": "user", "content": payload["chatInfo"]}]
        hint = " Run /compact in this conversation before continuing." if check_context_size(normalized) else ""
        enabled = payload.get("thinking")
        timeout = _THINKING_READ_TIMEOUT if enabled is True else _STANDARD_READ_TIMEOUT
        mark(model=model, thinking=enabled, session=session_hash(group))
        logger.info("school model=%s thinking=%s group_hash=%s read_timeout_s=%d",
                    model, enabled, session_hash(group), timeout)
        with closing(_school_events(config, payload, token, timeout, hint)) as events:
            for content, reasoning, usage in events:
                if isinstance(usage, dict):
                    reported = usage
                delta = {}
                if reasoning:
                    reasoning_parts.append(reasoning)
                    delta["reasoning_content"] = reasoning
                if content:
                    if not content_parts:
                        mark("first_text")
                    content_parts.append(content)
                    if not allowed_tool_names:
                        delta["content"] = content
                if delta:
                    yield chunk(delta)
        if is_cancelled():
            return
        text = "".join(content_parts)
        if not text.strip():
            phase = "reasoning_only" if reasoning_parts else "empty_response"
            raise GenerationError(phase, f"School model returned an empty response ({phase}). No automatic replay.")

        calls = []
        if allowed_tool_names:
            calls, prose = _tool_output(text, allowed_tool_names, check_calls)
            if prose:
                yield chunk({"role": "assistant", "content": prose})
            elif calls:
                yield chunk({"role": "assistant"})
            for index, call in enumerate(calls):
                yield chunk({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                             "function": call["function"]}]})

        usage, source = make_usage(normalized, text, "".join(reasoning_parts), reported)
        mark("generated", tool_count=len(calls), input_tokens=usage["prompt_tokens"],
             output_tokens=usage["completion_tokens"])
        record_usage(config, model, usage, source, group, current_lane(), enabled)
        yield chunk({}, "tool_calls" if calls else "stop", usage=usage, schoolapi_usage=source)
        return
    except GenerationError as error:
        failure = error
    except UpstreamIdleTimeout:
        if content_parts or reasoning_parts:
            failure = GenerationError("stream_timeout",
                f"School GenAI stopped sending output for {model} within {timeout}s (read timed out).{hint}")
        else:
            failure = GenerationError("first_output_timeout",
                f"School GenAI opened the stream but did not start generating for {model} within {timeout}s (read timed out).{hint}")
    except (LoginError, TokenExpiredError):
        failure = GenerationError("login_failed", "School login needs renewal. Run relogin.bat.")
    except CatalogUnavailable:
        failure = GenerationError("catalog_unavailable", "School model catalog unavailable.")
    except Exception as error:
        logger.error("School stream failed: %s", type(error).__name__)
        failure = GenerationError("stream_interrupted", "School stream interrupted. No automatic replay.")

    mark(result=failure.code)
    logger.warning("school request failed model=%s code=%s", model, failure.code)
    yield chunk({"content": f"[Error] {failure}"}, "error", error={"code": failure.code, "message": str(failure)})


def as_sse(chunks):
    with closing(chunks):
        for data in chunks:
            yield "data: " + json.dumps(data) + "\n\n"
        yield "data: [DONE]\n\n"


def stream_genai_response(chat_info, messages, model, max_tokens, config, thinking=None, chat_group_id=None):
    return as_sse(completion_chunks(messages, model, max_tokens, config, thinking=thinking, chat_group_id=chat_group_id))


def stream_genai_response_with_tools(chat_info, messages, model, max_tokens, config, allowed_tool_names=None,
                                     thinking=None, chat_group_id=None, check_calls=None):
    return as_sse(completion_chunks(messages, model, max_tokens, config, allowed_tool_names,
                                    thinking, chat_group_id, check_calls))
