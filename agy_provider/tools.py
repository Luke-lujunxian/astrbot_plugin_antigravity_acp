"""Host-owned pending calls. No tool handlers execute in this module or MCP child.

AstrBot v4.29.4 ToolSet / LLMResponse contract, pinned to 6133541.
The host runner remains responsible for approval, hooks, execution and audit.
"""

import asyncio
import copy
import json
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .builtin_tools import (
    SEARCH_ABORTED_NOTICE,
    BuiltinDenied,
    is_known_builtin,
    read_args_digest,
    read_offload_media_target,
    read_target,
)
from .config import Settings
from .bridge_transport import BridgeTransport, TOKEN_ENV
from .errors import AgyError
from .messages import canonical_calls, digest
from .paths import remove_tree_robust
from .schema_formats import (
    MAX_FORMAT_NAME_LENGTH,
    detect_dialect,
    validate_format_value,
)
from .schema_regex import (
    MAX_REGEX_WORK_UNITS,
    RegexBudgetError,
    RegexSchemaError,
    compile_ecma_regex,
)

SERVER_NAME = "astrbot"
CALL_MCP_TOOL_NAME = "call_mcp_tool"
FRAME_LIMIT = 1048576
MAX_TOOL_COUNT = 256
# The catalog is a tools/list response. FRAME_LIMIT bounds incoming requests.
MAX_TOOL_SCHEMA_BYTES = 2 * 1024 * 1024
MAX_SESSION_CALLS = 4096


def _sanitize_for_gemini(schema, depth=0):
    """为 Gemini 模型副本补齐缺失的 array.items 提示，不改变宿主原始契约校验。

    Gemini 的 GenerateContentRequest 要求所有 array 属性（含 Optional/anyOf 联合分支）
    必须携带 items 字段；执行端仍按独立的宿主原始 schema 校验，不收窄合法参数范围。
    """
    if depth > 32 or not isinstance(schema, dict):
        return schema
    schema_type = schema.get("type")
    is_array = schema_type == "array" or (
        isinstance(schema_type, list) and "array" in schema_type
    )
    if is_array and not isinstance(schema.get("items"), dict):
        schema["items"] = {"type": "string"}
    for map_key in ("properties", "patternProperties", "dependentSchemas", "dependencies"):
        mapping = schema.get(map_key)
        if isinstance(mapping, dict):
            for value in mapping.values():
                if isinstance(value, dict):
                    _sanitize_for_gemini(value, depth + 1)
    for key in (
        "items",
        "additionalProperties",
        "additionalItems",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "contentSchema",
    ):
        child = schema.get(key)
        if isinstance(child, dict):
            _sanitize_for_gemini(child, depth + 1)
        elif key == "items" and isinstance(child, list):
            for item in child:
                if isinstance(item, dict):
                    _sanitize_for_gemini(item, depth + 1)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        children = schema.get(key)
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    _sanitize_for_gemini(child, depth + 1)
    return schema


def validate_json(value, code, depth=0):
    """Validate the entire JSON tree, including unconstrained extra properties."""
    if depth > 32:
        raise AgyError(code, "JSON 嵌套超过预算。")
    kind = type(value)
    if kind is dict:
        for key, item in value.items():
            if not isinstance(key, str):
                raise AgyError(code, "JSON 对象键必须为字符串。")
            validate_json(key, code, depth + 1)
            validate_json(item, code, depth + 1)
    elif kind is list:
        for item in value:
            validate_json(item, code, depth + 1)
    elif kind is float:
        if not math.isfinite(value):
            raise AgyError(code, "JSON 不接受非有限数值。")
    elif kind is int:
        # Bound conversions even for direct in-process callers. This is below
        # Python's default decimal serialization limit of 4300 digits.
        if value.bit_length() > 14000:
            raise AgyError(code, "JSON 整数超过预算。")
    elif kind is str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise AgyError(code, "JSON 字符串包含无效 Unicode。") from None
    elif value is not None and kind is not bool:
        raise AgyError(code, "工具数据必须为 JSON 类型。")


def reject_constant(_value):
    raise ValueError("Non-finite JSON number")


_VALID_SCHEMA_TYPES = frozenset({
    "object",
    "array",
    "string",
    "integer",
    "number",
    "boolean",
    "null",
})

_ALLOWED_SCHEMA_KEYWORDS = frozenset({
    "type",
    "properties",
    "patternProperties",
    "required",
    "additionalProperties",
    "propertyNames",
    "dependentRequired",
    "dependentSchemas",
    "dependencies",
    "items",
    "prefixItems",
    "additionalItems",
    "contains",
    "minContains",
    "maxContains",
    "enum",
    "const",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "anyOf",
    "oneOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
    "nullable",
    "description",
    "title",
    "default",
    "examples",
    "readOnly",
    "writeOnly",
    "deprecated",
    "contentEncoding",
    "contentMediaType",
    "contentSchema",
    "$schema",
    "$id",
    "$comment",
    "$vocabulary",
})

_SCHEMA_STR_KEYWORDS = (
    "description",
    "title",
    "contentEncoding",
    "contentMediaType",
    "$schema",
    "$id",
    "$comment",
)
_SCHEMA_BOOL_KEYWORDS = (
    "uniqueItems",
    "readOnly",
    "writeOnly",
    "deprecated",
    "nullable",
)
_SCHEMA_INT_KEYWORDS = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
    "minContains",
    "maxContains",
)
_SCHEMA_SUBSCHEMA_KEYWORDS = (
    "additionalProperties",
    "additionalItems",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "contentSchema",
)


def _safe_diag_token(value: object, *, limit: int = 48) -> str:
    """清理控制字符与换行并截断长度，仅用于本地结构化诊断定位。"""
    if not isinstance(value, str):
        return "<non-str>"
    cleaned = "".join(
        ch if (ch.isprintable() and ch not in "\r\n\t") else " "
        for ch in value
    ).strip()
    if not cleaned:
        return "<empty>"
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def _safe_diag_path(segments: tuple[str, ...]) -> str:
    if not segments:
        return ""
    kept = [_safe_diag_token(seg, limit=40) for seg in segments[:8]]
    suffix = ".~" if len(segments) > 8 else ""
    return " @ " + ".".join(kept) + suffix


def _schema_error(message: str, reason: str, path: tuple[str, ...] = ()) -> AgyError:
    exc = AgyError("TOOL_SCHEMA", message)
    exc._diag_reason = f"{reason}{_safe_diag_path(path)}"
    return exc


def _validate_schema_node(
    schema,
    depth: int = 0,
    path: tuple[str, ...] = (),
    dialect: str = "draft2020-12",
    format_assertion: bool = False,
) -> None:
    if depth > 32:
        raise _schema_error("工具 schema 无效或嵌套过深。", "max_depth_exceeded", path)
    if depth == 0:
        if not isinstance(schema, dict):
            raise _schema_error("工具 schema 无效或嵌套过深。", "invalid_schema_type", path)
        validate_json(schema, "TOOL_SCHEMA")
    elif type(schema) is bool:
        return
    elif not isinstance(schema, dict):
        raise _schema_error("工具 schema 无效或嵌套过深。", "invalid_schema_type", path)

    unsupported = sorted(set(schema) - _ALLOWED_SCHEMA_KEYWORDS)
    if unsupported:
        shown = ",".join(_safe_diag_token(k, limit=40) for k in unsupported[:3])
        if len(unsupported) > 3:
            shown += f",+{len(unsupported) - 3}"
        raise _schema_error(
            "工具 schema 含未支持的验证约束。",
            f"unsupported_keyword={shown}",
            path,
        )

    for key in _SCHEMA_STR_KEYWORDS:
        if key in schema and not isinstance(schema[key], str):
            raise _schema_error("工具 schema 文本字段无效。", f"invalid_{key}", path)

    if "$vocabulary" in schema:
        vocab = schema["$vocabulary"]
        if not isinstance(vocab, dict) or any(
            not isinstance(k, str) or type(v) is not bool for k, v in vocab.items()
        ):
            raise _schema_error("工具 schema $vocabulary 无效。", "invalid_vocabulary", path)

    dialect, format_assertion = detect_dialect(schema, dialect, format_assertion)

    if "type" in schema:
        raw_type = schema["type"]
        if isinstance(raw_type, list):
            if not raw_type or any(
                not isinstance(t, str) or t not in _VALID_SCHEMA_TYPES for t in raw_type
            ):
                raise _schema_error("工具 schema 类型无效。", "invalid_type", path)
        elif not isinstance(raw_type, str) or raw_type not in _VALID_SCHEMA_TYPES:
            raise _schema_error("工具 schema 类型无效。", "invalid_type", path)

    props = schema.get("properties", {})
    if not isinstance(props, dict) or any(not isinstance(k, str) for k in props):
        raise _schema_error("工具属性无效。", "invalid_properties", path)
    for key, child in props.items():
        _validate_schema_node(child, depth + 1, (*path, "properties", key), dialect, format_assertion)

    if "patternProperties" in schema:
        pat_props = schema["patternProperties"]
        if not isinstance(pat_props, dict) or any(not isinstance(k, str) for k in pat_props):
            raise _schema_error("工具正则属性无效。", "invalid_pattern_properties", path)
        for pat, child in pat_props.items():
            try:
                compile_ecma_regex(pat)
            except RegexSchemaError as exc:
                raise _schema_error("工具 schema 正则属性无效。", exc.code, (*path, "patternProperties")) from None
            _validate_schema_node(child, depth + 1, (*path, "patternProperties"), dialect, format_assertion)

    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(k, str) for k in required):
        raise _schema_error("工具必填属性无效。", "invalid_required", path)

    if "dependentRequired" in schema:
        dep_req = schema["dependentRequired"]
        if not isinstance(dep_req, dict) or any(
            not isinstance(k, str) or not isinstance(v, list) or any(not isinstance(x, str) for x in v)
            for k, v in dep_req.items()
        ):
            raise _schema_error("工具依赖必填属性无效。", "invalid_dependentRequired", path)

    if "dependentSchemas" in schema:
        dep_schemas = schema["dependentSchemas"]
        if not isinstance(dep_schemas, dict) or any(not isinstance(k, str) for k in dep_schemas):
            raise _schema_error("工具依赖 schema 无效。", "invalid_dependentSchemas", path)
        for key, child in dep_schemas.items():
            _validate_schema_node(child, depth + 1, (*path, "dependentSchemas", key), dialect, format_assertion)

    if "dependencies" in schema:
        deps = schema["dependencies"]
        if not isinstance(deps, dict) or any(not isinstance(k, str) for k in deps):
            raise _schema_error("工具依赖定义无效。", "invalid_dependencies", path)
        for key, dep in deps.items():
            if isinstance(dep, list):
                if any(not isinstance(x, str) for x in dep):
                    raise _schema_error("工具依赖属性列表无效。", "invalid_dependencies", (*path, "dependencies", key))
            else:
                _validate_schema_node(dep, depth + 1, (*path, "dependencies", key), dialect, format_assertion)

    if "items" in schema:
        items_node = schema["items"]
        if isinstance(items_node, list):
            if not items_node:
                raise _schema_error("工具数组元组 schema 无效。", "invalid_items", path)
            for idx, child in enumerate(items_node):
                _validate_schema_node(child, depth + 1, (*path, "items", str(idx)), dialect, format_assertion)
        else:
            _validate_schema_node(items_node, depth + 1, (*path, "items"), dialect, format_assertion)

    if "prefixItems" in schema:
        prefix_items = schema["prefixItems"]
        if not isinstance(prefix_items, list) or not prefix_items:
            raise _schema_error("工具 prefixItems schema 无效。", "invalid_prefixItems", path)
        for idx, child in enumerate(prefix_items):
            _validate_schema_node(child, depth + 1, (*path, "prefixItems", str(idx)), dialect, format_assertion)

    for key in _SCHEMA_SUBSCHEMA_KEYWORDS:
        if key in schema:
            _validate_schema_node(schema[key], depth + 1, (*path, key), dialect, format_assertion)

    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            if not isinstance(schema[key], list) or not schema[key]:
                raise _schema_error("工具组合 schema 无效。", f"invalid_{key}", path)
            for idx, child in enumerate(schema[key]):
                _validate_schema_node(child, depth + 1, (*path, key, str(idx)), dialect, format_assertion)

    for key in _SCHEMA_INT_KEYWORDS:
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise _schema_error("工具 schema 长度无效。", f"invalid_{key}", path)

    for key in ("minimum", "maximum"):
        if key in schema and (
            type(schema[key]) not in (int, float)
            or (type(schema[key]) is float and not math.isfinite(schema[key]))
        ):
            raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)

    for key, bound_key in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if key in schema:
            val = schema[key]
            if dialect == "draft-04":
                if type(val) is not bool or bound_key not in schema:
                    raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)
            elif type(val) not in (int, float) or (type(val) is float and not math.isfinite(val)):
                raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)

    if "multipleOf" in schema:
        mult = schema["multipleOf"]
        if type(mult) not in (int, float) or (type(mult) is float and not math.isfinite(mult)) or mult <= 0:
            raise _schema_error("工具 schema multipleOf 无效。", "invalid_multipleOf", path)

    if "pattern" in schema:
        pat = schema["pattern"]
        if not isinstance(pat, str):
            raise _schema_error("工具 schema pattern 无效。", "invalid_pattern", path)
        try:
            compile_ecma_regex(pat)
        except RegexSchemaError as exc:
            raise _schema_error("工具 schema pattern 无效或存在 ReDoS 风险。", exc.code, (*path, "pattern")) from None

    if "format" in schema:
        fmt = schema["format"]
        if (
            not isinstance(fmt, str)
            or not (0 < len(fmt) <= MAX_FORMAT_NAME_LENGTH)
            or any(not ch.isprintable() or ch in "\r\n\t" for ch in fmt)
        ):
            raise _schema_error("工具 schema format 无效。", "invalid_format", (*path, "format"))

    if "enum" in schema and (
        not isinstance(schema["enum"], list) or not schema["enum"]
    ):
        raise _schema_error("工具 schema 枚举无效。", "invalid_enum", path)

    if "examples" in schema and not isinstance(schema["examples"], list):
        raise _schema_error("工具 schema examples 无效。", "invalid_examples", path)

    for key in _SCHEMA_BOOL_KEYWORDS:
        if key in schema and type(schema[key]) is not bool:
            raise _schema_error(f"工具 schema {key} 无效。", f"invalid_{key}", path)


def validate_schema(schema, depth=0):
    """Fail closed on schema constructs this stdlib validator cannot enforce."""
    _validate_schema_node(schema, depth=depth)


def _schema_key(value):
    """仅用于 schema 的 JSON 等价关系，历史指纹仍使用原序列化。"""
    if isinstance(value, dict):
        return (dict, frozenset((k, _schema_key(v)) for k, v in value.items()))
    if isinstance(value, list):
        return (list, tuple(map(_schema_key, value)))
    if type(value) in (float, int):
        return (int, value)
    return (type(value), value)


def result_text_bytes(content, attachments, used, limit):
    if not isinstance(content, str):
        raise AgyError("TOOL_RESULT", "仅支持宿主文本/JSON文本工具结果。")
    validate_json(content, "TOOL_RESULT")
    size = len(content.encode())
    for part in attachments or ():
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise AgyError("TOOL_RESULT", "工具图片标注无效。")
            validate_json(text, "TOOL_RESULT")
            size += len(text.encode())
    if used + size > limit or len(json.dumps(content, ensure_ascii=False).encode()) > 15 * FRAME_LIMIT:
        raise AgyError("TOOL_RESULT_LIMIT", "工具文本结果超过本轮总字节预算。")
    return size


def _args_key(frame):
    keys = [digest(frame[k]) for k in ("args", "rawInput") if k in frame]
    if len(set(keys)) > 1:
        raise AgyError("TOOL_PROTOCOL", "工具通知参数不一致。")
    return keys[0] if keys else None


def _validate_node(
    value,
    schema,
    depth: int,
    dialect: str,
    format_assertion: bool,
    budget: list[int],
) -> None:
    def invalid():
        raise AgyError("TOOL_ARGUMENTS", "工具参数不满足完整 schema。")

    if depth > 32:
        invalid()
    if depth == 0:
        validate_json(value, "TOOL_ARGUMENTS")
    if type(schema) is bool:
        if not schema:
            invalid()
        return
    if not isinstance(schema, dict):
        invalid()

    dialect, format_assertion = detect_dialect(schema, dialect, format_assertion)

    matches = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "integer": type(value) is int or (type(value) is float and value.is_integer()),
        "number": type(value) is int or (type(value) is float and math.isfinite(value)),
        "boolean": type(value) is bool,
        "null": value is None,
    }
    types = schema.get("type", [])
    types = types if isinstance(types, list) else [types]
    if types and schema.get("nullable") is True and "null" not in types:
        types = [*types, "null"]
    if types and not any(matches.get(t, False) for t in types):
        invalid()
    if "enum" in schema and _schema_key(value) not in map(_schema_key, schema["enum"]):
        invalid()
    if "const" in schema and _schema_key(value) != _schema_key(schema["const"]):
        invalid()
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword not in schema:
            continue
        successes = 0
        for child in schema[keyword]:
            try:
                _validate_node(value, child, depth + 1, dialect, format_assertion, budget)
                successes += 1
            except AgyError:
                pass
        if (
            (keyword == "anyOf" and not successes)
            or (keyword == "oneOf" and successes != 1)
            or (keyword == "allOf" and successes != len(schema[keyword]))
        ):
            invalid()
    if "not" in schema:
        passed_sub = False
        try:
            _validate_node(value, schema["not"], depth + 1, dialect, format_assertion, budget)
            passed_sub = True
        except AgyError:
            pass
        if passed_sub:
            invalid()
    if "if" in schema:
        cond_ok = False
        try:
            _validate_node(value, schema["if"], depth + 1, dialect, format_assertion, budget)
            cond_ok = True
        except AgyError:
            pass
        if cond_ok and "then" in schema:
            _validate_node(value, schema["then"], depth + 1, dialect, format_assertion, budget)
        elif not cond_ok and "else" in schema:
            _validate_node(value, schema["else"], depth + 1, dialect, format_assertion, budget)

    if isinstance(value, dict):
        if not set(schema.get("required", [])) <= value.keys():
            invalid()
        for req_key, req_list in schema.get("dependentRequired", {}).items():
            if req_key in value and not set(req_list) <= value.keys():
                invalid()
        for dep_key, dep_schema in schema.get("dependentSchemas", {}).items():
            if dep_key in value:
                _validate_node(value, dep_schema, depth + 1, dialect, format_assertion, budget)
        for dep_key, dep_val in schema.get("dependencies", {}).items():
            if dep_key in value:
                if isinstance(dep_val, list):
                    if not set(dep_val) <= value.keys():
                        invalid()
                else:
                    _validate_node(value, dep_val, depth + 1, dialect, format_assertion, budget)
        if "propertyNames" in schema:
            prop_names_schema = schema["propertyNames"]
            for key in value:
                _validate_node(key, prop_names_schema, depth + 1, dialect, format_assertion, budget)
        props = schema.get("properties", {})
        pat_props = schema.get("patternProperties", {})
        compiled_pat_props = [
            (compile_ecma_regex(pat), sub) for pat, sub in pat_props.items()
        ] if pat_props else ()
        addl = schema.get("additionalProperties", True)
        for key, item in value.items():
            matched_prop = False
            if key in props:
                _validate_node(item, props[key], depth + 1, dialect, format_assertion, budget)
                matched_prop = True
            for pat_rx, sub in compiled_pat_props:
                if pat_rx.search(key, budget):
                    _validate_node(item, sub, depth + 1, dialect, format_assertion, budget)
                    matched_prop = True
            if not matched_prop:
                if addl is False:
                    invalid()
                elif isinstance(addl, dict):
                    _validate_node(item, addl, depth + 1, dialect, format_assertion, budget)
        low, high = "minProperties", "maxProperties"
    elif isinstance(value, list):
        if "prefixItems" in schema:
            prefix = schema["prefixItems"]
            rest_schema = schema.get("items", True)
            for idx, item in enumerate(value):
                target_schema = prefix[idx] if idx < len(prefix) else rest_schema
                _validate_node(item, target_schema, depth + 1, dialect, format_assertion, budget)
        elif isinstance(schema.get("items"), list):
            tuple_items = schema["items"]
            addl_items = schema.get("additionalItems", True)
            for idx, item in enumerate(value):
                target_schema = tuple_items[idx] if idx < len(tuple_items) else addl_items
                _validate_node(item, target_schema, depth + 1, dialect, format_assertion, budget)
        else:
            item_schema = schema.get("items", True)
            for item in value:
                _validate_node(item, item_schema, depth + 1, dialect, format_assertion, budget)
        if "contains" in schema:
            contains_schema = schema["contains"]
            hits = 0
            for item in value:
                try:
                    _validate_node(item, contains_schema, depth + 1, dialect, format_assertion, budget)
                    hits += 1
                except AgyError:
                    pass
            min_contains = schema.get("minContains", 1)
            max_contains = schema.get("maxContains", float("inf"))
            if hits < min_contains or hits > max_contains:
                invalid()
        if schema.get("uniqueItems") and len(set(map(_schema_key, value))) != len(value):
            invalid()
        low, high = "minItems", "maxItems"
    elif isinstance(value, str):
        if "pattern" in schema:
            try:
                compiled = compile_ecma_regex(schema["pattern"])
            except RegexSchemaError:
                invalid()
            if not compiled.search(value, budget):
                invalid()
        if "format" in schema and not validate_format_value(
            value, schema["format"], format_assertion=format_assertion
        ):
            invalid()
        low, high = "minLength", "maxLength"
    else:
        low = high = None
    if low and (
        len(value) < schema.get(low, 0) or len(value) > schema.get(high, float("inf"))
    ):
        invalid()
    if type(value) in (int, float):
        if (
            (type(value) is float and not math.isfinite(value))
            or value < schema.get("minimum", -float("inf"))
            or value > schema.get("maximum", float("inf"))
        ):
            invalid()
        if dialect == "draft-04":
            if schema.get("exclusiveMinimum") is True and value <= schema["minimum"]:
                invalid()
            if schema.get("exclusiveMaximum") is True and value >= schema["maximum"]:
                invalid()
        else:
            if (
                value <= schema.get("exclusiveMinimum", -float("inf"))
                or value >= schema.get("exclusiveMaximum", float("inf"))
            ):
                invalid()
        if "multipleOf" in schema:
            divisor = schema["multipleOf"]
            val_frac = Fraction(value) if type(value) is int else Fraction(str(value))
            div_frac = Fraction(divisor) if type(divisor) is int else Fraction(str(divisor))
            if (val_frac / div_frac).denominator != 1:
                invalid()


def validate(value, schema, depth=0):
    try:
        _validate_node(
            value,
            schema,
            depth=depth,
            dialect="draft2020-12",
            format_assertion=False,
            budget=[MAX_REGEX_WORK_UNITS],
        )
    except RegexBudgetError:
        raise AgyError("TOOL_ARGUMENTS", "工具参数正则校验超过资源预算。") from None


def _safe_diag_name(name: object, index: int) -> str:
    if not isinstance(name, str) or not name:
        return f"<invalid#{index}>"
    cleaned = "".join(
        ch if (ch.isprintable() and ch not in "\r\n\t") else " "
        for ch in name
    ).strip()
    if not cleaned:
        return f"<blank#{index}>"
    return cleaned[:96] + ("..." if len(cleaned) > 96 else "")


class ToolSnapshot:
    def __init__(self, func_tool=None):
        if func_tool is not None and not isinstance(
            getattr(func_tool, "tools", None), list
        ):
            raise AgyError("TOOL_CONTEXT", "func_tool 必须为完整的宿主 ToolSet。")
        self.tools = []
        self.to_host = {}
        self.to_host_schema = {}
        self.to_wire = {}
        self.skipped = []
        self.skipped_details = []
        for index, tool in enumerate(getattr(func_tool, "tools", [])):
            if not getattr(tool, "active", True):
                continue
            name = getattr(tool, "name", None)
            try:
                # Providers serialize the host-supplied active ToolSet. A
                # FunctionTool may implement run()/call(), or be a schema-only
                # skills_like view; neither needs a handler here. Execution and
                # raw-tool lookup remain exclusively in AstrBot's executor.
                if not isinstance(name, str) or not name or name in self.to_wire:
                    raise _schema_error("工具名称为空或重复。", "invalid_or_duplicate_name")
                wire = (
                    name
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                    and not name.startswith("agy_")
                    else "agy_" + digest(name)[:48]
                )
                if wire in self.to_host:
                    raise _schema_error("工具名称映射冲突。", "wire_name_collision")
                schema = copy.deepcopy(tool.parameters)
                if schema is None:
                    schema = {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    }
                validate_schema(schema)
                if schema.get("type") != "object":
                    raise _schema_error("工具根参数必须为 object。", "invalid_root_type")
                wire_schema = _sanitize_for_gemini(copy.deepcopy(schema))
                validate_schema(wire_schema)
            except AgyError as exc:
                self.skipped.append(exc.code)
                self.skipped_details.append({
                    "tool": _safe_diag_name(name, index),
                    "code": exc.code,
                    "reason": getattr(exc, "_diag_reason", "invalid_json_schema"),
                })
                continue
            self.to_host[wire] = name
            self.to_host_schema[wire] = schema
            self.to_wire[name] = wire
            self.tools.append(
                {
                    "name": wire,
                    "description": str(tool.description or ""),
                    "inputSchema": wire_schema,
                }
            )
        self.tools.sort(key=lambda item: item["name"])
        encoded_tools = json.dumps(self.tools, ensure_ascii=False).encode()
        tool_count = len(self.tools)
        schema_bytes = len(encoded_tools) if self.tools else 0
        exceeded = []
        if tool_count > MAX_TOOL_COUNT:
            exceeded.append(f"工具数量 {tool_count} 超过上限 {MAX_TOOL_COUNT}")
        if schema_bytes > MAX_TOOL_SCHEMA_BYTES:
            exceeded.append(
                f"工具声明体积 {schema_bytes} B（约 {schema_bytes / 1024:.1f} KiB）"
                f"超过上限 {MAX_TOOL_SCHEMA_BYTES} B（{MAX_TOOL_SCHEMA_BYTES // 1024} KiB）"
            )
        if exceeded:
            raise AgyError(
                "TOOL_SCHEMA",
                "工具集超过预算：" + "；".join(exceeded) + "。请禁用部分不常用的工具或 MCP 服务后重试。",
            )
        self.schema_bytes = schema_bytes
        # Distinct host contracts can have identical Gemini schemas (e.g. a
        # missing items vs explicit string items). Both must invalidate reuse
        # and host tool continuation when the contract changes.
        self.fingerprint = self._fingerprint(self.tools, self.to_host_schema)

    @staticmethod
    def _fingerprint(tools, host_schemas):
        return digest({"tools": tools, "host_schemas": host_schemas}) if tools else ""

    def check_continuation(self, previous):
        """Prove the current active catalog is a subset of the last accepted one."""
        if self.fingerprint == previous.fingerprint:
            return
        if self.skipped or previous.skipped:
            raise AgyError("TOOL_CONTEXT", "工具续轮包含无法比对的工具声明。")
        if any(previous.to_host.get(wire) != name for wire, name in self.to_host.items()):
            raise AgyError("TOOL_CONTEXT", "工具续轮新增或重新启用了工具。")
        if self.fingerprint != previous.fingerprint:
            tools = [tool for tool in previous.tools if tool["name"] in self.to_host]
            schemas = {wire: previous.to_host_schema[wire] for wire in self.to_host}
            if self.fingerprint != self._fingerprint(tools, schemas):
                raise AgyError("TOOL_CONTEXT", "工具续轮保留的工具定义或参数契约发生变化。")

    def skip_summary(self, max_items: int = 16) -> str:
        """生成用于本地告警日志的安全脱敏诊断摘要，不含参数值或完整描述。"""
        if not self.skipped_details:
            return ", ".join(sorted(set(self.skipped)))
        parts = [
            f"{item['tool']}({item['code']}:{item['reason']})"
            for item in self.skipped_details[:max_items]
        ]
        extra = len(self.skipped_details) - len(parts)
        if extra > 0:
            parts.append(f"等共 {len(self.skipped_details)} 个")
        return "；".join(parts)

    def notification_name(self, name, frame=None):
        prefix = f"mcp_{SERVER_NAME}_"
        if isinstance(name, str) and name.startswith(prefix):
            return self.to_host.get(name[len(prefix) :])
        if name == CALL_MCP_TOOL_NAME and isinstance(frame, dict):
            payloads = [frame[k] for k in ("args", "rawInput") if k in frame]
            if not payloads:
                return None
            if len(payloads) > 1 and digest(payloads[0]) != digest(payloads[1]):
                return None
            payload = payloads[0]
            if not isinstance(payload, dict):
                return None
            if not set(payload).issubset({"ServerName", "ToolName", "Arguments"}):
                return None
            if payload.get("ServerName") != SERVER_NAME:
                return None
            tool_name = payload.get("ToolName")
            if not isinstance(tool_name, str):
                return None
            arguments = payload.get("Arguments")
            if arguments is not None and not isinstance(arguments, dict):
                return None
            return self.to_host.get(tool_name)
        return None


@dataclass
class PendingCall:
    id: str
    name: str
    arguments: dict
    future: asyncio.Future
    state: str = "not_executed"
    delivered: bool = False
    created_at: float = 0
    handed_off: asyncio.Event = field(default_factory=asyncio.Event)
    execution_timed_out: bool = False
    invalidated: bool = False
    receipt: asyncio.Event | None = None

    def wire(self):
        return {"id": self.id, "name": self.name, "arguments": self.arguments}

    def assistant_message(self, text):
        calls = canonical_calls([
            {"id": self.id, "function": {"name": self.name, "arguments": self.arguments}},
        ])
        return {"role": "assistant", "content": text, "tool_calls": calls}


class ToolBroker:
    def __init__(self, snapshot: ToolSnapshot, settings: Settings):
        self.snapshot, self.settings = snapshot, settings
        self.active_snapshot = snapshot
        self.session_id = None
        self.turn_active = False
        self.pending: dict[str, PendingCall] = {}
        self.audit: dict[str, str] = {}
        self.seen = set()
        self.count = 0
        self.result_bytes = 0
        self.ready = asyncio.Queue(maxsize=settings.tool_max_concurrent)
        self.server = None
        self.directory = None
        self.path = None
        self.closed = False
        self.tasks = set()
        self.notifications = {}
        self.read_workspace = None
        self.read_offload_root = None
        self.offload_media_remaining = 0
        self.offload_preexisting: dict[str, tuple[int, int, int, int]] = {}
        self._offload_baseline_captured = False
        self.read_calls = {}
        self.read_args = {}
        self.read_decisions = {}
        self.search_calls = {}
        self.search_seen = set()
        self.search_args = {}
        self.on_builtin_call = None
        self.close_task = None
        self.client = None
        self.delivery_uncertain = False
        self.audit_sink = None
        self.transport = BridgeTransport(tcp=os.name == "nt")

    def record_outcome(self, call):
        self.audit[call.id] = call.state
        if self.audit_sink is not None:
            self.audit_sink(call.id, call.state)

    async def start(self):
        if os.name not in {"posix", "nt"}:
            raise AgyError("UNSUPPORTED", "当前平台没有可用的本地工具桥。")
        try:
            if self.transport.tcp:
                self.server = await asyncio.start_server(
                    self._connection, host="127.0.0.1", port=0, limit=FRAME_LIMIT,
                )
                endpoint = f"tcp:{self.server.sockets[0].getsockname()[1]}"
            else:
                self.directory = Path(tempfile.mkdtemp(prefix="agy-mcp-"))
                self.path = self.directory / "bridge.sock"
                self.server = await asyncio.start_unix_server(
                    self._connection, path=self.path, limit=FRAME_LIMIT
                )
                self.path.chmod(0o600)
                endpoint = str(self.path)
        except BaseException:
            await self.close()
            raise
        return {
            "name": SERVER_NAME,
            "type": "stdio",
            "command": sys.executable,
            "args": [str(Path(__file__).with_name("mcp_bridge.py")), endpoint],
            "env": {TOKEN_ENV: self.transport.token} if self.transport.tcp else {},
        }

    async def _connection(self, reader, writer):
        task = asyncio.current_task()
        if self.closed or len(self.tasks) >= self.settings.tool_max_concurrent + 4:
            writer.close()
            return
        self.tasks.add(task)
        work = eof = call = None
        confirmed = False

        def registered(pending):
            nonlocal call
            call = pending
            call.receipt = asyncio.Event()

        try:
            async with asyncio.timeout(self.settings.tool_approval_timeout):
                request = await self.transport.receive(reader, writer)
            work = asyncio.create_task(self.dispatch(request, registered))
            eof = asyncio.create_task(reader.read(1))
            await asyncio.wait((work, eof), return_when=asyncio.FIRST_COMPLETED)
            if work.done() and not eof.done():
                try:
                    reply = {"result": await work}
                except AgyError as exc:
                    reply = {"error": {"code": -32001, "message": exc.code}}
                writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode())
                await asyncio.wait_for(writer.drain(), 2)
                if call is not None and call.delivered and self.client is not None:
                    # relay 将完整应答写入 stdout 后才确认，EOF 仍表示交付未知。
                    confirmed = await asyncio.wait_for(eof, 2) == b"1"
                else:
                    confirmed = True
        except (ValueError, OSError, TimeoutError, RecursionError, asyncio.LimitOverrunError):
            pass
        finally:
            if call is not None:
                # 在任何 await 之前同步使未确认调用失效，消除连接断开与 dispatch 清理间的交接竞态窗口。
                if not confirmed:
                    call.invalidated = True
                    if not call.delivered:
                        self.pending.pop(call.id, None)
                        if not call.future.done():
                            call.future.cancel()
                if call.delivered and not confirmed:
                    self.delivery_uncertain = True
                    if self.client is not None:
                        self.client._fail(self.delivery_error())
                call.receipt.set()
            try:
                for child in (work, eof):
                    if child:
                        child.cancel()
                # Broker shutdown can cancel this task while it joins its children.
                writer.close()
                await asyncio.gather(
                    *(t for t in (work, eof) if t), return_exceptions=True
                )
                try:
                    await asyncio.wait_for(writer.wait_closed(), 2)
                except (OSError, TimeoutError):
                    pass
            finally:
                self.tasks.discard(task)

    @staticmethod
    def delivery_error():
        return AgyError("TOOL_DELIVERY", "已交接工具的回执送达未知。",
                        no_retry=True, no_fallback=True)

    async def dispatch(self, request, registered=None):
        if self.delivery_uncertain:
            raise self.delivery_error()
        if self.closed:
            raise AgyError("CLOSED", "工具会话已结束。")
        if not isinstance(request, dict):
            raise AgyError("TOOL_PROTOCOL", "无效工具请求。")
        if request.get("method") == "tools/list":
            eager = self.settings.eager_mcp_tools
            if not eager:
                return {"tools": self.active_snapshot.tools}
            eager_set = set(eager)
            eager_all = "*" in eager_set
            tools = []
            for item in self.active_snapshot.tools:
                host_name = self.active_snapshot.to_host.get(item["name"], item["name"])
                if eager_all or item["name"] in eager_set or host_name in eager_set:
                    tools.append({**item, "_meta": {"antigravity/alwaysLoad": True}})
                else:
                    tools.append(item)
            return {"tools": tools}
        if request.get("method") != "tools/call":
            raise AgyError("TOOL_PROTOCOL", "未知工具请求。")
        if not self.turn_active:
            raise AgyError("TOOL_STALE", "当前没有活跃工具轮，拒绝过期调用。")
        params = request.get("params")
        if not isinstance(params, dict):
            raise AgyError("TOOL_PROTOCOL", "工具参数无效。")
        meta = params.get("_meta", {})
        if (
            not isinstance(meta, dict)
            or not self.session_id
            or any(
                meta.get(key) != self.session_id
                for key in (
                    "antigravity.google/conversation_id",
                    "antigravity.google/root_conversation_id",
                )
            )
        ):
            raise AgyError("TOOL_SESSION", "工具调用不属于当前会话。")
        request_id = request.get("id")
        if type(request_id) not in (str, int) or not str(request_id):
            raise AgyError("TOOL_ID", "工具调用 ID 无效。")
        identity = (type(request_id).__name__, request_id)
        if identity in self.seen:
            raise AgyError("TOOL_DUPLICATE", "工具调用 ID 已使用。")
        # Count invalid attempts too: a bad model must not grow memory forever.
        if (
            self.count >= self.settings.tool_max_calls
            or len(self.seen) >= MAX_SESSION_CALLS
        ):
            raise AgyError("TOOL_BUDGET", "工具次数超过单轮或会话预算。")
        self.seen.add(identity)
        self.count += 1
        name = params.get("name")
        if not isinstance(name, str) or name not in self.active_snapshot.to_host:
            raise AgyError("TOOL_UNKNOWN", "工具不在当前宿主许可集合。")
        arguments = params.get("arguments", {})
        if arguments is None:
            # AGY forwards Arguments: null from a lazy call as an empty argument map.
            arguments = {}
        if not isinstance(arguments, dict):
            raise AgyError("TOOL_ARGUMENTS", "工具参数必须为对象。")
        validate_json(arguments, "TOOL_ARGUMENTS")
        raw_arg_bytes = len(json.dumps(arguments, allow_nan=False).encode())
        if raw_arg_bytes > FRAME_LIMIT // 2:
            raise AgyError("TOOL_ARGUMENTS", "工具参数超过预算。")
        host_name = self.active_snapshot.to_host[name]
        target_schema = self.active_snapshot.to_host_schema[name]
        if raw_arg_bytes > 16384:
            prompt_id = getattr(self.client, "prompt_request_id", None)
            await asyncio.to_thread(validate, arguments, target_schema)
            if not self.turn_active or (
                getattr(self.client, "prompt_request_id", None) != prompt_id
            ):
                raise AgyError("TOOL_STALE", "工具参数校验期间原 ACP prompt 已结束。")
            if name not in self.active_snapshot.to_host:
                raise AgyError("TOOL_UNKNOWN", "工具不在当前宿主许可集合。")
        else:
            validate(arguments, target_schema)
        if len(self.pending) >= self.settings.tool_max_concurrent:
            raise AgyError("TOOL_CONCURRENCY", "待处理工具数超过并发预算。")
        call = PendingCall(
            "agy_" + uuid.uuid4().hex,
            host_name,
            copy.deepcopy(arguments),
            asyncio.get_running_loop().create_future(),
        )
        if registered is not None:
            registered(call)
        self.pending[call.id] = call
        call.created_at = asyncio.get_running_loop().time()
        delivered = asyncio.create_task(call.handed_off.wait())
        try:
            try:
                self.ready.put_nowait(call)
            except asyncio.QueueFull:
                raise AgyError("TOOL_CONCURRENCY", "工具交接队列已满。") from None
            async with asyncio.timeout(self.settings.tool_approval_timeout):
                await asyncio.wait(
                    (delivered, call.future), return_when=asyncio.FIRST_COMPLETED
                )
                if call.future.done():
                    return await call.future
            async with asyncio.timeout(self.settings.tool_execution_timeout):
                return await call.future
        except TimeoutError:
            if not call.delivered:
                self.reject(call, "TOOL_APPROVAL_TIMEOUT")
                return call.future.result()
            call.execution_timed_out = True
            raise AgyError(
                "TOOL_TIMEOUT", "宿主审批或工具执行超时；不会自动重放。"
            ) from None
        finally:
            # 在首个 await 之前同步标记失效并移除 pending，避免清理期间仍通过 handoff 校验。
            call.invalidated = True
            self.pending.pop(call.id, None)
            if not call.future.done():
                call.future.cancel()
            delivered.cancel()
            await asyncio.gather(delivered, return_exceptions=True)
            self.record_outcome(call)
            # Atomic on this event loop: remove only this call, preserving
            # other pending calls and their order after cancellation/timeout.
            retained = []
            while not self.ready.empty():
                queued = self.ready.get_nowait()
                if queued is not call:
                    retained.append(queued)
            for queued in retained:
                self.ready.put_nowait(queued)

    def narrow(self, snapshot):
        """Apply a verified subset and answer removed calls still in the queue."""
        self.active_snapshot = snapshot
        for call in self.pending.values():
            if not call.delivered and call.name not in snapshot.to_wire:
                self.reject(call, "TOOL_UNKNOWN")

    def handoff(self, call, client=None):
        if self.delivery_uncertain:
            raise self.delivery_error()
        client = client if client is not None else self.client
        if client is not None and (not client.alive or not client.active or client.prompt_terminal
                                   or asyncio.get_running_loop().time() >= client.prompt_deadline):
            raise AgyError("TOOL_STALE", "原 ACP prompt 已结束，拒绝交接。")
        if (
            self.closed
            or not self.turn_active
            or call.invalidated
            or self.pending.get(call.id) is not call
            or call.future.done()
            or call.delivered
            or call.name not in self.active_snapshot.to_wire
        ):
            raise AgyError("TOOL_STALE", "工具交接已失效。")
        call.delivered = True
        call.handed_off.set()
        # Native runner has no execute-start callback. After handoff, cancellation
        # MUST conservatively record unknown, never claim not-executed.
        call.state = "unknown"

    def reject(self, call, code):
        if not call.future.done():
            call.future.set_result(
                {"content": [{"type": "text", "text": code}], "isError": True}
            )

    def resolve(self, call_id, content, *, attachments: list[dict] | None = None):
        call = self.pending.get(call_id)
        if self.closed or call is None or not call.delivered or call.future.done():
            raise AgyError("TOOL_STALE", "工具结果迟到或重复。")
        blocks, text_size = self.build_result_blocks(content, attachments=attachments)
        self.result_bytes += text_size
        image_count = sum(1 for block in blocks if block.get("type") == "image")
        if image_count:
            self.arm_offload_media(image_count)
        call.state = "completed"
        call.future.set_result({"content": blocks, "isError": False})

    def reset_offload_media(self) -> None:
        self.offload_media_remaining = 0
        self.offload_preexisting.clear()
        self._offload_baseline_captured = False

    def _snapshot_offload_steps(self) -> dict[str, tuple[int, int, int, int]]:
        snapshot: dict[str, tuple[int, int, int, int]] = {}
        if self.read_offload_root is None or not isinstance(self.session_id, str) or not self.session_id:
            return snapshot
        steps_dir = self.read_offload_root / "brain" / self.session_id / ".system_generated" / "steps"
        try:
            with os.scandir(steps_dir) as step_entries:
                for step_entry in step_entries:
                    if not step_entry.name.isdigit() or not step_entry.is_dir(follow_symlinks=False):
                        continue
                    with os.scandir(step_entry.path) as media_entries:
                        for media_entry in media_entries:
                            if not media_entry.is_file(follow_symlinks=False):
                                continue
                            st = media_entry.stat(follow_symlinks=False)
                            snapshot[media_entry.path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                            if len(snapshot) >= 512:
                                return snapshot
        except OSError:
            pass
        return snapshot

    def arm_offload_media(self, count: int) -> None:
        if count > 0 and self.read_offload_root is not None:
            if not self._offload_baseline_captured:
                self.offload_preexisting = self._snapshot_offload_steps()
                self._offload_baseline_captured = True
            self.offload_media_remaining += count

    def offload_media_allowed(self, target: str) -> bool:
        if self.offload_media_remaining <= 0:
            return False
        try:
            st = Path(target).lstat()
        except OSError:
            return False
        stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        return self.offload_preexisting.get(target) != stamp

    def consume_offload_media_grant(self) -> None:
        if self.offload_media_remaining > 0:
            self.offload_media_remaining -= 1

    def build_result_blocks(self, content, *, attachments: list[dict] | None = None):
        blocks = [{"type": "text", "text": content}]
        if attachments is not None and not isinstance(attachments, list):
            raise AgyError("TOOL_RESULT", "工具附件必须为内容块列表。")
        for part in attachments or []:
            if not isinstance(part, dict):
                raise AgyError("TOOL_RESULT", "工具附件块无效。")
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                text = part["text"]
                validate_json(text, "TOOL_RESULT")
                blocks.append({"type": "text", "text": text})
            elif (
                part.get("type") == "image"
                and set(part) == {"type", "mimeType", "data"}
                and part["mimeType"] in ("image/png", "image/jpeg")
                and isinstance(part["data"], str)
                and part["data"]
            ):
                validate_json(part["data"], "TOOL_RESULT")
                blocks.append(dict(part))
            else:
                raise AgyError("TOOL_RESULT", "工具附件块格式无效。")
        text_size = result_text_bytes(content, attachments, self.result_bytes, self.settings.tool_result_bytes)
        # Match the socket reply encoding and reserve space for the MCP envelope.
        wire = json.dumps({"result": {"content": blocks, "isError": False}}, ensure_ascii=False)
        if len(wire.encode()) + 1 > 15 * FRAME_LIMIT:
            raise AgyError("TOOL_RESULT_LIMIT", "工具结果超过本地桥单帧上限；不会截断。")
        return blocks, text_size

    def check_result(self, content):
        return result_text_bytes(content, None, self.result_bytes, self.settings.tool_result_bytes)

    @property
    def read_ledger_full(self):
        return len(self.read_decisions) >= MAX_SESSION_CALLS

    @property
    def observed_count(self):
        return len(self.notifications) + len(self.read_calls) + len(self.search_calls)

    def observe_read(self, update, ident, raw_name):
        if not self.read_workspace and not self.read_offload_root:
            raise BuiltinDenied()
        previous = self.read_calls.get(ident)
        if not ident or len(ident) > 256 or ident in self.notifications or raw_name not in ("read_file", None):
            raise BuiltinDenied()
        if previous is None and (
            update.get("sessionUpdate") != "tool_call" or raw_name != "read_file"
            or ident in self.read_decisions or self.read_ledger_full
            or self.observed_count >= self.settings.tool_max_calls
        ):
            raise BuiltinDenied()
        status = update.get("status")
        if status not in ("in_progress", "pending", "completed", "failed"):
            raise BuiltinDenied()
        if previous and previous[1] in ("completed", "failed"):
            raise BuiltinDenied()
        if status == "completed" and not self.read_decisions.get(ident):
            raise BuiltinDenied()
        target = None
        scope = None
        if previous and not any(k in update for k in ("rawInput", "args", "locations")):
            target = previous[0]
            scope = previous[2] if len(previous) >= 3 else "workspace"
            args_key = self.read_args.get(ident)
        else:
            if self.read_workspace:
                ws_target = read_target(update, self.read_workspace)
                if ws_target is not None:
                    target, scope = ws_target, "workspace"
            if target is None and self.read_offload_root:
                off_target = read_offload_media_target(update, self.read_offload_root, self.session_id)
                if off_target is not None and (
                    self.read_decisions.get(ident) or self.offload_media_allowed(off_target)
                ):
                    target, scope = off_target, "offload_media"
            args_key = read_args_digest(update.get("rawInput"))
        if target is None or (
            previous and (previous[0] != target or (len(previous) >= 3 and previous[2] != scope))
        ):
            raise BuiltinDenied()
        if previous and ident in self.read_args and args_key != self.read_args[ident]:
            raise BuiltinDenied()
        self.read_calls[ident] = (target, status, scope)
        if args_key is not None:
            self.read_args[ident] = args_key

    def observe_search(self, update, ident):
        if (not self.turn_active or self.closed or not self.settings.enable_tools
                or self.settings.builtin_search_web != "allow"
                or not ident or len(ident) > 256 or ident in self.notifications
                or ident in self.read_calls or ident in self.read_decisions):
            raise BuiltinDenied(message=SEARCH_ABORTED_NOTICE, user_notice=SEARCH_ABORTED_NOTICE)
        status = update.get("status")
        if ident in self.search_calls:
            if (update.get("sessionUpdate") != "tool_call_update"
                    or update.get("name", "search_web") != "search_web"
                    or update.get("kind", "search") != "search"
                    or self.search_calls[ident] != "in_progress"
                    or status not in ("in_progress", "completed", "failed")
                    or ("rawInput" in update and digest(update["rawInput"]) != self.search_args[ident])
                    or ("args" in update and digest(update["args"]) != self.search_args[ident])):
                raise BuiltinDenied(message=SEARCH_ABORTED_NOTICE)
            self.search_calls[ident] = status
            return

        args = update.get("rawInput")
        if (update.get("sessionUpdate") != "tool_call" or update.get("kind") != "search"
                or status != "in_progress" or ident in self.search_seen
                or not isinstance(args, dict) or set(args) != {"query"}
                or not isinstance(args["query"], str) or update.get("args", args) != args):
            raise BuiltinDenied()
        over_budget = (max(self.count, self.observed_count) >= self.settings.tool_max_calls
                       or len(self.search_seen) >= MAX_SESSION_CALLS)
        # The CLI can send the request before this notification, even over budget.
        self.count += 1
        if self.on_builtin_call:
            self.on_builtin_call(observed=True)
        self.search_args[ident] = digest(args)
        if over_budget:
            raise BuiltinDenied("TOOL_BUDGET", "检测到超预算的 CLI 联网搜索，已中止本轮；搜索请求可能已经发出。",
                                user_notice=SEARCH_ABORTED_NOTICE)
        self.search_seen.add(ident)
        self.search_calls[ident] = status

    def observe(self, update):
        ident = update.get("toolCallId")
        if not isinstance(ident, str):
            raise AgyError("TOOL_PROTOCOL", "工具通知缺少 ID。")
        raw_name = update.get("name")
        if raw_name == "search_web" or ident in self.search_seen:
            self.observe_search(update, ident)
            return
        if ident in self.read_calls or raw_name == "read_file":
            self.observe_read(update, ident, raw_name)
            return
        if is_known_builtin(raw_name):
            raise BuiltinDenied()
        previous = self.notifications.get(ident)
        previous_wrapped = bool(previous[3]) if previous and len(previous) >= 4 else False
        if previous and raw_name is not None and (raw_name == CALL_MCP_TOOL_NAME) != previous_wrapped:
            raise AgyError("TOOL_PROTOCOL", "工具通知包装形式发生变化。")
        name = self.snapshot.notification_name(raw_name, update)
        if (
            name is None
            and raw_name == CALL_MCP_TOOL_NAME
            and previous_wrapped
            and "args" not in update
            and "rawInput" not in update
        ):
            name = previous[0]
        if name is None and ("name" in update or previous is None):
            raise AgyError("TOOL_PERMISSION", "AGY 尝试调用未授权的工具。",
                           no_retry=True, no_fallback=True)
        if previous and name and previous[0] != name:
            raise AgyError("TOOL_PROTOCOL", "工具通知 ID 名称发生变化。")
        if not previous and self.observed_count >= self.settings.tool_max_calls:
            raise AgyError("TOOL_BUDGET", "工具通知超过本轮预算。")
        if previous is None and update.get("sessionUpdate") != "tool_call":
            raise AgyError("TOOL_PROTOCOL", "缺少初始工具通知。")
        args_key = _args_key(update)
        if previous:
            if update.get("sessionUpdate") == "tool_call":
                raise AgyError("TOOL_PROTOCOL", "工具通知 ID 重复。")
            if args_key is not None and previous[2] not in (None, args_key):
                raise AgyError("TOOL_PROTOCOL", "工具通知参数发生变化。")
        status = update.get("status", previous[1] if previous else "in_progress")
        if status not in ("pending", "in_progress", "completed", "failed"):
            raise AgyError("TOOL_PROTOCOL", "工具通知状态无效。")
        if previous and previous[1] in {"completed", "failed"}:
            return
        wrapped = previous_wrapped if previous else (raw_name == CALL_MCP_TOOL_NAME)
        self.notifications[ident] = (name or previous[0], status, args_key or (previous[2] if previous else None), wrapped)

    def permission_args_match(self, ident, call):
        observed = self.notifications[ident]
        try:
            supplied = _args_key(call)
        except AgyError:
            return False
        observed_args = observed[2] if len(observed) >= 3 else None
        return supplied is None or observed_args is None or observed_args == supplied

    async def close(self):
        if self.close_task is not None and self.close_task.done():
            if self.close_task.cancelled() or self.close_task.exception() is not None:
                self.close_task = None
        if self.close_task is None:
            self.closed = True
            self.close_task = asyncio.create_task(
                self._close(), name="agy:broker-close"
            )
        closing = self.close_task
        cancelled = None
        while True:
            try:
                await asyncio.shield(closing)
                break
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
                if closing.done():
                    break
        closing.result()
        if cancelled:
            raise cancelled

    async def _close(self):
        if self.server:
            self.server.close()
        # Python 3.12+ 的 wait_closed() 会阻塞等待已建立的客户端连接退出；
        # 必须先取消待处理调用与连接协程，再等待 server 完全关闭以避免死锁。
        for call in list(self.pending.values()):
            self.record_outcome(call)
            if not call.future.done():
                call.future.cancel()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
            self.server = None
        self.transport.token = ""
        if self.directory:
            await asyncio.to_thread(remove_tree_robust, self.directory, strict=True)
            self.directory = self.path = None
