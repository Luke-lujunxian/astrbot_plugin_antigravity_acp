"""Run the mandatory AstrBot v4.29.4 source contract, with no fixture fallback."""

import hashlib
import os
from pathlib import Path
import unittest


# Source blob at AstrBot commit 61335414433db721b3f7ecc93f90deafe0a59d78.
RUNNER_SHA256 = "ac20138ada8ce83bc88ffec72e40ef4d5ac174a3695a27ae84ad2d9912537645"
REQUIRED_TESTS = (
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_cross_task_generator_advance_keeps_scope_isolated",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_no_visible_text_allows_fallback_both_streaming_and_nonstream",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_visible_prefix_blocks_fallback_and_resets_no_replay",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_comment32_paired_non_idempotent_side_effect_pre_vs_post_handoff",
    "tests.test_host_replay.ReplayTests.test_official_4294_fallback_contract",
    "tests.test_host_replay.ReplayTests.test_official_4294_mixed_fallback_preserves_tools_and_session_identity",
    "tests.test_tool_pipeline.ToolPipelineTests.test_late_tool_result_rebuilds_without_tools_once",
    "tests.test_tool_pipeline.ToolPipelineTests.test_official_4294_step_budget_retires_tool_prompt",
)


def main() -> int:
    source = os.environ.get("AGY_HOST_RUNNER_SOURCE")
    if not source or not Path(source).is_file():
        raise SystemExit("AGY_HOST_RUNNER_SOURCE must point to the official v4.29.4 runner file")
    data = Path(source).read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != RUNNER_SHA256:
        raise SystemExit("AGY_HOST_RUNNER_SOURCE does not match the pinned AstrBot v4.29.4 source")

    tests = unittest.defaultTestLoader.loadTestsFromNames(REQUIRED_TESTS)
    expected = tests.countTestCases()
    if expected != len(REQUIRED_TESTS):
        raise SystemExit("Required runner contract tests are missing")
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    if result.testsRun != expected or result.skipped or result.expectedFailures:
        raise SystemExit("Every required runner contract test must run and pass")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
