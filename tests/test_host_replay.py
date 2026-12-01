"""Exercise the native host's catch-and-fallback contract without AstrBot I/O.

Optionally run the exact official 4.29.4 method via AGY_HOST_RUNNER_SOURCE.
The optional source is read/AST-selected locally; tests never fetch code.
"""

import ast
import asyncio
from contextlib import aclosing
import os
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agy_provider.errors import AgyError
from agy_provider.host_compat import install_host_compat, uninstall_host_compat


class Response:
    is_chunk = False

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Attempt:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _OneAttempt:
    """AgyError is not EmptyModelOutputError, so native retry makes one attempt."""
    def __init__(self, **kwargs):
        pass

    async def __aiter__(self):
        yield _Attempt()


def runner_type(official_source=None):
    class Runner:
        async def reset(self, provider, request, tool_schema_mode="full"):
            self.provider = provider

        async def step_until_done(self):
            if False:
                yield

        async def _iter_llm_responses(self, **kwargs):
            provider = self.provider
            provider.calls += 1
            await asyncio.sleep(0)
            if provider.partial:
                yield Response(is_chunk=True, completion_text=provider.partial)
            if provider.error:
                raise provider.error
            yield Response(is_chunk=False, role="assistant", completion_text="success")

        async def _iter_llm_responses_with_fallback(self):
            # Same boundary as 4.29.4: broad Exception fallback, no attribute check.
            for candidate in [self.provider, *self.fallback_providers]:
                self.provider = candidate
                try:
                    async for response in self._iter_llm_responses():
                        yield response
                    return
                except Exception:
                    continue
            yield Response(role="err", completion_text="all failed")

        def _is_stop_requested(self):
            return False

        def _sanitize_malformed_tool_calls(self, response):
            pass

    if official_source:
        module = ast.parse(Path(official_source).read_text(encoding="utf-8"))
        cls = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "ToolLoopAgentRunner")
        method = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_iter_llm_responses_with_fallback")
        namespace = {"T": types, "LLMResponse": Response, "AsyncRetrying": _OneAttempt,
                     "EmptyModelOutputError": type("EmptyModelOutputError", (Exception,), {}),
                     "retry_if_exception_type": lambda *a, **k: None,
                     "stop_after_attempt": lambda *a, **k: None, "wait_exponential": lambda *a, **k: None,
                     "logger": Mock(), "asyncio": asyncio, "aclosing": aclosing,
                     "_ModelInterruptedBySteering": type("Steering", (Exception,), {}),
                     "ConversationPersistenceError": type("PersistenceError", (Exception,), {})}
        # Deferred annotations avoid importing AstrBot/typing/tenacity modules.
        code = "from __future__ import annotations\n" + ast.unparse(method)
        exec(compile(code, str(official_source), "exec"), namespace)
        Runner._iter_llm_responses_with_fallback = namespace[method.name]
    return Runner


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, runner, *, partial="", error=None, owned=True):
        one = SimpleNamespace(agy_plugin_owner="test-owner" if owned else "someone-else",
                              provider_config={"id": "primary"}, calls=0, partial=partial, error=error)
        two = SimpleNamespace(provider_config={"id": "fallback"}, calls=0, partial="", error=None)
        instance = runner()
        instance.provider, instance.fallback_providers = one, [two]
        instance.run_context = SimpleNamespace(messages=["hello"])
        instance.EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
        instance.EMPTY_OUTPUT_RETRY_WAIT_MIN_S, instance.EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 1, 4
        entities = SimpleNamespace(LLMResponse=Response)
        with patch.dict(sys.modules, {"astrbot.core.provider.entities": entities}):
            events = [event async for event in instance._iter_llm_responses_with_fallback()]
        return events, one, two, instance

    async def exercise(self, runner):
        install_host_compat(runner, owner="test-owner", logger=Mock())
        try:
            for partial, error in (("partial", AgyError("QUOTA", "safe")),
                                   ("", AgyError("UPSTREAM", "after tool", no_retry=True, no_fallback=True))):
                events, one, two, instance = await self.run_case(runner, partial=partial, error=error)
                self.assertEqual((one.calls, two.calls), (1, 0))
                self.assertEqual(events[-1].role, "err")
                self.assertIs(instance.provider, one)
            # Cooldown is no_retry but permits a different fallback before output.
            events, one, two, _ = await self.run_case(runner, error=AgyError("RATE_LIMIT", "cooldown", no_retry=True))
            self.assertEqual(two.calls, 1)
            events, one, two, _ = await self.run_case(runner, partial="foreign", error=AgyError("QUOTA", "safe"), owned=False)
            self.assertEqual(two.calls, 1)
            results = await asyncio.gather(
                self.run_case(runner, partial="partial", error=AgyError("QUOTA", "safe")),
                self.run_case(runner))
            self.assertEqual([result[2].calls for result in results], [0, 0])
            self.assertEqual(results[1][0][-1].completion_text, "success")
        finally:
            uninstall_host_compat(runner)

    async def test_partial_tool_and_preoutput_fallback_scopes(self):
        await self.exercise(runner_type())

    @unittest.skipUnless(os.environ.get("AGY_HOST_RUNNER_SOURCE"), "Optional official source not supplied")
    async def test_official_4294_fallback_contract(self):
        await self.exercise(runner_type(os.environ["AGY_HOST_RUNNER_SOURCE"]))

    @unittest.skipUnless(os.environ.get("AGY_HOST_430_RUNNER_SOURCE"), "Optional 4.30 source not supplied")
    async def test_official_430_fallback_contract(self):
        await self.exercise(runner_type(os.environ["AGY_HOST_430_RUNNER_SOURCE"]))

    async def test_430_input_uses_separate_turn_and_preserves_host_conversation_identity(self):
        class Runner(runner_type()):
            def follow_up(self, **kwargs):
                return "native ticket"

            async def reset(self, provider, request, tool_schema_mode="full"):
                self.provider = provider
                self.request = request

        original = Runner.follow_up
        install_host_compat(Runner, owner="test-owner", logger=Mock())
        self.addCleanup(uninstall_host_compat, Runner)
        runner = Runner()
        request = SimpleNamespace(session_id="", conversation=SimpleNamespace(cid="existing"))
        await runner.reset(SimpleNamespace(agy_plugin_owner="test-owner"), request)
        self.assertIs(runner.request, request)
        self.assertEqual(runner.follow_up(message_text="legacy"), "native ticket")
        runner._steering_signal = asyncio.Event()
        self.assertIsNone(runner.follow_up(message_text="new turn"))
        runner.provider = SimpleNamespace()
        self.assertEqual(runner.follow_up(message_text="foreign"), "native ticket")
        uninstall_host_compat(Runner)
        self.assertIs(Runner.follow_up, original)

    async def test_mixed_fallback_selects_schema_per_candidate(self):
        class Runner(runner_type()):
            async def reset(self, provider, request, tool_schema_mode="full", fallback_providers=()):
                self.provider = provider
                self.fallback_providers = fallback_providers
                self.tool_schema_mode = tool_schema_mode
                self._abort_signal = asyncio.Event()

            async def _iter_llm_responses(self, **kwargs):
                modes.append(self.tool_schema_mode)
                if self.provider is not last:
                    raise AgyError("UPSTREAM", "before output")
                yield Response(role="assistant", completion_text="ok")

        modes = []
        first, last = SimpleNamespace(), SimpleNamespace()
        acp = SimpleNamespace(agy_plugin_owner="test-owner")
        install_host_compat(Runner, owner="test-owner", logger=Mock())
        self.addCleanup(uninstall_host_compat, Runner)
        runner = Runner()
        await runner.reset(first, SimpleNamespace(), "skills_like", [acp, last])
        responses = [item async for item in runner._iter_llm_responses_with_fallback()]
        self.assertEqual(responses[-1].completion_text, "ok")
        self.assertEqual(modes, ["skills_like", "full", "skills_like"])

    async def test_uninstall_preserves_third_party_wrappers(self):
        runner = runner_type()
        original = runner._iter_llm_responses
        install_host_compat(runner, owner="test-owner", logger=Mock())
        ours = runner._iter_llm_responses
        def third_party(self, *args, **kwargs):
            return ours(self, *args, **kwargs)
        runner._iter_llm_responses = third_party
        uninstall_host_compat(runner)
        self.assertIs(runner._iter_llm_responses, third_party)
        self.assertIsNot(runner._iter_llm_responses, original)
        _, _, two, _ = await self.run_case(runner, partial="partial", error=AgyError("QUOTA", "safe"))
        self.assertEqual(two.calls, 1)

    async def test_acp_context_counter_estimates_each_step_and_preserves_other_providers(self):
        class Runner(runner_type()):
            async def reset(
                self, provider, request, tool_schema_mode="full",
                custom_token_counter=None, fallback_providers=None,
            ):
                await super().reset(provider, request, tool_schema_mode)
                self.token_counter = custom_token_counter
                self.fallback_providers = fallback_providers or []

        install_host_compat(Runner, owner="test-owner", logger=Mock())
        self.addCleanup(uninstall_host_compat, Runner)
        acp = SimpleNamespace(agy_plugin_owner="test-owner")
        other = SimpleNamespace()
        request = SimpleNamespace(session_id="conversation")
        counter = Mock()
        counter.count_tokens.side_effect = (
            lambda messages, trusted=0: trusted or sum(map(len, messages))
        )
        stale = 1_200_000
        messages = ["short conversation"]
        runner = Runner()
        await runner.reset(acp, request, custom_token_counter=counter, fallback_providers=[other])

        for _ in range(3):
            messages.append("tool result")
            self.assertEqual(
                runner.token_counter.count_tokens(messages, stale), sum(map(len, messages)),
            )
        messages.append("x" * 200_000)
        self.assertEqual(
            runner.token_counter.count_tokens(messages, stale), sum(map(len, messages)),
        )

        runner.provider = other
        self.assertEqual(runner.token_counter.count_tokens(messages, stale), stale)
        await runner.reset(other, request, custom_token_counter=counter)
        self.assertIs(runner.token_counter, counter)
        await runner.reset(other, request, custom_token_counter=counter, fallback_providers=[acp])
        self.assertEqual(runner.token_counter.count_tokens(messages, stale), stale)
        runner.provider = acp
        self.assertEqual(
            runner.token_counter.count_tokens(messages, stale), sum(map(len, messages)),
        )
        uninstall_host_compat(Runner)
        self.assertEqual(runner.token_counter.count_tokens(messages, stale), stale)
