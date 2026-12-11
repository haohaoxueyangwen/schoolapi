import json
import logging
import time
import uuid
from datetime import datetime

from flask import Blueprint, current_app, request, jsonify, stream_with_context, Response

from errors import openai_error
from tools.prompts import inject_tool_prompt
from tools.parsing import extract_tool_calls
from provider.genai import (
    convert_messages_to_genai_format,
    estimate_text_tokens,
    stream_genai_response,
    stream_genai_response_with_tools,
)
from provider.streaming import stream_with_keepalive
from config import request_thinking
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

        if not req_data or 'messages' not in req_data:
            return openai_error("Missing 'messages' field in request body")

        messages = req_data.get('messages', [])
        model = req_data.get('model', 'gpt-3.5-turbo')
        stream = req_data.get('stream', False)
        max_tokens = req_data.get('max_tokens') or req_data.get('max_completion_tokens') or 30000
        tools = req_data.get('tools', None)
        tool_choice = req_data.get('tool_choice', None)
        thinking = request_thinking(req_data, config)
        translation = request.path.startswith('/translation/')
        options = {"thinking": thinking}
        if translation:
            if tools:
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

        has_tools = bool(tools) and tool_choice != "none"
        allowed_tool_names = {
            tool["function"]["name"]
            for tool in (tools or [])
            if tool.get("type") == "function" and tool.get("function", {}).get("name")
        }

        logger.info("[%s] model=%s stream=%s tools=%s messages=%d",
                     request_id, model, stream, bool(has_tools), len(messages))

        if has_tools:
            messages = inject_tool_prompt(messages, tools, tool_choice)

        chat_info = convert_messages_to_genai_format(messages)

        if not chat_info:
            return openai_error("No user message found in 'messages'")
        try:
            split_current_turn(messages)
        except ValueError as error:
            return openai_error(str(error))

        def factory(current_messages):
            return stream_genai_response_with_tools(
                chat_info, current_messages, model, max_tokens, config, allowed_tool_names, **options
            )

        if stream:
            if has_tools:
                gen = factory(messages)
            else:
                gen = stream_genai_response(
                    chat_info, messages, model, max_tokens, config, **options
                )
            return Response(
                stream_with_context(stream_with_keepalive(gen, config, ": ping\n\n")),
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
            complete_content = ""
            complete_reasoning = ""
            complete_calls = []
            usage = None
            usage_source = None
            gen = (factory(messages) if has_tools else
                   stream_genai_response(chat_info, messages, model, max_tokens, config, **options))
            for line in stream_with_keepalive(gen, config, ": ping\n\n"):
                if line.startswith('data: '):
                    data_str = line[6:].split("\n\n", 1)[0].strip()
                    if data_str == '[DONE]':
                        continue
                    try:
                        data = json.loads(data_str)
                        if isinstance(data.get("usage"), dict):
                            usage = data["usage"]
                            usage_source = data.get("schoolapi_usage")
                        if 'choices' in data and data['choices']:
                            if data['choices'][0].get('finish_reason') == 'error':
                                return openai_error("Upstream request failed", error_type="api_error", status=502)
                            delta = data['choices'][0].get('delta', {})
                            content = delta.get('content', '')
                            if content:
                                complete_content += content
                            complete_reasoning += delta.get("reasoning_content") or ""
                            complete_calls.extend(delta.get('tool_calls', []))
                    except json.JSONDecodeError:
                        pass

            completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"

            if has_tools:
                tool_calls = [{key: value for key, value in call.items() if key != "index"}
                              for call in complete_calls] or None
                remaining_text = complete_content or None
            else:
                tool_calls, remaining_text = None, complete_content

            if tool_calls:
                message_obj = {
                    "role": "assistant",
                    "content": remaining_text,
                    "tool_calls": tool_calls
                }
                finish_reason = "tool_calls"
            else:
                message_obj = {
                    "role": "assistant",
                    "content": complete_content
                }
                finish_reason = "stop"

            if complete_reasoning:
                message_obj["reasoning_content"] = complete_reasoning

            response = {
                "id": completion_id,
                "object": "chat.completion",
                "created": int(datetime.now().timestamp()),
                "model": model,
                "choices": [{
                    "index": 0,
                    "message": message_obj,
                    "finish_reason": finish_reason
                }],
                "usage": usage or {
                    "prompt_tokens": 0,
                    "completion_tokens": estimate_text_tokens(complete_content),
                    "total_tokens": estimate_text_tokens(complete_content)
                },
                "schoolapi_usage": usage_source,
            }
            result = jsonify(response)
            if options.get('chat_group_id'):
                result.headers['X-SchoolAPI-Chat-Group'] = options['chat_group_id']
            return result

    except Exception as e:
        logger.exception("[%s] Unhandled error", request_id)
        return openai_error(
            str(e),
            error_type="server_error",
            code="internal_error",
            status=500
        )
    finally:
        elapsed = time.monotonic() - start_time
        logger.info("[%s] completed in %.2fs", request_id, elapsed)
