"""Publication gates: exact-source native checks and upgrade-aware emulator acceptance."""

import re
import unittest
from pathlib import Path
from unittest.mock import patch

import release_gates
from release_gates import (
    GateError,
    acceptance_description,
    verify_acceptance,
    verify_native,
)

REPO = "Ameer-Jamal/codex-android"
SHA = "a" * 40
DIGEST = "c" * 64
WORKFLOWS = Path(__file__).resolve().parent.parent / ".github/workflows"


def native_run(**overrides):
    run = {
        "id": 10,
        "path": ".github/workflows/android-native-checks.yml",
        "head_sha": SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
        "html_url": "https://example.invalid/run/10",
    }
    run.update(overrides)
    return run


def job(**overrides):
    value = {
        "name": "scoped-native",
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "success",
    }
    value.update(overrides)
    return value


class NativeGateTests(unittest.TestCase):
    def test_successful_main_run_at_exact_commit_is_accepted(self):
        jobs = {10: [job()]}
        self.assertEqual(verify_native([native_run()], jobs.get, REPO, SHA)["id"], 10)
        dispatched = native_run(event="workflow_dispatch")
        self.assertEqual(verify_native([dispatched], jobs.get, REPO, SHA)["id"], 10)

    def test_missing_run_is_rejected(self):
        with self.assertRaisesRegex(GateError, "No scoped native run"):
            verify_native([], lambda _: [job()], REPO, SHA)

    def test_wrong_source_runs_are_rejected(self):
        for field, value in [
            ("event", "pull_request"),
            ("event", "pull_request_target"),
            ("head_branch", "feature"),
            ("head_sha", "b" * 40),  # historical/other commit
            ("path", ".github/workflows/android.yml"),
            ("repository", {"full_name": "fork/codex-android"}),
            ("head_repository", {"full_name": "fork/codex-android"}),
        ]:
            with self.subTest(field=field, value=value), self.assertRaisesRegex(
                GateError, "No scoped native run"
            ):
                verify_native(
                    [native_run(**{field: value})], lambda _: [job()], REPO, SHA
                )

    def test_failed_or_unfinished_run_is_rejected(self):
        for status, conclusion in [
            ("completed", "failure"),
            ("completed", "cancelled"),
            ("completed", "skipped"),
            ("in_progress", None),
        ]:
            with self.subTest(conclusion=conclusion), self.assertRaises(GateError):
                verify_native(
                    [native_run(status=status, conclusion=conclusion)],
                    lambda _: [job()],
                    REPO,
                    SHA,
                )

    def test_newer_failed_run_is_not_hidden_by_older_success(self):
        runs = [native_run(id=10), native_run(id=11, conclusion="failure")]
        with self.assertRaisesRegex(GateError, "11"):
            verify_native(runs, lambda _: [job()], REPO, SHA)

    def test_job_must_be_present_successful_and_for_this_commit(self):
        for jobs in [
            [],
            [job(name="other")],
            [job(conclusion="failure")],
            [job(head_sha="b" * 40)],
            [job(), job()],
        ]:
            with self.subTest(jobs=jobs), self.assertRaises(GateError):
                verify_native([native_run()], lambda _: jobs, REPO, SHA)

    def test_non_sha_source_is_rejected(self):
        with self.assertRaisesRegex(GateError, "exact commit"):
            verify_native([native_run()], lambda _: [job()], REPO, "refs/pull/1/merge")

    def test_cli_queries_main_runs_for_exact_commit_only(self):
        calls = []

        def fake(path):
            calls.append(path)
            if "/jobs" in path:
                return {"jobs": [job()]}
            return {"workflow_runs": [native_run()]}

        with patch.object(release_gates, "gh_json", side_effect=fake):
            self.assertEqual(
                release_gates.main(["native", "--repo", REPO, "--sha", SHA]), 0
            )
        self.assertIn(f"head_sha={SHA}", calls[0])
        self.assertIn("branch=main", calls[0])
        self.assertIn("filter=latest", calls[1])


def accepted(description, state="success"):
    return [{"context": "android/emulator-api37", "state": state, "description": description}]


class AcceptanceGateTests(unittest.TestCase):
    candidate = "0.172.0-android.1"
    baseline = "0.170.0-android.2"

    def test_description_fits_github_status_limit(self):
        text = acceptance_description(True, DIGEST, "123.456.789-android.1000")
        self.assertLessEqual(len(text), 140)

    def test_exact_artifact_and_current_baseline_is_accepted(self):
        statuses = accepted(acceptance_description(True, DIGEST, self.baseline))
        self.assertEqual(
            verify_acceptance(statuses, DIGEST, self.candidate, self.baseline),
            self.baseline,
        )

    def test_missing_failed_or_legacy_acceptance_is_rejected(self):
        for statuses in [
            [],
            accepted(acceptance_description(True, DIGEST, self.baseline), "failure"),
            accepted(acceptance_description(True, DIGEST, self.baseline), "pending"),
            accepted(acceptance_description(False, DIGEST, self.baseline)),
            # Pre-upgrade format: no upgrade evidence.
            accepted("Emulator passed; SHA256 " + DIGEST[:16]),
            accepted(acceptance_description(True, DIGEST, self.baseline) + " "),
        ]:
            with self.subTest(statuses=statuses), self.assertRaises(GateError):
                verify_acceptance(statuses, DIGEST, self.candidate, self.baseline)

    def test_other_artifact_is_rejected(self):
        statuses = accepted(acceptance_description(True, "d" * 64, self.baseline))
        with self.assertRaisesRegex(GateError, "exact artifact"):
            verify_acceptance(statuses, DIGEST, self.candidate, self.baseline)

    def test_moved_latest_requires_retest(self):
        statuses = accepted(acceptance_description(True, DIGEST, self.baseline))
        with self.assertRaisesRegex(GateError, "retest"):
            verify_acceptance(statuses, DIGEST, self.candidate, "0.171.0-android.1")

    def test_baseline_must_be_older_than_candidate(self):
        statuses = accepted(acceptance_description(True, DIGEST, self.candidate))
        with self.assertRaisesRegex(ValueError, "older"):
            verify_acceptance(statuses, DIGEST, self.candidate, self.candidate)

    def test_cli_compares_against_live_latest_metadata(self):
        statuses = accepted(acceptance_description(True, DIGEST, self.baseline))
        with (
            patch.object(release_gates, "gh_json", return_value={"statuses": statuses}),
            patch.object(
                release_gates,
                "resolve_latest",
                return_value={"version": "0.171.0-android.1"},
            ),
            self.assertRaisesRegex(GateError, "retest"),
        ):
            release_gates.main(
                [
                    "acceptance",
                    "--repo",
                    REPO,
                    "--sha",
                    SHA,
                    "--sha256",
                    DIGEST,
                    "--version",
                    self.candidate,
                ]
            )


def section(text, start, stop):
    """Lines of `text` between a line matching `start` and the next `stop` match."""
    lines = text.splitlines()
    first = next(i for i, line in enumerate(lines) if re.fullmatch(start, line))
    rest = lines[first + 1 :]
    end = next((i for i, line in enumerate(rest) if re.fullmatch(stop, line)), len(rest))
    return rest[:end]


class WorkflowWiringTests(unittest.TestCase):
    def test_native_checks_run_for_every_main_pull_request_and_push(self):
        text = (WORKFLOWS / "android-native-checks.yml").read_text()
        triggers = section(text, "on:", r"\S.*")
        self.assertIn("  pull_request:", triggers)
        self.assertIn("  push:", triggers)
        self.assertNotIn("paths", "\n".join(triggers))
        self.assertNotIn("paths-ignore", text)
        self.assertEqual(triggers.count("    branches: [main]"), 2)
        self.assertRegex(text, r"(?m)^  scoped-native:$")
        # Main commits must not be cancelled or dropped by later pushes.
        self.assertIn("github.event_name == 'pull_request' && github.ref || github.sha", text)

    def test_publish_gates_precede_oidc_upload(self):
        text = (WORKFLOWS / "android-publish.yml").read_text()
        gate = section(text, "  native-gate:", r"  \S.*")
        self.assertIn("      actions: read", gate)
        self.assertNotIn("id-token", "\n".join(gate))
        self.assertNotIn("write", "\n".join(gate))
        self.assertIn("android/release_gates.py native", "\n".join(gate))
        publish = "\n".join(section(text, "  publish:", r"  \S.*"))
        self.assertIn("    needs: native-gate", publish)
        self.assertNotIn("always()", publish)
        acceptance = publish.index("android/release_gates.py acceptance")
        upload = publish.index("npm publish")
        self.assertLess(publish.index("Verify package and record checksum"), acceptance)
        self.assertLess(acceptance, upload)
        self.assertNotIn("SHA256 ' + os.environ", publish)


if __name__ == "__main__":
    unittest.main()
