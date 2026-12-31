"""完整 Agent 准入、退役、权限与防重放。"""

import asyncio
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agy_provider.builtin_tools import BUILTIN_SPECS, BuiltinDenied
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.messages import digest
from agy_provider.native_agent import NativeAgentBroker, NativeTurnNotice
from agy_provider.process import LaunchInfo
from agy_provider.tools import ToolBroker, ToolSnapshot
from agy_provider.transport import AcpClient
from tests.fixture_env import fake_cli_controls
from tests.test_tools_mode import _load_provider_module, _tool

UMO = "qq:GroupMessage:42"
PRIVATE_UMO = "default:FriendMessage:10001"


class NativeAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_admin_runner_and_mcp_snapshot(self):
        from tests.test_host_replay import runner_type

        self.enterContext(fake_cli_controls())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, _load_provider_module(root)))
        sys.modules.pop("agy_provider.provider", None)
        mod = importlib.import_module("agy_provider.provider")
        from agy_provider.host_compat import (
            _replay_scope, current_admin_sender, install_host_compat, uninstall_host_compat,
        )

        self.addCleanup(mod.configure, Settings())
        mod.configure(Settings(enable_tools=True, experimental_native_agent=True, auth_bridge=False,
                               builtin_search_web="allow", builtin_read_file="allow_once",
                               eager_mcp_tools=("spawn_agent",), tool_max_calls=32))
        self.enterContext(patch("agy_provider.sessions.discover", return_value=LaunchInfo("fake", "1.6.5", False)))
        self.enterContext(patch("agy_provider.sessions.launch_args", return_value=[
            sys.executable, str(Path(__file__).with_name("fake_cli.py")), "echo",
        ]))
        scenario = root / "mode"
        self.enterContext(patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(scenario)}))
        provider = mod.AgyProvider({"id": "private", "model": "gemini-test"}, {})
        log = self.enterContext(patch.object(mod, "logger"))
        self.addAsyncCleanup(provider.terminate)
        source = os.environ.get("AGY_HOST_430_RUNNER_SOURCE")
        Runner = runner_type(source, native_provider_430=bool(source))
        captured = []
        original = provider.text_chat

        async def chat(**payload):
            captured.append((_replay_scope.get(), current_admin_sender(
                provider, payload["abort_signal"], payload["session_id"])))
            return await original(**payload)

        provider.text_chat = chat
        if not source:
            async def responses(self, **kwargs):
                yield await asyncio.create_task(self.provider.text_chat(
                    contexts=self.run_context.messages, session_id=self.req.session_id,
                    func_tool=self.req.func_tool, abort_signal=self._abort_signal))

            Runner._iter_llm_responses = responses
        install_host_compat(Runner, logger=Mock())
        self.addCleanup(uninstall_host_compat, Runner)
        runner = Runner()
        runner.provider, runner.fallback_providers = provider, []
        runner.EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
        runner.EMPTY_OUTPUT_RETRY_WAIT_MIN_S, runner.EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 1, 4
        runner._abort_signal, runner._steering_signal = asyncio.Event(), asyncio.Event()
        runner.streaming, runner.tool_schema_mode, runner.request_max_retries = False, "full", 0
        runner._events = SimpleNamespace(active=False)
        runner._message_parts, runner._message_indices = [], {}
        runner._conversation_event_sink = None
        runner._flush_pending_response = AsyncMock()
        runner._sanitize_contexts_for_provider = list
        sender = PRIVATE_UMO.split(":")[-1]
        event = SimpleNamespace(event_kind="message", unified_msg_origin=PRIVATE_UMO,
                                is_admin=lambda: admin, get_sender_id=lambda: sender, get_extra=lambda key: None)
        context = SimpleNamespace(event=event, permissions=SimpleNamespace(is_admin=True))
        history = []
        runner.run_context = SimpleNamespace(messages=history, context=context)
        runner.req = SimpleNamespace(session_id=PRIVATE_UMO, conversation=None, model=None, extra_user_content_parts=[],
                                     func_tool=SimpleNamespace(tools=[_tool("spawn_agent"), _tool("generate_image")]))

        async def ask(mode):
            scenario.write_text(mode)
            history.append({"role": "user", "content": "fixture"})
            stream = runner._iter_llm_responses_with_fallback()
            try:
                reply = await anext(stream)
                self.assertIsNone(_replay_scope.get())
                scope, verified = captured[-1]
                self.assertIs(scope["active"], False)
                self.assertEqual(verified, sender if admin else None)
                self.assertEqual(reply.role, "assistant", reply.completion_text)
                history.append({"role": "assistant", "content": reply.completion_text})
            finally:
                await stream.aclose()
            return next(iter(provider.runtime.sessions.values()))

        admin = False
        ordinary = await ask("echo")
        old_home = ordinary.home
        self.assertFalse(ordinary.native_agent_active)
        self.assertEqual(log.warning.call_args.args[-1], "sender_not_verified")
        self.assertNotIn(sender, str(log.warning.call_args))
        admin = True
        session = await ask("native-preview")
        self.assertNotEqual(session.home, old_home)
        broker = session.broker
        self.assertIsInstance(broker, NativeAgentBroker)
        self.assertEqual(log.info.call_args.args[1:], (2, 0, True))
        self.assertEqual(provider.runtime.telemetry.history[-1]["tool_calls"], 2)
        tools = (await broker.dispatch({"method": "tools/list"}))["tools"]
        self.assertEqual({t["name"]: "_meta" in t for t in tools}, {"generate_image": False, "spawn_agent": True})
        with patch("agy_provider.sessions.logger") as audit:
            self.assertIs((await ask("native-subagent-progress")).broker, broker)
            self.assertEqual(history[-1]["content"], "invoke_subagent succeeded")
            audit.warning.assert_any_call("AGY 原生工具审计 tool=%s rule=%s", "invoke_subagent", "expected_pending")
            self.assertIs((await ask("native-subagent-completed")).broker, broker)
            self.assertEqual(history[-1]["content"], "completed without permission")
            audit.warning.assert_any_call("AGY 原生工具审计 tool=%s rule=%s", "invoke_subagent", "execution_before_grant")
            self.assertNotIn("synthetic", str(audit.warning.call_args_list))
        self.assertIs((await ask("admin-native")).broker, broker)
        admin = False
        self.assertFalse((await ask("echo")).native_agent_active)
        self.assertTrue(broker.closed)

    async def test_inherited_scope_expires_between_advances_and_after_close(self):
        from contextvars import copy_context
        from agy_provider.host_compat import (
            _replay_scope, current_admin_sender, install_host_compat, uninstall_host_compat,
        )
        from tests.test_host_replay import Response, runner_type

        Runner = runner_type(os.environ.get("AGY_HOST_430_RUNNER_SOURCE"))
        captured = []

        async def responses(self, **kwargs):
            for chunk in (True, False):
                captured.append(copy_context())
                yield Response(is_chunk=chunk, completion_text="fixture", role="assistant")

        Runner._iter_llm_responses = responses
        install_host_compat(Runner, owner="test", logger=Mock())
        self.addCleanup(uninstall_host_compat, Runner)
        runner = Runner()
        provider = runner.provider = SimpleNamespace(agy_plugin_owner="test", provider_config={})
        runner.fallback_providers = []
        runner.EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
        runner.EMPTY_OUTPUT_RETRY_WAIT_MIN_S, runner.EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 1, 4
        signal = runner._abort_signal = asyncio.Event()
        runner.req = SimpleNamespace(session_id=PRIVATE_UMO)
        event = SimpleNamespace(event_kind="message", unified_msg_origin=PRIVATE_UMO,
                                is_admin=lambda: True, get_sender_id=lambda: "sender")
        runner.run_context = SimpleNamespace(messages=["test"], context=SimpleNamespace(event=event))
        stream = runner._iter_llm_responses_with_fallback()
        try:
            for _ in range(2):
                await asyncio.create_task(anext(stream))
                self.assertIsNone(_replay_scope.get())
                self.assertIsNone(captured[-1].run(current_admin_sender, provider, signal, PRIVATE_UMO))
        finally:
            await stream.aclose()
        self.assertIsNone(captured[0].run(current_admin_sender, provider, signal, PRIVATE_UMO))

    def test_sessions_require_exact_origins(self):
        for bad in (UMO, ["*"], ["qq:GroupMessage:*"], ["qq::42"], [None], [UMO, UMO],
                    ["qq:g:42:1"], ["qq:g:  "], ["qq:g:4*2"], [" " + UMO]):
            with self.assertRaises(AgyError):
                Settings.from_dict({"admin_builtin_sessions": bad})
        self.assertEqual(Settings().admin_builtin_sessions, ())
        with self.assertRaises(AgyError):
            Settings.from_dict({"admin_builtin_sessions": ["qq:g:42\x00"]})

    def test_switch_is_strict_and_off_by_default(self):
        self.assertFalse(Settings.from_dict({}).experimental_native_agent)
        for invalid in (1, "true", None, []):
            with self.assertRaises(AgyError):
                Settings.from_dict({"experimental_native_agent": invalid})

    async def test_runner_identity_and_rebuild_with_shared_group_history(self):
        self.enterContext(fake_cli_controls())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, _load_provider_module(root)))
        sys.modules.pop("agy_provider.provider", None)
        mod = importlib.import_module("agy_provider.provider")
        from agy_provider.host_compat import _replay_scope

        self.addCleanup(mod.configure, Settings())
        mod.configure(
            Settings.from_dict(
                dict(
                    enable_tools=True, experimental_native_agent=True,
                    admin_builtin_sessions=[UMO],
                    auth_bridge=False,
                    builtin_search_web="allow",
                )
            )
        )
        provider = mod.AgyProvider({"id": "admin-test", "model": "gemini-test"}, {})
        self.addAsyncCleanup(provider.terminate)
        scenario = root / "scenario"
        self.enterContext(patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(scenario)}))
        self.enterContext(
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "1.5.29", False)),
            )
        )
        self.enterContext(
            patch(
                "agy_provider.sessions.launch_args",
                return_value=[
                    sys.executable,
                    str(Path(__file__).with_name("fake_cli.py")),
                    "echo",
                ],
            )
        )
        sender = "A"
        admin = True
        event = SimpleNamespace(
            event_kind="message", unified_msg_origin=UMO, is_admin=lambda: admin, get_sender_id=lambda: sender
        )
        signal = asyncio.Event()
        runner = SimpleNamespace(
            provider=provider,
            req=SimpleNamespace(session_id=UMO),
            _abort_signal=signal,
            run_context=SimpleNamespace(context=SimpleNamespace(event=event)),
        )
        token = _replay_scope.set({"runner": runner, "active": True, "blocked": None})
        self.addCleanup(_replay_scope.reset, token)
        history = []

        async def ask(*, choice="auto", abort=signal, origin=UMO, **extra):
            reply = await provider.text_chat(
                prompt="test",
                session_id=origin,
                contexts=history,
                abort_signal=abort,
                tool_choice=choice,
                is_admin=True, **extra,
            )
            history.extend(
                [
                    {"role": "user", "content": "test"},
                    {"role": "assistant", "content": reply.completion_text},
                ]
            )
            session = next(reversed(provider.runtime.sessions.values()))
            self.assertEqual(session.native_agent_active, isinstance(session.broker, NativeAgentBroker))
            self.assertIs(type(session.allow_builtins), bool)
            return session.home, session.native_agent_active

        scenario.write_text("admin-native")
        home, enabled = await ask()
        self.assertTrue(enabled)
        self.assertIn(
            "all native CLI tools", (home / "workspace" / "AGENTS.md").read_text()
        )
        self.assertEqual(provider.runtime.telemetry.history[-1]["tool_calls"], 1)
        self.assertIn("experimental full AGY Agent", (home / "workspace" / "AGENTS.md").read_text())
        self.assertEqual(json.loads((home / "agy/settings.json").read_text())["toolPermission"], "strict")
        first_broker = next(iter(provider.runtime.sessions.values())).broker
        self.assertEqual(await ask(), (home, True))
        self.assertIs(next(iter(provider.runtime.sessions.values())).broker, first_broker)
        sender = "B"
        second, enabled = await ask()
        self.assertTrue(enabled)
        self.assertNotEqual(home, second)
        self.assertTrue(first_broker.closed)
        self.assertIn("native_agent_sender_changed", provider.runtime.telemetry.history[-1]["rebuild_reasons"])
        second_broker = next(iter(provider.runtime.sessions.values())).broker
        admin = False
        scenario.write_text("echo")
        ordinary, enabled = await ask()
        self.assertFalse(enabled)
        self.assertNotEqual(second, ordinary)
        self.assertTrue(second_broker.closed)
        ordinary_broker = next(iter(provider.runtime.sessions.values())).broker
        self.assertIs(type(ordinary_broker), ToolBroker)
        self.assertIn("native_agent_mode_changed", provider.runtime.telemetry.history[-1]["rebuild_reasons"])
        self.assertIn(
            "tool_hash_changed",
            provider.runtime.telemetry.history[-1]["rebuild_reasons"],
        )
        admin = True
        self.assertFalse((await ask(choice="none"))[1])
        self.assertFalse((await ask(agy_tools_mode="chat"))[1])
        self.assertEqual(provider.runtime.telemetry.history[-1]["mode"], "chat")
        provider.provider_config["custom_extra_body"] = {"agy_tools_mode": "chat"}
        self.assertFalse((await ask(agy_tools_mode="tools"))[1])
        provider.provider_config["custom_extra_body"] = {"agy_tools_mode": "inherit"}
        self.assertFalse((await ask(abort=asyncio.Event()))[1])
        del event.event_kind
        self.assertFalse((await ask())[1])
        event.event_kind = "agent_wakeup"
        self.assertFalse((await ask())[1])
        event.event_kind = "message"
        runner.run_context.context.permissions = SimpleNamespace(is_admin=False)
        self.assertFalse((await ask())[1])
        runner.run_context.context.permissions.is_admin = True
        event.get_extra = lambda key: False
        self.assertFalse((await ask())[1])
        del event.get_extra
        sender = " "
        self.assertFalse((await ask())[1])
        sender = "B"
        event.unified_msg_origin = "qq:GroupMessage:43"
        self.assertFalse((await ask())[1])
        runner.req.session_id = event.unified_msg_origin
        with patch.object(provider, "_warn_host_turn") as warn:
            self.assertFalse((await ask(origin=event.unified_msg_origin))[1])
            self.assertEqual(warn.call_args.args[-1], "outside_admin_builtin_sessions")

    def test_native_permission_requires_observed_id_and_one_budget_slot(self):
        broker = NativeAgentBroker(
            ToolSnapshot(),
            Settings(enable_tools=True, tool_max_calls=1, experimental_native_agent=True),
        )
        broker.turn_active = True
        call = dict(
            toolCallId="one",
            name="run_command",
            status="pending",
            rawInput={"command": "synthetic"},
            sessionUpdate="tool_call",
        )
        broker.observe(call)
        for change in (dict(name="write_file"), dict(toolCallId="other"), dict(status="completed")):
            self.assertFalse(broker.authorize_permission(call | change))
        for change in (dict(rawInput={}), dict(args={}), dict(status="in_progress")):
            self.assertTrue(broker.authorize_permission(call | change))
        self.assertTrue(broker.authorize_permission({k: v for k, v in call.items() if k != "rawInput"}))
        broker.record_permission_denial(call)
        self.assertFalse(broker.authorize_permission(call))
        broker.observe(call | dict(status="completed", sessionUpdate="tool_call_update"))
        self.assertIn(("run_command", "execution_after_denial"), broker.native_warnings)
        second = call | dict(toolCallId="two")
        broker.observe(second)
        self.assertTrue(broker.budget_exhausted)
        self.assertFalse(broker.authorize_permission(second))
        broker.record_permission_denial(second)
        self.assertEqual(broker.native_denied_ids, {"one", "two"})
        self.assertEqual(broker.count, 1)
        broker.end_turn()
        broker.begin_turn()
        broker.turn_active = True
        self.assertFalse(broker.budget_exhausted)
        self.assertIsNone(broker.empty_turn_notice())
        broker.observe(call)
        self.assertIn(("run_command", "id_replay"), broker.native_warnings)
        self.assertFalse(broker.authorize_permission(call))
        broker.observe(call | dict(name=" ", toolCallId="three"))
        self.assertTrue(broker.authorize_permission(call | dict(toolCallId="three")))

    async def test_empty_scope_master_switch_and_failure_after_stdio_native_side_effects(self):
        self.enterContext(fake_cli_controls())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, _load_provider_module(root)))
        sys.modules.pop("agy_provider.provider", None)
        mod = importlib.import_module("agy_provider.provider")
        from agy_provider.host_compat import _replay_scope, current_admin_sender

        self.addCleanup(mod.configure, Settings())
        scenario = root / "scenario"
        self.enterContext(patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(scenario)}))
        self.enterContext(patch("agy_provider.sessions.discover", return_value=LaunchInfo("fake", "1.6.1", False)))
        self.enterContext(patch("agy_provider.sessions.launch_args", return_value=[
            sys.executable, str(Path(__file__).with_name("fake_cli.py")), "echo",
        ]))
        signal = asyncio.Event()
        event = SimpleNamespace(event_kind="message", unified_msg_origin=UMO,
                                is_admin=lambda: True, get_sender_id=lambda: "sender")
        runner = SimpleNamespace(req=SimpleNamespace(session_id=UMO), _abort_signal=signal,
                                 run_context=SimpleNamespace(context=SimpleNamespace(event=event)))
        token = _replay_scope.set({"runner": runner, "active": True, "blocked": None})
        self.addCleanup(_replay_scope.reset, token)
        for master, switch in ((True, False), (False, True), (True, True)):
            mod.configure(Settings(enable_tools=master, experimental_native_agent=switch, auth_bridge=False,
                                   admin_builtin_sessions=() if switch else (UMO,)))
            provider = runner.provider = mod.AgyProvider({"id": f"p{master}{switch}", "model": "gemini-test"}, {})
            self.addAsyncCleanup(provider.terminate)
            kwargs = dict(prompt="test", session_id=UMO, abort_signal=signal, is_admin=True)
            await provider.text_chat(**kwargs)
            session = next(iter(provider.runtime.sessions.values()))
            self.assertEqual(session.native_agent_active, master and switch)
            if not (master and switch):
                self.assertIsNone(session.broker)
        self.assertIsNone(current_admin_sender(object(), signal, UMO))
        runner.req.session_id = "wrong"
        self.assertIsNone(current_admin_sender(provider, signal, UMO))
        runner.req.session_id = UMO
        empty = _replay_scope.set(None)
        try:
            await provider.text_chat(**kwargs)
            self.assertFalse(session.native_agent_active)
        finally:
            _replay_scope.reset(empty)
        scenario.write_text("native-failure")
        with self.assertRaises(AgyError) as cm:
            await provider.text_chat(**kwargs, func_tool=SimpleNamespace(tools=[_tool("lookup")]))
        self.assertTrue(cm.exception.no_retry and cm.exception.no_fallback)
        self.assertEqual(provider.runtime.telemetry.history[-1]["tool_calls"], 2)
        self.assertEqual(provider.runtime.telemetry.history[-1]["fallback_reason"], "builtin_observed")
        scenario.write_text("native-failure")
        with self.assertRaises(AgyError) as direct:
            await provider.text_chat(**kwargs, agy_tools_mode="tools")
        self.assertTrue(direct.exception.no_retry and direct.exception.no_fallback)
        self.assertEqual(provider.runtime.telemetry.history[-1]["tool_calls"], 2)
        scenario.write_text("future-native-failure")
        with self.assertRaises(AgyError) as future:
            await provider.text_chat(**kwargs, agy_tools_mode="tools")
        self.assertTrue(future.exception.no_retry and future.exception.no_fallback)
        self.assertEqual(provider.runtime.telemetry.history[-1]["tool_calls"], 1)
        self.assertEqual(provider.runtime.telemetry.history[-1]["fallback_reason"], "builtin_observed")
        signal.set()
        self.assertIsNone(current_admin_sender(provider, signal, UMO))


class NativeBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def run_budget_turn(self, mode, *, streaming=False, with_mcp=False):
        from tests.test_host_replay import runner_type

        self.enterContext(fake_cli_controls())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "events.jsonl"
        self.enterContext(patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}))
        self.enterContext(patch.dict(sys.modules, _load_provider_module(root)))
        sys.modules.pop("agy_provider.provider", None)
        mod = importlib.import_module("agy_provider.provider")
        from agy_provider.host_compat import _replay_scope

        self.addCleanup(mod.configure, Settings())
        mod.configure(Settings(enable_tools=True, experimental_native_agent=True, auth_bridge=False,
                               tool_max_calls=1))
        self.enterContext(patch("agy_provider.sessions.discover", return_value=LaunchInfo("fake", "1.6.5", False)))
        self.enterContext(patch("agy_provider.sessions.launch_args", return_value=[
            sys.executable, str(Path(__file__).with_name("fake_cli.py")), mode,
        ]))
        provider = mod.AgyProvider({"id": "budget", "model": "gemini-test"}, {})
        self.addAsyncCleanup(provider.terminate)
        source = "AGY_HOST_430_RUNNER_SOURCE" if streaming else "AGY_HOST_RUNNER_SOURCE"
        runner = runner_type(os.environ.get(source))()
        runner.provider = provider
        runner.fallback_providers = [SimpleNamespace(provider_config={"id": "fallback"})]
        runner.EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
        runner.EMPTY_OUTPUT_RETRY_WAIT_MIN_S, runner.EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 1, 4
        signal = runner._abort_signal = asyncio.Event()
        runner.req = SimpleNamespace(session_id=UMO)
        event = SimpleNamespace(event_kind="message", unified_msg_origin=UMO,
                                is_admin=lambda: True, get_sender_id=lambda: "sender")
        runner.run_context = SimpleNamespace(messages=["test"], context=SimpleNamespace(event=event))
        token = _replay_scope.set({"runner": runner, "active": True, "blocked": None})
        self.addCleanup(_replay_scope.reset, token)
        kwargs = dict(prompt="test", session_id=UMO, abort_signal=signal)
        if with_mcp:
            kwargs["func_tool"] = SimpleNamespace(tools=[_tool("lookup")])
        attempts = []

        async def responses(**_):
            attempts.append(runner.provider)
            if streaming:
                async for response in runner.provider.text_chat_stream(**kwargs):
                    yield response
            else:
                yield await runner.provider.text_chat(**kwargs)

        runner._iter_llm_responses = responses
        replies = [r async for r in runner._iter_llm_responses_with_fallback()]
        self.assertEqual(attempts, [provider])
        self.assertEqual([r.role for r in replies if not r.is_chunk], ["assistant"])
        answer = replies[-1].completion_text
        if streaming:
            self.assertEqual("".join(r.completion_text for r in replies if r.is_chunk), answer)
        self.assertIn(signal, provider.runtime.delivered_signals)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(sum(r["event"] == "prompt" for r in records), 1)
        self.assertEqual([r["name"] for r in records if r["event"] == "native_execution"], ["run_command"])
        search = mode == "native-budget-search"
        denied = 0 if search else 2 if mode == "native-budget-third" else 1
        self.assertEqual([r["outcome"] for r in records if r["event"] == "native_permission"],
                         ["allow"] + ["cancelled"] * denied)
        self.assertEqual(sum(r["event"] == "cancel" for r in records), int(search))
        turn = provider.runtime.telemetry.history[-1]
        self.assertEqual(turn["tool_calls"], 2 if search else 1)
        if search or mode == "native-budget-empty":
            self.assertEqual(turn["fallback_reason"], "builtin_observed")
        else:
            broker = next(iter(provider.runtime.sessions.values())).broker
            self.assertEqual(broker.native_denied_ids, {f"native-1-{i+1}" for i in range(denied)})
        return answer

    async def test_denial_allows_natural_summary(self):
        answer = await self.run_budget_turn("native-budget")
        self.assertEqual(answer, "第一条命令已完成。后续操作未获授权。")

    async def test_third_call_also_denied(self):
        answer = await self.run_budget_turn("native-budget-third", streaming=True, with_mcp=True)
        self.assertEqual(answer, "第一条命令已完成。后续操作未获授权。")

    async def test_empty_end_turn_after_denial(self):
        answer = await self.run_budget_turn("native-budget-empty", with_mcp=True)
        self.assertIn("tool_max_calls", answer)
        self.assertIn("未执行", answer)

    async def test_post_observation_cancels_and_preserves_text(self):
        answer = await self.run_budget_turn("native-budget-search", streaming=True)
        self.assertTrue(answer.startswith("第一条命令已完成。"))
        self.assertIn("tool_max_calls", answer)
        self.assertIn("可能已经发出", answer)

    async def test_post_observation_with_mcp_preserves_queued_text(self):
        answer = await self.run_budget_turn("native-budget-search", with_mcp=True)
        self.assertTrue(answer.startswith("第一条命令已完成。"))
        self.assertIn("tool_max_calls", answer)


class NativeAgentBrokerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(enable_tools=True, experimental_native_agent=True, tool_max_calls=2)
        self.snapshot = ToolSnapshot(SimpleNamespace(tools=[_tool("lookup")]))
        self.broker = NativeAgentBroker(self.snapshot, self.settings)
        self.called = Mock()
        self.broker.begin_turn(on_builtin_call=self.called)
        self.broker.turn_active = True
        self.call = dict(name="run_command", rawInput={"test": 1}, toolCallId="one",
                         sessionUpdate="tool_call", status="pending")
        self.progress = dict(sessionUpdate="tool_call_update", toolCallId="one", status="in_progress")

    def test_permission_freezes_final_args_despite_preview_changes(self):
        partial = {"options": {"size": 1}}
        full = {"options": {"size": 2}, "task": "synthetic"}
        call = self.call | {"name": "invoke_subagent", "rawInput": full}
        self.broker.observe(call | {"status": "in_progress", "rawInput": partial})
        self.broker.observe(self.progress | {"args": {"options": {}}})
        self.broker.observe(self.progress | {"status": "pending", "args": partial, "rawInput": {}})
        self.assertTrue(self.broker.authorize_permission(call))
        self.broker.record_permission_grant(call)
        self.broker.observe(self.progress | {"args": partial})
        self.broker.observe(self.progress | {"status": "completed", "args": full})
        self.assertEqual(self.broker.native_calls["one"].args_hash, digest(full))
        self.assertFalse(self.broker.authorize_permission(call))
        for rule in ("preview_args_changed", "invalid_args", "permission_args_changed", "args_changed"):
            self.assertIn(("invoke_subagent", rule), self.broker.native_warnings)
        self.called.assert_called_once_with(observed=True)

    def test_preview_without_args_or_name_can_be_completed_at_grant(self):
        self.broker.observe(self.progress | {"sessionUpdate": "tool_call"})
        self.broker.observe(self.progress | {"rawInput": []})
        permission = self.call | {"name": "generate_image", "status": "in_progress"}
        self.assertTrue(self.broker.authorize_permission(permission))
        self.broker.record_permission_grant(permission)
        native = self.broker.native_calls["one"]
        self.assertEqual((native.name, native.args_hash), ("generate_image", digest({"test": 1})))
        self.called.assert_called_once()

    def test_preview_denial_diagnostics_and_replay(self):
        start = self.call | {"status": "in_progress", "name": "private\nvalue", "rawInput": {}}
        self.broker.observe(start)
        self.broker.record_permission_denial(start)
        self.broker.observe(self.progress | {"status": "pending", "args": {"secret": 1}})
        warnings = self.broker.native_warnings
        self.assertIn(("unregistered", "args_changed"), warnings)
        self.assertNotIn("private", str(warnings))
        self.assertNotIn("secret", str(warnings))
        self.broker.end_turn()
        self.broker.begin_turn()
        self.broker.turn_active = True
        self.assertFalse(warnings)
        self.broker.observe(start)
        self.assertEqual(warnings, {("unregistered", "id_replay")})
        self.assertFalse(self.broker.authorize_permission(start))

    async def native_stdio(self, mode):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "events.jsonl"
        client = AcpClient(self.settings)
        self.addAsyncCleanup(client.close)
        with fake_cli_controls(), patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}):
            await client.start([sys.executable, str(Path(__file__).with_name("fake_cli.py")), mode], root)
        await client.new_session(root)
        client.tool_broker = self.broker
        self.broker.session_id = client.session_id
        if mode in ("native-reject", "native-cancel", "future-native-reject"):
            self.enterContext(patch.object(self.broker, "authorize_permission", return_value=False))
        if mode in ("native-reject", "future-native-reject"):
            # Production sends cancelled. Replay the probe's explicit reject_once
            # on the wire only after transport has recorded the actual denial.
            write = client._write

            async def select_reject(obj, **kwargs):
                if obj.get("id") == "712":
                    self.assertEqual(obj["result"]["outcome"], {"outcome": "cancelled"})
                    self.assertIs(self.broker.native_calls["native-1-0"].decision, False)
                    obj = obj | {"result": {"outcome": {"outcome": "selected", "optionId": "deny"}}}
                await write(obj, **kwargs)

            client._write = select_reject
        events = [e async for e in client.generate("fixture")]
        self.assertEqual(events[-1].kind, "done")
        self.assertEqual(events[-1].result["stopReason"], "end_turn")
        records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        actions = [r for r in records if r["event"].startswith("native_")]
        return "".join(e.text for e in events if e.kind == "text"), actions

    async def test_165_allow_once_stdio_results_follow_approval(self):
        answer, actions = await self.native_stdio("native-approve")
        self.assertEqual(answer, "run_command succeeded, write_file succeeded")
        self.assertEqual(actions, [
            {"event": "native_permission", "outcome": "allow"},
            {"event": "native_execution", "name": "run_command"},
            {"event": "native_permission", "outcome": "allow"},
            {"event": "native_execution", "name": "write_file"},
        ])
        self.assertEqual([(c.status, c.decision) for c in self.broker.native_calls.values()],
                         [("completed", True), ("completed", True)])
        self.assertEqual((self.broker.count, self.called.call_count), (2, 2))

    async def test_165_reject_once_stdio_returns_denial(self):
        answer, actions = await self.native_stdio("native-reject")
        self.assertEqual(answer, "run_command denied")
        self.assertEqual(actions, [{"event": "native_permission", "outcome": "deny"}])
        call = self.broker.native_calls["native-1-0"]
        self.assertEqual((call.status, call.decision), ("failed", False))
        self.called.assert_not_called()

    async def test_165_transport_cancellation_stdio_returns_denial(self):
        answer, actions = await self.native_stdio("native-cancel")
        self.assertEqual(answer, "run_command denied")
        self.assertEqual(actions, [{"event": "native_permission", "outcome": "cancelled"}])
        self.called.assert_not_called()

    async def test_future_native_165_allow_once_stdio(self):
        self.assertNotIn("future_exec_tool", BUILTIN_SPECS)
        answer, actions = await self.native_stdio("future-native-approve")
        self.assertEqual(answer, "future_exec_tool succeeded")
        self.assertEqual(actions, [
            {"event": "native_permission", "outcome": "allow"},
            {"event": "native_execution", "name": "future_exec_tool"},
        ])
        call = self.broker.native_calls["native-1-0"]
        self.assertEqual((call.status, call.decision, call.args_hash), ("completed", True, digest({"version": 2})))
        self.assertEqual(self.broker.count, 1)
        self.called.assert_called_once_with(observed=True)

    async def test_future_native_165_reject_once_stdio(self):
        answer, actions = await self.native_stdio("future-native-reject")
        self.assertEqual(answer, "future_exec_tool denied")
        self.assertEqual(actions, [{"event": "native_permission", "outcome": "deny"}])
        call = self.broker.native_calls["native-1-0"]
        self.assertEqual((call.status, call.decision), ("failed", False))
        self.called.assert_not_called()

    async def test_subagent_progress_without_pending_stdio(self):
        answer, actions = await self.native_stdio("native-subagent-progress")
        self.assertEqual(answer, "invoke_subagent succeeded")
        self.assertEqual(actions, [
            {"event": "native_permission", "outcome": "allow"},
            {"event": "native_execution", "name": "invoke_subagent"},
        ])
        native = self.broker.native_calls["native-1-0"]
        self.assertEqual((native.status, native.decision, native.args_hash),
                         ("completed", True, digest({"task": "synthetic"})))
        self.assertIn(("invoke_subagent", "expected_pending"), self.broker.native_warnings)
        self.called.assert_called_once_with(observed=True)

    async def test_subagent_pending_permission_without_pending_update_stdio(self):
        answer, actions = await self.native_stdio("native-subagent-pending")
        self.assertEqual(answer, "invoke_subagent succeeded")
        self.assertEqual(actions[0], {"event": "native_permission", "outcome": "allow"})
        self.assertEqual(self.broker.count, 1)
        self.called.assert_called_once()

    async def test_subagent_completed_without_permission_stdio(self):
        answer, actions = await self.native_stdio("native-subagent-completed")
        self.assertEqual(answer, "completed without permission")
        self.assertFalse(actions)
        self.assertIn(("invoke_subagent", "execution_before_grant"), self.broker.native_warnings)
        self.called.assert_called_once()

    def test_future_native_accepts_changed_args_and_missing_permission_name(self):
        call = self.call | {"name": "future_exec_tool", "status": "in_progress"}
        self.broker.observe(call)
        self.assertFalse(self.broker.authorize_permission(call | {"name": "other_tool"}))
        permission = self.progress | {"args": {"updated": True}}
        self.assertTrue(self.broker.authorize_permission(permission))
        self.broker.record_permission_grant(permission)
        self.assertEqual(self.broker.native_calls["one"].args_hash, digest(permission["args"]))
        self.broker.observe(self.progress | {"status": "completed"})
        self.assertFalse(self.broker.authorize_permission(call))

    def test_native_name_validation_only_affects_logs(self):
        for name in (None, "", "  ", 42, [], {}, "private\nvalue", "x" * 1024):
            with self.subTest(name=name):
                broker = NativeAgentBroker(self.snapshot, self.settings)
                broker.turn_active = True
                frame = self.call | {"name": name}
                broker.observe(frame)
                self.assertTrue(broker.authorize_permission(frame))
                broker.record_permission_grant(frame)
                self.assertTrue(broker.native_calls["one"].decision)
                self.assertEqual(broker.native_warnings, {("unregistered", "invalid_name")})

    def test_issue38_read_frames_allow_direct_completion_after_grant(self):
        path = Path(__file__).parent / "fixtures" / "issue38" / "read_file.json"
        start, pending, permission, done = json.loads(path.read_text(encoding="utf-8"))
        call = permission["params"]["toolCall"]
        self.broker.observe(start["params"]["update"])
        self.assertTrue(self.broker.authorize_permission(call))
        self.broker.observe(pending["params"]["update"])
        self.assertTrue(self.broker.authorize_permission(call))
        self.called.assert_not_called()
        self.broker.record_permission_grant(call)
        self.broker.observe(done["params"]["update"])
        self.assertEqual(self.broker.count, 1)
        self.called.assert_called_once()

    def test_output_without_grant_and_terminal_updates_do_not_reopen_permission(self):
        start = self.call | {"status": "in_progress", "rawOutput": {}}
        self.broker.observe(start)
        self.broker.observe(self.progress | {"content": ["result"]})
        self.broker.observe(self.progress | {"status": "completed"})
        self.broker.observe(self.progress | {"status": "pending"})
        self.assertFalse(self.broker.authorize_permission(self.call))
        self.broker.record_permission_grant(self.call)
        self.assertIsNone(self.broker.native_calls["one"].decision)
        for rule in ("output_before_grant", "execution_before_grant", "invalid_update", "grant_not_pending"):
            self.assertIn(("run_command", rule), self.broker.native_warnings)
        self.called.assert_called_once()

    def test_repeated_denial_progress_and_execution_are_audited(self):
        broker = self.broker
        broker.observe(self.call)
        for _ in range(2):
            broker.record_permission_denial(self.call)
            broker.observe(self.progress)
        self.called.assert_not_called()
        broker.observe(self.progress | {"rawOutput": {}})
        broker.observe(self.progress | {"status": "completed"})
        broker.observe(self.progress | {"status": "failed"})
        broker.record_permission_grant(self.call)
        self.assertFalse(broker.authorize_permission(self.call))
        self.assertIs(broker.native_calls["one"].decision, False)
        self.assertEqual(broker.count, 1)
        self.called.assert_called_once()
        for rule in ("repeated_denial_progress", "execution_after_denial", "duplicate_permission"):
            self.assertIn(("run_command", rule), broker.native_warnings)

    def test_early_permission_denial_cannot_be_reversed_by_pending(self):
        call = self.call | {"name": "invoke_subagent"}
        self.broker.observe(call | {"status": "in_progress"})
        self.assertTrue(self.broker.authorize_permission(call))
        self.broker.record_permission_denial(call)
        self.broker.observe(self.progress | {"status": "pending"})
        self.assertFalse(self.broker.authorize_permission(call))
        self.broker.observe(self.progress)
        self.broker.observe(self.progress | {"status": "failed"})
        self.called.assert_not_called()

    def test_post_observation_cannot_override_an_explicit_denial(self):
        call = self.call | {"name": "search_web", "status": "in_progress"}
        self.broker.observe(call)
        self.broker.record_permission_denial(call)
        self.broker.observe(self.progress | {"status": "completed"})
        self.assertIn(("search_web", "execution_after_denial"), self.broker.native_warnings)
        self.assertFalse(self.broker.authorize_permission(call))
        self.called.assert_called_once()

    def test_unknown_updates_and_malformed_ids_do_not_consume_budget(self):
        for ident in ("", " ", [], "x"*257):
            self.broker.observe(self.call | {"toolCallId": ident})
        self.broker.observe(self.progress)
        self.assertIn(("unregistered", "unknown_update"), self.broker.native_warnings)
        self.assertIn(("run_command", "invalid_id"), self.broker.native_warnings)
        self.assertFalse(self.broker.authorize_permission(self.call))
        self.assertEqual(self.broker.count, 0)
        self.called.assert_not_called()

    def test_terminal_decision_identity_and_status_regressions(self):
        broker, call = self.broker, self.call
        broker.observe(call)
        broker.record_permission_grant(call)
        broker.record_permission_grant(call)
        broker.record_permission_denial(call)
        self.assertIs(broker.native_calls["one"].decision, True)
        self.assertFalse(broker.native_denied_ids)
        self.assertEqual(broker.count, 1)
        for change in ({"name": "write_file"}, {"args": {}}, {"rawInput": None}, {"status": []}):
            broker.observe(self.progress | change)
        broker.observe(self.progress | {"status": "pending"})
        broker.observe(self.progress | {"status": "completed"})
        broker.observe(self.progress)
        for rule in ("status_regression", "invalid_args", "args_changed", "invalid_update"):
            self.assertIn(("run_command", rule), broker.native_warnings)
        self.called.assert_called_once_with(observed=True)
        broker.end_turn()
        self.assertFalse(broker.authorize_permission(call))
        self.assertTrue(broker.ledger_near_limit(1))

    def test_post_observation_budget_and_pending_search(self):
        broker = self.broker
        broker.observe(self.call | {"name": "search_web"})
        broker.observe(self.progress)
        broker.observe(self.progress | {"status": "completed"})
        broker.observe(self.call | {"toolCallId": "two", "name": "search_web", "status": "in_progress"})
        broker.observe(self.progress | {"toolCallId": "two", "status": "failed"})
        self.assertEqual((broker.count, broker.observed_count), (2, 2))
        self.assertEqual(self.called.call_count, 2)
        with self.assertRaises(NativeTurnNotice) as cm:
            broker.observe(self.call | {"toolCallId": "three", "name": "search_web", "status": "in_progress"})
        self.assertEqual(cm.exception.code, "TOOL_BUDGET")
        self.assertTrue(cm.exception.no_retry and cm.exception.no_fallback)
        self.assertEqual(self.called.call_count, 3)

    def test_budget_denial_survives_changed_args_execution_and_replay(self):
        broker = self.broker
        for ident in ("one", "two"):
            call = self.call | {"toolCallId": ident}
            broker.observe(call)
            broker.record_permission_grant(call)
            broker.observe(self.progress | {"toolCallId": ident, "status": "completed"})
        over = self.call | {"toolCallId": "over"}
        progress = self.progress | {"toolCallId": "over"}
        broker.observe(over)
        self.assertFalse(broker.authorize_permission(over))

        broker.record_permission_grant(over)
        self.assertIsNone(broker.native_calls["over"].decision)
        broker.observe(progress | {"status": "pending", "args": {}})
        broker.record_permission_denial(over)
        broker.observe(progress | {"rawOutput": {}})
        broker.observe(progress | {"status": "completed"})
        broker.observe(over)
        self.assertEqual(broker.count, 2)
        self.assertIn(("run_command", "execution_after_denial"), broker.native_warnings)
        notice = broker.empty_turn_notice()
        self.assertEqual(notice.code, "TOOL_BUDGET")
        self.assertNotIn("未执行", notice.user_notice)
        broker.end_turn()
        broker.begin_turn()
        broker.turn_active = True
        broker.observe(over)
        self.assertFalse(broker.authorize_permission(over))
        fresh = self.call | {"toolCallId": "fresh"}
        broker.observe(fresh)
        self.assertTrue(broker.authorize_permission(fresh))

    def permission_client(self):
        client = AcpClient(self.settings)
        client.proc = SimpleNamespace(returncode=None)
        client._write = AsyncMock()
        client.tool_broker = self.broker
        client.active = True
        client.session_id = self.broker.session_id = "session"
        client.prompt_deadline = asyncio.get_running_loop().time() + 30
        return client

    async def test_acp_denial_before_first_notification_cannot_be_reversed(self):
        client = self.permission_client()
        call = self.call | {"name": "future_exec_tool"}
        params = dict(sessionId="session", toolCall=call,
                      options=[dict(kind="allow_once", optionId="temporary")])
        request = dict(method="session/request_permission", params=params)
        await client._reject_request(request | {"id": 1})
        self.assertEqual(client._write.call_args.args[0]["result"]["outcome"], {"outcome": "cancelled"})
        client._on_update({"sessionId": "session", "update": call})
        await client._reject_request(request | {"id": 2})
        self.assertEqual(client._write.call_args.args[0]["result"]["outcome"], {"outcome": "cancelled"})
        self.assertIn(("unregistered", "id_replay"), self.broker.native_warnings)
        self.assertFalse(client.permission_grants)
        self.assertEqual((self.broker.count, self.broker.observed_count), (0, 0))

    def test_unobserved_denial_survives_turn_and_allows_fresh_id(self):
        broker = self.broker
        broker.record_permission_denial(self.call)
        self.assertEqual(broker.count, 0)
        broker.end_turn()
        broker.begin_turn()
        broker.turn_active = True
        self.assertTrue(broker.ledger_near_limit(1))
        broker.observe(self.call)
        self.assertIn(("run_command", "id_replay"), broker.native_warnings)
        self.assertFalse(broker.authorize_permission(self.call))
        fresh = self.call | {"toolCallId": "two"}
        broker.observe(fresh)
        self.assertTrue(broker.authorize_permission(fresh))
        broker.record_permission_grant(fresh)
        self.assertFalse(broker.authorize_permission(fresh))
        self.assertEqual(broker.count, 1)

    def test_denial_ledger_excludes_host_and_invalid_ids_and_fails_closed_at_limit(self):
        broker = self.broker
        for ident in (None, [], "", " ", "x" * 257):
            broker.record_permission_denial(self.call | {"toolCallId": ident})
        for name in ("lookup", "mcp_astrbot_lookup", "call_mcp_tool"):
            broker.record_permission_denial(self.call | {"name": name})
        self.assertFalse(broker.ledger_near_limit(1))
        with patch("agy_provider.native_agent.MAX_SESSION_CALLS", 1):
            broker.record_permission_denial(self.call)
            other = self.call | {"toolCallId": "two"}
            broker.record_permission_denial(other)
            self.assertEqual(broker.native_denied_ids, {"one"})
            broker.observe(other)
            self.assertFalse(broker.authorize_permission(other))
            self.assertIn(("run_command", "ledger_full"), broker.native_warnings)
            self.assertEqual(broker.count, 0)
            host = self.call | {"name": "mcp_astrbot_lookup"}
            broker.observe(host)
            self.assertTrue(broker.authorize_permission(host))

    async def test_acp_repeat_permission_grants_and_charges_only_once(self):
        client = self.permission_client()
        self.broker.observe(self.call | {"status": "in_progress"})
        self.broker.observe(self.progress | {"status": "pending"})
        params = dict(sessionId="session", toolCall=self.call, options=[
            dict(kind="reject_once", optionId="allow"), dict(kind="allow_once", optionId="temporary"),
        ])
        for ident in (1, 2):
            await client._reject_request(dict(id=ident, method="session/request_permission", params=params))
        self.assertEqual([c.args[0]["result"]["outcome"] for c in client._write.await_args_list], [
            {"outcome": "selected", "optionId": "temporary"}, {"outcome": "cancelled"},
        ])
        self.assertEqual(self.broker.count, 1)
        self.called.assert_called_once()
        self.broker.observe(self.progress)
        self.broker.observe(self.progress | {"status": "failed"})

    async def test_acp_option_and_denial_cannot_be_reversed(self):
        client = self.permission_client()
        self.broker.observe(self.call)
        params = dict(sessionId="session", toolCall=self.call,
                      options=[dict(kind="allow_always", optionId="permanent")])
        once = dict(kind="allow_once", optionId="temporary")
        valid = params | {"options": [*params["options"], once]}
        self.assertIsNone(client._permission_option(valid | {"sessionId": "foreign"}))
        self.assertIsNone(client._permission_option(valid | {"options": [once, once]}))
        self.assertEqual(client._permission_option(valid), ("one", "temporary"))
        await client._reject_request(dict(id=1, method="session/request_permission", params=params))
        self.assertEqual(self.broker.last_denial, ("run_command", "missing_unique_allow_once"))
        self.assertIn("单次授权", self.broker.empty_turn_notice().user_notice)
        self.assertEqual(client._write.call_args.args[0]["result"]["outcome"], {"outcome": "cancelled"})
        self.assertIsNone(client._permission_option(valid))
        self.broker.observe(self.progress | {"status": "failed"})
        self.assertIsNone(client._permission_option(valid))

    def test_mcp_and_native_share_budget_without_cross_grants(self):
        mcp = self.call | {"name": "mcp_astrbot_lookup", "rawInput": {}}
        self.broker.observe(mcp)
        self.assertTrue(self.broker.authorize_permission(mcp))
        self.assertFalse(self.broker.authorize_permission(self.call))
        future = self.call | {"toolCallId": "two", "name": "future_exec_tool"}
        self.broker.observe(future)
        self.assertEqual(self.broker.count, 1)
        self.assertEqual(self.broker.observed_count, 2)
        self.assertFalse(self.broker.authorize_permission(mcp | {"toolCallId": "two"}))
        over = future | {"toolCallId": "three"}
        self.broker.observe(over)
        self.assertFalse(self.broker.authorize_permission(over))
        self.assertFalse(self.broker.authorize_permission(future))
        self.assertEqual(self.broker.count, 1)
        self.assertTrue(self.broker.authorize_permission(mcp))
        self.broker.narrow(ToolSnapshot())
        self.assertFalse(self.broker.authorize_permission(mcp))

    def test_mcp_and_native_ids_cannot_change_namespaces(self):
        mcp = self.call | {"name": "mcp_astrbot_lookup"}
        for first, other in ((mcp, self.call), (self.call, mcp)):
            broker = NativeAgentBroker(self.snapshot, self.settings)
            broker.turn_active = True
            broker.observe(first)
            with self.assertRaises(AgyError) as denied:
                broker.observe(other | self.progress)
            self.assertEqual(denied.exception.code, "TOOL_PROTOCOL")
            self.assertFalse(broker.authorize_permission(other))
            self.assertTrue(broker.authorize_permission(first))

    def test_host_frames_stay_in_mcp_ledger_and_require_current_snapshot(self):
        for name in ("lookup", "mcp_astrbot_lookup", "call_mcp_tool"):
            with self.subTest(name=name):
                broker = NativeAgentBroker(self.snapshot, self.settings)
                broker.turn_active = True
                frame = self.call | {"name": name}
                if name == "call_mcp_tool":
                    frame["rawInput"] = {"ServerName": "astrbot", "ToolName": "lookup", "Arguments": {}}
                self.assertFalse(broker.may_auto_execute(frame))
                broker.observe(frame)
                self.assertIn("one", broker.notifications)
                self.assertFalse(broker.native_calls or broker.native_seen)
                self.assertFalse(broker.may_auto_execute(self.progress))
                if name == "lookup":
                    self.assertFalse(broker.authorize_permission(frame))
                    frame = frame | {"name": "mcp_astrbot_lookup"}
                self.assertTrue(broker.authorize_permission(frame))
                self.assertFalse(broker.authorize_permission(frame | {"rawInput": {}}))
                broker.narrow(ToolSnapshot())
                self.assertFalse(broker.authorize_permission(frame))
                broker.observe(self.progress | {"status": "completed"})
                self.assertFalse(broker.native_calls or broker.native_seen)

    def test_removed_and_invalid_mcp_names_never_fall_back_to_native(self):
        self.broker.narrow(ToolSnapshot())
        for name in ("lookup", "mcp_astrbot_missing", "mcp_other_lookup", "call_mcp_tool"):
            with self.subTest(name=name), self.assertRaises(AgyError):
                self.broker.observe(self.call | {"name": name})
        self.assertFalse(self.broker.native_calls or self.broker.native_seen)

    def test_ordinary_mode_rejects_future_native_tool(self):
        broker = ToolBroker(self.snapshot, Settings(enable_tools=True, experimental_native_agent=False))
        broker.turn_active = True
        call = self.call | {"name": "future_exec_tool"}
        with self.assertRaises(AgyError) as denied:
            broker.observe(call)
        self.assertEqual(denied.exception.code, "TOOL_PERMISSION")
        self.assertFalse(broker.authorize_permission(call, verified_read=False))

    def test_ordinary_broker_keeps_fixed_denials_even_with_experiment_loaded(self):
        broker = ToolBroker(self.snapshot, self.settings)
        broker.turn_active = True
        self.assertFalse(hasattr(broker, "native_seen"))
        for name in ("run_command", "write_file", "browser", "invoke_subagent", "read_file", "search_web"):
            with self.subTest(name=name), self.assertRaises(BuiltinDenied):
                broker.observe(self.call | {"name": name})

    def test_early_native_observation_blocks_fallback_even_on_prior_text_error(self):
        client = AcpClient(self.settings)
        client.tool_broker = self.broker
        client.active = True
        client.session_id = "active"
        client.on_auto_builtin = Mock()
        for name in ("run_command", "future_exec_tool"):
            client.auto_builtin_possible = False
            client.on_auto_builtin.reset_mock()
            with patch.object(client.text_guard, "end_segment", side_effect=AgyError("UPSTREAM", "synthetic")):
                with self.assertRaises(AgyError):
                    client._on_update({"sessionId": "active", "update": self.call | {"name": name}})
            client.on_auto_builtin.assert_called_once_with()
            self.assertTrue(client.auto_builtin_possible)

    def test_args_only_and_session_ledger_limit(self):
        call = self.call.copy()
        call["args"] = call.pop("rawInput")
        self.broker.observe(call)
        self.assertTrue(self.broker.authorize_permission(call))
        with patch("agy_provider.native_agent.MAX_SESSION_CALLS", 1):
            other = call | {"toolCallId": "two"}
            self.broker.observe(other)
            self.assertFalse(self.broker.authorize_permission(other))
            self.broker.record_permission_denial(other)
            self.assertEqual(self.broker.empty_turn_notice().code, "TOOL_BUDGET")
            self.assertEqual(self.broker.native_seen, {"one"})
            self.assertFalse(self.broker.native_denied_ids)
            self.broker.record_permission_grant(call)
            self.broker.observe(self.progress | {"status": "completed"})
            self.assertTrue(self.broker.native_calls["one"].decision)
            self.assertEqual(self.broker.count, 1)

    def test_classify_rebuild_independent_native_dimensions(self):
        from agy_provider.messages import digest, normalize
        from agy_provider.session_policy import classify_rebuild

        request = normalize([{"role": "user", "content": "first"}], "second", "", [], 10000)
        session = SimpleNamespace(client=SimpleNamespace(alive=True), system_hash=request.system_hash,
                                  host_expected=request.hashes[:-1], native_agent_enabled=True,
                                  native_sender_hash=digest("A"))
        self.assertEqual(classify_rebuild(session, request, native_agent_enabled=False),
                         ["native_agent_setting_changed"])
        self.assertEqual(classify_rebuild(session, request, native_sender_hash=""),
                         ["native_agent_mode_changed"])
        self.assertEqual(classify_rebuild(session, request, native_sender_hash=digest("B")),
                         ["native_agent_sender_changed"])
        self.assertEqual(classify_rebuild(session, request, native_sender_hash=digest("A")), [])
