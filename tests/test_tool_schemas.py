"""Gemini schema hints must not change the host execution contract."""

import asyncio
import copy
import unittest
from types import SimpleNamespace

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.tools import FRAME_LIMIT, MAX_TOOL_SCHEMA_BYTES, ToolBroker, ToolSnapshot


def snapshot_for(array_schema):
    schema = {
        "type": "object",
        "properties": {"values": array_schema},
        "required": ["values"],
        "additionalProperties": False,
    }
    tool = SimpleNamespace(
        name="echo", active=True, description="echo", parameters=schema,
    )
    return ToolSnapshot(SimpleNamespace(tools=[tool])), schema


class ToolSchemaTests(unittest.IsolatedAsyncioTestCase):
    def broker(self, snapshot):
        broker = ToolBroker(snapshot, Settings(auth_bridge=False, enable_tools=True))
        broker.session_id = "schema-session"
        broker.turn_active = True
        return broker

    def request(self, values):
        return {
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "echo",
                "arguments": {"values": values},
                "_meta": {
                    "antigravity.google/conversation_id": "schema-session",
                    "antigravity.google/root_conversation_id": "schema-session",
                },
            },
        }

    async def round_trip(self, snapshot, values):
        broker = self.broker(snapshot)
        task = asyncio.create_task(broker.dispatch(self.request(values)))
        try:
            # If validation rejects a value, fail immediately rather than wait
            # on the empty ready queue until the execution budget expires.
            await asyncio.sleep(0)
            if task.done():
                await task
                self.fail("Tool call completed without host handoff")
            call = broker.ready.get_nowait()
            self.assertEqual(call.arguments, {"values": values})
            broker.handoff(call)
            broker.resolve(call.id, "host result")
            result = await asyncio.wait_for(task, 1)
            self.assertEqual(result, {
                "content": [{"type": "text", "text": "host result"}],
                "isError": False,
            })
            self.assertFalse(broker.pending)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_missing_items_accepts_numbers_objects_empty_and_nested_values(self):
        snapshot, _ = snapshot_for({"type": "array"})
        self.assertEqual(
            snapshot.tools[0]["inputSchema"]["properties"]["values"]["items"],
            {"type": "string"},
        )
        for values in ([1, 2.5], [{"name": "object"}], [], [[1], [{"n": 2}]]):
            with self.subTest(values=values):
                await self.round_trip(snapshot, values)

    async def test_nested_array_missing_items_uses_original_contract(self):
        snapshot, _ = snapshot_for({"type": "array", "items": {"type": "array"}})
        self.assertEqual(
            snapshot.tools[0]["inputSchema"]["properties"]["values"]["items"]["items"],
            {"type": "string"},
        )
        await self.round_trip(snapshot, [[1, {"nested": True}], []])

    async def test_explicit_string_items_still_rejects_non_strings(self):
        snapshot, _ = snapshot_for({"type": "array", "items": {"type": "string"}})
        await self.round_trip(snapshot, ["valid"])
        await self.round_trip(snapshot, [])
        for values in ([1], [{}], [["nested"]]):
            with self.subTest(values=values):
                broker = self.broker(snapshot)
                with self.assertRaises(AgyError) as caught:
                    await broker.dispatch(self.request(values))
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")
                self.assertTrue(broker.ready.empty())
                self.assertFalse(broker.pending)

    def test_host_schema_and_model_schema_are_independent_copies(self):
        original_array = {"type": "array", "items": {"type": "array"}}
        before = copy.deepcopy(original_array)
        snapshot, source = snapshot_for(original_array)
        self.assertEqual(source["properties"]["values"], before)
        self.assertEqual(snapshot.to_host_schema["echo"], source)
        source["properties"]["values"]["minItems"] = 3
        self.assertNotIn("minItems", snapshot.to_host_schema["echo"]["properties"]["values"])
        snapshot.tools[0]["inputSchema"]["properties"]["values"]["items"]["items"]["type"] = "number"
        self.assertEqual(snapshot.to_host_schema["echo"]["properties"]["values"], before)

    def test_fingerprint_distinguishes_host_contracts_with_identical_model_schema(self):
        unconstrained, _ = snapshot_for({"type": "array"})
        strings, _ = snapshot_for({"type": "array", "items": {"type": "string"}})
        same, _ = snapshot_for({"type": "array"})
        self.assertEqual(unconstrained.tools, strings.tools)
        self.assertNotEqual(unconstrained.fingerprint, strings.fingerprint)
        self.assertEqual(unconstrained.fingerprint, same.fingerprint)

    async def test_optional_union_combinators_and_deep_arrays_sanitized_without_narrowing(self):
        # 覆盖 Pydantic Optional[list] (anyOf)、联合类型列表、additionalProperties 及 >8 层嵌套
        deep = {"type": "array"}
        for _ in range(10):
            deep = {"type": "object", "properties": {"next": deep}}
        schema = {
            "type": "object",
            "properties": {
                "opt_any": {"anyOf": [{"type": "array"}, {"type": "null"}]},
                "opt_one": {"oneOf": [{"type": "array"}, {"type": "string"}]},
                "opt_all": {"allOf": [{"type": "array"}]},
                "union_type": {"type": ["array", "null"]},
                "dict_of_lists": {
                    "type": "object",
                    "additionalProperties": {"type": "array"},
                },
                "deep": deep,
            },
            "additionalProperties": False,
        }
        original = copy.deepcopy(schema)
        tool = SimpleNamespace(
            name="complex", active=True, description="complex", parameters=schema
        )
        snap = ToolSnapshot(SimpleNamespace(tools=[tool]))
        self.assertEqual(snap.skipped, [])
        wire_props = snap.tools[0]["inputSchema"]["properties"]
        self.assertEqual(
            wire_props["opt_any"]["anyOf"][0]["items"], {"type": "string"}
        )
        self.assertEqual(
            wire_props["opt_one"]["oneOf"][0]["items"], {"type": "string"}
        )
        self.assertEqual(
            wire_props["opt_all"]["allOf"][0]["items"], {"type": "string"}
        )
        self.assertEqual(wire_props["union_type"]["items"], {"type": "string"})
        self.assertEqual(
            wire_props["dict_of_lists"]["additionalProperties"]["items"],
            {"type": "string"},
        )
        cursor = wire_props["deep"]
        for _ in range(10):
            cursor = cursor["properties"]["next"]
        self.assertEqual(cursor["items"], {"type": "string"})
        # 宿主原始契约保持独立，仍接受非字符串数组与 null
        self.assertEqual(snap.to_host_schema["complex"], original)
        broker = self.broker(snap)
        req = {
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "complex",
                "arguments": {
                    "opt_any": [1, {"ok": True}],
                    "opt_one": [42],
                    "opt_all": [False],
                    "union_type": None,
                    "dict_of_lists": {"k": [1, 2]},
                },
                "_meta": {
                    "antigravity.google/conversation_id": "schema-session",
                    "antigravity.google/root_conversation_id": "schema-session",
                },
            },
        }
        task = asyncio.create_task(broker.dispatch(req))
        try:
            await asyncio.sleep(0)
            call = broker.ready.get_nowait()
            broker.handoff(call)
            broker.resolve(call.id, "ok")
            res = await asyncio.wait_for(task, 1)
            self.assertFalse(res["isError"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def test_tool_snapshot_count_and_size_budgets_and_sanitized_errors(self):
        # 256 个工具应在预算内通过；非活跃工具不计入预算
        def make_tool(idx, desc="short"):
            return SimpleNamespace(
                name=f"secret_tool_{idx}",
                active=True,
                description=desc,
                parameters={
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "additionalProperties": False,
                },
            )

        inactive = SimpleNamespace(
            name="inactive_extra", active=False, description="unused", parameters=None,
        )
        for count in (129, 256):
            with self.subTest(count=count):
                tools = SimpleNamespace(tools=[*(make_tool(i) for i in range(count)), inactive])
                snapshot = ToolSnapshot(tools)
                self.assertEqual(len(snapshot.tools), count)
                self.assertGreater(snapshot.schema_bytes, 0)

        # 超过 256 个工具应报明确数量超限且不泄露工具名或描述
        with self.assertRaises(AgyError) as over_count:
            ToolSnapshot(SimpleNamespace(tools=[make_tool(i, f"SECRET_DESC_{i}") for i in range(257)]))
        self.assertEqual(over_count.exception.code, "TOOL_SCHEMA")
        msg = str(over_count.exception)
        self.assertIn("257", msg)
        self.assertIn("256", msg)
        self.assertNotIn("secret_tool_", msg)
        self.assertNotIn("SECRET_DESC_", msg)

        # 超过旧 512 KiB 但在新 2 MiB 体积预算内应通过（例如 100 个工具总计 ~800 KiB）
        medium_desc = "D" * 8000
        ok_medium_bytes = ToolSnapshot(
            SimpleNamespace(tools=[make_tool(i, medium_desc) for i in range(100)])
        )
        self.assertEqual(len(ok_medium_bytes.tools), 100)
        self.assertGreater(ok_medium_bytes.schema_bytes, FRAME_LIMIT // 2)
        self.assertLessEqual(ok_medium_bytes.schema_bytes, 2 * FRAME_LIMIT)

        # 仅体积超过 2 MiB 时应报明确体积超限且不泄露工具名或描述
        big_desc = "SECRET_PAYLOAD_" + ("X" * 30000)
        with self.assertRaises(AgyError) as over_bytes:
            ToolSnapshot(SimpleNamespace(tools=[make_tool(i, big_desc) for i in range(80)]))
        self.assertEqual(over_bytes.exception.code, "TOOL_SCHEMA")
        bmsg = str(over_bytes.exception)
        self.assertIn("工具声明体积", bmsg)
        self.assertIn("2048 KiB", bmsg)
        self.assertNotIn("工具数量", bmsg)
        self.assertNotIn("secret_tool_", bmsg)
        self.assertNotIn("SECRET_PAYLOAD_", bmsg)

        # 数量与体积同时超限时，两项原因均应明确报告
        both_desc = "Y" * 10000
        with self.assertRaises(AgyError) as over_both:
            ToolSnapshot(SimpleNamespace(tools=[make_tool(i, both_desc) for i in range(257)]))
        self.assertEqual(over_both.exception.code, "TOOL_SCHEMA")
        both_msg = str(over_both.exception)
        self.assertIn("工具数量 257", both_msg)
        self.assertIn("工具声明体积", both_msg)

    def test_exact_utf8_schema_budget_and_one_byte_over(self):
        tool = SimpleNamespace(name="utf8", active=True, description="", parameters=None)
        toolset = SimpleNamespace(tools=[tool])
        remaining = MAX_TOOL_SCHEMA_BYTES - ToolSnapshot(toolset).schema_bytes
        multibyte_chars, tail = divmod(remaining, len("测".encode("utf-8")))
        tool.description = "测" * multibyte_chars + "x" * tail

        self.assertEqual(ToolSnapshot(toolset).schema_bytes, MAX_TOOL_SCHEMA_BYTES)
        tool.description += "x"
        with self.assertRaises(AgyError) as caught:
            ToolSnapshot(toolset)
        self.assertEqual(caught.exception.code, "TOOL_SCHEMA")
        self.assertIn(f"{MAX_TOOL_SCHEMA_BYTES + 1} B", caught.exception.public_message)
        self.assertNotIn("测", caught.exception.public_message)


if __name__ == "__main__":
    unittest.main()
