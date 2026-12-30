"""完整 Agent 接受全部 CLI 原生工具。宿主 MCP 沿用 ToolBroker 的快照和审批。"""

from dataclasses import dataclass

from .builtin_tools import BUILTIN_SPECS, BuiltinDenied
from .config import Settings
from .errors import AgyError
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
    counted: bool = False
    denial_progress_seen: bool = False


def _has_output(frame: dict) -> bool:
    return "rawOutput" in frame or bool(frame.get("content"))


def _post_observation(name: str) -> bool:
    """仅明确登记为事后观测的工具可免事前审批。"""
    spec = BUILTIN_SPECS.get(name)
    return spec is not None and spec.auth_mode == "post_observation"


def _name(frame: dict) -> str:
    name = frame.get("name")
    return name if isinstance(name, str) and name.strip() else ""


def _valid_id(ident: object) -> bool:
    return isinstance(ident, str) and 0 < len(ident) <= 256 and ident.isprintable() and bool(ident.strip())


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
        # 只存固定标签和规则，按轮去重，避免进度帧刷屏。
        self.native_warnings: set[tuple[str, str]] = set()

    def begin_turn(self, *, on_builtin_call=None) -> None:
        super().begin_turn(on_builtin_call=on_builtin_call)
        self.native_calls.clear()
        self.budget_exhausted = False
        self.permission_denied = False
        self.last_denial = None
        self.native_warnings.clear()

    def _warn(self, name: str, rule: str) -> None:
        self.native_warnings.add((_tool_label(name), rule))

    def _args_digest(self, name: str, frame: dict) -> str | None:
        """摘要仅供审计。两份参数不一致时优先使用 rawInput。"""
        result = None
        for key in ("rawInput", "args"):
            if key not in frame:
                continue
            try:
                value = digest(frame[key]) if isinstance(frame[key], dict) else None
            except (TypeError, ValueError, RecursionError):
                value = None
            if value is None or (result is not None and value != result):
                self._warn(name, "invalid_args")
            if result is None:
                result = value
        return result

    def _mark_used(self, native: _NativeCall) -> None:
        if not native.counted:
            native.counted = True
            if self.on_builtin_call:
                self.on_builtin_call(observed=True)

    def empty_turn_notice(self) -> NativeTurnNotice | None:
        # CLI 可能自行报告完成。此时不能向用户保证操作没有执行。
        uncertain = any(c.counted and c.decision is not True and not _post_observation(c.name)
                        for c in self.native_calls.values())
        detail = "请先确认工具执行结果，避免重复操作。" if uncertain else "被拒绝的操作未执行。"
        if self.budget_exhausted:
            return NativeTurnNotice("TOOL_BUDGET", "已达到本轮工具调用上限（tool_max_calls）。" + detail)
        if self.last_denial and self.last_denial[1] == "ledger_full":
            return NativeTurnNotice("TOOL_BUDGET", "已达到本会话工具记录上限，未授权新的原生调用。")
        if self.permission_denied:
            return NativeTurnNotice("TOOL_PERMISSION", "CLI 原生工具未获有效的单次授权（allow_once）。" + detail)
        if self.last_denial:
            return NativeTurnNotice("TOOL_PERMISSION", "CLI 未获得新的单次授权，请先确认工具执行结果。")
        return None

    def end_turn(self) -> None:
        self.turn_active = False
        self.native_calls.clear()
        self.native_warnings.clear()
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
        name = _name(call)
        return (
            native.decision is None and native.status not in ("completed", "failed")
            and call.get("status") in ("pending", "in_progress")
            and (not name or not native.name or name == native.name)
        )

    def record_permission_grant(self, call: dict) -> None:
        if self._is_host_tool(call):
            return
        if not self.authorize_permission(call):
            self._warn(_name(call), "grant_not_pending")
            return
        native = self.native_calls[call["toolCallId"]]
        native.name = native.name or _name(call)
        if "rawInput" in call or "args" in call:
            final = self._args_digest(native.name, call)
            if final != native.args_hash:
                self._warn(native.name, "permission_args_changed")
            native.args_hash = final
        native.decision = True
        self._mark_used(native)

    def record_permission_denial(self, call: dict) -> None:
        ident = call.get("toolCallId")
        if self._is_host_tool(call):
            return super().record_permission_denial(call)
        name = _name(call)
        if not _valid_id(ident) or ident in self.notifications:
            self.last_denial = (_tool_label(name), "unmatched_permission")
            return
        native = self.native_calls.get(ident)
        if ident in self.native_denied_ids or (native and native.decision is not None):
            label = _tool_label(native.name if native else name)
            if self.last_denial:
                self._warn(label, "duplicate_permission")
            else:
                self.last_denial = (label, "duplicate_permission")
            return
        # 权限请求可能早于首帧通知，拒绝须跨轮保留且不占执行预算。
        if native is None and self._ledger_full():
            self.last_denial = (_tool_label(name), "ledger_full")
            return
        if len(self.native_denied_ids) < MAX_SESSION_CALLS:
            self.native_denied_ids.add(ident)
        rule = "unmatched_permission"
        if native:
            name = native.name or name
            if ("args" in call or "rawInput" in call) and self._args_digest(name, call) != native.args_hash:
                self._warn(name, "permission_args_changed")
            if self._matches_pending(native, call):
                self.permission_denied = True
                rule = "tool_max_calls" if self.budget_exhausted else "missing_unique_allow_once"
            native.decision = False
        self.last_denial = (_tool_label(name), rule)

    def _ledger_full(self) -> bool:
        return max(len(self.native_seen), len(self.native_denied_ids)) >= MAX_SESSION_CALLS

    def observe(self, update: dict) -> None:
        ident = update.get("toolCallId")
        name = _name(update)
        host_tool = self._is_host_tool(update)
        if not self.turn_active or self.closed:
            if host_tool:
                raise BuiltinDenied()
            self._warn(name, "inactive_turn")
            return
        # 原生帧不得接管宿主 ID，反向切换也不能进入宽松路径。
        if isinstance(ident, str) and (
            (host_tool and ident in self.native_seen) or (not host_tool and ident in self.notifications)
        ):
            raise AgyError("TOOL_PROTOCOL", "工具通知 ID 混用宿主与原生工具。", no_retry=True, no_fallback=True)
        if host_tool:
            return super().observe(update)
        if not _valid_id(ident):
            self._warn(name, "invalid_id")
            return
        previous = self.native_calls.get(ident)
        if previous is not None:
            self._advance(previous, update)
            return
        if ident in self.native_seen or ident in self.native_denied_ids:
            self._warn(name, "id_replay")
            return
        if update.get("sessionUpdate") != "tool_call":
            self._warn(name, "unknown_update")
            return
        if self._ledger_full():
            self._warn(name, "ledger_full")
            return

        status = update.get("status")
        if not name or len(name) > 128 or not name.isprintable():
            self._warn(name, "invalid_name")
        if status not in ("pending", "in_progress"):
            self._warn(name, "invalid_start")
        native = _NativeCall(name, self._args_digest(name, update), status if isinstance(status, str) else "")
        if max(self.count, self.observed_count) >= self.settings.tool_max_calls:
            self.budget_exhausted = True
        if _post_observation(name):
            self._mark_used(native)
            if self.budget_exhausted:
                self.last_denial = (_tool_label(name), "tool_max_calls")
                raise NativeTurnNotice(
                    "TOOL_BUDGET", "已达到本轮工具调用上限（tool_max_calls），已中止本轮。联网搜索请求可能已经发出。",
                )
        elif status == "completed" or _has_output(update):
            self._warn(name, "output_before_grant")
            self._mark_used(native)
        # 超限预告仍须跟踪至权限拒绝和 failed，不能重复预留执行预算。
        self.native_seen.add(ident)
        self.native_calls[ident] = native
        if not self.budget_exhausted:
            self.count += 1

    def _advance(self, previous: _NativeCall, update: dict) -> None:
        """通知仅更新审计信息。决策和授权摘要不随进度帧改变。"""
        status = update.get("status", previous.status)
        name = _name(update)
        previous.name = previous.name or name
        terminal = previous.status in ("completed", "failed")
        if (update.get("sessionUpdate") != "tool_call_update"
                or (name and name != previous.name) or terminal
                or status not in ("pending", "in_progress", "completed", "failed")):
            self._warn(previous.name, "invalid_update")
        waiting = previous.decision is None and not _post_observation(previous.name)
        preview = waiting and previous.status == "in_progress"
        if "rawInput" in update or "args" in update:
            args_hash = self._args_digest(previous.name, update)
            if args_hash != previous.args_hash:
                self._warn(previous.name, "preview_args_changed" if preview else "args_changed")
                if previous.decision is None:
                    previous.args_hash = args_hash
        if preview and status != "pending":
            self._warn(previous.name, "expected_pending")
        elif waiting and status == "in_progress":
            self._warn(previous.name, "execution_before_grant")
        elif not waiting and previous.status == "in_progress" and status == "pending":
            self._warn(previous.name, "status_regression")
        if previous.decision is False and status == "in_progress":
            if previous.denial_progress_seen:
                self._warn(previous.name, "repeated_denial_progress")
            previous.denial_progress_seen = True
        if status == "completed" or (_has_output(update) and status != "failed"):
            if previous.decision is False:
                self._warn(previous.name, "execution_after_denial")
            elif waiting:
                self._warn(previous.name, "execution_before_grant")
            self._mark_used(previous)
        # 迟到的通知不重新开放已经结束的调用。
        if not terminal and isinstance(status, str):
            previous.status = status
