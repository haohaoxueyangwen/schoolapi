import json


TOOL_SYSTEM_PROMPT = """\
Available local operations, executed by the external client:

{tool_definitions}

When a local operation is needed, return a JSON object with this shape, without Markdown or XML:
{{"name": "<function-name>", "arguments": {{<arguments-as-json>}}}}

{tool_examples}

Rules:
1. You can request multiple operations by returning multiple JSON objects on separate lines.
2. Otherwise respond normally in plain text only when the user's task is finished, genuinely blocked, or requires information only the user can provide.
3. The client executes requests and returns operation_results. Use the actual results to continue or answer.
4. The "arguments" field MUST be a valid JSON object matching the tool's parameter schema.
5. Use only the declared operation names and wait for actual execution results.
6. Do not invent output or claim an operation has run before the client returns its result.
7. A sentence such as "I need to locate/read/check" is only progress, not completion. If local work remains, include the actual next operation JSON in this SAME response. The client cannot execute a plan written as prose. After an unsuccessful lookup, request the next appropriate lookup or explain a real blocker; do not stop at a promise to try another location."""

TOOL_CHOICE_REQUIRED_PROMPT = "\nYou MUST request at least one local operation in your response."
TOOL_CHOICE_SPECIFIC_PROMPT = (
    '\nYou MUST request the local operation named "{name}" in your response.'
)

# Keep this transport reminder next to the latest input/result. Some web models
# otherwise finish with a progress sentence despite the system-level contract.
CURRENT_OPERATION_REMINDER = (
    "\n\n【本次回复的本地执行约定】如果你还要查找、读取、检查或运行，请在本次回复中直接附上下一条完整的 JSON 操作请求："
    '{"name":"上文已声明的操作名","arguments":{对应参数}}。'
    "客户端只会执行这类 JSON，无法执行“我需要先找位置”“再试其他路径”等说明。"
    "未找到一条路径不代表任务完成，仍有可行查找步骤就给出下一条操作。"
    "任务完成、确实阻塞或需要用户提供必要信息时，再给出最终答复。"
    "遵守原有权限及用户要求；不要虚构路径、笔记内容或结果。"
)

COMMON_TOOL_EXAMPLES = {
    "pwsh": {"description": "Show current working directory", "command": "Get-Location"},
    "Bash": {"command": "pwd"},
    "Read": {"file_path": "/absolute/path/to/file"},
    "read": {"file_path": "C:\\absolute\\path\\note.md", "offset": 1, "limit": 40},
    "glob": {"pattern": "**/*.md", "path": "C:\\absolute\\vault"},
    "Glob": {"pattern": "**/*.py", "path": "/absolute/project/path"},
    "Grep": {
        "pattern": "search text",
        "path": "/absolute/project/path",
        "output_mode": "content",
    },
    "LS": {"path": "/absolute/project/path"},
}


def flatten_message_content(content):
    if content is None:
        return ""

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = [flatten_message_content(item) for item in content]
        return "\n".join(part for part in parts if part)

    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
        if "content" in content:
            return flatten_message_content(content["content"])
        if "input" in content:
            return json.dumps(content["input"], ensure_ascii=False)
        return json.dumps(content, ensure_ascii=False)

    return str(content)


def normalize_message_content(message):
    normalized = dict(message)
    normalized["content"] = flatten_message_content(message.get("content", ""))
    return normalized


def format_tool_definitions(tools):
    definitions = []
    for tool in tools:
        if tool.get("type") != "function":
            continue
        func = tool["function"]
        params = func.get("parameters", {})
        definitions.append(json.dumps({"name": func["name"], "description": func.get("description", ""),
                                       "parameters": params}, ensure_ascii=False))
    return "\n".join(definitions)


def format_tool_examples(tools):
    examples = []
    for tool in tools:
        if tool.get("type") != "function":
            continue
        name = tool.get("function", {}).get("name")
        if name not in COMMON_TOOL_EXAMPLES:
            continue
        call_obj = {
            "name": name,
            "arguments": COMMON_TOOL_EXAMPLES[name],
        }
        examples.append(json.dumps(call_obj, ensure_ascii=False))

    if not examples:
        return ""
    return "Examples of local operation requests:\n" + "\n".join(examples)


def inject_tool_prompt(messages, tools, tool_choice=None):
    tool_defs = format_tool_definitions(tools)
    tool_examples = format_tool_examples(tools)
    tool_prompt = TOOL_SYSTEM_PROMPT.format(
        tool_definitions=tool_defs,
        tool_examples=tool_examples,
    )

    if tool_choice == "required":
        tool_prompt += TOOL_CHOICE_REQUIRED_PROMPT
    elif isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        name = tool_choice["function"]["name"]
        tool_prompt += TOOL_CHOICE_SPECIFIC_PROMPT.format(name=name)

    new_messages = []
    has_system = False

    for msg in messages:
        role = msg.get("role")

        if role == "system":
            system_content = flatten_message_content(msg.get("content", ""))
            new_messages.append(
                {
                    "role": "system",
                    "content": system_content + "\n\n" + tool_prompt,
                }
            )
            has_system = True

        elif role == "tool":
            tool_call_id = msg.get("tool_call_id", "unknown")
            tool_content = flatten_message_content(msg.get("content", ""))
            new_messages.append(
                {
                    "role": "user",
                    "content": json.dumps({"operation_results": [{"id": tool_call_id, "output": tool_content}]},
                                          ensure_ascii=False),
                }
            )

        elif role == "assistant" and msg.get("tool_calls"):
            tc_text = flatten_message_content(msg.get("content")) or ""
            for tc in msg["tool_calls"]:
                func = tc.get("function", {})
                call_obj = {
                    "id": tc.get("id", ""),
                    "name": func.get("name", ""),
                    "arguments": json.loads(func.get("arguments", "{}")),
                }
                tc_text += "\n" + json.dumps(call_obj, ensure_ascii=False)
            new_messages.append({"role": "assistant", "content": tc_text.strip()})

        else:
            new_messages.append(normalize_message_content(msg))

    if not has_system:
        new_messages.insert(0, {"role": "system", "content": tool_prompt})

    for message in reversed(new_messages):
        if message.get("role") == "user":
            message["content"] += CURRENT_OPERATION_REMINDER
            break

    return new_messages
