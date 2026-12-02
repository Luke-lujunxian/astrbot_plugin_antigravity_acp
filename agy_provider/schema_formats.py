"""面向不同 JSON Schema 方言的 format 语义判定与纯标准库校验器。"""

from __future__ import annotations

from datetime import date
import ipaddress
import re
from urllib.parse import urlsplit

from .schema_regex import RegexSchemaError, compile_ecma_regex

MAX_FORMAT_NAME_LENGTH = 128
MAX_FORMAT_VALUE_LENGTH = 8192

_VOCAB_2020_FORMAT_ASSERTION = "https://json-schema.org/draft/2020-12/vocab/format-assertion"
_VOCAB_2019_FORMAT = "https://json-schema.org/draft/2019-09/vocab/format"

_DATE_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_TIME_RE = re.compile(
    r"\A([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]+)?(?:[Zz]|([+-])([0-9]{2}):([0-9]{2}))\Z"
)
_DURATION_RE = re.compile(
    r"\AP(?:[0-9]+W|(?:[0-9]+Y)?(?:[0-9]+M)?(?:[0-9]+D)?(?:T(?:[0-9]+H)?(?:[0-9]+M)?(?:[0-9]+S)?)?)\Z"
)
_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_SCHEME_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*\Z")
_HOST_LABEL_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_LOCAL_ATOM_RE = re.compile(r"\A[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+\Z")
_REL_JP_RE = re.compile(r"\A(?:0|[1-9][0-9]*)(#|(?:\/.*))?\Z", re.DOTALL)


def detect_dialect(
    schema: dict,
    inherited_dialect: str = "draft2020-12",
    inherited_format_assertion: bool = False,
) -> tuple[str, bool]:
    """根据 $schema 与 $vocabulary 解析当前节点适用的方言及 format 校验模式。

    - Draft-04 / Draft-06 / Draft-07：启用已知标准 format 语义校验（未知 format 仍放行）。
    - Draft 2019-09 / Draft 2020-12（及省略 $schema 的默认 2020-12 上下文）：
      默认遵循 format-annotation 仅作标注，除非 $vocabulary 显式开启 format-assertion。
    """
    dialect = inherited_dialect
    format_assertion = inherited_format_assertion

    raw_schema = schema.get("$schema")
    if isinstance(raw_schema, str):
        uri = raw_schema.strip().lower().rstrip("#")
        if "draft-04" in uri:
            dialect = "draft-04"
            format_assertion = True
        elif "draft-06" in uri:
            dialect = "draft-06"
            format_assertion = True
        elif "draft-07" in uri:
            dialect = "draft-07"
            format_assertion = True
        elif "2019-09" in uri:
            dialect = "draft2019-09"
            format_assertion = False
        elif "2020-12" in uri:
            dialect = "draft2020-12"
            format_assertion = False
        else:
            dialect = "custom"
            format_assertion = False

    vocab = schema.get("$vocabulary")
    if isinstance(vocab, dict):
        if _VOCAB_2020_FORMAT_ASSERTION in vocab:
            format_assertion = bool(vocab[_VOCAB_2020_FORMAT_ASSERTION])
        elif _VOCAB_2019_FORMAT in vocab:
            format_assertion = bool(vocab[_VOCAB_2019_FORMAT])

    return dialect, format_assertion


def _is_date(value: str) -> bool:
    if not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_time(value: str) -> bool:
    match = _TIME_RE.match(value)
    if not match:
        return False
    hh, mm, ss = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 60):
        return False
    if match.group(4) is not None:
        oh, om = int(match.group(5)), int(match.group(6))
        if not (0 <= oh <= 23 and 0 <= om <= 59):
            return False
    return True


def _is_date_time(value: str) -> bool:
    for sep in ("T", "t"):
        if sep in value:
            head, tail = value.split(sep, 1)
            return _is_date(head) and _is_time(tail)
    return False


def _is_duration(value: str) -> bool:
    if value in ("P", "PT") or value.endswith("T"):
        return False
    return bool(_DURATION_RE.match(value))


def _is_ipv4(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    try:
        ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return True


def _is_ipv6(value: str) -> bool:
    if not value or "%" in value or any(ch.isspace() for ch in value):
        return False
    try:
        ipaddress.IPv6Address(value)
    except ipaddress.AddressValueError:
        return False
    return True


def _is_ascii_hostname(value: str) -> bool:
    if not value or len(value) > 253:
        return False
    labels = value.split(".")
    if any(not label or not _HOST_LABEL_RE.match(label) for label in labels):
        return False
    # 拒绝纯数字顶级域，同时兼容单标签主机名需至少含非数字或合法标签。
    if len(labels) >= 1 and labels[-1].isdigit():
        return False
    return True


def _is_idn_hostname(value: str) -> bool:
    if not value or len(value) > 253 or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    if value.startswith(".") or value.endswith(".") or ".." in value:
        return False
    try:
        ascii_host = value.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return _is_ascii_hostname(ascii_host)


def _split_email(value: str, *, allow_idn: bool) -> tuple[str, str] | None:
    if not value or len(value) > 320 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return None
    if not allow_idn and not value.isascii():
        return None
    if value.startswith('"'):
        # 线性扫描带引号的 local-part（RFC 5322/6531 允许引号内包含空格）。
        escaped = False
        end_quote = -1
        for i in range(1, len(value)):
            ch = value[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == '"':
                end_quote = i
                break
        if end_quote <= 0 or end_quote + 1 >= len(value) or value[end_quote + 1] != "@":
            return None
        local = value[:end_quote + 1]
        domain = value[end_quote + 2:]
        return local, domain
    if value.count("@") != 1:
        return None
    local, domain = value.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    if allow_idn:
        if not all(
            part and not any(c.isspace() or c in '@<>()[],;:\\"' for c in part)
            for part in local.split(".")
        ):
            return None
    elif not all(_LOCAL_ATOM_RE.match(part) for part in local.split(".")):
        return None
    return local, domain


def _is_email(value: str, *, allow_idn: bool) -> bool:
    parts = _split_email(value, allow_idn=allow_idn)
    if parts is None:
        return False
    _, domain = parts
    if domain.startswith("[") and domain.endswith("]"):
        inner = domain[1:-1]
        if inner.lower().startswith("ipv6:"):
            return _is_ipv6(inner[5:])
        return _is_ipv4(inner)
    return _is_idn_hostname(domain) if allow_idn else _is_ascii_hostname(domain)


def _valid_percent_escapes(text: str) -> bool:
    idx = 0
    length = len(text)
    hex_chars = "0123456789abcdefABCDEF"
    while True:
        pos = text.find("%", idx)
        if pos < 0:
            return True
        if pos + 2 >= length or text[pos + 1] not in hex_chars or text[pos + 2] not in hex_chars:
            return False
        idx = pos + 3


_URI_DISALLOWED_CHARS = frozenset('<>"\\{}|^`')


def _is_uri(value: str, *, require_scheme: bool, allow_unicode: bool) -> bool:
    if not value and require_scheme:
        return False
    if not allow_unicode and not value.isascii():
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch in _URI_DISALLOWED_CHARS for ch in value):
        return False
    if not _valid_percent_escapes(value):
        return False
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    if require_scheme and not _SCHEME_RE.match(parsed.scheme):
        return False
    if parsed.scheme and not _SCHEME_RE.match(parsed.scheme):
        return False
    # RFC 3986 §4.2：相对引用若无 scheme 且不以 /、?、# 开头，首段路径不能包含 ':'
    if not parsed.scheme and not parsed.netloc and not value.startswith(("/", "?", "#")):
        first_segment = parsed.path.split("/", 1)[0]
        if ":" in first_segment:
            return False
    # 非法的独立 '[' 或 ']'（非 IPv6 字面量）由 urlsplit 或下面检查拦截。
    if ("[" in parsed.path or "]" in parsed.path or "[" in parsed.query or "]" in parsed.query
            or "[" in parsed.fragment or "]" in parsed.fragment):
        return False
    return True


def _is_uri_template(value: str) -> bool:
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value):
        return False
    in_expr = False
    expr_len = 0
    for ch in value:
        if ch == "{":
            if in_expr:
                return False
            in_expr = True
            expr_len = 0
        elif ch == "}":
            if not in_expr or expr_len == 0:
                return False
            in_expr = False
        elif in_expr:
            expr_len += 1
    return not in_expr


def _is_json_pointer(value: str) -> bool:
    if value == "":
        return True
    if not value.startswith("/"):
        return False
    idx = 0
    length = len(value)
    while True:
        pos = value.find("~", idx)
        if pos < 0:
            return True
        if pos + 1 >= length or value[pos + 1] not in ("0", "1"):
            return False
        idx = pos + 2


def _is_relative_json_pointer(value: str) -> bool:
    match = _REL_JP_RE.match(value)
    if not match:
        return False
    tail = match.group(1)
    if tail is None or tail == "#":
        return True
    return _is_json_pointer(tail)


def _is_regex(value: str) -> bool:
    try:
        compile_ecma_regex(value)
    except RegexSchemaError:
        return False
    return True


_FORMAT_CHECKERS = {
    "date": _is_date,
    "time": _is_time,
    "date-time": _is_date_time,
    "duration": _is_duration,
    "ipv4": _is_ipv4,
    "ipv6": _is_ipv6,
    "uuid": lambda v: bool(_UUID_RE.match(v)),
    "hostname": _is_ascii_hostname,
    "idn-hostname": _is_idn_hostname,
    "email": lambda v: _is_email(v, allow_idn=False),
    "idn-email": lambda v: _is_email(v, allow_idn=True),
    "uri": lambda v: _is_uri(v, require_scheme=True, allow_unicode=False),
    "uri-reference": lambda v: _is_uri(v, require_scheme=False, allow_unicode=False),
    "iri": lambda v: _is_uri(v, require_scheme=True, allow_unicode=True),
    "iri-reference": lambda v: _is_uri(v, require_scheme=False, allow_unicode=True),
    "uri-template": _is_uri_template,
    "json-pointer": _is_json_pointer,
    "relative-json-pointer": _is_relative_json_pointer,
    "regex": _is_regex,
}


def validate_format_value(value: str, fmt: str, *, format_assertion: bool) -> bool:
    """按方言策略校验字符串 format。未启用的标注模式或未知 format 一律放行。"""
    if not format_assertion:
        return True
    checker = _FORMAT_CHECKERS.get(fmt)
    if checker is None:
        return True
    if len(value) > MAX_FORMAT_VALUE_LENGTH:
        return False
    return checker(value)
