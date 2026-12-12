import logging
import time
import uuid

from flask import Blueprint, current_app, request, jsonify, stream_with_context, Response

from errors import openai_error
from tools.prompts import inject_tool_prompt
from provider.genai import as_sse, completion_chunks
from provider.streaming import stream_with_keepalive
from config import request_thinking, model_registry, CatalogUnavailable, LoginError, TokenExpiredError
from tools.validation import prepare_tools, validate_calls
from jsonschema import SchemaError
from genai_types import new_chat_group_id
from provider.web_payload import split_current_turn
from provider.conversations import client_session_key, school_chat_group

logger = logging.getLogger(__name__)

chat_bp = Blueprint('chat', __name__)


@chat_bp.route('/v1/chat/completions', methods=['POST'])
@chat_bp.route('/translation/v1/chat/completions', methods=['POST'])
def chat_completions():
    config = current_app.config["APP_CONFIG"]
    request_id = f"req_{uuid.uuid4().hex[:16]}"
    start_time = time.monotonic()

    try:
        req_data = request.get_json()

        if not isinstance(req_data, dict) or 'messages' not in req_data:
            return openai_error("Missing 'messages' field in request body")

        messages = req_data.get('messages', [])
        if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
            return openai_error("Expected a message array")
        model = req_data.get('model', 'deepseek-pro')
        stream = req_data.get('stream', False)
        max_tokens = req_data.get("max_tokens", req_data.get("max_completion_tokens", 30000))
        if type(stream) is not bool or type(max_tokens) is not int or max_tokens <= 0:
            return openai_error("Expected a boolean stream and a positive integer output limit")
        tools = req_data.get('tools', None)
        tool_choice = req_data.get('tool_choice', None)
        thinking = request_thinking(req_data, config)
        translation = request.path.startswith('/translation/')
        options = {"thinking": thinking}
        if translation:
            roles = [msg.get("role") for msg in messages]
            if roles not in (["user"], ["system", "user"]) or not all(
                    isinstance(msg.get("content"), str) and msg["content"].strip()
                    and not any(k in msg for k in ("tool_calls", "tool_call_id", "function_call")) for msg in messages):
                return openai_error("Translation accepts only one excerpt and an optional system prompt")
            if tools or tool_choice not in (None, "none", "auto"):
                return openai_error("Translation endpoint accepts text requests without tools")
            model = "deepseek-pro"
            options = {"thinking": False, "chat_group_id": new_chat_group_id("translation")}
        else:
            try:
                session_key = client_session_key(req_data, request.headers)
                if session_key is not None:
                    options["chat_group_id"] = school_chat_group(session_key)
            except ValueError as error:
                return openai_error(str(error))

        if not isinstance(model, str) or model not in model_registry.get_models(config.token_manager.get_token(), _config=config):
            return openai_error("Unknown school model. Use /v1/models.")
        try:
            if tools is not None and not isinstance(tools, list):
                raise ValueError("tools must be an array")
            definitions = []
            for item in tools or []:
                if item.get("type") != "function" or not isinstance(item.get("function"), dict):
                    raise ValueError("Expected a function tool")
                definitions.append({**item["function"], "type": "function"})
            selected = tool_choice if tool_choice is not None else "auto"
            if isinstance(selected, dict):
                selected = {"type": selected.get("type"), "name": selected.get("function", {}).get("name")}
            tools, validators, tool_choice, allowed_tool_names = prepare_tools({"tools": definitions, "tool_choice": selected})
            if type(req_data.get("parallel_tool_calls", True)) is not bool:
                raise ValueError("parallel_tool_calls must be boolean")
        except (ValueError, TypeError, AttributeError, SchemaError):
            return openai_error("Invalid function definitions or tool choice")
        has_tools = bool(allowed_tool_names)

        logger.info("[%s] model=%s stream=%s tools=%s messages=%d",
                     request_id, model, stream, bool(has_tools), len(messages))

        if has_tools:
            messages = inject_tool_prompt(messages, tools, tool_choice)

        try:
            split_current_turn(messages)
        except ValueError as error:
            return openai_error(str(error))

        chunks = completion_chunks(
            messages, model, max_tokens, config, allowed_tool_names,
            check_calls=lambda batch: validate_calls(batch, req_data, allowed_tool_names, validators, tool_choice),
            **options,
        )
        if stream:
            gen = as_sse(chunks)
            return Response(
                stream_with_context(stream_with_keepalive(gen, config, ": ping\n\n", translation=translation)),
                mimetype='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'Connection': 'keep-alive',
                    'Content-Type': 'text/event-stream; charset=utf-8',
                    'X-Accel-Buffering': 'no',
                    **({'X-SchoolAPI-Chat-Group': options['chat_group_id']} if options.get('chat_group_id') else {}),
                }
            )

        else:
            parts, thoughts, calls = [], [], []
            final = None
            for data in stream_with_keepalive(chunks, config, None, translation=translation, objects=True):
                if data is None:
                    continue
                choice = data["choices"][0]
                if choice["finish_reason"] == "error":
                    error = data["error"]
                    return openai_error(error["message"], error_type="api_error", code=error["code"], status=502)
                delta = choice["delta"]
                if delta.get("content"):
                    parts.append(delta["content"])
                if delta.get("reasoning_content"):
                    thoughts.append(delta["reasoning_content"])
                calls.extend({k: v for k, v in call.items() if k != "index"} for call in delta.get("tool_calls", []))
                if choice["finish_reason"]:
                    final = data
            if final is None:
                return openai_error("Upstream stream ended unexpectedly", error_type="api_error",
                                    code="stream_interrupted", status=502)
            message = {"role": "assistant", "content": "".join(parts) or None}
            if calls:
                message["tool_calls"] = calls
            if thoughts:
                message["reasoning_content"] = "".join(thoughts)
            response = {**final, "object": "chat.completion",
                        "choices": [{"index": 0, "message": message,
                                     "finish_reason": final["choices"][0]["finish_reason"]}]}
            result = jsonify(response)
            if options.get('chat_group_id'):
                result.headers['X-SchoolAPI-Chat-Group'] = options['chat_group_id']
            return result

    except (TokenExpiredError, CatalogUnavailable, LoginError):
        raise
    except Exception as e:
        logger.error("[%s] Unhandled error: %s", request_id, type(e).__name__)
        return openai_error(
            "Local gateway processing failed",
            error_type="server_error",
            code="internal_error",
            status=500
        )
    finally:
        elapsed = time.monotonic() - start_time
        logger.info("[%s] completed in %.2fs", request_id, elapsed)
