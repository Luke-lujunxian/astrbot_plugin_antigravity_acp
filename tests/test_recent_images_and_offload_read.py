"""近期历史图片保留窗口与 MCP offload 媒体只读放行测试。"""

import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from tests.fixture_env import fake_cli_controls

from agy_provider.builtin_tools import BuiltinDenied, read_offload_media_target
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import ImageFingerprints, prepare_media
from agy_provider.messages import digest, normalize, prompt_blocks
from agy_provider.process import LaunchInfo, _guardrails, launch_args as real_launch_args
from agy_provider.sessions import Runtime, Session
from agy_provider.tools import ToolBroker, ToolSnapshot
from agy_provider.transport import AcpClient

FIXTURE = Path(__file__).with_name("fake_cli.py")


def _png_bytes(rgb: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = b"\x00" + bytes(rgb)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _png_data_url(rgb: tuple[int, int, int] = (10, 20, 30)) -> str:
    return "data:image/png;base64," + base64.b64encode(_png_bytes(rgb)).decode("ascii")


def _tool(name: str = "echo"):
    return SimpleNamespace(
        active=True,
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )


class GuardrailsOffloadTests(unittest.TestCase):
    def test_guardrails_copy_for_mcp_offload_media_and_isolation(self):
        mcp_read_deny = _guardrails(True, read_allowed=False, search_allowed=False, has_mcp=True)
        self.assertIn("Do not use built-in file tools", mcp_read_deny)
        self.assertIn(".system_generated/steps/", mcp_read_deny)
        self.assertIn("offloaded from AstrBot MCP tool results", mcp_read_deny)

        mcp_read_allow = _guardrails(True, read_allowed=True, search_allowed=False, has_mcp=True)
        self.assertIn("request read_file for a top-level .txt file", mcp_read_allow)
        self.assertIn(".system_generated/steps/", mcp_read_allow)

        no_mcp_read_deny = _guardrails(True, read_allowed=False, search_allowed=False, has_mcp=False)
        self.assertEqual(no_mcp_read_deny.startswith("Do not use built-in file tools. "), True)
        self.assertNotIn(".system_generated/steps/", no_mcp_read_deny)

        no_tools = _guardrails(False, read_allowed=True, has_mcp=True)
        self.assertNotIn(".system_generated/steps/", no_tools)
        self.assertIn("No tools are available in this session.", no_tools)


class OffloadMediaReadPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agy-offload-read-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.app_dir = self.home / "agy"
        self.app_dir.mkdir(mode=0o700)
        if os.name == "posix":
            self.app_dir.chmod(0o700)
        self.session_id = "sess-offload-1"
        self.step_dir = self.app_dir / "brain" / self.session_id / ".system_generated" / "steps" / "5"
        self.step_dir.mkdir(parents=True)
        self.media_jpg = self.step_dir / "media_0.jpg"
        self.media_png = self.step_dir / "media_1.png"
        self.media_webp = self.step_dir / "media_abc-2.webp"
        for p in (self.media_jpg, self.media_png, self.media_webp):
            p.write_bytes(b"fake-media-bytes")
            if os.name == "posix":
                p.chmod(0o644)

        settings = Settings(enable_tools=True, builtin_read_file="deny", tool_max_calls=2, auth_bridge=False)
        snapshot = ToolSnapshot(SimpleNamespace(tools=[_tool("echo")]))
        self.broker = ToolBroker(snapshot, settings)
        self.broker.session_id = self.session_id
        self.broker.read_offload_root = self.app_dir
        self.broker.turn_active = True

        self.client = AcpClient(settings)
        self.client.verified_read = False  # 1.5.26/1.5.27 must allow MCP offload media even without workspace verified_read
        self.client.tool_broker = self.broker
        self.client.proc = SimpleNamespace(returncode=None)
        self.client.active = True
        self.client.session_id = self.session_id
        self.client.prompt_deadline = asyncio.get_running_loop().time() + 30
        self.client._write = AsyncMock()

    def _call(self, path: Path | str, *, ident: str = "read-off-1", status: str = "pending", locations=None, args=None, raw_input=None):
        raw = str(path)
        raw_in = {"Path": raw} if raw_input is None else raw_input
        ar = {"Path": raw} if args is None else args
        return {
            "toolCallId": ident,
            "name": "read_file",
            "kind": "read",
            "status": status,
            "args": ar,
            "rawInput": raw_in,
            "locations": [{"path": raw}] if locations is None else locations,
        }

    async def test_valid_offload_media_allows_once_without_builtin_read_file_and_charges_budget(self):
        for idx, media_path in enumerate((self.media_jpg, self.media_png), start=1):
            ident = f"off-{idx}"
            self.client._on_update({
                "sessionId": self.session_id,
                "update": {"sessionUpdate": "tool_call", **self._call(media_path, ident=ident, status="in_progress")},
            })
            # Status-only pending update without args/locations must inherit verified target
            self.client._on_update({
                "sessionId": self.session_id,
                "update": {"sessionUpdate": "tool_call_update", "toolCallId": ident, "name": "read_file", "status": "pending"},
            })
            await self.client._reject_request({
                "jsonrpc": "2.0",
                "id": f"perm-{idx}",
                "method": "session/request_permission",
                "params": {
                    "sessionId": self.session_id,
                    "toolCall": self._call(media_path, ident=ident, status="pending"),
                    "options": [
                        {"optionId": "allow-once", "kind": "allow_once"},
                        {"optionId": "always", "kind": "allow_always"},
                    ],
                },
            })
            self.assertEqual(
                self.client._write.call_args.args[0]["result"],
                {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
            )
            self.assertEqual(self.broker.count, idx)
            # Duplicate permission request with same ID is cancelled
            await self.client._reject_request({
                "jsonrpc": "2.0",
                "id": f"perm-{idx}-dup",
                "method": "session/request_permission",
                "params": {
                    "sessionId": self.session_id,
                    "toolCall": self._call(media_path, ident=ident, status="pending"),
                    "options": [{"optionId": "allow-once", "kind": "allow_once"}],
                },
            })
            self.assertEqual(
                self.client._write.call_args.args[0]["result"],
                {"outcome": {"outcome": "cancelled"}},
            )
            self.client._on_update({
                "sessionId": self.session_id,
                "update": {"sessionUpdate": "tool_call_update", **self._call(media_path, ident=ident, status="completed")},
            })

        # Third call hits observed_count >= tool_max_calls=2 budget on observe_read
        with self.assertRaises(BuiltinDenied):
            self.client._on_update({
                "sessionId": self.session_id,
                "update": {"sessionUpdate": "tool_call", **self._call(self.media_webp, ident="off-3", status="in_progress")},
            })
        # Even if read_calls is cleared, broker.count == 2 still rejects permission
        self.broker.read_calls.clear()
        self.client._on_update({
            "sessionId": self.session_id,
            "update": {"sessionUpdate": "tool_call", **self._call(self.media_webp, ident="off-3", status="in_progress")},
        })
        self.client._on_update({
            "sessionId": self.session_id,
            "update": {"sessionUpdate": "tool_call_update", **self._call(self.media_webp, ident="off-3", status="pending")},
        })
        await self.client._reject_request({
            "jsonrpc": "2.0",
            "id": "perm-3",
            "method": "session/request_permission",
            "params": {
                "sessionId": self.session_id,
                "toolCall": self._call(self.media_webp, ident="off-3", status="pending"),
                "options": [{"optionId": "allow-once", "kind": "allow_once"}],
            },
        })
        self.assertEqual(
            self.client._write.call_args.args[0]["result"],
            {"outcome": {"outcome": "cancelled"}},
        )
        with self.assertRaises(BuiltinDenied):
            self.broker.observe({"sessionUpdate": "tool_call_update", "toolCallId": "off-3", "status": "completed"})

    async def test_rejects_unauthorized_paths_tampered_args_and_disabled_policies(self):
        # Non-media files in session / brain / auth / outside must be rejected
        oauth = self.app_dir / "antigravity-oauth-token"
        oauth.write_text("SECRET", encoding="utf-8")
        transcript = self.app_dir / "brain" / self.session_id / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text("{}", encoding="utf-8")
        other_sess_media = self.app_dir / "brain" / "other-session" / ".system_generated" / "steps" / "1" / "media_0.png"
        other_sess_media.parent.mkdir(parents=True, exist_ok=True)
        other_sess_media.write_bytes(b"png")
        bad_step_media = self.app_dir / "brain" / self.session_id / ".system_generated" / "steps" / "abc" / "media_0.png"
        bad_step_media.parent.mkdir(parents=True, exist_ok=True)
        bad_step_media.write_bytes(b"png")
        non_media_in_step = self.step_dir / "notes.txt"
        non_media_in_step.write_text("hi", encoding="utf-8")
        outside = self.home / "outside.png"
        outside.write_bytes(b"png")

        for bad_path in (
            oauth,
            self.app_dir / "settings.json",
            transcript,
            other_sess_media,
            bad_step_media,
            non_media_in_step,
            outside,
            f"file://{self.media_jpg}",
            str(self.step_dir / ".." / "5" / "media_0.jpg"),
        ):
            with self.subTest(bad_path=str(bad_path)):
                self.assertIsNone(
                    read_offload_media_target(self._call(bad_path), self.app_dir, self.session_id)
                )
                with self.assertRaises(BuiltinDenied):
                    self.broker.observe({"sessionUpdate": "tool_call", **self._call(bad_path)})

        # Mismatched locations / mismatched args vs rawInput / completed without grant
        self.assertIsNone(
            read_offload_media_target(self._call(self.media_jpg, locations=[]), self.app_dir, self.session_id)
        )
        self.assertIsNone(
            read_offload_media_target(
                self._call(self.media_jpg, args={"Path": str(self.media_jpg), "StartLine": 1}),
                self.app_dir,
                self.session_id,
            )
        )
        with self.assertRaises(BuiltinDenied):
            self.broker.observe({"sessionUpdate": "tool_call_update", **self._call(self.media_jpg, ident="no-grant", status="completed")})

        # Tampering pagination args between observe and permission cancels and blocks ID
        self.client._on_update({
            "sessionId": self.session_id,
            "update": {"sessionUpdate": "tool_call", **self._call(self.media_jpg, ident="tamper", status="pending")},
        })
        await self.client._reject_request({
            "jsonrpc": "2.0",
            "id": "perm-tamper",
            "method": "session/request_permission",
            "params": {
                "sessionId": self.session_id,
                "toolCall": self._call(
                    self.media_jpg,
                    ident="tamper",
                    status="pending",
                    args={"Path": str(self.media_jpg), "ByteOffset": 0},
                    raw_input={"Path": str(self.media_jpg), "ByteOffset": 0},
                ),
                "options": [{"optionId": "allow", "kind": "allow_once"}],
            },
        })
        self.assertEqual(self.client._write.call_args.args[0]["result"], {"outcome": {"outcome": "cancelled"}})
        self.assertEqual(self.broker.count, 0)

        # Disabled tools or missing read_offload_root rejects
        self.broker.settings = Settings(enable_tools=False, auth_bridge=False)
        self.client._on_update({
            "sessionId": self.session_id,
            "update": {"sessionUpdate": "tool_call", **self._call(self.media_jpg, ident="disabled", status="pending")},
        })
        await self.client._reject_request({
            "jsonrpc": "2.0",
            "id": "perm-disabled",
            "method": "session/request_permission",
            "params": {
                "sessionId": self.session_id,
                "toolCall": self._call(self.media_jpg, ident="disabled", status="pending"),
                "options": [{"optionId": "allow", "kind": "allow_once"}],
            },
        })
        self.assertEqual(self.client._write.call_args.args[0]["result"], {"outcome": {"outcome": "cancelled"}})

        self.broker.read_offload_root = None
        with self.assertRaises(BuiltinDenied):
            self.broker.observe({"sessionUpdate": "tool_call", **self._call(self.media_jpg, ident="no-root")})

    @unittest.skipUnless(os.name == "posix", "POSIX symlink/hardlink/mode checks")
    def test_posix_rejects_symlink_hardlink_and_world_writable_offload_paths(self):
        secret = self.home / "secret.png"
        secret.write_bytes(b"secret")
        sym_media = self.step_dir / "media_sym.png"
        sym_media.symlink_to(secret)
        self.assertIsNone(read_offload_media_target(self._call(sym_media), self.app_dir, self.session_id))

        link_media = self.step_dir / "media_link.png"
        os.link(secret, link_media)
        self.assertIsNone(read_offload_media_target(self._call(link_media), self.app_dir, self.session_id))

        self.step_dir.chmod(0o777)
        try:
            self.assertIsNone(read_offload_media_target(self._call(self.media_jpg), self.app_dir, self.session_id))
        finally:
            self.step_dir.chmod(0o755)

    async def test_runtime_open_attaches_read_offload_root_only_when_mcp_active(self):
        settings = Settings(enable_tools=True, builtin_read_file="deny", auth_bridge=False)
        runtime = Runtime(settings, self.home / "rt")
        self.addAsyncCleanup(runtime.close)

        def fake_client_factory(_settings):
            return SimpleNamespace(
                verified_read=False,
                session_id="sess-1527",
                start=AsyncMock(),
                new_session=AsyncMock(return_value={"models": {"availableModels": []}}),
                close=AsyncMock(),
            )

        session_mcp = Session()
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.AcpClient", side_effect=fake_client_factory),
            patch.object(ToolBroker, "start", AsyncMock(return_value={"name": "astrbot"})),
        ):
            await runtime.open(session_mcp, "sys", ToolSnapshot(SimpleNamespace(tools=[_tool("echo")])))
        self.assertIsNotNone(session_mcp.broker)
        self.assertIsNone(session_mcp.broker.read_workspace)
        expected_app = session_mcp.home / "agy"
        self.assertEqual(
            session_mcp.broker.read_offload_root,
            expected_app.resolve() if os.name == "posix" else expected_app,
        )
        await session_mcp.close()

        session_search_only = Session()
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.AcpClient", side_effect=fake_client_factory),
        ):
            await runtime.open(session_search_only, "sys", ToolSnapshot(None), allow_builtins=True)
        # builtin_search_web is deny and builtin_read_file is deny -> no broker at all
        self.assertIsNone(session_search_only.broker)
        await session_search_only.close()

        rt_search = Runtime(Settings(enable_tools=True, builtin_search_web="allow", auth_bridge=False), self.home / "rt2")
        self.addAsyncCleanup(rt_search.close)
        session_no_mcp = Session()
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.AcpClient", side_effect=fake_client_factory),
        ):
            await rt_search.open(session_no_mcp, "sys", ToolSnapshot(None), allow_builtins=True)
        self.assertIsNotNone(session_no_mcp.broker)
        self.assertIsNone(session_no_mcp.broker.read_offload_root)
        await session_no_mcp.close()


class RecentHistoricalImagesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(fake_cli_controls())
        self.temp = tempfile.TemporaryDirectory(prefix="agy-recent-imgs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_prepare_media_window_and_budget_and_tool_continuation(self):
        urls = [_png_data_url((i * 40 + 10, 20, 30)) for i in range(4)]
        contexts = []
        for idx, url in enumerate(urls[:-1]):
            contexts.append({"role": "user", "content": [{"type": "text", "text": f"turn {idx}"}, {"type": "image_url", "image_url": {"url": url}}]})
            contexts.append({"role": "assistant", "content": f"reply {idx}"})

        # keep_recent_image_turns=2 preserves turns 1 & 2, degrades turn 0 (both prompt!=None and prompt==None)
        settings = Settings(enable_images=True, image_max_count=1, keep_recent_image_turns=2)
        # Current turn uses urls[-1] (1 image == image_max_count) plus retained history does not starve current turn
        with self.subTest("prompt_not_none"):
            norm, extras = await prepare_media(contexts, "follow up", None, [urls[-1]], settings)
            self.assertEqual(len(extras), 1)
            self.assertEqual(extras[0]["type"], "image")
            user_msgs = [m for m in norm if m["role"] == "user"]
            # Since retained history has image_max_count=1 on history_images too, newest retained turn (idx 2)
            # succeeds and idx 1 degrades cleanly on budget without failing!
            self.assertEqual(user_msgs[0]["content"][1]["type"], "historical_image")
            self.assertEqual(user_msgs[1]["content"][1]["type"], "historical_image")
            self.assertEqual(user_msgs[2]["content"][1]["type"], "image")

        settings_multi = Settings(enable_images=True, image_max_count=8, keep_recent_image_turns=2)
        with self.subTest("prompt_not_none_keeps_last_2_turns"):
            norm, _ = await prepare_media(contexts, "follow up", None, None, settings_multi)
            user_msgs = [m for m in norm if m["role"] == "user"]
            self.assertEqual(user_msgs[0]["content"][1]["type"], "historical_image")
            self.assertEqual(user_msgs[1]["content"][1]["type"], "image")
            self.assertEqual(user_msgs[2]["content"][1]["type"], "image")

        with self.subTest("contexts_only_latest_is_current"):
            ctx_with_latest = [*contexts, {"role": "user", "content": [{"type": "text", "text": "cur"}, {"type": "image_url", "image_url": {"url": urls[-1]}}]}]
            norm, extras = await prepare_media(ctx_with_latest, None, None, None, settings_multi)
            self.assertEqual(extras, [])
            user_msgs = [m for m in norm if m["role"] == "user"]
            self.assertEqual([m["content"][1]["type"] for m in user_msgs], ["historical_image", "image", "image", "image"])

        with self.subTest("remote_urls_never_download_in_retained_history"):
            http_contexts = [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.invalid/old.png"}}]},
                {"role": "assistant", "content": "ok"},
            ]
            with (
                patch("agy_provider.media._download", side_effect=AssertionError("history must not download")),
                patch("agy_provider.media._resolve", side_effect=AssertionError("history must not DNS resolve")),
            ):
                norm, _ = await prepare_media(http_contexts, "next", None, None, settings_multi)
            self.assertEqual(norm[0]["content"][0]["type"], "historical_image")

        with self.subTest("tool_continuation_accepts_known_retained_image_and_rejects_smuggled"):
            call = {"id": "c-1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
            cont_ctx = [
                {"role": "user", "content": [{"type": "text", "text": "check"}, {"type": "image_url", "image_url": {"url": urls[0]}}]},
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c-1", "content": "ok"},
            ]
            norm_ok, extras_ok = await prepare_media(
                cont_ctx, None, [{"type": "image_url", "image_url": {"url": urls[0]}}], None, settings_multi
            )
            self.assertEqual(extras_ok, [])
            self.assertEqual(norm_ok[0]["content"][1]["type"], "image")

            with self.assertRaises(AgyError) as caught:
                await prepare_media(
                    cont_ctx, None, [{"type": "image_url", "image_url": {"url": urls[1]}}], None, settings_multi
                )
            self.assertEqual(caught.exception.code, "INPUT")

    def test_prompt_blocks_attaches_recent_images_respects_budget_and_omitted_cut(self):
        img0 = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(_png_bytes((1, 2, 3))).decode()}
        img1 = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(_png_bytes((4, 5, 6))).decode()}
        img2 = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(_png_bytes((7, 8, 9))).decode()}
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "第一轮 " * 20}, img0]},
            {"role": "assistant", "content": "答1 " * 20},
            {"role": "user", "content": [{"type": "text", "text": "第二轮 " * 20}, img1]},
            {"role": "assistant", "content": "答2 " * 20},
            {"role": "user", "content": [{"type": "text", "text": "第三轮 " * 20}, img2]},
            {"role": "assistant", "content": "答3 " * 20},
            {"role": "user", "content": "最新纯文本提问"},
        ]

        # Default keep_recent_image_turns=0 keeps historical behavior unchanged
        b0, o0 = prompt_blocks(messages, 160000)
        self.assertEqual(o0, 0)
        self.assertEqual([b["type"] for b in b0], ["text"])

        # keep_recent_image_turns=2 attaches img1 & img2 with Historical image labels
        b2, o2 = prompt_blocks(messages, 160000, keep_recent_image_turns=2)
        self.assertEqual(o2, 0)
        self.assertEqual([b["type"] for b in b2], ["text", "text", "image", "text", "image", "text"])
        self.assertEqual(b2[2], img1)
        self.assertEqual(b2[4], img2)
        self.assertIn(digest(img1), b2[1]["text"])
        self.assertIn(digest(img2), b2[3]["text"])
        self.assertIn("最新纯文本提问", b2[5]["text"])
        self.assertNotIn(img0, b2)

        # When budget forces omitting turn 0 and turn 1 (cut=4), only img2 remains attached
        small_budget = len(b2[0]["text"].encode()) // 2
        b_trim, o_trim = prompt_blocks(messages, small_budget, keep_recent_image_turns=2)
        self.assertGreaterEqual(o_trim, 2)
        if o_trim >= 4 and o_trim < 6:
            self.assertEqual([b for b in b_trim if b.get("type") == "image"], [img2])

    async def test_runtime_stream_rebuild_includes_retained_images_within_window(self):
        settings = Settings(
            auth_bridge=False,
            enable_images=True,
            session_reuse_mode="strict",
            keep_recent_image_turns=2,
        )
        runtime = Runtime(settings, self.root / "rt-recent")
        self.addAsyncCleanup(runtime.close)
        log_path = self.root / "cli.jsonl"
        urls = [_png_data_url((i * 50 + 10, 20, 30)) for i in range(3)]

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        async def run_turn(req):
            async for ev in runtime.stream(req, "sess-key", "gemini-test", "default"):
                if ev.kind == "done":
                    return ev.text
            return ""

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
        ):
            # Turn 1: user sends img0
            raw1, parts1 = await prepare_media([], "看图0", None, [urls[0]], settings)
            req1 = normalize(raw1, "看图0", "sys-A", parts1, settings.history_bytes, images=True)
            ans1 = await run_turn(req1)

            # Turn 2: rebuild (sys-B) -> should still attach img0 from Turn 1
            hist2 = [
                {"role": "user", "content": [{"type": "text", "text": "看图0"}, {"type": "image_url", "image_url": {"url": urls[0]}}]},
                {"role": "assistant", "content": ans1},
            ]
            raw2, parts2 = await prepare_media(hist2, "追问图0", None, None, settings)
            req2 = normalize(raw2, "追问图0", "sys-B", parts2, settings.history_bytes, images=True)
            ans2 = await run_turn(req2)

            # Turn 3 & 4: two more user turns push Turn 1 outside keep_recent_image_turns=2
            hist4 = hist2 + [
                {"role": "user", "content": "追问图0"},
                {"role": "assistant", "content": ans2},
                {"role": "user", "content": [{"type": "text", "text": "看图1"}, {"type": "image_url", "image_url": {"url": urls[1]}}]},
                {"role": "assistant", "content": "ans3"},
            ]
            raw4, parts4 = await prepare_media(hist4, "再问图1", None, None, settings)
            req4 = normalize(raw4, "再问图1", "sys-C", parts4, settings.history_bytes, images=True)
            await run_turn(req4)

        prompts = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if json.loads(line)["event"] == "prompt"]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[0]["block_types"].count("image"), 1)
        # Turn 2 rebuild kept img0
        self.assertEqual(prompts[1]["block_types"].count("image"), 1)
        # Turn 4 rebuild kept img1 (within last 2 prior user turns: turn 2 & turn 3), dropped img0 (turn 1)
        self.assertEqual(prompts[2]["block_types"].count("image"), 1)
        self.assertIn("image_sha256", prompts[2]["texts"][1])


if __name__ == "__main__":
    unittest.main()
