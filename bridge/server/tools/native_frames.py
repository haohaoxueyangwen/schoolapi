"""Strict conversion of the native action-frame syntax emitted by Kimi."""
import json
import math
import re
import uuid


class ToolProtocolError(ValueError):
    pass


_ATTR = re.compile(r'''([A-Za-z_][A-Za-z0-9_]*)=("[^"]*"|'[^']*')''')
_GROUP = re.compile(r'<\|open\|>tools<\|sep\|>(.*?)<\|close\|>tools(?:<\|sep\|>)?', re.DOTALL)
_CALL = re.compile(r'<\|open\|>call\s+([^<>]*?)<\|sep\|>(.*?)<\|close\|>call(?:<\|sep\|>)?', re.DOTALL)
_ARG = re.compile(r'<\|open\|>argument\s+([^<>]*?)<\|sep\|>(.*?)<\|close\|>argument(?:<\|sep\|>)?', re.DOTALL)


def _empty(value):
    return not re.sub(r'<\|sep\|>|\s+', '', value)


def _attrs(raw, required, optional=()):
    pairs = _ATTR.findall(raw)
    attrs = {key: value[1:-1] for key, value in pairs}
    if (len(pairs) != len(attrs) or _ATTR.sub('', raw).strip()
            or not set(required) <= attrs.keys() or attrs.keys() - set(required) - set(optional)):
        raise ToolProtocolError("Malformed native action attributes; no operations were executed")
    return attrs


def _value(raw, kind):
    if kind == 'string':
        return raw
    try:
        value = json.loads(raw.strip())
    except ValueError as error:
        raise ToolProtocolError("Malformed typed native argument; no operations were executed") from error
    valid = ((kind == 'number' and type(value) in (int, float) and math.isfinite(value))
             or (kind == 'integer' and type(value) is int)
             or (kind == 'boolean' and type(value) is bool)
             or (kind == 'object' and isinstance(value, dict))
             or (kind == 'array' and isinstance(value, list))
             or (kind == 'null' and value is None))
    if not valid:
        raise ToolProtocolError("Native argument type does not match its value; no operations were executed")
    return value


def extract_native_frames(text, allowed_tool_names):
    if '<|open|>' not in text:
        return None
    # Native frames must form the entire formal reply. Never execute an example
    # quoted in prose, a code fence, or a partial serialized action.
    text = re.sub(r'<\|close\|>message(?:<\|sep\|>)?\s*$', '', text.strip())
    groups = list(_GROUP.finditer(text))
    if not groups or not _empty(_GROUP.sub('', text)):
        raise ToolProtocolError("Incomplete or quoted native action frame; no operations were executed")
    result = []
    for group in groups:
        body = group.group(1)
        calls = list(_CALL.finditer(body))
        if not calls or not _empty(_CALL.sub('', body)):
            raise ToolProtocolError("Incomplete native call list; no operations were executed")
        for call in calls:
            attrs = _attrs(call.group(1), ('tool',), ('index',))
            name = attrs['tool']
            if name not in allowed_tool_names:
                raise ToolProtocolError("Native frame requested an undeclared operation; no operations were executed")
            arguments = {}
            raw_arguments = call.group(2)
            for argument in _ARG.finditer(raw_arguments):
                fields = _attrs(argument.group(1), ('key', 'type'))
                key = fields['key']
                if key in arguments:
                    raise ToolProtocolError("Duplicate native argument; no operations were executed")
                arguments[key] = _value(argument.group(2), fields['type'])
            if not _empty(_ARG.sub('', raw_arguments)):
                raise ToolProtocolError("Incomplete native arguments; no operations were executed")
            result.append({'id': 'call_' + uuid.uuid4().hex[:24], 'type': 'function',
                           'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}})
    return result
