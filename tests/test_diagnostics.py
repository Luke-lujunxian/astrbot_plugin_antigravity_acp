import asyncio
import errno
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401 -- install the offline host logger

from agy_provider.admin_commands import doctor_text
from agy_provider.config import Settings
from agy_provider.errors import AgyError, remote_error
from agy_provider.onboarding import environment, next_step
from agy_provider.probe import capability_summary, probe
from agy_provider.process import capture, resolve_binary, spawn
from agy_provider.transport import AcpClient


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def test_capability_projection_preserves_explicit_false_and_missing_fields(self):
        self.assertEqual(capability_summary({
            "mcpCapabilities": {"http": False, "sse": "false", "extra": True},
            "promptCapabilities": {"image": True, "audio": None},
        }), {"mcpCapabilities": {"http": False}, "promptCapabilities": {"image": True}})
        self.assertEqual(capability_summary(None), {"mcpCapabilities": {}, "promptCapabilities": {}})

    def test_wrapper_messages_are_allowlisted_and_redacted(self):
        for text in (
            "Refusing auth bridge outside AGY plugin session directory",
            "Invalid isolated ACP directories",
            "Unexpected existing auth symlink",
            "Unexpected existing isolated auth file; refusing overwrite",
        ):
            error = remote_error(text + " /private/user TOKEN-FAKE")
            self.assertEqual(error.code, "CLI_WRAPPER")
            self.assertNotIn("TOKEN-FAKE", str(error))
            self.assertNotIn("/private/user", str(error))

    def test_unrelated_wrapper_mentions_do_not_imply_directory_refusal(self):
        self.assertEqual(remote_error("wrapper exited unexpectedly").code, "UPSTREAM")

    def test_unexpected_eof_variants_map_to_network_with_word_boundaries(self):
        for text in (
            "UNAVAILABLE: unexpected EOF",
            "stream closed: unexpected  eof",
            "transport failed: unexpected_eof",
            "read error: unexpected-eof",
            'Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF',
            '": EOF',
            "⚠ The stream was interrupted. Please continue the task you were working on.",
        ):
            with self.subTest(text=text):
                self.assertEqual(remote_error(text).code, "NETWORK")
        for non_match in ("unexpected eofmarker", "nonunexpected eof", "eof"):
            with self.subTest(non_match=non_match):
                self.assertEqual(remote_error(non_match).code, "UPSTREAM")

    def test_retry_notice_relaxes_bare_eof_case_insensitively(self):
        for text in ("eof", "EOF", "read failed: Eof", "⚠ API error (attempt 1): eof"):
            with self.subTest(text=text):
                self.assertEqual(remote_error(text, retry_notice=True).code, "NETWORK")
        self.assertEqual(remote_error("eofmarker", retry_notice=True).code, "UPSTREAM")

    def test_refresh_errors_preserve_transport_and_explicit_oauth_codes(self):
        for message, code in (
            ("credential refresh: [SSL: UNEXPECTED_EOF_WHILE_READING]", "TLS"),
            ("source.go:407: credential refresh: UNEXPECTED_EOF_WHILE_READING", "TLS"),
            ("credential refresh: net/http: TLS handshake timeout", "TLS"),
            ("credential refresh: read ECONNRESET", "NETWORK"),
            ("credential refresh: lookup failed: no such host", "NETWORK"),
            ("credential refresh: request timed out", "TIMEOUT"),
            ('Failed to fetch credential: OAuth response {"error":"invalid_grant"}', "AUTH"),
            ("HTTP/1.1 401 Unauthorized", "AUTH"),
            ("HTTP/1.1 407 Proxy Authentication Required", "PROXY_AUTH"),
            ('{"status_code": 407}', "PROXY_AUTH"),
            ("authentication failed: context deadline exceeded", "TIMEOUT"),
            ("authentication required", "AUTH"),
        ):
            with self.subTest(message=message):
                for strict_auth in (False, True):
                    error = remote_error(
                        {"code": -32000, "message": message + " FAKE-PRIVATE /private/test"},
                        strict_auth=strict_auth,
                    )
                    self.assertEqual(error.code, code)
                    self.assertNotIn("FAKE-PRIVATE", str(error))
                    self.assertNotIn("/private/test", str(error))
                    self.assertIsNone(error.retry_after)
                    self.assertFalse(error.no_retry or error.no_fallback)
        self.assertEqual(remote_error("could not refresh credential").code, "AUTH")
        self.assertEqual(remote_error("could not refresh credential", strict_auth=True).code, "UPSTREAM")

    @unittest.skipUnless(os.name == "posix", "POSIX executable bits")
    async def test_missing_execute_bits_with_optional_backup_are_read_only(self):
        with tempfile.TemporaryDirectory(prefix="private-parent-") as directory:
            binary = Path(directory) / "agy-private"
            binary.touch()
            binary.chmod(0)
            backup = binary.with_name(binary.name + ".123.old")
            backup.mkdir()
            settings = Settings(command=str(binary))

            report = await probe(settings)
            self.assertEqual(report["permission_detail"], "missing_execute_bits")
            self.assertNotIn("自更新", next_step(report))
            backup.rmdir()
            backup.touch()
            backup.chmod(0o755)

            report = await probe(settings)
            self.assertEqual((report["error_code"], report["stage"]), ("PERMISSION", "discovery"))
            self.assertEqual(report["permission_detail"], "missing_execute_bits_with_backup")
            self.assertFalse(report["model_prompt_sent"])
            summary = doctor_text(report, next_step(report))
            self.assertIn("可能在自更新后", summary)
            for secret in (directory, binary.name, backup.name):
                self.assertNotIn(secret, summary)
                self.assertNotIn(secret, str(report))
            self.assertEqual(stat.S_IMODE(binary.stat().st_mode), 0)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o755)

    @unittest.skipUnless(os.name == "posix", "POSIX executable bits")
    async def test_present_execute_bits_point_to_other_permission_causes(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "agy"
            binary.touch()
            binary.chmod(0o700)
            with patch("agy_provider.process.os.access", return_value=False):
                denied = await probe(Settings(command=str(binary)))
            self.assertEqual(denied["permission_detail"], "execute_denied")
            self.assertIn("noexec", next_step(denied))
            self.assertNotIn("自更新", next_step(denied))
            with patch(
                "agy_provider.process.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=PermissionError(errno.EACCES, "FAKE-PRIVATE")),
            ):
                with self.assertRaises(AgyError) as caught:
                    await spawn([str(binary)])
            self.assertEqual(caught.exception.permission_detail, "execute_denied")
            self.assertNotIn("FAKE-PRIVATE", str(caught.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX executable bits")
    def test_path_search_reports_denied_candidate_only_without_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            disabled = home / "agy"
            disabled.touch()
            disabled.chmod(0o644)
            later = home / "later"
            later.mkdir()
            enabled = later / "agy"
            enabled.touch()
            enabled.chmod(0o755)
            with patch("agy_provider.process.Path.home", return_value=home):
                with patch.dict(os.environ, {"PATH": os.pathsep.join((directory, str(later)))}):
                    self.assertEqual(resolve_binary(Settings()), str(enabled))
                with patch.dict(os.environ, {"PATH": directory}):
                    with self.assertRaises(AgyError) as caught:
                        resolve_binary(Settings())
            self.assertEqual(caught.exception.permission_detail, "missing_execute_bits")

    async def test_permission_metadata_denial_and_unknown_details_are_redacted(self):
        with patch(
            "agy_provider.process.Path.stat",
            side_effect=PermissionError(errno.EACCES, "FAKE-PRIVATE"),
        ):
            report = await probe(Settings(command="/fixture/private-cli"))
        self.assertEqual(report["permission_detail"], "path_access_denied")
        self.assertNotIn("FAKE-PRIVATE", str(report))
        with patch(
            "agy_provider.probe.discover",
            AsyncMock(side_effect=AgyError("PERMISSION", "FAKE-PRIVATE", permission_detail="FAKE-PRIVATE")),
        ):
            report = await probe(Settings())
        self.assertNotIn("permission_detail", report)
        self.assertNotIn("FAKE-PRIVATE", str(report))

    @unittest.skipUnless(os.name == "nt", "Windows executable semantics")
    async def test_windows_resolution_and_permission_errors_do_not_use_posix_bits(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "agy.exe"
            binary.touch()
            with patch("agy_provider.process.os.access", return_value=False) as access:
                self.assertEqual(resolve_binary(Settings(command=str(binary))), str(binary))
            access.assert_not_called()
            with patch(
                "agy_provider.process.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=PermissionError(errno.EACCES, "FAKE-PRIVATE")),
            ):
                with self.assertRaises(AgyError) as caught:
                    await spawn([str(binary)])
            self.assertEqual(caught.exception.code, "PERMISSION")
            self.assertIsNone(caught.exception.permission_detail)
            self.assertNotIn("FAKE-PRIVATE", str(caught.exception))

    def test_discovery_scope_respects_explicit_command_without_echoing_it(self):
        result = environment(Settings(command="/private/user/native-cli"))
        self.assertIn("显式 command", result["discovery_hint"])
        self.assertNotIn("/private/user", str(result))
        default = environment(Settings())["discovery_hint"]
        self.assertIn("PATH", default)
        self.assertIn(".local/bin", default)
        if os.name == "nt":
            self.assertIn("LOCALAPPDATA", default)

    def test_new_error_hints_are_actionable(self):
        for code, word in (
            ("NOT_INSTALLED", "Docker"),
            ("COMMAND_NOT_FOUND", "command"),
            ("STARTUP_EXIT", "握手"),
            ("CLI_WRAPPER", "原生可执行文件"),
        ):
            self.assertIn(word, next_step({"status": "blocked", "error_code": code}))
        self.assertIn(
            "agy_customizations_mode=inherit",
            next_step(
                {
                    "status": "blocked",
                    "error_code": "UNSUPPORTED",
                    "minimal_tools_status": "unsupported",
                }
            ),
        )

    async def test_closed_stdout_without_process_exit_is_not_startup_exit(self):
        client = AcpClient(Settings())
        waiting = asyncio.Event()
        client.proc = SimpleNamespace(wait=waiting.wait, returncode=None)
        error = await client._transport_error(AgyError("TRANSPORT", "closed pipe"))
        self.assertEqual(error.code, "TRANSPORT")
        self.assertIsNone(error.exit_code)

    async def test_stdin_failure_collects_wrapper_evidence_and_reaps_child(self):
        client = AcpClient(Settings())
        client.proc = SimpleNamespace(wait=AsyncMock(return_value=23), returncode=23)
        client._write = AsyncMock(side_effect=AgyError("TRANSPORT", "closed pipe"))

        async def evidence():
            await asyncio.sleep(0)
            client.stderr_diagnostics.append(("CLI_WRAPPER", "initialize"))

        client.stderr_reader = asyncio.create_task(evidence())
        with self.assertRaises(AgyError) as caught:
            await client.request("initialize", {}, 5)
        self.assertEqual(
            (caught.exception.code, caught.exception.exit_code), ("CLI_WRAPPER", 23)
        )
        self.assertFalse(client.pending)
        self.assertTrue(client.stderr_reader.done())

    async def test_missing_interpreter_is_launch_failure_for_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "existing-cli"
            binary.touch()
            with patch(
                "agy_provider.process.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=FileNotFoundError),
            ):
                with self.assertRaises(AgyError) as caught:
                    await spawn([str(binary)])
        self.assertEqual(caught.exception.code, "LAUNCH")

    async def test_version_help_failure_keeps_only_exit_code_and_classification(self):
        proc = SimpleNamespace(
            returncode=17,
            stdin=None,
            stdout=SimpleNamespace(read=AsyncMock(side_effect=[b""])),
            stderr=SimpleNamespace(read=AsyncMock(side_effect=[b"private-path FAKE-PRIVATE", b""])),
            wait=AsyncMock(return_value=17),
        )
        with (
            patch("agy_provider.process.spawn", AsyncMock(return_value=proc)),
            patch("agy_provider.process.stop_process", AsyncMock()) as stop,
        ):
            with self.assertRaises(AgyError) as caught:
                await capture(["fake-agy", "--version"], 5)
        self.assertEqual(
            (caught.exception.code, caught.exception.exit_code), ("UPSTREAM", 17)
        )
        self.assertNotIn("FAKE-PRIVATE", str(caught.exception))
        stop.assert_awaited_once_with(proc)

    def test_explicit_rpc_error_and_other_stages_keep_precedence(self):
        client = AcpClient(Settings())
        client.stage = "session/new"
        client.stderr_diagnostics.append(("CLI_WRAPPER", "session/new"))
        self.assertEqual(
            client._diagnose(AgyError("AUTH", "authentication required")).code, "AUTH"
        )
        client.stage = "initialize"
        self.assertEqual(
            client._diagnose(AgyError("TRANSPORT", "closed pipe")).code, "TRANSPORT"
        )
