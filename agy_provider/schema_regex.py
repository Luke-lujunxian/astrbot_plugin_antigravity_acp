"""面向 JSON Schema 的纯标准库 ReDoS 防护型 ECMA-262 正则编译器与匹配器。"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
import threading
import unicodedata

MAX_PATTERN_LENGTH = 1024
MAX_AST_DEPTH = 32
MAX_QUANTIFIER_BOUND = 1024
MAX_NFA_STATES = 1024
MAX_CHARCLASS_ITEMS = 256
MAX_DFA_STATES = 512
MAX_REGEX_WORK_UNITS = 1_000_000

_MAX_CODEPOINT = 0x10FFFF

_OP_CHAR = 0
_OP_SPLIT = 1
_OP_ANCHOR = 2
_OP_LOOKAHEAD = 3
_OP_MATCH = 4

_ANCHOR_START = 1
_ANCHOR_END = 2
_ANCHOR_WORD = 3
_ANCHOR_NON_WORD = 4

_DIGIT_RANGES = ((48, 57),)
_WORD_RANGES = ((48, 57), (65, 90), (95, 95), (97, 122))
_SPACE_RANGES = (
    (9, 13),
    (32, 32),
    (160, 160),
    (5760, 5760),
    (8192, 8202),
    (8232, 8233),
    (8239, 8239),
    (8287, 8287),
    (12288, 12288),
    (65279, 65279),
)
_DOT_EXCLUDED = ((10, 10), (13, 13), (8232, 8233))
_ALL_RANGES = ((0, _MAX_CODEPOINT),)

_UNICODE_CATEGORIES = frozenset({
    "L", "Lu", "Ll", "Lt", "Lm", "Lo",
    "M", "Mn", "Mc", "Me",
    "N", "Nd", "Nl", "No",
    "P", "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po",
    "S", "Sm", "Sc", "Sk", "So",
    "Z", "Zs", "Zl", "Zp",
    "C", "Cc", "Cf", "Cs", "Co", "Cn",
})
_UNICODE_ALIASES = {
    "Letter": "L",
    "Mark": "M",
    "Number": "N",
    "Punctuation": "P",
    "Symbol": "S",
    "Separator": "Z",
    "Other": "C",
}

_SYNTAX_ESCAPES = frozenset("^$\\.*+?()[]{}|/-")


class RegexSchemaError(ValueError):
    """正则编译期错误：语法非法、包含非正则回溯特性或超出复杂度预算。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class RegexBudgetError(RuntimeError):
    """正则运行期资源预算耗尽。"""


def _merge_ranges(ranges: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    if not ranges:
        return ()
    ordered = sorted(ranges)
    merged: list[tuple[int, int]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return tuple(merged)


def _complement_ranges(ranges: tuple[tuple[int, int], ...]) -> tuple[tuple[int, int], ...]:
    if not ranges:
        return _ALL_RANGES
    result: list[tuple[int, int]] = []
    cursor = 0
    for lo, hi in ranges:
        if cursor < lo:
            result.append((cursor, lo - 1))
        cursor = hi + 1
    if cursor <= _MAX_CODEPOINT:
        result.append((cursor, _MAX_CODEPOINT))
    return tuple(result)


_NOT_DIGIT_RANGES = _complement_ranges(_DIGIT_RANGES)
_NOT_WORD_RANGES = _complement_ranges(_WORD_RANGES)
_NOT_SPACE_RANGES = _complement_ranges(_SPACE_RANGES)
_DOT_RANGES = _complement_ranges(_DOT_EXCLUDED)


@dataclass(frozen=True)
class _Predicate:
    ranges: tuple[tuple[int, int], ...]
    props: tuple[tuple[str, bool], ...] = ()
    negated_props: bool = False

    def matches(self, ch: str) -> bool:
        cp = ord(ch)
        if self.ranges:
            lo = 0
            hi = len(self.ranges) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                r_lo, r_hi = self.ranges[mid]
                if cp < r_lo:
                    hi = mid - 1
                elif cp > r_hi:
                    lo = mid + 1
                else:
                    return not self.negated_props
        if self.props:
            cat = unicodedata.category(ch)
            hit = any(
                (cat == name if len(name) == 2 else cat[0] == name) == positive
                for name, positive in self.props
            )
            return not hit if self.negated_props else hit
        return self.negated_props


_ANY_PRED = _Predicate(_ALL_RANGES)
_DOT_PRED = _Predicate(_DOT_RANGES)


def _is_word_cp(cp: int) -> bool:
    return (
        48 <= cp <= 57
        or 65 <= cp <= 90
        or cp == 95
        or 97 <= cp <= 122
    )


# AST 节点定义
@dataclass(frozen=True)
class _AstEmpty:
    pass


@dataclass(frozen=True)
class _AstChar:
    pred: _Predicate


@dataclass(frozen=True)
class _AstAnchor:
    kind: int


@dataclass(frozen=True)
class _AstLookahead:
    positive: bool
    sub: object


@dataclass(frozen=True)
class _AstSeq:
    items: tuple[object, ...]


@dataclass(frozen=True)
class _AstAlt:
    branches: tuple[object, ...]


@dataclass(frozen=True)
class _AstRepeat:
    node: object
    min_rep: int
    max_rep: int | None


class _Parser:
    def __init__(self, pattern: str):
        self.pattern = pattern
        self.length = len(pattern)
        self.pos = 0
        self.depth = 0
        self.group_names: set[str] = set()

    def parse(self) -> object:
        ast = self._parse_alt(allow_lookahead=True, at_zero=False)
        if self.pos != self.length:
            raise RegexSchemaError("invalid_pattern", "正则表达式存在未匹配的右括号。")
        return ast

    def _parse_alt(self, *, allow_lookahead: bool, at_zero: bool) -> object:
        branches = [self._parse_seq(allow_lookahead=allow_lookahead, at_zero=at_zero)]
        while self.pos < self.length and self.pattern[self.pos] == "|":
            self.pos += 1
            branches.append(self._parse_seq(allow_lookahead=allow_lookahead, at_zero=at_zero))
        if len(branches) == 1:
            return branches[0]
        return _AstAlt(tuple(branches))

    def _parse_seq(self, *, allow_lookahead: bool, at_zero: bool) -> object:
        items: list[object] = []
        zero_state = at_zero
        while self.pos < self.length:
            ch = self.pattern[self.pos]
            if ch in (")", "|"):
                break
            if ch in ("*", "+", "?"):
                raise RegexSchemaError("invalid_pattern", "正则量词缺少修饰对象。")
            if ch == "{":
                raise RegexSchemaError("invalid_pattern", "正则量词缺少修饰对象。")

            atom, is_assertion = self._parse_atom(allow_lookahead=allow_lookahead, at_zero=zero_state)
            if self.pos < self.length and self.pattern[self.pos] in ("*", "+", "?", "{"):
                if is_assertion:
                    raise RegexSchemaError("invalid_pattern", "ECMA-262 正则不允许对断言使用量词。")
                atom = self._parse_quantifier(atom)
                zero_state = False
            elif isinstance(atom, _AstAnchor) and atom.kind == _ANCHOR_START and not items:
                zero_state = True
            elif isinstance(atom, _AstLookahead):
                # 零宽前瞻不消耗字符，仍停留在字符串索引 0。
                pass
            elif isinstance(atom, _AstEmpty):
                pass
            else:
                zero_state = False
            items.append(atom)

        if not items:
            return _AstEmpty()
        if len(items) == 1:
            return items[0]
        return _AstSeq(tuple(items))

    def _parse_atom(self, *, allow_lookahead: bool, at_zero: bool) -> tuple[object, bool]:
        ch = self.pattern[self.pos]
        if ch == "^":
            self.pos += 1
            return _AstAnchor(_ANCHOR_START), True
        if ch == "$":
            self.pos += 1
            return _AstAnchor(_ANCHOR_END), True
        if ch == ".":
            self.pos += 1
            return _AstChar(_DOT_PRED), False
        if ch == "[":
            return _AstChar(self._parse_char_class()), False
        if ch == "(":
            return self._parse_group(allow_lookahead=allow_lookahead, at_zero=at_zero)
        if ch == "\\":
            return self._parse_escape_outside()
        self.pos += 1
        cp = ord(ch)
        return _AstChar(_Predicate(((cp, cp),))), False

    def _parse_group(self, *, allow_lookahead: bool, at_zero: bool) -> tuple[object, bool]:
        self.pos += 1  # 跳过 '('
        self.depth += 1
        if self.depth > MAX_AST_DEPTH:
            raise RegexSchemaError("unsafe_pattern", "正则表达式括号嵌套过深。")
        try:
            is_lookahead = False
            positive_la = True
            if self.pos < self.length and self.pattern[self.pos] == "?":
                self.pos += 1
                if self.pos >= self.length:
                    raise RegexSchemaError("invalid_pattern", "正则分组语法不完整。")
                kind = self.pattern[self.pos]
                if kind == ":":
                    self.pos += 1
                elif kind in ("=", "!"):
                    if not allow_lookahead or not at_zero:
                        raise RegexSchemaError(
                            "unsafe_pattern",
                            "仅允许在行首 ^ 锚定位置使用非嵌套前瞻断言。",
                        )
                    is_lookahead = True
                    positive_la = kind == "="
                    self.pos += 1
                elif kind == "<":
                    self.pos += 1
                    if self.pos < self.length and self.pattern[self.pos] in ("=", "!"):
                        raise RegexSchemaError("unsafe_pattern", "不支持后行断言正则特性。")
                    end_name = self.pattern.find(">", self.pos)
                    if end_name <= self.pos:
                        raise RegexSchemaError("invalid_pattern", "命名捕获组名称无效。")
                    name = self.pattern[self.pos:end_name]
                    if not all(c.isalnum() or c in "_$" for c in name) or name[0].isdigit():
                        raise RegexSchemaError("invalid_pattern", "命名捕获组名称无效。")
                    if name in self.group_names:
                        raise RegexSchemaError("invalid_pattern", "命名捕获组名称重复。")
                    self.group_names.add(name)
                    self.pos = end_name + 1
                else:
                    raise RegexSchemaError("invalid_pattern", "不支持的正则分组语法。")

            if is_lookahead:
                body = self._parse_alt(allow_lookahead=False, at_zero=False)
                if self.pos >= self.length or self.pattern[self.pos] != ")":
                    raise RegexSchemaError("invalid_pattern", "正则表达式缺少右括号。")
                self.pos += 1
                return _AstLookahead(positive_la, body), True

            # 分组内可能出现无量词 ^ 锚定传播；一旦带量词会在 _parse_seq 中被拦截或重判，
            # 因此只允许在最外层 ^ 后立即跟随未量化的前瞻，分组内部统一禁用前瞻以免被外层量词包裹。
            body = self._parse_alt(allow_lookahead=False, at_zero=False)
            if self.pos >= self.length or self.pattern[self.pos] != ")":
                raise RegexSchemaError("invalid_pattern", "正则表达式缺少右括号。")
            self.pos += 1
            return body, False
        finally:
            self.depth -= 1

    def _parse_quantifier(self, atom: object) -> object:
        ch = self.pattern[self.pos]
        if ch == "*":
            self.pos += 1
            min_rep, max_rep = 0, None
        elif ch == "+":
            self.pos += 1
            min_rep, max_rep = 1, None
        elif ch == "?":
            self.pos += 1
            min_rep, max_rep = 0, 1
        else:
            # '{m}', '{m,}', '{m,n}'
            self.pos += 1
            min_start = self.pos
            while self.pos < self.length and "0" <= self.pattern[self.pos] <= "9":
                self.pos += 1
            if self.pos == min_start or self.pos >= self.length:
                raise RegexSchemaError("invalid_pattern", "正则次数限定符格式无效。")
            min_rep = int(self.pattern[min_start:self.pos])
            if min_rep > MAX_QUANTIFIER_BOUND:
                raise RegexSchemaError("unsafe_pattern", "正则次数限定符超过安全预算。")
            if self.pattern[self.pos] == "}":
                self.pos += 1
                max_rep = min_rep
            elif self.pattern[self.pos] == ",":
                self.pos += 1
                if self.pos < self.length and self.pattern[self.pos] == "}":
                    self.pos += 1
                    max_rep = None
                else:
                    max_start = self.pos
                    while self.pos < self.length and "0" <= self.pattern[self.pos] <= "9":
                        self.pos += 1
                    if self.pos == max_start or self.pos >= self.length or self.pattern[self.pos] != "}":
                        raise RegexSchemaError("invalid_pattern", "正则次数限定符格式无效。")
                    max_rep = int(self.pattern[max_start:self.pos])
                    self.pos += 1
                    if max_rep > MAX_QUANTIFIER_BOUND:
                        raise RegexSchemaError("unsafe_pattern", "正则次数限定符超过安全预算。")
                    if max_rep < min_rep:
                        raise RegexSchemaError("invalid_pattern", "正则次数限定符下界大于上界。")
            else:
                raise RegexSchemaError("invalid_pattern", "正则次数限定符格式无效。")

        if self.pos < self.length and self.pattern[self.pos] == "?":
            # 非贪婪修饰对布尔存在性匹配结果无影响，合法跳过即可。
            self.pos += 1
        if self.pos < self.length and self.pattern[self.pos] in ("*", "+", "?", "{"):
            raise RegexSchemaError("invalid_pattern", "不允许连续堆叠正则量词。")
        return _AstRepeat(atom, min_rep, max_rep)

    def _read_hex(self, count: int) -> int:
        if self.pos + count > self.length:
            raise RegexSchemaError("invalid_pattern", "正则十六进制转义不完整。")
        chunk = self.pattern[self.pos:self.pos + count]
        try:
            value = int(chunk, 16)
        except ValueError:
            raise RegexSchemaError("invalid_pattern", "正则十六进制转义无效。") from None
        if any(c not in "0123456789abcdefABCDEF" for c in chunk):
            raise RegexSchemaError("invalid_pattern", "正则十六进制转义无效。")
        self.pos += count
        return value

    def _read_unicode_escape(self) -> int:
        if self.pos < self.length and self.pattern[self.pos] == "{":
            self.pos += 1
            start = self.pos
            while self.pos < self.length and self.pattern[self.pos] in "0123456789abcdefABCDEF":
                self.pos += 1
            if self.pos == start or self.pos >= self.length or self.pattern[self.pos] != "}":
                raise RegexSchemaError("invalid_pattern", "正则 Unicode 码点转义无效。")
            if self.pos - start > 6:
                raise RegexSchemaError("invalid_pattern", "正则 Unicode 码点超出范围。")
            cp = int(self.pattern[start:self.pos], 16)
            self.pos += 1
            if cp > _MAX_CODEPOINT:
                raise RegexSchemaError("invalid_pattern", "正则 Unicode 码点超出范围。")
            return cp
        return self._read_hex(4)

    def _read_property_escape(self, positive: bool) -> _Predicate:
        if self.pos >= self.length or self.pattern[self.pos] != "{":
            raise RegexSchemaError("invalid_pattern", "正则 Unicode 属性转义缺少大括号。")
        self.pos += 1
        end = self.pattern.find("}", self.pos)
        if end <= self.pos:
            raise RegexSchemaError("invalid_pattern", "正则 Unicode 属性转义无效。")
        raw = self.pattern[self.pos:end]
        self.pos = end + 1
        if raw.startswith("General_Category="):
            raw = raw.split("=", 1)[1]
        elif raw.startswith("gc="):
            raw = raw.split("=", 1)[1]
        raw = _UNICODE_ALIASES.get(raw, raw)
        if raw == "ASCII":
            return _Predicate(((0, 127),) if positive else ((128, _MAX_CODEPOINT),))
        if raw == "Any":
            return _ANY_PRED if positive else _Predicate(())
        if raw not in _UNICODE_CATEGORIES:
            raise RegexSchemaError("invalid_pattern", "不支持的正则 Unicode 属性。")
        return _Predicate((), props=((raw, positive),))

    def _parse_single_escape_cp(self, *, in_class: bool) -> int:
        ch = self.pattern[self.pos]
        self.pos += 1
        if ch == "n":
            return 10
        if ch == "r":
            return 13
        if ch == "t":
            return 9
        if ch == "f":
            return 12
        if ch == "v":
            return 11
        if ch == "b" and in_class:
            return 8
        if ch == "0":
            if self.pos < self.length and "0" <= self.pattern[self.pos] <= "9":
                raise RegexSchemaError("unsafe_pattern", "不支持八进制或反向引用转义。")
            return 0
        if "1" <= ch <= "9":
            raise RegexSchemaError("unsafe_pattern", "不支持反向引用正则特性。")
        if ch == "k":
            raise RegexSchemaError("unsafe_pattern", "不支持命名反向引用正则特性。")
        if ch == "x":
            return self._read_hex(2)
        if ch == "u":
            return self._read_unicode_escape()
        if ch == "c":
            if self.pos >= self.length:
                raise RegexSchemaError("invalid_pattern", "正则控制字符转义不完整。")
            ctrl = self.pattern[self.pos]
            if not ("A" <= ctrl <= "Z" or "a" <= ctrl <= "z"):
                raise RegexSchemaError("invalid_pattern", "正则控制字符转义无效。")
            self.pos += 1
            return ord(ctrl.upper()) - 64
        if ch in _SYNTAX_ESCAPES or (in_class and ch in "^]-\\"):
            return ord(ch)
        if ch in ("A", "Z", "G", "Q", "E") or ch.isalpha():
            raise RegexSchemaError("invalid_pattern", "不支持或无效的正则转义序列。")
        return ord(ch)

    def _parse_escape_outside(self) -> tuple[object, bool]:
        self.pos += 1  # 跳过 '\'
        if self.pos >= self.length:
            raise RegexSchemaError("invalid_pattern", "正则表达式末尾存在孤立反斜杠。")
        ch = self.pattern[self.pos]
        if ch == "b":
            self.pos += 1
            return _AstAnchor(_ANCHOR_WORD), True
        if ch == "B":
            self.pos += 1
            return _AstAnchor(_ANCHOR_NON_WORD), True
        if ch == "d":
            self.pos += 1
            return _AstChar(_Predicate(_DIGIT_RANGES)), False
        if ch == "D":
            self.pos += 1
            return _AstChar(_Predicate(_NOT_DIGIT_RANGES)), False
        if ch == "w":
            self.pos += 1
            return _AstChar(_Predicate(_WORD_RANGES)), False
        if ch == "W":
            self.pos += 1
            return _AstChar(_Predicate(_NOT_WORD_RANGES)), False
        if ch == "s":
            self.pos += 1
            return _AstChar(_Predicate(_SPACE_RANGES)), False
        if ch == "S":
            self.pos += 1
            return _AstChar(_Predicate(_NOT_SPACE_RANGES)), False
        if ch in ("p", "P"):
            self.pos += 1
            return _AstChar(self._read_property_escape(ch == "p")), False
        cp = self._parse_single_escape_cp(in_class=False)
        return _AstChar(_Predicate(((cp, cp),))), False

    def _parse_char_class(self) -> _Predicate:
        self.pos += 1  # 跳过 '['
        negated = False
        if self.pos < self.length and self.pattern[self.pos] == "^":
            negated = True
            self.pos += 1
        ranges: list[tuple[int, int]] = []
        props: list[tuple[str, bool]] = []
        items = 0
        prev_cp: int | None = None
        pending_range = False

        while self.pos < self.length:
            ch = self.pattern[self.pos]
            if ch == "]":
                self.pos += 1
                if pending_range and prev_cp is not None:
                    ranges.append((prev_cp, prev_cp))
                    ranges.append((45, 45))
                elif prev_cp is not None:
                    ranges.append((prev_cp, prev_cp))
                merged = _merge_ranges(ranges)
                if not props:
                    if negated:
                        merged = _complement_ranges(merged)
                    return _Predicate(merged)
                return _Predicate(merged, tuple(props), negated)

            items += 1
            if items > MAX_CHARCLASS_ITEMS:
                raise RegexSchemaError("unsafe_pattern", "正则字符类项数超过安全预算。")

            if ch == "-" and prev_cp is not None and not pending_range:
                if self.pos + 1 < self.length and self.pattern[self.pos + 1] != "]":
                    pending_range = True
                    self.pos += 1
                    continue

            if ch == "\\":
                self.pos += 1
                if self.pos >= self.length:
                    raise RegexSchemaError("invalid_pattern", "正则字符类转义不完整。")
                esc = self.pattern[self.pos]
                class_ranges: tuple[tuple[int, int], ...] | None = None
                if esc == "d":
                    class_ranges = _DIGIT_RANGES
                elif esc == "D":
                    class_ranges = _NOT_DIGIT_RANGES
                elif esc == "w":
                    class_ranges = _WORD_RANGES
                elif esc == "W":
                    class_ranges = _NOT_WORD_RANGES
                elif esc == "s":
                    class_ranges = _SPACE_RANGES
                elif esc == "S":
                    class_ranges = _NOT_SPACE_RANGES
                if class_ranges is not None:
                    self.pos += 1
                    if pending_range:
                        raise RegexSchemaError("invalid_pattern", "正则字符范围端点不能为简写类。")
                    if prev_cp is not None:
                        ranges.append((prev_cp, prev_cp))
                        prev_cp = None
                    ranges.extend(class_ranges)
                    continue
                if esc in ("p", "P"):
                    self.pos += 1
                    if pending_range:
                        raise RegexSchemaError("invalid_pattern", "正则字符范围端点不能为属性类。")
                    if prev_cp is not None:
                        ranges.append((prev_cp, prev_cp))
                        prev_cp = None
                    pred = self._read_property_escape(esc == "p")
                    ranges.extend(pred.ranges)
                    props.extend(pred.props)
                    continue
                if esc == "B":
                    raise RegexSchemaError("invalid_pattern", "字符类内不支持 \\B 转义。")
                cp = self._parse_single_escape_cp(in_class=True)
            else:
                cp = ord(ch)
                self.pos += 1

            if pending_range:
                assert prev_cp is not None
                if prev_cp > cp:
                    raise RegexSchemaError("invalid_pattern", "正则字符范围下界大于上界。")
                ranges.append((prev_cp, cp))
                prev_cp = None
                pending_range = False
            else:
                if prev_cp is not None:
                    ranges.append((prev_cp, prev_cp))
                prev_cp = cp

        raise RegexSchemaError("invalid_pattern", "正则字符类缺少闭合右括号。")


class _NfaBuilder:
    def __init__(self):
        self.ops: list[int] = []
        self.out1: list[int] = []
        self.out2: list[int] = []
        self.args: list[object] = []

    def new_state(self, op: int, out1: int = -1, out2: int = -1, arg: object = None) -> int:
        idx = len(self.ops)
        if idx >= MAX_NFA_STATES:
            raise RegexSchemaError("unsafe_pattern", "正则表达式 NFA 状态数超过安全预算。")
        self.ops.append(op)
        self.out1.append(out1)
        self.out2.append(out2)
        self.args.append(arg)
        return idx

    def compile_node(self, node: object) -> tuple[int, list[tuple[int, int]]]:
        """返回 (entry_state, [(state_idx, slot), ...])。"""
        if isinstance(node, _AstEmpty):
            s = self.new_state(_OP_SPLIT)
            return s, [(s, 1)]
        if isinstance(node, _AstChar):
            s = self.new_state(_OP_CHAR, arg=node.pred)
            return s, [(s, 1)]
        if isinstance(node, _AstAnchor):
            s = self.new_state(_OP_ANCHOR, arg=node.kind)
            return s, [(s, 1)]
        if isinstance(node, _AstLookahead):
            sub_compiled = _compile_ast(node.sub, add_search_prefix=False)
            s = self.new_state(_OP_LOOKAHEAD, arg=(node.positive, sub_compiled))
            return s, [(s, 1)]
        if isinstance(node, _AstSeq):
            if not node.items:
                s = self.new_state(_OP_SPLIT)
                return s, [(s, 1)]
            entry, exits = self.compile_node(node.items[0])
            for item in node.items[1:]:
                nxt_entry, nxt_exits = self.compile_node(item)
                self._patch(exits, nxt_entry)
                exits = nxt_exits
            return entry, exits
        if isinstance(node, _AstAlt):
            split = self.new_state(_OP_SPLIT)
            exits: list[tuple[int, int]] = []
            cur = split
            for idx, branch in enumerate(node.branches):
                b_entry, b_exits = self.compile_node(branch)
                exits.extend(b_exits)
                if idx == 0:
                    self.out1[cur] = b_entry
                elif idx < len(node.branches) - 1:
                    nxt_split = self.new_state(_OP_SPLIT, out1=b_entry)
                    self.out2[cur] = nxt_split
                    cur = nxt_split
                else:
                    self.out2[cur] = b_entry
            return split, exits
        if isinstance(node, _AstRepeat):
            return self._compile_repeat(node)
        raise AssertionError(f"Unknown AST node: {node!r}")

    def _compile_repeat(self, node: _AstRepeat) -> tuple[int, list[tuple[int, int]]]:
        pieces: list[tuple[int, list[tuple[int, int]]]] = []
        for _ in range(node.min_rep):
            pieces.append(self.compile_node(node.node))
        if node.max_rep is None:
            loop_entry, loop_exits = self.compile_node(node.node)
            split = self.new_state(_OP_SPLIT, out1=loop_entry)
            self._patch(loop_exits, split)
            pieces.append((split, [(split, 2)]))
        else:
            for _ in range(node.max_rep - node.min_rep):
                opt_entry, opt_exits = self.compile_node(node.node)
                split = self.new_state(_OP_SPLIT, out1=opt_entry)
                pieces.append((split, [*opt_exits, (split, 2)]))
        if not pieces:
            s = self.new_state(_OP_SPLIT)
            return s, [(s, 1)]
        entry, exits = pieces[0]
        for nxt_entry, nxt_exits in pieces[1:]:
            self._patch(exits, nxt_entry)
            exits = nxt_exits
        return entry, exits

    def _patch(self, exits: list[tuple[int, int]], target: int) -> None:
        for idx, slot in exits:
            if slot == 1:
                self.out1[idx] = target
            else:
                self.out2[idx] = target


def _always_start_anchored(node: object) -> bool:
    if isinstance(node, _AstAnchor):
        return node.kind == _ANCHOR_START
    if isinstance(node, _AstSeq) and node.items:
        return _always_start_anchored(node.items[0])
    if isinstance(node, _AstAlt) and node.branches:
        return all(_always_start_anchored(b) for b in node.branches)
    return False


class CompiledRegex:
    """不可变、线程安全的 ReDoS 防护型正则匹配对象。"""

    def __init__(
        self,
        ops: tuple[int, ...],
        out1: tuple[int, ...],
        out2: tuple[int, ...],
        args: tuple[object, ...],
        start_state: int,
        match_state: int,
    ):
        self._ops = ops
        self._out1 = out1
        self._out2 = out2
        self._args = args
        self._start = start_state
        self._match_bit = 1 << match_state
        self._has_word_anchor = any(
            op == _OP_ANCHOR and arg in (_ANCHOR_WORD, _ANCHOR_NON_WORD)
            for op, arg in zip(ops, args)
        )
        self._char_states = tuple(
            idx for idx, op in enumerate(ops) if op == _OP_CHAR
        )
        self._has_props = any(
            isinstance(args[idx], _Predicate) and bool(args[idx].props)
            for idx in self._char_states
        )
        self._dfa: dict[tuple[int, int, int], int] = {}
        self._dfa_lock = threading.Lock()
        self._boundaries, self._eq_masks, self._ascii_eq = self._build_minterms()

    def _build_minterms(self):
        if self._has_props or not self._char_states:
            return (), (), None
        pts: set[int] = {0, _MAX_CODEPOINT + 1}
        for idx in self._char_states:
            pred: _Predicate = self._args[idx]
            for lo, hi in pred.ranges:
                pts.add(lo)
                pts.add(hi + 1)
        sorted_pts = sorted(pts)
        # 归并等价类区间：每个区间代表代码点对所有 CHAR 状态具有完全相同的匹配掩码。
        mask_to_eq: dict[int, int] = {}
        eq_masks: list[int] = []
        boundaries: list[int] = []
        boundary_eq: list[int] = []
        for i in range(len(sorted_pts) - 1):
            sample = sorted_pts[i]
            sample_ch = chr(sample)
            cmask = 0
            for idx in self._char_states:
                if self._args[idx].matches(sample_ch):
                    cmask |= 1 << idx
            eq = mask_to_eq.get(cmask)
            if eq is None:
                eq = len(eq_masks)
                mask_to_eq[cmask] = eq
                eq_masks.append(cmask)
            if not boundary_eq or boundary_eq[-1] != eq:
                boundaries.append(sample)
                boundary_eq.append(eq)

        # 建立 ASCII 0..255 快查表与二分映射。
        self._boundary_eq = tuple(boundary_eq)
        ascii_eq = tuple(
            boundary_eq[bisect_right(boundaries, cp) - 1]
            for cp in range(256)
        )
        return tuple(boundaries), tuple(eq_masks), ascii_eq

    def _classify(self, ch: str) -> int:
        cp = ord(ch)
        if cp < 256 and self._ascii_eq is not None:
            return self._ascii_eq[cp]
        idx = bisect_right(self._boundaries, cp) - 1
        return self._boundary_eq[idx]

    def _epsilon_closure(
        self,
        seed_mask: int,
        at_start: bool,
        at_end: bool,
        prev_word: bool,
        curr_word: bool,
        text: str,
        budget: list[int],
    ) -> int:
        closure = 0
        work = seed_mask
        visited = seed_mask
        ops = self._ops
        out1 = self._out1
        out2 = self._out2
        args = self._args
        while work:
            lsb = work & -work
            q = lsb.bit_length() - 1
            work ^= lsb
            op = ops[q]
            if op == _OP_CHAR or op == _OP_MATCH:
                closure |= lsb
            elif op == _OP_SPLIT:
                for nxt in (out1[q], out2[q]):
                    if nxt >= 0:
                        bit = 1 << nxt
                        if not (visited & bit):
                            visited |= bit
                            work |= bit
            elif op == _OP_ANCHOR:
                kind = args[q]
                if (
                    (kind == _ANCHOR_START and at_start)
                    or (kind == _ANCHOR_END and at_end)
                    or (kind == _ANCHOR_WORD and prev_word != curr_word)
                    or (kind == _ANCHOR_NON_WORD and prev_word == curr_word)
                ):
                    nxt = out1[q]
                    if nxt >= 0:
                        bit = 1 << nxt
                        if not (visited & bit):
                            visited |= bit
                            work |= bit
            elif op == _OP_LOOKAHEAD:
                if at_start:
                    positive, sub = args[q]
                    if sub._run(text, budget) == positive:
                        nxt = out1[q]
                        if nxt >= 0:
                            bit = 1 << nxt
                            if not (visited & bit):
                                visited |= bit
                                work |= bit
        return closure

    def _step_char_mask(self, state_mask: int, ch: str, eq_id: int) -> int:
        if eq_id >= 0:
            active = state_mask & self._eq_masks[eq_id]
        else:
            active = state_mask
        nxt = 0
        out1 = self._out1
        args = self._args
        while active:
            lsb = active & -active
            q = lsb.bit_length() - 1
            active ^= lsb
            if eq_id >= 0 or args[q].matches(ch):
                nxt |= 1 << out1[q]
        return nxt

    def _run(self, text: str, budget: list[int]) -> bool:
        n = len(text)
        first_word = _is_word_cp(ord(text[0])) if n > 0 else False
        state = self._epsilon_closure(
            1 << self._start,
            at_start=True,
            at_end=(n == 0),
            prev_word=False,
            curr_word=first_word,
            text=text,
            budget=budget,
        )
        if state & self._match_bit:
            return True
        if not state:
            return False

        has_word = self._has_word_anchor
        use_eq = not self._has_props and self._ascii_eq is not None
        dfa = self._dfa
        steps = 0
        limit = budget[0]

        for i, ch in enumerate(text):
            steps += 1
            if steps > limit:
                raise RegexBudgetError("正则表达式匹配超过资源预算。")
            nxt_pos = i + 1
            at_end = nxt_pos == n
            if has_word:
                prev_word = _is_word_cp(ord(ch))
                curr_word = _is_word_cp(ord(text[nxt_pos])) if not at_end else False
                flags = (1 if at_end else 0) | (2 if prev_word else 0) | (4 if curr_word else 0)
            else:
                prev_word = curr_word = False
                flags = 1 if at_end else 0

            if use_eq:
                eq_id = self._classify(ch)
                key = (state, eq_id, flags)
                nxt_state = dfa.get(key)
                if nxt_state is None:
                    # NFA 回退展开也计入资源预算，防止极少数状态爆炸模式耗尽 CPU。
                    steps += state.bit_count()
                    if steps > limit:
                        raise RegexBudgetError("正则表达式匹配超过资源预算。")
                    raw = self._step_char_mask(state, ch, eq_id)
                    nxt_state = self._epsilon_closure(
                        raw,
                        at_start=False,
                        at_end=at_end,
                        prev_word=prev_word,
                        curr_word=curr_word,
                        text=text,
                        budget=budget,
                    )
                    if len(dfa) < MAX_DFA_STATES:
                        with self._dfa_lock:
                            if len(dfa) < MAX_DFA_STATES:
                                dfa.setdefault(key, nxt_state)
            else:
                steps += state.bit_count()
                if steps > limit:
                    raise RegexBudgetError("正则表达式匹配超过资源预算。")
                raw = self._step_char_mask(state, ch, -1)
                nxt_state = self._epsilon_closure(
                    raw,
                    at_start=False,
                    at_end=at_end,
                    prev_word=prev_word,
                    curr_word=curr_word,
                    text=text,
                    budget=budget,
                )

            state = nxt_state
            if state & self._match_bit:
                budget[0] -= steps
                return True
            if not state:
                budget[0] -= steps
                return False

        budget[0] -= steps
        return bool(state & self._match_bit)

    def search(self, text: str, budget: list[int] | None = None) -> bool:
        """在文本任意位置搜索匹配（遵循 ECMA-262 语义与工作预算）。"""
        active_budget = budget if budget is not None else [MAX_REGEX_WORK_UNITS]
        if active_budget[0] <= 0:
            raise RegexBudgetError("正则表达式匹配超过资源预算。")
        return self._run(text, active_budget)


def _compile_ast(ast: object, *, add_search_prefix: bool) -> CompiledRegex:
    builder = _NfaBuilder()
    body_entry, body_exits = builder.compile_node(ast)
    match_state = builder.new_state(_OP_MATCH)
    builder._patch(body_exits, match_state)

    if add_search_prefix and not _always_start_anchored(ast):
        # 构造前置 (?:[\s\S])*? 循环，以单遍 NFA 完成任意起始位置的 search()。
        search_split = builder.new_state(_OP_SPLIT, out1=body_entry)
        any_char = builder.new_state(_OP_CHAR, out1=search_split, arg=_ANY_PRED)
        builder.out2[search_split] = any_char
        start_state = search_split
    else:
        start_state = body_entry

    return CompiledRegex(
        ops=tuple(builder.ops),
        out1=tuple(builder.out1),
        out2=tuple(builder.out2),
        args=tuple(builder.args),
        start_state=start_state,
        match_state=match_state,
    )


@lru_cache(maxsize=1024)
def compile_ecma_regex(pattern: str) -> CompiledRegex:
    """编译并缓存安全受限的 ECMA-262 正则表达式。"""
    if not isinstance(pattern, str):
        raise RegexSchemaError("invalid_pattern", "正则表达式必须为字符串。")
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise RegexSchemaError("unsafe_pattern", "正则表达式长度超过安全预算。")
    ast = _Parser(pattern).parse()
    return _compile_ast(ast, add_search_prefix=True)
