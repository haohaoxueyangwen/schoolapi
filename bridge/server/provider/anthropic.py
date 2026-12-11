import json
import logging
import ast
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple

import requests

from config import GENAI_URL, build_genai_headers, model_registry, genai_thinking_options
from context_compress import check_context_size
from genai_types import new_chat_group_id
from tools.parsing import extract_tool_calls, _tag_prefix_len
from tools.prompts import inject_tool_prompt
from provider.streaming import iter_genai_lines, UpstreamIdleTimeout
from provider.usage import make_usage, record_usage
from provider.web_payload import split_current_turn

GENAI_MODEL_FILE = Path.home() / ".claude" / "genai-model.txt"
ANTHROPIC_MODEL_PREFIXES = ("claude-", "anthropic-")

# Token expiration keywords from GenAI backend business errors
_TOKEN_EXPIRED_KEYWORDS = ("Token失效", "token失效", "token expired", "请重新登录", "未登录")


def _is_token_expired_error(err_msg: str) -> bool:
    """Check if an error message indicates token expiration."""
    return any(kw in err_msg for kw in _TOKEN_EXPIRED_KEYWORDS)


def _resolve_model(requested_model: str, token: str = "", config: Any = None) -> str:
    """Map Anthropic model names to the real GenAI model from genai-model.txt.

    Three-way resolution:
    1. Anthropic-prefixed (claude-*, anthropic-*) → map to genai-model.txt
    2. Known GenAI model (verified against GenAI model list) → pass through
    3. Unknown / unrecognized → fall back to genai-model.txt
    """
    # Anthropic model names → always map to genai-model.txt
    if requested_model.startswith(ANTHROPIC_MODEL_PREFIXES):
        try:
            real = GENAI_MODEL_FILE.read_text().strip()
            if real:
                return real
        except FileNotFoundError:
            pass
        return "deepseek-chat"

    # Known GenAI model → pass through unchanged
    if token:
        try:
            valid_models = model_registry.get_models(token, _config=config)
            if requested_model in valid_models:
                return requested_model
        except Exception:
            pass

    # Unknown model (e.g. stale deepseek-v4-pro from a previous profile) →
    # fall back to genai-model.txt
    try:
        real = GENAI_MODEL_FILE.read_text().strip()
        if real:
            return real
    except FileNotFoundError:
        pass
    return "deepseek-chat"

logger = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"
BARE_TOOL_CALL_RE = re.compile(r'\{\s*"name"\s*:\s*"')

DSML_OPEN_RE = r"<\s*[|｜]DSML[|｜](?:tool_calls|invoke|parameter)\b"
DSML_CLOSE_RE = r"</\s*[|｜]DSML[|｜](?:tool_calls|invoke|parameter)\s*>"
THINK_OPEN_PREFIX = "<think"
THINK_CLOSE = "</think>"


def anthropic_content_to_text(content: Any) -> str:
    """Convert Anthropic content format to plain text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)

    text_parts: List[str] = []
    for part in content:
        if isinstance(part, str):
            text_parts.append(part)
            continue
        if not isinstance(part, dict):
            text_parts.append(str(part))
            continue
        part_type = part.get("type")
        if part_type == "text":
            text_parts.append(part.get("text", ""))
        elif part_type == "tool_use":
            text_parts.append(
                f"[tool_use name={part.get('name', '')} id={part.get('id', '')}] "
                f"{json.dumps(part.get('input', {}), ensure_ascii=False)}"
            )
        elif part_type == "tool_result":
            text_parts.append(f"[tool_result id={part.get('tool_use_id', '')}] {tool_result_content_to_text(part.get('content', ''))}")
        elif part_type == "image":
            text_parts.append("[image]")
        else:
            text_parts.append(json.dumps(part, ensure_ascii=False))
    return "\n".join(part for part in text_parts if part)


def json_dumps_compact(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def anthropic_allowed_tool_names(body: Dict[str, Any]) -> set[str]:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return set()
    return {
        tool["name"]
        for tool in tools
        if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"]
    }


def anthropic_tools_to_openai_tools(tools: Any) -> List[Dict[str, Any]]:
    converted: List[Dict[str, Any]] = []
    if not isinstance(tools, list):
        return converted

    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        converted.append({
            "type": "function",
            "function": {
                "name": tool.get("name"),
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return converted


def anthropic_tool_choice_to_openai(tool_choice: Any) -> Any:
    if not isinstance(tool_choice, dict):
        return None
    choice_type = tool_choice.get("type")
    if choice_type == "any":
        return "required"
    if choice_type == "tool" and tool_choice.get("name"):
        return {"type": "function", "function": {"name": tool_choice["name"]}}
    if choice_type == "none":
        return "none"
    return None


def tool_result_content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return anthropic_content_to_text(content)
    if content is None:
        return ""
    return str(content)


def escape_tool_result_attr(value: Any) -> str:
    return str(value or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def anthropic_tool_results_visible_text(tool_results: List[Dict[str, Any]]) -> str:
    blocks: List[Dict[str, Any]] = []
    for result in tool_results:
        content = tool_result_content_to_text(result.get("content", ""))
        blocks.append({"id": result.get("tool_use_id", ""), "output": content,
                       "error": bool(result.get("is_error"))})
    return json.dumps({"operation_results": blocks}, ensure_ascii=False) if blocks else ""


def split_anthropic_content(content: Any) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    text_parts: List[str] = []
    tool_uses: List[Dict[str, Any]] = []
    tool_results: List[Dict[str, Any]] = []
    if isinstance(content, str):
        return content, tool_uses, tool_results
    if not isinstance(content, list):
        return ("" if content is None else str(content)), tool_uses, tool_results

    for part in content:
        if isinstance(part, str):
            text_parts.append(part)
            continue
        if not isinstance(part, dict):
            text_parts.append(str(part))
            continue
        part_type = part.get("type")
        if part_type == "text":
            text_parts.append(part.get("text", ""))
        elif part_type == "tool_use":
            tool_uses.append(part)
        elif part_type == "tool_result":
            tool_results.append(part)
        elif part_type == "image":
            text_parts.append("[image]")
        else:
            text_parts.append(json.dumps(part, ensure_ascii=False))

    return "\n".join(part for part in text_parts if part), tool_uses, tool_results


def anthropic_message_to_genai_messages(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    role = message.get("role", "user")
    if role not in ("user", "assistant", "system"):
        role = "user"

    text, tool_uses, tool_results = split_anthropic_content(message.get("content", ""))
    if tool_results:
        visible_text = anthropic_tool_results_visible_text(tool_results)
        if text:
            visible_text = f"{visible_text}\n\n{text}" if visible_text else text
        return [{"role": "user", "content": visible_text}]

    if role == "assistant" and tool_uses:
        content = text or ""
        for tool_use in tool_uses:
            call_obj = {
                "id": tool_use.get("id", ""),
                "name": tool_use.get("name", ""),
                "arguments": tool_use.get("input", {}),
            }
            content += "\n" + json.dumps(call_obj, ensure_ascii=False)
        return [{"role": "assistant", "content": content.strip()}]

    return [{"role": role, "content": text}]


def anthropic_messages_to_genai_format(body: Dict[str, Any], token: str, config: Any = None) -> Tuple[str, List[Dict[str, Any]], str]:
    """Convert Anthropic Messages API format to GenAI format.

    Returns:
        Tuple of (system_prompt, messages, model)
    """
    model = _resolve_model(body.get("model", "GPT-5.5"), token, config=config)
    # Extract system prompt
    system_texts: List[str] = []
    system = body.get("system")
    if isinstance(system, str) and system.strip():
        system_texts.append(system)
    elif isinstance(system, list):
        for item in system:
            if isinstance(item, dict) and item.get("type") == "text":
                system_texts.append(item.get("text", ""))
            elif isinstance(item, str):
                system_texts.append(item)

    system_prompt = "\n\n".join(system_texts)

    # Convert messages
    messages: List[Dict[str, Any]] = []
    for message in body.get("messages", []):
        if not isinstance(message, dict):
            continue
        messages.extend(anthropic_message_to_genai_messages(message))

    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})

    openai_tools = anthropic_tools_to_openai_tools(body.get("tools"))
    tool_choice = anthropic_tool_choice_to_openai(body.get("tool_choice"))
    if openai_tools and tool_choice != "none":
        messages = inject_tool_prompt(messages, openai_tools, tool_choice)

    return system_prompt, messages, model


def extract_content_from_genai(response_data: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extract content and reasoning from GenAI response."""
    try:
        if "choices" in response_data and len(response_data["choices"]) > 0:
            delta = response_data["choices"][0].get("delta", {})
            content = delta.get("content") or None
            reasoning = delta.get("reasoning_content") or delta.get("reasoning") or None
            return content, reasoning
    except (KeyError, IndexError, TypeError):
        pass
    return None, None


def filter_thinking_and_dsml(text: str) -> str:
    """Filter out <think>...</think> and DSML tool tags."""
    # Remove thinking tags
    text = re.sub(r"<think\b[^>]*>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)

    # Remove DSML tags
    text = re.sub(DSML_OPEN_RE, "", text, flags=re.IGNORECASE)
    text = re.sub(DSML_CLOSE_RE, "", text, flags=re.IGNORECASE)

    return text


def partial_marker_start(text: str, position: int, marker: str) -> int:
    marker = marker.lower()
    for index in range(len(text) - 1, position - 1, -1):
        suffix = text[index:].lower()
        if marker.startswith(suffix) and suffix != marker:
            return index
    return -1


def filter_thinking_text_delta(text: str, state: Dict[str, Any]) -> str:
    """Filter thinking markup even when <think> spans multiple stream chunks."""
    pending = state.pop("pending_think_open", "")
    if pending:
        text = pending + text

    output: List[str] = []
    position = 0
    while position < len(text):
        lower = text.lower()
        if state.get("in_thinking"):
            close_index = lower.find(THINK_CLOSE, position)
            if close_index < 0:
                return "".join(output)
            position = close_index + len(THINK_CLOSE)
            state["in_thinking"] = False
            continue

        open_index = lower.find(THINK_OPEN_PREFIX, position)
        stray_close_index = lower.find(THINK_CLOSE, position)
        if stray_close_index >= 0 and (open_index < 0 or stray_close_index < open_index):
            output.append(text[position:stray_close_index])
            position = stray_close_index + len(THINK_CLOSE)
            continue

        if open_index < 0:
            partial_open = partial_marker_start(text, position, THINK_OPEN_PREFIX)
            if partial_open >= 0:
                output.append(text[position:partial_open])
                state["pending_think_open"] = text[partial_open:]
            else:
                output.append(text[position:])
            break

        output.append(text[position:open_index])
        tag_end = text.find(">", open_index)
        if tag_end < 0:
            state["in_thinking"] = True
            break
        position = tag_end + 1
        state["in_thinking"] = True

    return filter_thinking_and_dsml("".join(output))


def strip_thinking_markup(text: str) -> str:
    cleaned = re.sub(r"<think\b[^>]*>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"^\s*</think>\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*<think\b[^>]*>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned.strip()


def strip_markdown_json_fence(text: str) -> str:
    stripped = text.strip()
    match = re.fullmatch(r"```(?:json|JSON)?\s*(.*?)\s*```", stripped, flags=re.DOTALL)
    return match.group(1).strip() if match else stripped


def extract_balanced_json(text: str) -> Optional[str]:
    starts = [index for index in (text.find("{"), text.find("[")) if index >= 0]
    if not starts:
        return None
    start = min(starts)
    stack: List[str] = []
    in_string = False
    escape = False
    quote = ""
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                in_string = False
            continue
        if char in ("'", '"'):
            in_string = True
            quote = char
            continue
        if char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]":
            if not stack or char != stack[-1]:
                return None
            stack.pop()
            if not stack:
                return text[start:index + 1]
    return None


def quote_unquoted_json_keys(text: str) -> str:
    return re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_-]*)(\s*:)', r'\1"\2"\3', text)


def parse_json_like_object(arguments: str) -> Optional[Any]:
    candidates = []
    cleaned = strip_markdown_json_fence(strip_thinking_markup(arguments))
    if cleaned:
        candidates.append(cleaned)
    balanced = extract_balanced_json(cleaned or arguments)
    if balanced and balanced not in candidates:
        candidates.append(balanced)

    for candidate in candidates:
        for value in (candidate, quote_unquoted_json_keys(candidate)):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                pass
            try:
                return ast.literal_eval(value)
            except (SyntaxError, ValueError):
                pass
    return None


def parse_tool_arguments(arguments: Any) -> Dict[str, Any]:
    if isinstance(arguments, dict):
        if set(arguments) == {"arguments"}:
            nested_value = arguments.get("arguments")
            if isinstance(nested_value, dict):
                return parse_tool_arguments(nested_value)
            if isinstance(nested_value, str):
                return parse_tool_arguments(nested_value)
        return arguments
    if not isinstance(arguments, str) or not arguments.strip():
        return {}
    parsed = parse_json_like_object(arguments)
    if parsed is None:
        return {"arguments": arguments}
    if isinstance(parsed, str):
        nested = parse_tool_arguments(parsed)
        return nested if nested else {"arguments": parsed}
    if isinstance(parsed, dict):
        return parse_tool_arguments(parsed)
    return {"arguments": parsed}


def tool_arguments_json(arguments: Any) -> str:
    return json_dumps_compact(parse_tool_arguments(arguments))


def normalize_tool_input(tool_name: str, arguments: Any) -> Dict[str, Any]:
    parsed = parse_tool_arguments(arguments)
    aliases = {
        "Grep": {
            "cpattern": "pattern",
            "regex": "pattern",
            "file_path": "path",
            "filePath": "path",
        },
        "Glob": {
            "glob": "pattern",
            "file_path": "path",
            "filePath": "path",
        },
        "Read": {
            "path": "file_path",
            "filePath": "file_path",
        },
    }
    for alias, canonical in aliases.get(tool_name, {}).items():
        if canonical not in parsed and alias in parsed:
            parsed[canonical] = parsed.pop(alias)

    if tool_name == "Bash" and "command" not in parsed:
        value = parsed.get("arguments")
        if isinstance(value, str) and value:
            return {"command": value}
        if isinstance(value, dict):
            nested = normalize_tool_input(tool_name, value)
            if nested.get("command"):
                return nested
    return parsed


def tool_input_json(tool_name: str, arguments: Any) -> str:
    return json_dumps_compact(normalize_tool_input(tool_name, arguments))


def stream_genai_as_anthropic(
    messages: List[Dict[str, Any]],
    model: str,
    max_tokens: int,
    token: str,
    config: Any,
    allowed_tool_names: Optional[set[str]] = None,
    original_model: str = "",
    thinking: Optional[bool] = None,
) -> Generator[str, None, None]:
    """Stream GenAI response in Anthropic Messages API format.

    model: resolved model name for GenAI backend (aiType)
    original_model: model name to report back to Claude Code (preserves user-facing display)
    """
    started_at = time.monotonic()
    first_token_at = None
    content_parts: List[str] = []
    message_id = f"msg_{uuid.uuid4().hex[:24]}"
    created = int(datetime.now().timestamp())

    headers = build_genai_headers(token)
    root_ai_type = model_registry.get_root_ai_type(model, token, _config=config)

    history, chat_info = split_current_turn(messages)
    prompt_tokens = max(1, len(chat_info) // 4)

    # Check if context is too large — remind user to /compact
    needs_compact = check_context_size(messages)
    estimated_usage, _ = make_usage(messages)
    reported_usage = None

    chat_group_id = new_chat_group_id()

    genai_data = {
        "chatInfo": chat_info or "hello",
        "messages": history,
        "type": "3",
        "stream": True,
        "chatGroupId": chat_group_id,
        "aiType": model,
        "aiSecType": "1",
        "promptTokens": prompt_tokens,
        "rootAiType": root_ai_type,
        "maxToken": max_tokens
    }
    genai_data.update(genai_thinking_options(model, token, config, thinking))
    logger.info("upstream options model=%s thinking=%s", model, genai_data.get("thinking", "school-default"))

    logger.debug("=== GenAI Request (Anthropic mode) ===")
    logger.debug("Model: %s, rootAiType: %s", model, root_ai_type)

    def write_sse(event: str, data: Dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    # Use original model name for Claude Code display, resolved for backend
    display_model = original_model or model

    # Send message_start event
    yield write_sse("message_start", {
        "type": "message_start",
        "message": {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": display_model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": estimated_usage["prompt_tokens"], "output_tokens": 0},
        },
    })

    text_block_started = False
    text_block_stopped = False
    delta_count = 0
    buffer = ""
    tool_buffer = ""
    tool_detected = False
    thinking_state: Dict[str, Any] = {"in_thinking": False}
    reasoning_parts: List[str] = []

    compact_reminder_shown = False

    def emit_text(text: str) -> Generator[str, None, None]:
        nonlocal first_token_at, text_block_started, delta_count, compact_reminder_shown
        if not text:
            return
        if first_token_at is None:
            first_token_at = time.monotonic()
        if not text_block_started:
            yield write_sse("content_block_start", {
                "type": "content_block_start",
                "index": 1 if reasoning_parts else 0,
                "content_block": {"type": "text", "text": ""},
            })
            text_block_started = True
        if needs_compact and not compact_reminder_shown:
            compact_reminder_shown = True
            reminder = "⚠️ 上下文已超过400k字符，建议输入 /compact 压缩对话以避免超时。\n\n"
            content_parts.append(reminder)
            yield write_sse("content_block_delta", {
                "type": "content_block_delta",
                "index": 1 if reasoning_parts else 0,
                "delta": {"type": "text_delta", "text": reminder},
            })
        content_parts.append(text)
        delta_count += 1
        yield write_sse("content_block_delta", {
            "type": "content_block_delta",
            "index": 1 if reasoning_parts else 0,
            "delta": {"type": "text_delta", "text": text},
        })

    def close_text_block() -> Generator[str, None, None]:
        nonlocal text_block_stopped
        if text_block_started and not text_block_stopped:
            yield write_sse("content_block_stop", {"type": "content_block_stop", "index": 1 if reasoning_parts else 0})
            text_block_stopped = True

    try:
        max_retries = 3
        retry_delay = 2.0

        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                logger.info("Retry attempt %d/%d for model=%s", attempt, max_retries, model)
                time.sleep(retry_delay)
                token = config.token_manager.get_token()
                headers = build_genai_headers(token)
                reasoning_parts.clear()
                reported_usage = None

            try:
                response = requests.post(
                    GENAI_URL,
                    headers=headers,
                    json=genai_data,
                    stream=True,
                    timeout=(15, 60)
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as net_err:
                logger.warning("Network error (attempt %d): %s", attempt, net_err)
                if attempt < max_retries and not isinstance(net_err, requests.exceptions.Timeout):
                    continue
                yield write_sse("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"Network error: {net_err}"},
                })
                return

            if response.status_code == 401:
                new_token = config.token_manager.force_refresh(token)
                if new_token:
                    logger.info("Token refreshed after 401")
                    token = new_token
                    headers = build_genai_headers(new_token)
                    response = requests.post(
                        GENAI_URL, headers=headers, json=genai_data,
                        stream=True, timeout=(15, 60)
                    )

            if response.status_code != 200:
                err_text = response.text[:300]
                is_quota = '额度' in err_text or 'quota' in err_text.lower()
                logger.warning("GenAI API error %d (attempt %d): %s", response.status_code, attempt, err_text)
                if is_quota and attempt < max_retries:
                    continue
                yield write_sse("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"Upstream API error: {response.status_code}"},
                })
                return

            # 流式读取 — 成功拿到 200，开始解析
            finished = False
            got_content = False
            quota_error_in_stream = False

            stream_error = None
            try:
                for line in iter_genai_lines(response):
                    if line is None:
                        break
                    if finished:
                        break

                    if line:
                        try:
                            line_str = line.decode('utf-8') if isinstance(line, bytes) else line

                            if line_str.startswith('data:'):
                                line_str = line_str[5:].strip()

                            if line_str:
                                genai_json = json.loads(line_str)
                                if isinstance(genai_json.get("usage"), dict):
                                    reported_usage = genai_json["usage"]

                                if isinstance(genai_json, dict) and genai_json.get("success") is False:
                                    err_msg = genai_json.get("message", "Unknown upstream error")
                                    if '额度' in err_msg:
                                        quota_error_in_stream = True
                                        break
                                    if _is_token_expired_error(err_msg) and attempt < max_retries:
                                        logger.warning("Token expired in stream, will refresh and retry (attempt %d)", attempt)
                                        config.token_manager.force_refresh(token)
                                        quota_error_in_stream = True  # reuse retry path
                                        break
                                    logger.warning("GenAI business error: %s", err_msg)
                                    yield write_sse("error", {
                                        "type": "error",
                                        "error": {"type": "api_error", "message": f"Upstream error: {err_msg}"},
                                    })
                                    return

                                if isinstance(genai_json, dict) and genai_json.get("code") in (500, 400, 403, 404):
                                    err_msg = genai_json.get("errMsg") or genai_json.get("message") or "Unknown upstream error"
                                    if '额度' in err_msg:
                                        quota_error_in_stream = True
                                        break
                                    if _is_token_expired_error(err_msg) and attempt < max_retries:
                                        logger.warning("Token expired (code=%s), will refresh and retry (attempt %d)",
                                                       genai_json.get("code"), attempt)
                                        config.token_manager.force_refresh(token)
                                        quota_error_in_stream = True  # reuse retry path
                                        break
                                    logger.warning("GenAI error (code=%s): %s", genai_json.get("code"), err_msg)
                                    yield write_sse("error", {
                                        "type": "error",
                                        "error": {"type": "api_error", "message": f"Upstream error: {err_msg}"},
                                    })
                                    return

                                if "choices" in genai_json and len(genai_json["choices"]) > 0:
                                    choice = genai_json["choices"][0]
                                    if choice.get("finish_reason") is not None:
                                        finished = True
                                        if choice["finish_reason"] in ("length", "content_filter"):
                                            yield write_sse("error", {
                                                "type": "error",
                                                "error": {"type": "api_error", "message": "Upstream response was truncated or filtered"},
                                            })
                                            return

                                content, _reasoning = extract_content_from_genai(genai_json)
                                if _reasoning:
                                    reasoning_parts.append(_reasoning)

                                if content:
                                    content = filter_thinking_text_delta(content, thinking_state)

                                if content:
                                    got_content = True
                                    if allowed_tool_names or reasoning_parts or genai_data.get("thinking"):
                                        tool_detected = True
                                        tool_buffer += content
                                        continue
                                    if tool_detected:
                                        tool_buffer += content
                                        continue

                                    buffer += content
                                    tag_pos = buffer.find("<tool_call")
                                    if tag_pos >= 0:
                                        pre_text = buffer[:tag_pos]
                                        yield from emit_text(pre_text)
                                        tool_detected = True
                                        tool_buffer = buffer[tag_pos:]
                                        buffer = ""
                                        continue

                                    bare_tool_match = BARE_TOOL_CALL_RE.search(buffer) if allowed_tool_names else None
                                    if bare_tool_match:
                                        pre_text = buffer[:bare_tool_match.start()]
                                        yield from emit_text(pre_text)
                                        tool_detected = True
                                        tool_buffer = buffer[bare_tool_match.start():]
                                        buffer = ""
                                        continue

                                    if allowed_tool_names and not text_block_started and buffer.lstrip().startswith("{"):
                                        tool_detected = True
                                        tool_buffer = buffer
                                        buffer = ""
                                        continue

                                    prefix_len = _tag_prefix_len(buffer, "<tool_call")
                                    if prefix_len > 0:
                                        safe_text = buffer[:-prefix_len]
                                        yield from emit_text(safe_text)
                                        buffer = buffer[-prefix_len:]
                                    else:
                                        yield from emit_text(buffer)
                                        buffer = ""

                        except json.JSONDecodeError:
                            pass
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                stream_error = e

            # Handle stream error during iteration
            if stream_error:
                if not got_content and attempt < max_retries and not isinstance(stream_error, UpstreamIdleTimeout):
                    logger.info("Stream error before content, retrying (attempt %d): %s", attempt, stream_error)
                    continue
                else:
                    yield write_sse("error", {
                        "type": "error",
                        "error": {"type": "api_error", "message": f"Stream error: {stream_error}"},
                    })
                    return

            # 判断是否需要重试（额度错误或空响应）
            if quota_error_in_stream and attempt < max_retries:
                logger.info("Quota error in stream, retrying (attempt %d)", attempt)
                continue
            if not got_content:
                if attempt < max_retries:
                    logger.info("Empty response from upstream, retrying (attempt %d)", attempt)
                    continue
                yield write_sse("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": "School model returned an empty response after 3 attempts; try another model"},
                })
                return

            # 成功或最终失败，跳出重试循环
            break

        if reasoning_parts:
            yield write_sse("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            })
            yield write_sse("content_block_delta", {
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "".join(reasoning_parts)},
            })
            yield write_sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        logger.info("upstream reasoning model=%s chars=%d", model, sum(map(len, reasoning_parts)))

        stop_reason = "end_turn"
        if tool_detected:
            tool_buffer += buffer
            buffer = ""
            tool_calls, remaining = extract_tool_calls(
                tool_buffer,
                allowed_tool_names=allowed_tool_names,
            )
            if tool_calls:
                if remaining:
                    yield from emit_text(remaining)
                yield from close_text_block()

                next_index = (1 if reasoning_parts else 0) + (1 if text_block_started else 0)
                for offset, tool_call in enumerate(tool_calls):
                    function = tool_call.get("function", {})
                    block_index = next_index + offset
                    tool_id = tool_call.get("id") or f"toolu_genai_{uuid.uuid4().hex[:24]}"
                    tool_name = function.get("name") or "tool"
                    arguments = function.get("arguments", "{}")
                    yield write_sse("content_block_start", {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {
                            "type": "tool_use",
                            "id": tool_id,
                            "name": tool_name,
                            "input": {},
                        },
                    })
                    yield write_sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": block_index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": tool_input_json(tool_name, arguments),
                        },
                    })
                    yield write_sse("content_block_stop", {
                        "type": "content_block_stop",
                        "index": block_index,
                    })
                stop_reason = "tool_use"
            else:
                yield from emit_text(tool_buffer)
        else:
            yield from emit_text(buffer)

        yield from close_text_block()

        # Calculate output tokens
        output_text = "".join(content_parts)
        usage, usage_source = make_usage(messages, tool_buffer if tool_detected else output_text,
                                        "".join(reasoning_parts), reported_usage)
        output_tokens = usage["completion_tokens"]
        record_usage(config, model, usage, usage_source)

        # Send message_delta with stop_reason
        yield write_sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": usage["prompt_tokens"], "output_tokens": output_tokens},
            "schoolapi_usage": usage_source,
        })

        # Send message_stop
        yield write_sse("message_stop", {"type": "message_stop"})

        total_elapsed = time.monotonic() - started_at
        ttft_ms = (first_token_at - started_at) * 1000 if first_token_at else 0
        logger.info(
            "stream metrics model=%s output_chars=%d output_tokens=%d ttft_ms=%.0f total=%.2fs",
            model,
            len(output_text),
            output_tokens,
            ttft_ms,
            total_elapsed,
        )

    except Exception as e:
        logger.exception("Error in stream_genai_as_anthropic")
        yield write_sse("error", {
            "type": "error",
            "error": {"type": "api_error", "message": str(e)},
        })
