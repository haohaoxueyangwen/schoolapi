import json
import logging
import time
import uuid

from flask import Blueprint, current_app, request, jsonify, stream_with_context, Response

from provider.anthropic import (
    anthropic_allowed_tool_names,
    anthropic_messages_to_genai_format,
    parse_tool_arguments,
    stream_genai_as_anthropic,
)
from provider.streaming import stream_with_keepalive
from config import request_thinking
from provider.usage import estimate_messages
from provider.web_payload import split_current_turn

logger = logging.getLogger(__name__)

messages_bp = Blueprint('messages', __name__)


def anthropic_error(message: str, error_type: str = "api_error", code: str = "internal_error", status: int = 500) -> tuple:
    """Return an Anthropic-style error response."""
    return jsonify({
        "type": "error",
        "error": {
            "type": error_type,
            "message": message,
        }
    }), status


@messages_bp.route('/messages', methods=['POST'])
@messages_bp.route('/v1/messages', methods=['POST'])
def messages():
    """Handle Anthropic Messages API requests."""
    config = current_app.config["APP_CONFIG"]
    request_id = f"msg_{uuid.uuid4().hex[:16]}"
    start_time = time.monotonic()

    try:
        req_data = request.get_json()

        if not req_data or 'messages' not in req_data:
            return anthropic_error("Missing 'messages' field in request body", error_type="invalid_request_error", status=400)

        messages = req_data.get('messages', [])
        original_model = req_data.get('model', 'GPT-5.5')
        stream = req_data.get('stream', True)
        max_tokens = req_data.get('max_tokens', 30000)

        logger.info("[%s] model=%s stream=%s messages=%d",
                     request_id, original_model, stream, len(messages))

        # Get current token
        token = config.token_manager.get_token()

        # Convert Anthropic format to GenAI format
        _, genai_messages, resolved_model = anthropic_messages_to_genai_format(req_data, token, config=config)
        allowed_tool_names = anthropic_allowed_tool_names(req_data)
        tool_choice = req_data.get("tool_choice")
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "none":
            allowed_tool_names = set()

        if not genai_messages:
            return anthropic_error("No valid messages provided", error_type="invalid_request_error", status=400)
        try:
            split_current_turn(genai_messages)
        except ValueError as error:
            return anthropic_error(str(error), error_type="invalid_request_error", status=400)

        def factory(current_messages):
            return stream_genai_as_anthropic(
                current_messages,
                resolved_model,
                max_tokens,
                token,
                config,
                allowed_tool_names=allowed_tool_names,
                original_model=original_model,
                thinking=request_thinking(req_data, config),
            )

        source = factory(genai_messages)
        gen = stream_with_keepalive(
            source,
            config,
            'event: ping\ndata: {"type":"ping"}\n\n',
        )
        if stream:
            return Response(
                stream_with_context(gen),
                mimetype='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'Connection': 'close',
                    'Content-Type': 'text/event-stream; charset=utf-8',
                    'X-Accel-Buffering': 'no',
                }
            )

        else:
            # Non-streaming response - collect streaming response and return as single message
            output_text_parts = []
            output_thinking_parts = []
            tool_blocks = {}
            stop_reason = "end_turn"
            measured_usage = {}
            usage_source = None
            for chunk in gen:
                event = None
                data = None
                for line in chunk.strip().splitlines():
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: "):
                        try:
                            data = json.loads(line[6:])
                        except json.JSONDecodeError:
                            data = None

                if not data:
                    continue
                if event == "message_start":
                    measured_usage.update(data.get("message", {}).get("usage", {}))
                if event == "error":
                    return anthropic_error(data.get("error", {}).get("message", "Upstream request failed"), status=502)
                if event == "content_block_start" and data.get("content_block", {}).get("type") == "tool_use":
                    block = data["content_block"]
                    tool_blocks[data["index"]] = {
                        "type": "tool_use",
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "_partial_json": "",
                    }
                elif event == "content_block_delta":
                    delta = data.get("delta", {})
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        output_text_parts.append(delta["text"])
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        output_thinking_parts.append(delta["thinking"])
                    elif delta.get("type") == "input_json_delta":
                        tool = tool_blocks.setdefault(data.get("index", 0), {
                            "type": "tool_use",
                            "id": f"toolu_{uuid.uuid4().hex[:24]}",
                            "name": "tool",
                            "_partial_json": "",
                        })
                        tool["_partial_json"] += delta.get("partial_json", "")
                elif event == "message_delta":
                    stop_reason = data.get("delta", {}).get("stop_reason") or stop_reason
                    measured_usage.update(data.get("usage", {}))
                    usage_source = data.get("schoolapi_usage")

            message_id = f"msg_{uuid.uuid4().hex[:24]}"
            output_text = "".join(output_text_parts)
            output_tokens = max(1, len(output_text) // 4) if output_text else 0
            content = []
            if output_thinking_parts:
                content.append({"type": "thinking", "thinking": "".join(output_thinking_parts)})
            if output_text:
                content.append({"type": "text", "text": output_text})
            for index in sorted(tool_blocks):
                tool = tool_blocks[index]
                content.append({
                    "type": "tool_use",
                    "id": tool["id"],
                    "name": tool["name"],
                    "input": parse_tool_arguments(tool.pop("_partial_json", "")),
                })
            if not content:
                content.append({"type": "text", "text": ""})

            response = {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": original_model,
                "content": content,
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": measured_usage.get("input_tokens", 0),
                    "output_tokens": measured_usage.get("output_tokens", output_tokens),
                },
                "schoolapi_usage": usage_source,
            }
            return jsonify(response)

    except Exception as e:
        logger.exception("[%s] Unhandled error", request_id)
        return anthropic_error(
            str(e),
            error_type="api_error",
            status=500
        )
    finally:
        elapsed = time.monotonic() - start_time
        logger.info("[%s] completed in %.2fs", request_id, elapsed)


@messages_bp.route('/messages/count_tokens', methods=['POST'])
@messages_bp.route('/v1/messages/count_tokens', methods=['POST'])
def count_tokens():
    """Estimate token count for Anthropic Messages API."""
    try:
        req_data = request.get_json() or {}
        config = current_app.config["APP_CONFIG"]
        _, messages, _ = anthropic_messages_to_genai_format(req_data, config.token_manager.get_token(), config=config)
        estimated_tokens = estimate_messages(messages)

        return jsonify({
            "input_tokens": estimated_tokens,
            "schoolapi_usage": {"input_source": "estimated", "is_estimate": True},
        })
    except Exception as e:
        logger.exception("Error counting tokens")
        return anthropic_error("Could not estimate full request tokens; check model and login status", status=502)
