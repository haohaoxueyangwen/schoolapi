"""Text/function-call Responses compatibility over the existing school transport."""
import copy
import json
import time
import uuid

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context
from jsonschema import Draft202012Validator, SchemaError

from config import model_registry, request_thinking
from errors import openai_error
from provider.genai import stream_genai_response, stream_genai_response_with_tools
from provider.streaming import stream_with_keepalive
from provider.usage import estimate_text
from provider.web_payload import split_current_turn
from provider.conversations import client_session_key, school_chat_group
from tools.prompts import inject_tool_prompt

responses_bp = Blueprint("responses", __name__)


def _id(prefix):
    return prefix + uuid.uuid4().hex[:24]


def _text(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ValueError("Message content must be text or a list of text parts")
    parts = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") not in ("input_text", "output_text", "text") or not isinstance(part.get("text"), str):
            raise ValueError("Only text content is supported; image, audio and file inputs are not implemented")
        parts.append(part["text"])
    return "\n".join(parts)


def input_messages(items):
    messages, pending, seen = [], {}, set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each input item must be an object")
        kind = item.get("type", "message")
        if kind == "message":
            role = item.get("role")
            if role not in ("user", "assistant", "system", "developer"):
                raise ValueError("Unsupported message role")
            messages.append({"role": "system" if role == "developer" else role, "content": _text(item.get("content", ""))})
        elif kind == "function_call":
            name, call_id, arguments = item.get("name"), item.get("call_id"), item.get("arguments")
            if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id or call_id in seen:
                raise ValueError("Function calls need a name and a unique call_id")
            if not isinstance(arguments, str) or not isinstance(json.loads(arguments), dict):
                raise ValueError("Function arguments must be a JSON object encoded as a string")
            seen.add(call_id)
            pending[call_id] = name
            messages.append({"role": "assistant", "content": json.dumps({"id": call_id, "name": name, "arguments": json.loads(arguments)}, ensure_ascii=False)})
        elif kind == "function_call_output":
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ValueError("Function output has no matching pending call_id")
            pending.pop(call_id)
            output = _text(item.get("output"))
            result = {"id": call_id, "output": output}
            if messages and messages[-1].get("_results") is not None:
                messages[-1]["_results"].append(result)
            else:
                messages.append({"role": "user", "content": "", "_results": [result]})
        elif kind == "reasoning":
            if item.get("encrypted_content"):
                raise ValueError("Encrypted reasoning replay is not supported")
            # Reasoning is not a formal action request or user instruction.
        else:
            raise ValueError("Unsupported Responses input item: " + str(kind))
    if pending:
        raise ValueError("Return an output for every pending function call before continuing")
    for message in messages:
        results = message.pop("_results", None)
        if results is not None:
            message["content"] = json.dumps({"operation_results": results}, ensure_ascii=False)
    return messages


def prepare(body, config, session_key=None):
    if not isinstance(body, dict) or "input" not in body:
        raise ValueError("Missing input")
    for key in ("stream", "store", "parallel_tool_calls", "background"):
        if key in body and type(body[key]) is not bool:
            raise ValueError(key + " must be a boolean")
    if body.get("background") or body.get("conversation"):
        raise ValueError("Background jobs and Conversations are not implemented")
    include = body.get("include") or []
    if not isinstance(include, list) or any(value != "reasoning.encrypted_content" for value in include):
        raise ValueError("Unsupported Responses include field")
    if body.get("truncation", "disabled") != "disabled":
        raise ValueError("Automatic Responses truncation is not implemented")
    text_options = body.get("text") or {}
    if not isinstance(text_options, dict) or text_options.get("format", {}).get("type", "text") != "text":
        raise ValueError("Only text output format is supported")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("A school model ID is required")
    if model not in model_registry.get_models(config.token_manager.get_token(), _config=config):
        raise ValueError("Unknown school model; use an ID from /v1/models")
    cap = body.get("max_output_tokens", 8192)
    if type(cap) is not int or cap <= 0:
        raise ValueError("max_output_tokens must be a positive integer")
    history = []
    previous_group = None
    previous = body.get("previous_response_id")
    if previous is not None:
        if not isinstance(previous, str):
            raise ValueError("previous_response_id must be a string")
        stored = config.response_store.get(previous)
        history = stored["history"]
        previous_group = stored.get("chat_group_id")
    current = body["input"]
    if isinstance(current, str):
        current = [{"role": "user", "content": current}]
    if not isinstance(current, list) or not current:
        raise ValueError("input must be nonempty text or an item array")
    history = history + copy.deepcopy(current)
    messages = input_messages(history)
    instructions = body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise ValueError("instructions must be a string")
        messages.insert(0, {"role": "system", "content": instructions})
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise ValueError("tools must be an array")
    definitions, validators = [], {}
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise ValueError("Only client-executed function tools are supported")
        name = tool.get("name")
        if not isinstance(name, str) or not name or name in validators:
            raise ValueError("Each tool needs a unique name")
        schema = tool.get("parameters", {"type": "object"})
        if not isinstance(schema, dict):
            raise ValueError("Function parameters must be a JSON Schema object")
        Draft202012Validator.check_schema(schema)
        # Schemas remain local; remote references are never fetched.
        def remote_ref(value):
            if isinstance(value, dict):
                return any(k in ("$ref", "$dynamicRef") and isinstance(v, str) and not v.startswith("#") or remote_ref(v) for k, v in value.items())
            return isinstance(value, list) and any(remote_ref(v) for v in value)
        if remote_ref(schema):
            raise ValueError("External schema references are not supported")
        validators[name] = Draft202012Validator(schema)
        definitions.append({"type": "function", "function": {"name": name, "description": tool.get("description", ""), "parameters": schema}})
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, dict):
        if choice.get("type") != "function" or choice.get("name") not in validators:
            raise ValueError("tool_choice must select a declared function")
        choice = {"type": "function", "function": {"name": choice["name"]}}
    elif choice not in ("auto", "none", "required"):
        raise ValueError("Unsupported tool_choice")
    if choice == "required" and not definitions:
        raise ValueError("tool_choice required needs declared tools")
    allowed = set(validators) if choice != "none" else set()
    if allowed:
        messages = inject_tool_prompt(messages, definitions, choice)
    split_current_turn(messages)
    if len(json.dumps(history, ensure_ascii=False).encode("utf-8")) > config.response_store.max_bytes // 2:
        raise ValueError("Input history exceeds the local Responses memory budget")
    return history, messages, allowed, validators, choice, school_chat_group(session_key, previous_group)


def response_events(body, config, prepared):
    history, messages, allowed, validators, choice, chat_group_id = prepared
    response = {"id": _id("resp_"), "object": "response", "created_at": int(time.time()),
                "status": "in_progress", "model": body["model"], "output": [], "error": None,
                "incomplete_details": None, "usage": None, "instructions": body.get("instructions"),
                "max_output_tokens": body.get("max_output_tokens", 8192),
                "previous_response_id": body.get("previous_response_id"), "store": body.get("store", True),
                "tools": body.get("tools", []), "tool_choice": body.get("tool_choice", "auto"),
                "parallel_tool_calls": body.get("parallel_tool_calls", True),
                "reasoning": body.get("reasoning", {"effort": None, "summary": None}),
                "text": {"format": {"type": "text"}}, "metadata": body.get("metadata") or {},
                "temperature": None, "top_p": None, "truncation": "disabled"}
    sequence = 0

    def event(kind, **data):
        nonlocal sequence
        value = {"type": kind, "sequence_number": sequence, **data}
        sequence += 1
        return "event: " + kind + "\ndata: " + json.dumps(value, ensure_ascii=False) + "\n\n"

    yield event("response.created", response=response)
    yield event("response.in_progress", response=response)
    options = {"thinking": request_thinking(body, config), "chat_group_id": chat_group_id}
    source = (stream_genai_response_with_tools("", messages, body["model"], response["max_output_tokens"], config, allowed, **options)
              if allowed else stream_genai_response("", messages, body["model"], response["max_output_tokens"], config, **options))
    blocks, calls, terminal = {}, [], False
    try:
        for chunk in source:
            for line in chunk.splitlines():
                if not line.startswith("data: ") or line[6:] == "[DONE]":
                    continue
                data = json.loads(line[6:])
                if isinstance(data.get("usage"), dict):
                    usage = data["usage"]
                    response["usage"] = {"input_tokens": usage["prompt_tokens"], "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                                         "output_tokens": usage["completion_tokens"], "output_tokens_details": {"reasoning_tokens": 0},
                                         "total_tokens": usage["total_tokens"]}
                    response["schoolapi_usage"] = data.get("schoolapi_usage")
                option = data.get("choices", [{}])[0]
                delta = option.get("delta", {})
                finish = option.get("finish_reason")
                if finish == "error":
                    raise ValueError(delta.get("content") or "School upstream request failed")
                if finish:
                    terminal = True
                calls.extend(delta.get("tool_calls", []))
                for kind, value in (("reasoning", delta.get("reasoning_content")), ("message", delta.get("content"))):
                    if not value:
                        continue
                    if kind not in blocks:
                        index = len(response["output"])
                        item = ({"type": "message", "id": _id("msg_"), "role": "assistant", "status": "in_progress", "content": []}
                                if kind == "message" else {"type": "reasoning", "id": _id("rs_"), "status": "in_progress", "summary": [], "encrypted_content": None})
                        response["output"].append(item)
                        blocks[kind] = (index, item)
                        yield event("response.output_item.added", output_index=index, item=item)
                        part = {"type": "output_text", "text": "", "annotations": [], "logprobs": []} if kind == "message" else {"type": "summary_text", "text": ""}
                        item["content" if kind == "message" else "summary"].append(part)
                        yield event("response.content_part.added" if kind == "message" else "response.reasoning_summary_part.added",
                                    item_id=item["id"], output_index=index, **({"content_index": 0} if kind == "message" else {"summary_index": 0}), part=part)
                    index, item = blocks[kind]
                    item["content" if kind == "message" else "summary"][0]["text"] += value
                    yield event("response.output_text.delta" if kind == "message" else "response.reasoning_summary_text.delta",
                                item_id=item["id"], output_index=index, **({"content_index": 0, "logprobs": []} if kind == "message" else {"summary_index": 0}), delta=value)
        if not terminal:
            raise ValueError("School upstream ended without a completion marker")
        if not body.get("parallel_tool_calls", True) and len(calls) > 1:
            raise ValueError("School model returned multiple calls with parallel_tool_calls:false; none were released")
        if ((choice == "required" and not calls) or
                (isinstance(choice, dict) and not any(c["function"]["name"] == choice["function"]["name"] for c in calls))):
            raise ValueError("School model did not return the requested function call")
        # Validate the entire batch before releasing any executable item.
        for call in calls:
            function = call["function"]
            if function["name"] not in allowed:
                raise ValueError("School model requested an undeclared function")
            validators[function["name"]].validate(json.loads(function["arguments"]))
        if response["store"]:
            preview = copy.deepcopy(response)
            preview["output"].extend({"type": "function_call", "id": "fc_" + "0" * 24,
                                      "call_id": c["id"], "name": c["function"]["name"],
                                      "arguments": c["function"]["arguments"], "status": "completed"} for c in calls)
            size = len(json.dumps({"response": preview, "history": history + preview["output"]}, ensure_ascii=False).encode("utf-8"))
            if size + 1024 > config.response_store.max_bytes:
                raise ValueError("Response history exceeds the local storage budget; no functions were released")
        for kind, (index, item) in blocks.items():
            part = item["content" if kind == "message" else "summary"][0]
            indices = {"content_index": 0} if kind == "message" else {"summary_index": 0}
            yield event("response.output_text.done" if kind == "message" else "response.reasoning_summary_text.done", item_id=item["id"], output_index=index, **indices, text=part["text"], **({"logprobs": []} if kind == "message" else {}))
            yield event("response.content_part.done" if kind == "message" else "response.reasoning_summary_part.done", item_id=item["id"], output_index=index, **indices, part=part)
            item["status"] = "completed"
            yield event("response.output_item.done", output_index=index, item=item)
        for call in calls:
            function = call["function"]
            index = len(response["output"])
            item = {"type": "function_call", "id": _id("fc_"), "call_id": call["id"], "name": function["name"], "arguments": "", "status": "in_progress"}
            response["output"].append(item)
            yield event("response.output_item.added", output_index=index, item=item)
            item["arguments"] = function["arguments"]
            yield event("response.function_call_arguments.delta", output_index=index, item_id=item["id"], delta=item["arguments"])
            yield event("response.function_call_arguments.done", output_index=index, item_id=item["id"], name=item["name"], arguments=item["arguments"])
            item["status"] = "completed"
            yield event("response.output_item.done", output_index=index, item=item)
        if response["usage"] and "reasoning" in blocks:
            reasoning = blocks["reasoning"][1]["summary"][0]["text"]
            response["usage"]["output_tokens_details"]["reasoning_tokens"] = min(estimate_text(reasoning), response["usage"]["output_tokens"])
        response["status"] = "completed"
        response["completed_at"] = int(time.time())
        if response["store"]:
            config.response_store.put(response, history + response["output"], chat_group_id)
        yield event("response.completed", response=response)
    except Exception as error:
        response["status"] = "failed"
        response["error"] = {"code": "server_error", "message": str(error)}
        for item in response["output"]:
            if item.get("status") == "in_progress":
                item["status"] = "incomplete"
        yield event("response.failed", response=response)
    finally:
        source.close()


@responses_bp.route("/v1/responses", methods=["POST"])
def create_response():
    config = current_app.config["APP_CONFIG"]
    body = request.get_json(silent=True)
    try:
        prepared = prepare(body, config, client_session_key(body, request.headers) if isinstance(body, dict) else None)
    except KeyError:
        return openai_error("Previous response is missing, expired, evicted or from before an API restart; replay full input", code="previous_response_not_found", status=404)
    except (ValueError, TypeError, AttributeError, SchemaError) as error:
        return openai_error(str(error))
    stream = stream_with_keepalive(response_events(body, config, prepared), config, ": ping\n\n")
    if body.get("stream", False):
        return Response(stream_with_context(stream), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-SchoolAPI-Chat-Group": prepared[-1]})
    try:
        for chunk in stream:
            for line in chunk.splitlines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    if data["type"] == "response.completed":
                        response = jsonify(data["response"])
                        response.headers["X-SchoolAPI-Chat-Group"] = prepared[-1]
                        return response
                    if data["type"] == "response.failed":
                        return openai_error(data["response"]["error"]["message"], error_type="api_error", code="upstream_error", status=502)
    finally:
        stream.close()
    return openai_error("Responses stream ended unexpectedly", error_type="api_error", status=502)


@responses_bp.route("/v1/responses/<response_id>", methods=["GET", "DELETE"])
def stored_response(response_id):
    store = current_app.config["APP_CONFIG"].response_store
    try:
        if request.method == "DELETE":
            store.delete(response_id)
            return jsonify({"id": response_id, "object": "response.deleted", "deleted": True})
        return jsonify(store.get(response_id)["response"])
    except KeyError:
        return openai_error("Response is not available in this API process", code="response_not_found", status=404)
