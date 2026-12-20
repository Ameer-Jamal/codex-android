"""Offline tests for ship.py: every GitHub, npm, git and subprocess effect is faked."""

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ship

SHA = "a" * 40
OTHER = "b" * 40
DIGEST = "c" * 64
VERSION = "0.175.0-android.1"
BASELINE = "0.170.0-android.2"
BUILD_ID, NATIVE_ID, PUBLISH_ID = 101, 202, 303
ARCHIVE = f"codex-android-{VERSION}.tgz"
SIDECAR = hashlib.sha256(f"{DIGEST}  {ARCHIVE}\n".encode()).hexdigest()


def missing(path):
    return subprocess.CalledProcessError(1, ["gh", "api", path], stderr="HTTP 404")


class FakeEnv:
    """Scripted world. Never touches the network, git or a real subprocess."""

    def __init__(self, reports):
        self.reports_root = Path(reports)
        self.clock = 0.0
        self.main = SHA
        self.head = SHA
        self.dirty = ""
        self.latest = BASELINE
        self.build = {"status": "completed", "conclusion": "success"}
        self.native = {"status": "completed", "conclusion": "success"}
        self.job_conclusion = "success"
        self.pending_polls = 0  # checks report in_progress for this many polls
        self.pipeline_exit = 0
        self.result = {}
        self.publish_runs = []
        self.publish_conclusion = "success"
        self.dispatch_effect = "run"  # run | none | timeout | duplicate
        self.release_ready = True
        self.asset_digest = DIGEST
        self.tag_sha = SHA
        self.commands = []

    # --- Env interface -------------------------------------------------
    def monotonic(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += seconds

    def utcnow(self):
        return f"t+{int(self.clock)}"

    def git(self, *args):
        if args[0] == "rev-parse":
            return self.head + "\n"
        if args[0] == "status":
            return self.dirty
        raise AssertionError(args)

    def npm_latest(self):
        return self.latest

    def run(self, argv, timeout):
        self.commands.append(argv)
        if Path(argv[1]).name == "pipeline-test.py":
            return self._pipeline(argv)
        if Path(argv[1]).name == "release.sh":
            assert argv[2:] == ["publish", str(BUILD_ID)], argv
            if self.dispatch_effect == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if self.dispatch_effect in ("run", "duplicate"):
                self.publish_runs.append(self._publish_run(PUBLISH_ID))
            if self.dispatch_effect == "duplicate":
                self.publish_runs.append(self._publish_run(PUBLISH_ID + 1))
            return 0 if self.dispatch_effect != "none" else 1
        raise AssertionError(argv)

    def gh_json(self, path):
        repo = f"repos/{ship.REPO}"
        if path == f"{repo}/commits/main":
            return {"sha": self.main}
        if path.startswith(f"{repo}/actions/workflows/android.yml/runs"):
            return {"workflow_runs": [self._check(BUILD_ID, ship.BUILD_WORKFLOW, self.build)]}
        if path.startswith(f"{repo}/actions/workflows/android-native-checks.yml/runs"):
            native = self._check(
                NATIVE_ID, ".github/workflows/android-native-checks.yml", self.native
            )
            native["repository"] = {"full_name": ship.REPO}
            return {"workflow_runs": [native]}
        if path.startswith(f"{repo}/actions/runs/{NATIVE_ID}/jobs"):
            return {"jobs": [{"name": "scoped-native", "head_sha": SHA,
                              "status": "completed", "conclusion": self.job_conclusion}]}
        if path.startswith(f"{repo}/commits/{SHA}/status"):
            return {"statuses": self.statuses()}
        if path.startswith(f"{repo}/actions/workflows/android-publish.yml/runs"):
            runs = self.publish_runs
            if "head_sha=" in path:
                runs = [r for r in runs if r["head_sha"] in path]
            return {"workflow_runs": runs}
        for run in self.publish_runs:
            if path == f"{repo}/actions/runs/{run['id']}":
                return dict(run, status="completed", conclusion=self.publish_conclusion)
        if path == f"{repo}/releases/tags/v{VERSION}":
            if not self.release_ready:
                raise missing(path)
            return {"tag_name": f"v{VERSION}", "draft": False, "assets": [
                {"name": ARCHIVE, "digest": f"sha256:{self.asset_digest}"},
                {"name": ARCHIVE + ".sha256", "digest": f"sha256:{SIDECAR}"},
            ]}
        if path == f"{repo}/git/ref/tags/v{VERSION}":
            return {"object": {"type": "tag", "sha": "d" * 40}}
        if path == f"{repo}/git/tags/{'d' * 40}":
            return {"object": {"type": "commit", "sha": self.tag_sha}}
        raise AssertionError(f"unexpected API call {path}")

    # --- helpers --------------------------------------------------------
    def _check(self, run_id, workflow, outcome):
        run = {"id": run_id, "path": workflow, "head_sha": SHA, "head_branch": "main",
               "event": "push", "head_repository": {"full_name": ship.REPO},
               "html_url": f"https://example.invalid/{run_id}", **outcome}
        if self.pending_polls:
            run.update(status="in_progress", conclusion=None)
        return run

    def _publish_run(self, run_id):
        return {"id": run_id, "path": ship.PUBLISH_WORKFLOW, "head_sha": SHA,
                "head_branch": "main", "event": "workflow_dispatch", "status": "queued",
                "head_repository": {"full_name": ship.REPO}}

    def statuses(self):
        if not self.result:
            return []
        return [{"context": "android/emulator-api37", "state": "success",
                 "description": f"Emulator passed; SHA256 {DIGEST}; upgrade from {BASELINE}"}]

    def _pipeline(self, argv):
        assert argv[2:5] == [str(BUILD_ID), "--api", "37"], argv
        record = {"build_run": str(BUILD_ID), "source": SHA, "harness_source": SHA,
                  "harness_dirty": False, "sha256": DIGEST, "version": VERSION,
                  "baseline": BASELINE, "api": 37, "exit_code": self.pipeline_exit}
        record.update(self.result_override if hasattr(self, "result_override") else {})
        self.result = record
        report = self.reports_root / f"pipeline-{BUILD_ID}-api37"
        report.mkdir(parents=True, exist_ok=True)
        (report / "result.json").write_text(json.dumps(record))
        return self.pipeline_exit

    def after_publish(self):
        """What the publish workflow does once it succeeds."""
        self.latest = VERSION

    def tick_pending(self):
        if self.pending_polls:
            self.pending_polls -= 1


class ShipTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.env = FakeEnv(self.root / "reports")
        sleep = self.env.sleep

        def advance(seconds):
            sleep(seconds)
            self.env.tick_pending()

        self.env.sleep = advance
        # Guard: any real subprocess (gh, git, npm, curl, bash) fails the test.
        guard = patch.object(subprocess, "run", side_effect=AssertionError("live call"))
        guard.start()
        self.addCleanup(guard.stop)
        popen = patch.object(subprocess, "Popen", side_effect=AssertionError("live call"))
        popen.start()
        self.addCleanup(popen.stop)

    def ship(self, *extra):
        argv = ["--state-dir", str(self.root / "state"), "--poll", "10",
                "--checks-timeout", "100", "--discover-timeout", "30",
                "--publish-timeout", "100", "--verify-timeout", "40", *extra]
        with patch("sys.stdout"), patch("sys.stderr"):
            return ship.main(argv, env=self.env)

    def state(self):
        return json.loads((self.root / "state" / f"{SHA}.json").read_text())

    def dispatches(self):
        return [c for c in self.env.commands if Path(c[1]).name == "release.sh"]

    def pipelines(self):
        return [c for c in self.env.commands if Path(c[1]).name == "pipeline-test.py"]

    # --- success --------------------------------------------------------
    def test_default_waits_accepts_and_never_publishes(self):
        self.env.pending_polls = 3
        self.assertEqual(self.ship(), ship.OK)
        state = self.state()
        self.assertEqual(state["stage"], "accepted")
        self.assertEqual(state["build_run_id"], BUILD_ID)
        self.assertEqual(state["native_run_id"], NATIVE_ID)
        self.assertEqual(state["acceptance"]["sha256"], DIGEST)
        self.assertEqual(len(self.pipelines()), 1)
        self.assertEqual(self.dispatches(), [])
        self.assertNotIn("publish", state)
        self.assertEqual(list((self.root / "state").glob("*.json.*")), [])

    def test_publish_success_dispatches_once_and_verifies(self):
        self.env.publish_conclusion = "success"
        original = self.env.gh_json

        def world(path):
            if path.endswith(f"/actions/runs/{PUBLISH_ID}"):
                self.env.after_publish()
            return original(path)

        self.env.gh_json = world
        self.assertEqual(self.ship("--publish"), ship.OK)
        state = self.state()
        self.assertEqual(state["stage"], "verified")
        self.assertEqual(state["publish"]["run_id"], PUBLISH_ID)
        self.assertEqual(state["publish"]["conclusion"], "success")
        self.assertEqual(len(self.dispatches()), 1)
        # Resuming a finished ship is idempotent: no retest, no dispatch.
        self.assertEqual(self.ship("--publish"), ship.OK)
        self.assertEqual(len(self.dispatches()), 1)
        self.assertEqual(len(self.pipelines()), 1)

    def test_resume_reuses_still_valid_acceptance(self):
        self.assertEqual(self.ship(), ship.OK)
        self.assertEqual(self.ship(), ship.OK)
        self.assertEqual(len(self.pipelines()), 1)
        self.env.latest = "0.171.0-android.1"  # npm latest moved: retest
        self.assertEqual(self.ship(), ship.FAILED)
        self.assertIn("npm latest moved", self.state()["error"])
        self.assertEqual(len(self.pipelines()), 2)

    # --- failure --------------------------------------------------------
    def test_failed_android_build_stops_before_acceptance(self):
        self.env.build = {"status": "completed", "conclusion": "failure"}
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertEqual(self.state()["stage"], "failed")
        self.assertIn("Android build 101 concluded failure", self.state()["error"])
        self.assertEqual(self.env.commands, [])

    def test_failed_native_job_stops_before_acceptance(self):
        self.env.job_conclusion = "failure"
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertIn("scoped-native did not succeed", self.state()["error"])
        self.assertEqual(self.env.commands, [])

    def test_check_wait_is_bounded_and_resumable(self):
        self.env.pending_polls = 1000
        self.assertEqual(self.ship(), ship.INCOMPLETE)
        self.assertLessEqual(self.env.clock, 110)
        self.assertEqual(self.state()["stage"], "resolved")
        self.env.pending_polls = 0
        self.assertEqual(self.ship(), ship.OK)

    def test_sha_must_be_current_main(self):
        self.assertEqual(self.ship("--sha", OTHER), ship.FAILED)
        self.env.main = OTHER
        self.assertEqual(self.ship("--sha", SHA), ship.FAILED)
        self.assertEqual(self.env.commands, [])

    def test_failed_or_mismatched_acceptance_blocks_publish(self):
        self.env.pipeline_exit = 1
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertIn("pipeline-test.py exited 1", self.state()["error"])
        self.env.pipeline_exit = 0
        self.env.result_override = {"source": OTHER}
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertIn("source=", self.state()["error"])
        self.env.result_override = {"harness_dirty": True}
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertIn("harness_dirty=True", self.state()["error"])
        self.assertEqual(self.dispatches(), [])

    def test_publish_requires_clean_exact_main_checkout(self):
        for field, value in [("dirty", "?? stray\n"), ("head", OTHER)]:
            with self.subTest(field=field):
                env = self.env
                setattr(env, field, value)
                self.assertEqual(self.ship("--publish"), ship.FAILED)
                self.assertIn(
                    "clean checkout" if field == "dirty" else "Local checkout is at",
                    self.state()["error"],
                )
                self.assertEqual(self.dispatches(), [])
                setattr(env, field, "" if field == "dirty" else SHA)

    def test_main_moving_before_dispatch_blocks_publish(self):
        original = self.env.gh_json
        calls = {"main": 0}

        def world(path):
            if path.endswith("/commits/main"):
                calls["main"] += 1
                if calls["main"] > 2:  # resolve, start check, then pre-dispatch gate
                    return {"sha": OTHER}
            return original(path)

        self.env.gh_json = world
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertIn("main moved", self.state()["error"])
        self.assertEqual(self.dispatches(), [])

    def test_failed_publish_run_is_terminal(self):
        self.env.publish_conclusion = "failure"
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertEqual(self.state()["stage"], "publish_failed")
        self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertEqual(len(self.dispatches()), 1)

    def test_release_digest_or_tag_mismatch_fails_verification(self):
        for field, value in [("asset_digest", "e" * 64), ("tag_sha", OTHER)]:
            with self.subTest(field=field):
                self.setUp()
                setattr(self.env, field, value)
                self.env.publish_conclusion = "success"
                self.env.latest = BASELINE
                original = self.env.gh_json
                env = self.env

                def world(path, env=env, original=original):
                    if path.endswith(f"/actions/runs/{PUBLISH_ID}"):
                        env.after_publish()
                    return original(path)

                self.env.gh_json = world
                self.assertEqual(self.ship("--publish"), ship.FAILED)
                self.assertEqual(self.state()["stage"], "failed")
                self.assertIn(
                    "digest" if field == "asset_digest" else "points at",
                    self.state()["error"],
                )
                self.assertEqual(len(self.dispatches()), 1)

    def test_npm_latest_not_moving_is_bounded_and_never_redispatches(self):
        self.env.publish_conclusion = "success"  # but latest stays BASELINE
        self.assertEqual(self.ship("--publish"), ship.INCOMPLETE)
        self.assertEqual(self.state()["stage"], "published")
        self.assertIn("npm latest is", self.state()["error"])
        self.env.after_publish()
        self.assertEqual(self.ship("--publish"), ship.OK)
        self.assertEqual(len(self.dispatches()), 1)

    # --- uncertain publish ---------------------------------------------
    def test_unconfirmed_dispatch_is_uncertain_and_never_repeated(self):
        for effect in ["timeout", "none"]:
            with self.subTest(effect=effect):
                self.setUp()
                self.env.dispatch_effect = effect
                self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
                state = self.state()
                self.assertEqual(state["stage"], "uncertain")
                self.assertIn("dispatch_exit", state["publish"])
                self.assertIn("no visible run", state["error"])
                self.assertLessEqual(self.env.clock, 40)
                self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
                self.assertEqual(len(self.dispatches()), 1)

    def test_uncertain_dispatch_adopts_a_run_that_appears_later(self):
        self.env.dispatch_effect = "timeout"
        self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
        self.env.publish_runs.append(self.env._publish_run(PUBLISH_ID))
        self.env.after_publish()
        self.assertEqual(self.ship("--publish"), ship.OK)
        self.assertEqual(self.state()["publish"]["run_id"], PUBLISH_ID)
        self.assertEqual(len(self.dispatches()), 1)

    def test_crash_after_recording_dispatch_never_redispatches(self):
        def crash(argv, timeout):
            self.env.commands.append(argv)
            raise KeyboardInterrupt

        self.ship()  # accepted
        run = self.env.run
        self.env.run = lambda argv, timeout: (
            crash(argv, timeout) if "release.sh" in argv[1] else run(argv, timeout)
        )
        with self.assertRaises(KeyboardInterrupt):
            self.ship("--publish")
        self.assertEqual(self.state()["stage"], "dispatching")
        self.env.run = run
        self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
        self.assertEqual(len(self.dispatches()), 1)

    def test_duplicate_publish_runs_are_uncertain(self):
        self.env.dispatch_effect = "duplicate"
        self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
        self.assertIn("Duplicate", self.state()["error"])

    def test_existing_publish_run_blocks_dispatch(self):
        self.env.publish_runs.append(self.env._publish_run(999))
        self.assertEqual(self.ship("--publish"), ship.UNCERTAIN)
        self.assertIn("already exist", self.state()["error"])
        self.assertEqual(self.dispatches(), [])
        self.assertNotIn("publish", self.state())

    def test_publish_in_progress_for_another_commit_defers_dispatch(self):
        self.env.publish_runs.append(dict(self.env._publish_run(998), head_sha=OTHER))
        self.assertEqual(self.ship("--publish"), ship.INCOMPLETE)
        self.assertIn("still in progress", self.state()["error"])
        self.assertEqual(self.dispatches(), [])

    # --- durability -----------------------------------------------------
    def test_status_writes_are_atomic(self):
        self.assertEqual(self.ship(), ship.OK)
        before = (self.root / "state" / f"{SHA}.json").read_text()
        with patch.object(ship.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.ship(), ship.FAILED)
        self.assertEqual((self.root / "state" / f"{SHA}.json").read_text(), before)
        self.assertEqual(list((self.root / "state").glob("*.json.*")), [])

    def test_concurrent_ship_is_refused(self):
        import fcntl

        lock = self.root / "state" / f"{SHA}.lock"
        lock.parent.mkdir(parents=True)
        with open(lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.ship("--publish"), ship.FAILED)
        self.assertEqual(self.env.commands, [])

    def test_real_env_is_not_constructed_by_tests(self):
        with patch.object(ship, "Env", side_effect=AssertionError("live env")):
            self.assertEqual(self.ship(), ship.OK)


if __name__ == "__main__":
    unittest.main()
