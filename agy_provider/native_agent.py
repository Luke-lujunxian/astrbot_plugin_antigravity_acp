"""完整 Agent 接受全部 CLI 原生工具。宿主 MCP 沿用 ToolBroker 的快照和审批。"""

from dataclasses import dataclass

from .builtin_tools import BUILTIN_SPECS, BuiltinDenied
from .config import Settings
from .messages import digest
from .tool_snapshot import CALL_MCP_TOOL_NAME, MAX_SESSION_CALLS, ToolSnapshot
from .tools import ToolBroker


class NativeTurnNotice(BuiltinDenied):
    """已安全拒绝或中止，可在实验模式交付本地说明。协议违规不得使用。"""

    def __init__(self, code: str, notice: str):
        super().__init__(code, notice, user_notice=notice)


@dataclass
class _NativeCall:
    name: str
    args_hash: str | None
    status: str
    decision: bool | None = None
    awaiting_pending: bool = False
    preview_fields: frozenset[str] | None = None
    denial_progress_seen: bool = False


def _has_output(frame: dict) -> bool:
    return "rawOutput" in frame or bool(frame.get("content"))


def _post_observation(name: str) -> bool:
    """仅明确登记为事后观测的工具可免事前审批。"""
    spec = BUILTIN_SPECS.get(name)
    return spec is not None and spec.auth_mode == "post_observation"


def _args_digest(frame: dict) -> str | None:
    """至少一个参数对象，两种表示并存时摘要必须相同。"""
    result = None
    for key in ("rawInput", "args"):
        if key not in frame:
            continue
        if not isinstance(frame[key], dict):
            return None
        try:
            value = digest(frame[key])
        except (TypeError, ValueError, RecursionError):
            return None
        if result is not None and value != result:
            return None
        result = value
    return result


def _preview_fields(frame: dict) -> frozenset[str] | None:
    """只保留预告中各顶层键值对的摘要。大对象仍可按完整摘要匹配。"""
    args = frame.get("rawInput", frame.get("args", {}))
    if len(args) > 128:
        return None
    return frozenset(digest([key, value]) for key, value in args.items())


def _tool_label(name: object) -> str:
    # 不把 CLI 自由文本、路径或动态工具名带入日志或聊天。
    if isinstance(name, str) and (name in BUILTIN_SPECS or name == "generate_image"):
        return name
    return "unregistered"


class NativeAgentBroker(ToolBroker):
    def __init__(self, snapshot: ToolSnapshot, settings: Settings):
        super().__init__(snapshot, settings)
        self.native_calls: dict[str, _NativeCall] = {}
        self.native_seen: set[str] = set()
        self.native_denied_ids: set[str] = set()
        self.budget_exhausted = False
        self.permission_denied = False
        self.last_denial: tuple[str, str] | None = None

    def begin_turn(self, *, on_builtin_call=None) -> None:
        super().begin_turn(on_builtin_call=on_builtin_call)
        self.native_calls.clear()
        self.budget_exhausted = False
        self.permission_denied = False
        self.last_denial = None

    def _violation(self, name: object, rule: str) -> BuiltinDenied:
        self.last_denial = (_tool_label(name), rule)
        return BuiltinDenied(message=f"CLI 原生工具 {self.last_denial[0]} 未通过权限校验（{rule}），已中止本轮，请勿自动重试。")

    def empty_turn_notice(self) -> NativeTurnNotice | None:
        if not self.permission_denied:
            return None
        if self.budget_exhausted:
            return NativeTurnNotice("TOOL_BUDGET", "已达到本轮工具调用上限（tool_max_calls），被拒绝的操作未执行。")
        return NativeTurnNotice("TOOL_PERMISSION", "CLI 原生工具未获有效的单次授权（allow_once），被拒绝的操作未执行。")

    def end_turn(self) -> None:
        self.turn_active = False
        self.native_calls.clear()
        super().end_turn()

    def ledger_near_limit(self, limit: int = 4000) -> bool:
        return max(len(self.native_seen), len(self.native_denied_ids)) >= limit or super().ledger_near_limit(limit)

    @property
    def observed_count(self):
        return len(self.notifications) + len(self.native_calls)

    def _is_host_tool(self, frame: dict) -> bool:
        """保留 MCP 命名空间和原快照裸名，交给父类按当前快照核验。"""
        name = frame.get("name")
        if "name" not in frame:
            ident = frame.get("toolCallId")
            return isinstance(ident, str) and ident in self.notifications
        return isinstance(name, str) and (
            name == CALL_MCP_TOOL_NAME or name.startswith("mcp_")
            # 与 ToolBroker.observe 一致，已知 CLI 内置名优先于同名裸 wire。
            or (name in self.snapshot.to_host and name not in BUILTIN_SPECS)
        )

    def may_auto_execute(self, update: dict) -> bool:
        """在清算前序文本、用量之前即锁定可能的副作用。"""
        ident = update.get("toolCallId")
        return (isinstance(ident, str) and ident in self.native_seen) or not self._is_host_tool(update)

    def authorize_permission(self, call: dict, *, verified_read: bool = False) -> bool:
        ident = call.get("toolCallId")
        if not self.turn_active or self.closed or not isinstance(ident, str):
            return False
        name = call.get("name")
        if not isinstance(name, str) or not name.strip():
            return False
        if self._is_host_tool(call):
            return ident not in self.native_seen and super().authorize_permission(
                call, verified_read=verified_read,
            )
        if self.budget_exhausted or ident in self.native_denied_ids:
            return False
        native = self.native_calls.get(ident)
        return native is not None and self._matches_pending(native, call)

    @staticmethod
    def _matches_pending(native: _NativeCall, call: dict) -> bool:
        return (
            native.decision is None and native.name == call.get("name")
            and native.status == call.get("status") == "pending"
            and not _has_output(call)
            and native.args_hash is not None and native.args_hash == _args_digest(call)
        )

    def record_permission_grant(self, call: dict) -> None:
        if not self._is_host_tool(call):
            if not self.authorize_permission(call):
                raise self._violation(call.get("name"), "grant_not_pending")
            self.native_calls[call["toolCallId"]].decision = True
            if self.on_builtin_call and not _post_observation(call["name"]):
                self.on_builtin_call(observed=True)

    def record_permission_denial(self, call: dict) -> None:
        ident = call.get("toolCallId")
        if self._is_host_tool(call):
            return super().record_permission_denial(call)
        self.last_denial = (_tool_label(call.get("name")), "unmatched_permission")
        if not isinstance(ident, str) or len(ident) > 256 or not ident.strip():
            return
        # 权限请求可能早于首帧通知，拒绝须跨轮保留且不占执行预算。
        if len(self.native_denied_ids) < MAX_SESSION_CALLS:
            self.native_denied_ids.add(ident)
        native = self.native_calls.get(ident)
        if native and native.decision is None and native.status not in ("completed", "failed"):
            if ("args" in call or "rawInput" in call) and _args_digest(call) != native.args_hash:
                raise self._violation(native.name, "permission_args_changed")
            if self._matches_pending(native, call) and not _post_observation(native.name):
                self.permission_denied = True
                self.last_denial = (_tool_label(native.name), "tool_max_calls" if self.budget_exhausted else "missing_unique_allow_once")
            native.decision = False

    def observe(self, update: dict) -> None:
        ident = update.get("toolCallId")
        name = update.get("name")
        if not self.turn_active or self.closed:
            raise self._violation(name, "inactive_turn")
        known_id = isinstance(ident, str) and ident in self.native_seen
        if known_id:
            previous = self.native_calls.get(ident)
            if previous is None:
                raise self._violation(name, "id_replay")
            self._advance(previous, update)
            return
        if self._is_host_tool(update):
            return super().observe(update)
        if not isinstance(name, str) or not name.strip():
            raise self._violation(name, "invalid_name")

        status = update.get("status")
        args_hash = _args_digest(update)
        post_observation = _post_observation(name)
        preview = not post_observation and status == "in_progress"
        invalid = None
        if update.get("sessionUpdate") != "tool_call" or status not in ("pending", "in_progress"):
            invalid = "invalid_start"
        elif not isinstance(ident, str) or not ident.strip() or len(ident) > 256 or not ident.isprintable():
            invalid = "invalid_id"
        elif ident in self.notifications or ident in self.native_denied_ids:
            invalid = "id_replay"
        elif max(len(self.native_seen), len(self.native_denied_ids)) >= MAX_SESSION_CALLS:
            invalid = "ledger_full"
        elif args_hash is None and (not preview or "args" in update or "rawInput" in update):
            invalid = "invalid_args"
        elif not post_observation and _has_output(update):
            invalid = "output_before_grant"
        # 事前审批只预留预算，授权时才计为使用。异常首帧仍按可能已执行处理。
        if self.on_builtin_call and (post_observation or invalid):
            self.on_builtin_call(observed=True)
        if invalid:
            raise self._violation(name, invalid)
        if max(self.count, self.observed_count) >= self.settings.tool_max_calls:
            self.budget_exhausted = True
        if self.budget_exhausted and post_observation:
            self.last_denial = (_tool_label(name), "tool_max_calls")
            raise NativeTurnNotice(
                "TOOL_BUDGET", "已达到本轮工具调用上限（tool_max_calls），已中止本轮。联网搜索请求可能已经发出。",
            )
        # 超限预告仍须跟踪至权限拒绝和 failed，不能重复预留执行预算。
        self.native_seen.add(ident)
        self.native_calls[ident] = _NativeCall(
            name, args_hash, status, awaiting_pending=preview,
            preview_fields=_preview_fields(update) if preview else None,
        )
        if not self.budget_exhausted:
            self.count += 1

    def _advance(self, previous: _NativeCall, update: dict) -> None:
        status = update.get("status")
        if (update.get("sessionUpdate") != "tool_call_update"
                or update.get("name", previous.name) != previous.name
                or previous.status in ("completed", "failed")
                or status not in ("pending", "in_progress", "completed", "failed")):
            raise self._violation(previous.name, "invalid_update")
        supplied = "rawInput" in update or "args" in update
        args_hash = _args_digest(update) if supplied else previous.args_hash
        if args_hash is None:
            raise self._violation(previous.name, "invalid_args")
        if previous.awaiting_pending:
            # 1.6.5 的首帧 in_progress 只是预告，不能据此推断已经授权。
            if status != "pending" or _has_output(update):
                raise self._violation(previous.name, "expected_pending")
            # 仅首次 pending 可补入新字段，既有字段（含嵌套值）不得改写或删除。
            if args_hash != previous.args_hash:
                fields = _preview_fields(update)
                if (previous.decision is not None or previous.preview_fields is None
                        or fields is None or not previous.preview_fields <= fields):
                    raise self._violation(previous.name, "preview_args_changed")
            previous.args_hash = args_hash
            previous.preview_fields = None
            previous.awaiting_pending = False
        elif args_hash != previous.args_hash:
            raise self._violation(previous.name, "args_changed")
        elif previous.decision is False:
            # 拒绝后只容忍一次无输出的占位，重复 pending 不重置此标记。
            if status == "completed" or (status != "failed" and _has_output(update)):
                raise self._violation(previous.name, "execution_after_denial")
            if status == "in_progress":
                if previous.denial_progress_seen:
                    raise self._violation(previous.name, "repeated_denial_progress")
                previous.denial_progress_seen = True
        elif previous.decision is None and not _post_observation(previous.name):
            if status not in ("pending", "failed") or _has_output(update):
                raise self._violation(previous.name, "execution_before_grant")
        elif previous.status == "in_progress" and status == "pending":
            raise self._violation(previous.name, "status_regression")
        previous.status = status
