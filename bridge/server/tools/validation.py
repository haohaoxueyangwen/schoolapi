"""Validate all client-executed functions before releasing any tool event."""
import json
from jsonschema import Draft202012Validator, ValidationError


def prepare_tools(body):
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
    return definitions, validators, choice, allowed


def validate_calls(calls, body, allowed, validators, choice):
    if not body.get("parallel_tool_calls", True) and len(calls) > 1:
        raise ValueError("School model returned multiple calls with parallel_tool_calls:false; none were released")
    if ((choice == "required" and not calls) or
            (isinstance(choice, dict) and not any(c["function"]["name"] == choice["function"]["name"] for c in calls))):
        raise ValueError("School model did not return the requested function call")
    if isinstance(choice, dict) and any(c["function"]["name"] != choice["function"]["name"] for c in calls):
        raise ValueError("Unexpected extra function in forced tool batch")
    # Validate the entire batch before releasing any executable item.
    for call in calls:
        function = call["function"]
        if function["name"] not in allowed:
            raise ValueError("School model requested an undeclared function")
        try:
            validators[function["name"]].validate(json.loads(function["arguments"]))
        except (ValidationError, ValueError) as exc:
            raise ValueError("Invalid function arguments for declared schema") from exc
