import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agy_provider.config import Settings
from agy_provider.errors import AgyError, remote_error
from agy_provider import quota
from agy_provider.process import spawn

SAMPLE = Path(__file__).parent / "fixtures/issue38/quota_usage_sample.json"


class QuotaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = quota.QuotaService(Settings())
        self.addAsyncCleanup(self.service.close)
        self.environment = self.enterContext(patch.object(quota, "_environment", return_value=(("test",), True)))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.binary = Path(directory) / "agy"
        self.binary.touch()
        self.enterContext(patch("agy_provider.process.resolve_binary", return_value=str(self.binary)))
        self.enterContext(patch.object(quota, "resolve_binary", return_value=str(self.binary)))
        self.version = self.enterContext(patch.object(quota, "capture", AsyncMock(return_value="1.5.17")))
        self.groups = quota._groups(SAMPLE.read_bytes())
        self.query = self.enterContext(patch.object(quota, "_usage", AsyncMock(return_value=self.groups)))

    def test_sample_and_rejected_shapes(self):
        self.assertEqual(len(self.groups[0]["models_shared"]), 8)
        self.assertEqual(self.groups[0]["buckets"][0]["window"], "weekly")
        self.assertIsNone(self.groups[1]["buckets"][1]["reset_time"])
        for value in [None, 2, -1, True, "0.1", float("nan")]:
            data = json.loads(SAMPLE.read_bytes())
            data["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = value
            with self.assertRaisesRegex(AgyError, "QUOTA_FORMAT"):
                quota._groups(json.dumps(data))
        with self.assertRaisesRegex(AgyError, "QUOTA_FORMAT"):
            quota._groups(b"not json")

    async def test_cold_get_manual_refresh_cache_failure_and_login_switch(self):
        self.assertIsNone(self.service.snapshot()["fetched_at"])
        self.query.assert_not_awaited()
        result = await self.service.refresh()
        await self.service.refresh()
        self.query.assert_awaited_once()
        self.assertFalse(result["stale"])
        self.service.updated -= 61
        self.assertTrue(self.service.snapshot()["stale"])
        self.query.side_effect = AgyError("UPSTREAM", "PRIVATE_ERROR")
        failed = await self.service.refresh()
        self.assertEqual(failed["groups"], self.groups)
        self.assertTrue(failed["stale"])
        self.assertNotIn("PRIVATE_ERROR", str(failed))
        self.environment.return_value = (("replaced",), True)
        self.assertEqual(self.service.snapshot()["groups"], [])
        self.assertNotEqual(self.service.snapshot()["login_env"], result["login_env"])
        self.query.side_effect = None
        await self.service.refresh()
        self.query.side_effect = AgyError("AUTH", "PRIVATE_URL")
        logged_out = await self.service.refresh(force=True)
        self.assertEqual(logged_out["groups"], [])
        self.assertEqual(logged_out["error"]["code"], "AUTH")

    async def test_coalesces_refresh_and_cancellation_is_per_waiter(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def query(*args):
            started.set()
            await release.wait()
            return self.groups
        self.query.side_effect = query
        a = asyncio.create_task(self.service.refresh())
        await started.wait()
        b = asyncio.create_task(self.service.refresh(force=True))
        a.cancel()
        await asyncio.gather(a, return_exceptions=True)
        release.set()
        self.assertEqual((await b)["groups"], self.groups)
        self.query.assert_awaited_once()

    async def test_close_reports_closed_to_active_refresh_waiter(self):
        started = asyncio.Event()

        async def query(*args):
            started.set()
            await asyncio.Event().wait()

        self.query.side_effect = query
        waiter = asyncio.create_task(self.service.refresh())
        await started.wait()
        await self.service.close()
        with self.assertRaisesRegex(AgyError, "CLOSED"):
            await waiter

    async def test_account_change_inflight_and_unobservable_keyring(self):
        async def switch(*_):
            self.environment.return_value = (("new",), True)
            return self.groups
        self.query.side_effect = switch
        result = await self.service.refresh()
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["error"]["code"], "ENV_CHANGED")
        self.environment.return_value = (("keyring",), False)
        self.query.side_effect = None
        self.assertEqual((await self.service.refresh())["groups"], self.groups)
        self.assertEqual(self.service.snapshot()["groups"], [])

    async def test_unknown_old_cli_does_not_run_slash_command(self):
        self.version.return_value = "1.5.2"
        data = await self.service.refresh()
        self.assertEqual(data["capability"], "unsupported")
        self.query.assert_not_awaited()

    async def test_automatic_failure_cooldown_and_manual_retry(self):
        self.query.side_effect = AgyError("AUTH", "private")
        first = await self.service.refresh()
        self.assertEqual(await self.service.refresh(), first)
        self.query.assert_awaited_once()
        self.query.side_effect = None
        self.assertEqual((await self.service.refresh(force=True))["groups"], self.groups)
        self.assertEqual(self.query.await_count, 2)

    async def test_refresh_transport_error_does_not_clear_snapshot_or_require_manual_retry(self):
        await self.service.refresh()
        self.query.side_effect = remote_error("credential refresh: UNEXPECTED_EOF_WHILE_READING FAKE-PRIVATE")
        failed = await self.service.refresh(force=True)
        self.assertEqual(failed["error"]["code"], "TLS")
        self.assertEqual(failed["groups"], self.groups)
        self.assertTrue(failed["stale"])
        self.assertNotIn("FAKE-PRIVATE", str(failed))
        self.assertEqual(await self.service.refresh(), failed)
        self.service.retry_after -= quota.RETRY_COOLDOWN_SECONDS + 1
        self.query.side_effect = None
        self.assertFalse((await self.service.refresh())["stale"])
        self.assertEqual(self.query.await_count, 3)

    async def test_version_cache_detects_an_atomic_binary_replacement(self):
        replacement = self.binary.with_name("incoming")
        self.binary.write_bytes(b"v1")
        replacement.write_bytes(b"v2")
        stamp = self.binary.stat()
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.version.side_effect = ["1.5.17", "1.5.21"]
        old = await self.service.refresh()
        self.assertEqual((await self.service.refresh(force=True))["cli_version"], "1.5.17")
        replacement.replace(self.binary)
        status = self.service.snapshot()
        self.assertGreater(status["cli_revision"], old["cli_revision"])
        self.assertEqual(status["login_env"], old["login_env"])
        self.assertEqual(status["groups"], [])
        self.assertEqual(self.query.await_count, 2)
        self.assertEqual((await self.service.refresh())["cli_version"], "1.5.21")
        self.assertEqual(self.version.await_count, 2)

    async def test_replacement_clears_unsupported_cooldown_without_manual_refresh(self):
        self.version.side_effect = ["1.5.2", "1.5.21"]
        self.assertEqual((await self.service.refresh())["error"]["code"], "UNSUPPORTED")
        self.query.assert_not_awaited()
        self.binary.write_bytes(b"upgraded")
        self.assertEqual((await self.service.refresh())["groups"], self.groups)
        self.query.assert_awaited_once()

    async def test_replacement_during_version_probe_never_dispatches_usage(self):
        async def replace(*args, **kwargs):
            self.binary.write_bytes(b"changed")
            return "1.5.21"

        self.version.side_effect = replace
        data = await self.service.refresh()
        self.assertEqual(data["error"]["code"], "CLI_CHANGED")
        self.query.assert_not_awaited()

    async def test_replacement_during_usage_discards_inflight_result(self):
        async def replace(*args):
            self.binary.write_bytes(b"changed")
            return self.groups

        self.query.side_effect = replace
        data = await self.service.refresh()
        self.assertEqual(data["error"]["code"], "CLI_CHANGED")
        self.assertEqual(data["groups"], [])
        self.assertEqual(self.service.snapshot()["capability"], "unknown")

    async def test_aba_replacement_during_usage_reports_cli_changed(self):
        current = ("cli-a",)

        async def aba_usage(*args):
            nonlocal current
            current = ("cli-b",)
            self.service.snapshot()
            current = ("cli-a",)
            self.service.snapshot()
            return self.groups

        with (
            patch.object(quota, "configured_binary_identity", side_effect=lambda _s: current),
            patch.object(quota, "resolve_binary", return_value="cli-a"),
        ):
            self.query.side_effect = aba_usage
            data = await self.service.refresh(force=True)
        self.assertEqual(data["error"]["code"], "CLI_CHANGED")
        self.assertEqual(data["groups"], [])

    def test_failed_usage_payload_preserves_specific_diagnostics(self):
        for reason, code in (
            ("credential refresh: UNEXPECTED_EOF_WHILE_READING", "TLS"),
            ("credential refresh: ECONNRESET", "NETWORK"),
            ("authentication failed: context deadline exceeded", "TIMEOUT"),
            ("credential refresh: invalid_grant", "AUTH"),
            ("credential helper failed", "QUOTA_FAILED"),
        ):
            with self.subTest(code=code), self.assertRaises(AgyError) as caught:
                quota._groups(json.dumps({"status": "failed", "error": reason + " FAKE-PRIVATE"}))
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn("FAKE-PRIVATE", str(caught.exception))

    async def test_transient_failure_expires_and_environment_change_clears_definite_error(self):
        self.query.side_effect = AgyError("QUOTA_FAILED", "private")
        failed = await self.service.refresh()
        self.assertEqual(await self.service.refresh(), failed)
        self.query.assert_awaited_once()
        self.service.retry_after -= 61
        self.query.side_effect = None
        self.assertFalse((await self.service.refresh())["stale"])
        self.assertEqual(self.query.await_count, 2)

        self.binary.write_bytes(b"older")
        self.version.return_value = "1.5.2"
        unsupported = await self.service.refresh(force=True)
        self.assertEqual(unsupported["error"]["code"], "UNSUPPORTED")
        self.service.retry_after -= 61
        self.assertEqual(await self.service.refresh(), unsupported)
        self.assertEqual(self.version.await_count, 2)
        self.environment.return_value = (("new login",), True)
        self.binary.write_bytes(b"updated version")
        self.version.return_value = "1.5.17"
        self.assertEqual((await self.service.refresh())["groups"], self.groups)
        self.assertEqual(self.version.await_count, 3)


class QuotaChildTests(unittest.IsolatedAsyncioTestCase):
    async def child(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            proc = None
            async def launch(argv, cwd, env):
                nonlocal proc
                self.assertEqual(argv, ["agy", "-p", "/usage", "--output-format", "json"])
                proc = await spawn([sys.executable, "-c", script], cwd, env=env)
                return proc
            with patch.object(quota, "spawn", launch):
                try:
                    return await quota._usage("agy", {}, Path(tmp))
                finally:
                    self.assertIsNotNone(proc.returncode)

    async def test_stdin_closed_and_bounded_stdout(self):
        script = "import sys; assert sys.stdin.read() == ''; print(" + repr(SAMPLE.read_text()) + ")"
        self.assertEqual(len(await self.child(script)), 2)
        with self.assertRaisesRegex(AgyError, "QUOTA_FORMAT"):
            await self.child("print('x' * 300000)")

    async def test_login_and_timeout_reap_child_without_echoing_stderr(self):
        with self.assertRaises(AgyError) as caught:
            await self.child("import sys,time; print('authorization code private_marker', file=sys.stderr); time.sleep(10)")
        self.assertEqual(caught.exception.code, "AUTH")
        self.assertNotIn("private_marker", str(caught.exception))
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.3):
                await self.child("import time; time.sleep(10)")

    async def test_terminal_stderr_distinguishes_refresh_from_real_auth_rejection(self):
        for status in (0, 17):
            for message, expected in (
                ("authentication failed to refresh credential\n[SSL: UNEXPECTED_EOF_WHILE_READING]", "TLS"),
                ("authentication failed: invalid_grant", "AUTH"),
            ):
                script = f"import sys; print({message + ' FAKE-PRIVATE'!r}, file=sys.stderr); sys.exit({status})"
                with self.subTest(status=status, expected=expected), self.assertRaises(AgyError) as caught:
                    await self.child(script)
                self.assertEqual((caught.exception.code, caught.exception.exit_code), (expected, status))
                self.assertNotIn("FAKE-PRIVATE", str(caught.exception))

    async def test_terminal_json_and_stderr_agree_independently_of_exit_code(self):
        for status in (0, 17):
            for reason, expected in (("authentication failed", "TLS"), ("invalid_grant", "AUTH")):
                payload = json.dumps({"status": "error", "error": reason + " FAKE-PRIVATE"})
                script = (
                    f"import sys; print({payload!r}); "
                    "print('credential: UNEXPECTED_EOF_WHILE_READING FAKE-PRIVATE', file=sys.stderr); "
                    f"sys.exit({status})"
                )
                with self.subTest(status=status, expected=expected), self.assertRaises(AgyError) as caught:
                    await self.child(script)
                self.assertEqual((caught.exception.code, caught.exception.exit_code), (expected, status))
                self.assertNotIn("FAKE-PRIVATE", str(caught.exception))
