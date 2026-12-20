"""Ship one exact main commit: wait for CI, run Android 17 acceptance, then optionally publish.

    python3 android/ship.py [--sha SHA]            # verify only; never publishes
    python3 android/ship.py [--sha SHA] --publish  # also dispatch publish exactly once

Steps, each recorded in a durable, atomically replaced status file
(~/.codex/codex-android-release/ship/<sha>.json) so a rerun resumes safely:

1. Resolve the exact `main` head SHA (or require --sha to equal it).
2. Wait, bounded, for the newest push-triggered Android build and scoped
   native checks of this repository's main at exactly that SHA to succeed.
3. Run pipeline-test.py against that build on API 37, then verify its
   result.json and the posted commit status (release_gates acceptance).
4. Only with --publish, on a clean checkout of that SHA that is still remote
   main: dispatch `release.sh publish` once (npm trusted publishing via OIDC
   in android-publish.yml). The dispatch is recorded *before* it is sent; if
   its outcome cannot be confirmed the status becomes `uncertain` and no
   later run will dispatch again until an operator resolves it.
5. Wait for the publish run, then verify npm `latest`, the GitHub release,
   its asset digests and that tag v<version> points at the SHA.

Exit codes: 0 done, 1 failed, 2 usage, 3 incomplete (bounded wait expired;
rerun to resume), 4 uncertain or blocked publish (operator must inspect).
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_gates import (  # noqa: E402
    EMULATOR_CONTEXT,
    GateError,
    _main_run_for,
    verify_acceptance,
    verify_native,
)

REPO = "Ameer-Jamal/codex-android"
API = 37
HERE = Path(__file__).resolve().parent
BUILD_WORKFLOW = ".github/workflows/android.yml"
PUBLISH_WORKFLOW = ".github/workflows/android-publish.yml"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"\d+\.\d+\.\d+-android\.\d+")
DEFAULT_ROOT = Path.home() / ".codex/codex-android-release"

OK, FAILED, USAGE, INCOMPLETE, UNCERTAIN = 0, 1, 2, 3, 4


class ShipError(Exception):
    code = FAILED
    stage = "failed"


class Incomplete(ShipError):
    code = INCOMPLETE
    stage = None  # keep the current stage; a rerun resumes from it


class Uncertain(ShipError):
    code = UNCERTAIN
    stage = "uncertain"


class PublishFailed(ShipError):
    stage = "publish_failed"


class Env:
    """Every side effect ship.py performs; tests substitute an offline fake."""

    def __init__(self, repo_root=HERE.parent, reports_root=DEFAULT_ROOT / "emulator"):
        self.repo_root = Path(repo_root)
        self.reports_root = Path(reports_root)

    def gh_json(self, path):
        output = subprocess.run(
            ["gh", "api", path], check=True, capture_output=True, text=True, timeout=60
        ).stdout
        return json.loads(output)

    def run(self, argv, timeout):
        return subprocess.run(argv, check=False, timeout=timeout).returncode

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout

    def npm_latest(self):
        from emulator_version import resolve_latest

        return resolve_latest()["version"]

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def utcnow(self):
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """Durable status: write a temp file, fsync, atomically replace, fsync dir."""

    def __init__(self, path, env, sha):
        self.path = Path(path)
        self.env = env
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
            if self.state.get("sha") != sha or self.state.get("repo") != REPO:
                raise ShipError(f"Status file {self.path} belongs to another source")
        else:
            self.state = {"repo": REPO, "sha": sha, "stage": "resolved", "events": []}
            self.save()

    def update(self, event=None, **fields):
        self.state.update(fields)
        if event:
            self.state["events"].append({"at": self.env.utcnow(), "event": event})
        self.save()

    def save(self):
        self.state["updated_at"] = self.env.utcnow()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                output.write(json.dumps(self.state, indent=2, sort_keys=True) + "\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp)
            raise
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


@contextlib.contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ShipError(f"Another ship.py holds {path}; not running twice") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def wait(env, timeout, poll, probe, what):
    """Call probe() until it returns a value; it returns None while pending."""
    deadline = env.monotonic() + timeout
    while True:
        result = probe()
        if result is not None:
            return result
        if env.monotonic() >= deadline:
            raise Incomplete(f"Timed out after {timeout}s waiting for {what}; rerun to resume")
        env.sleep(poll)


def main_sha(env):
    sha = env.gh_json(f"repos/{REPO}/commits/main").get("sha", "")
    if not SHA.fullmatch(sha):
        raise ShipError("GitHub returned an invalid main SHA")
    return sha


def build_status(env, sha):
    runs = env.gh_json(
        f"repos/{REPO}/actions/workflows/android.yml/runs"
        f"?head_sha={sha}&branch=main&event=push&per_page=100"
    )["workflow_runs"]
    runs = [
        run
        for run in runs
        if run.get("path") == BUILD_WORKFLOW
        and run.get("head_sha") == sha
        and run.get("head_branch") == "main"
        and run.get("event") == "push"
        and (run.get("head_repository") or {}).get("full_name") == REPO
    ]
    if not runs:
        return None
    run = max(runs, key=lambda item: item["id"])
    if run.get("status") != "completed":
        return None
    if run.get("conclusion") != "success":
        raise ShipError(f"Android build {run['id']} concluded {run.get('conclusion')}")
    return run


def native_status(env, sha):
    runs = env.gh_json(
        f"repos/{REPO}/actions/workflows/android-native-checks.yml/runs"
        f"?head_sha={sha}&branch=main&event=push&per_page=100"
    )["workflow_runs"]
    runs = [r for r in runs if r.get("event") == "push" and _main_run_for(r, REPO, sha)]
    if not runs or max(runs, key=lambda r: r["id"]).get("status") != "completed":
        return None
    try:
        return verify_native(
            runs,
            lambda run_id: env.gh_json(
                f"repos/{REPO}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
            )["jobs"],
            REPO,
            sha,
        )
    except GateError as error:
        raise ShipError(str(error)) from None


def wait_checks(env, sha, args):
    found = {}

    def probe():
        if "build" not in found:
            run = build_status(env, sha)
            if run:
                found["build"] = run
        if "native" not in found:
            run = native_status(env, sha)
            if run:
                found["native"] = run
        return found if len(found) == 2 else None

    wait(env, args.checks_timeout, args.poll, probe, "Android and native push checks")
    return found["build"], found["native"]


def require_checkout(env, sha, clean):
    head = env.git("rev-parse", "HEAD").strip()
    if head != sha:
        raise ShipError(f"Local checkout is at {head}, not {sha}; check out the exact SHA")
    if clean and env.git("status", "--porcelain", "--untracked-files=all").strip():
        raise ShipError("Publishing requires a clean checkout; commit or remove local changes")


def check_acceptance(env, sha, acceptance):
    statuses = env.gh_json(f"repos/{REPO}/commits/{sha}/status?per_page=100")["statuses"]
    try:
        return verify_acceptance(
            statuses, acceptance["sha256"], acceptance["version"], env.npm_latest()
        )
    except (GateError, ValueError) as error:
        raise ShipError(f"Acceptance status check failed: {error}") from None


def read_result(env, sha, build_id):
    report = env.reports_root / f"pipeline-{build_id}-api{API}" / "result.json"
    try:
        result = json.loads(report.read_text())
    except (OSError, ValueError) as error:
        raise ShipError(f"Missing or unreadable acceptance result {report}: {error}") from None
    expected = {
        "build_run": str(build_id),
        "source": sha,
        "harness_source": sha,
        "harness_dirty": False,
        "api": API,
        "exit_code": 0,
    }
    for key, value in expected.items():
        if result.get(key) != value:
            raise ShipError(f"Acceptance result {key}={result.get(key)!r}, expected {value!r}")
    if not DIGEST.fullmatch(str(result.get("sha256"))) or not VERSION.fullmatch(
        str(result.get("version"))
    ):
        raise ShipError("Acceptance result lacks an exact digest and version")
    return {
        "build_run_id": build_id,
        "sha256": result["sha256"],
        "version": result["version"],
        "baseline": result.get("baseline"),
        "report": str(report),
    }


def accept(env, store, sha, build_id, args):
    previous = store.state.get("acceptance")
    if previous and previous.get("build_run_id") == build_id:
        try:
            check_acceptance(env, sha, previous)
            print(f"Reusing acceptance of SHA-256 {previous['sha256']}", flush=True)
            return previous
        except ShipError as error:
            print(f"Previous acceptance no longer valid ({error}); retesting", flush=True)
    require_checkout(env, sha, clean=False)
    store.update(event=f"running {EMULATOR_CONTEXT} acceptance", stage="accepting")
    try:
        code = env.run(
            [
                sys.executable,
                str(HERE / "pipeline-test.py"),
                str(build_id),
                "--api",
                str(API),
                "--sdk",
                str(args.sdk),
            ],
            timeout=args.acceptance_timeout,
        )
    except subprocess.TimeoutExpired:
        raise ShipError(f"Acceptance exceeded {args.acceptance_timeout}s") from None
    if code != 0:
        raise ShipError(f"pipeline-test.py exited {code}")
    acceptance = read_result(env, sha, build_id)
    check_acceptance(env, sha, acceptance)
    return acceptance


def publish_runs(env, sha=None):
    query = f"?head_sha={sha}&per_page=100" if sha else "?per_page=100"
    runs = env.gh_json(f"repos/{REPO}/actions/workflows/android-publish.yml/runs{query}")[
        "workflow_runs"
    ]
    return [run for run in runs if run.get("path") == PUBLISH_WORKFLOW]


def ours(run, sha):
    return (
        run.get("head_sha") == sha
        and run.get("head_branch") == "main"
        and run.get("event") == "workflow_dispatch"
        and (run.get("head_repository") or {}).get("full_name") == REPO
    )


def publish_gate(env, sha):
    require_checkout(env, sha, clean=True)
    if main_sha(env) != sha:
        raise ShipError("main moved; the publish workflow would run another commit")
    existing = [run["id"] for run in publish_runs(env, sha) if run.get("head_sha") == sha]
    if existing:
        raise Uncertain(
            f"Publish run(s) {existing} already exist for {sha}; not dispatching a duplicate"
        )
    busy = [run["id"] for run in publish_runs(env) if run.get("status") != "completed"]
    if busy:
        raise Incomplete(f"Publish run(s) {busy} still in progress; rerun later")


def discover(env, store, sha, args):
    publish = store.state["publish"]

    def probe():
        runs = [run for run in publish_runs(env, sha) if ours(run, sha)]
        if len(runs) > 1:
            raise Uncertain(f"Duplicate publish runs {[r['id'] for r in runs]} for {sha}")
        return runs[0] if runs else None

    try:
        run = wait(env, args.discover_timeout, args.poll, probe, "the dispatched publish run")
    except Incomplete:
        raise Uncertain(
            f"Publish dispatch (exit {publish.get('dispatch_exit')}) has no visible run; "
            f"inspect Actions. Remove {store.path} only if nothing was dispatched."
        ) from None
    publish["run_id"] = run["id"]
    store.update(event=f"publish run {run['id']}", stage="dispatched", publish=publish)


def wait_publish(env, store, args):
    publish = store.state["publish"]

    def probe():
        run = env.gh_json(f"repos/{REPO}/actions/runs/{publish['run_id']}")
        return run if run.get("status") == "completed" else None

    run = wait(env, args.publish_timeout, args.poll, probe, f"publish run {publish['run_id']}")
    publish["conclusion"] = run.get("conclusion")
    publish["url"] = run.get("html_url")
    if publish["conclusion"] != "success":
        store.update(publish=publish)
        raise PublishFailed(f"Publish run {publish['run_id']} concluded {publish['conclusion']}")
    store.update(event="publish succeeded", stage="published", publish=publish)


def release_problem(env, sha, version, digest):
    """None when verified; a string while pending; raises on contradictions."""
    try:
        latest = env.npm_latest()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"npm latest unavailable: {error}"
    if latest != version:
        return f"npm latest is {latest}, not {version}"
    tag = f"v{version}"
    try:
        release = env.gh_json(f"repos/{REPO}/releases/tags/{tag}")
        ref = env.gh_json(f"repos/{REPO}/git/ref/tags/{tag}")["object"]
        if ref.get("type") == "tag":
            ref = env.gh_json(f"repos/{REPO}/git/tags/{ref['sha']}")["object"]
    except subprocess.CalledProcessError as error:
        return f"GitHub release {tag} not ready: {error}"
    if release.get("tag_name") != tag or release.get("draft"):
        raise ShipError(f"GitHub release {tag} is a draft or has the wrong tag")
    if ref.get("type") != "commit" or ref.get("sha") != sha:
        raise ShipError(f"Tag {tag} points at {ref.get('sha')}, not {sha}")
    archive = f"codex-android-{version}.tgz"
    sidecar = hashlib.sha256(f"{digest}  {archive}\n".encode()).hexdigest()
    expected = {archive: digest, archive + ".sha256": sidecar}
    assets = {asset.get("name"): asset.get("digest") for asset in release.get("assets", [])}
    for name, value in expected.items():
        if name not in assets or not assets[name]:
            return f"GitHub asset {name} not uploaded yet"
        if assets[name] != f"sha256:{value}":
            raise ShipError(f"GitHub asset {name} digest {assets[name]} != sha256:{value}")
    return None


def verify_release(env, store, sha, args):
    acceptance = store.state["acceptance"]
    pending = {}

    def probe():
        pending["last"] = release_problem(env, sha, acceptance["version"], acceptance["sha256"])
        return True if pending["last"] is None else None

    try:
        wait(env, args.verify_timeout, args.poll, probe, "npm and GitHub release")
    except Incomplete as error:
        raise Incomplete(f"{error}: {pending.get('last')}") from None
    store.update(
        event="npm latest, GitHub digests and tag verified",
        stage="verified",
        verified={"version": acceptance["version"], "sha256": acceptance["sha256"]},
    )


def finish_publish(env, store, sha, args):
    publish = store.state["publish"]
    if publish.get("conclusion") not in (None, "success"):
        raise PublishFailed(
            f"Publish run {publish.get('run_id')} concluded {publish['conclusion']}; "
            "not dispatching again"
        )
    if "run_id" not in publish:
        discover(env, store, sha, args)
    if publish.get("conclusion") != "success":
        wait_publish(env, store, args)
    if store.state.get("stage") != "verified":
        verify_release(env, store, sha, args)
    print(f"Verified codex-android@{store.state['acceptance']['version']} from {sha}")
    return OK


def run_ship(args, env):
    sha = args.sha or main_sha(env)
    if not SHA.fullmatch(sha):
        raise ShipError("Use the complete 40-character commit SHA")
    path = Path(args.state_dir) / f"{sha}.json"
    with exclusive(path.with_suffix(".lock")):
        store = Store(path, env, sha)
        try:
            return ship(args, env, store, sha)
        except ShipError as error:
            fields = {"error": str(error)}
            if error.stage:
                fields["stage"] = error.stage
            store.update(event=f"{type(error).__name__}: {error}", **fields)
            raise


def ship(args, env, store, sha):
    # Once a dispatch has been recorded, never dispatch again; only track it.
    if store.state.get("publish"):
        return finish_publish(env, store, sha, args)
    if main_sha(env) != sha:
        raise ShipError(f"{sha} is not the current main head")
    build, native = wait_checks(env, sha, args)
    store.update(
        event="Android and native push checks passed",
        stage="checks_passed",
        build_run_id=build["id"],
        native_run_id=native["id"],
        error=None,
    )
    acceptance = accept(env, store, sha, build["id"], args)
    store.update(event="acceptance verified", stage="accepted", acceptance=acceptance)
    if not args.publish:
        print(
            f"Accepted codex-android@{acceptance['version']} SHA-256 "
            f"{acceptance['sha256']}; not publishing without --publish"
        )
        return OK
    publish_gate(env, sha)
    check_acceptance(env, sha, acceptance)  # fresh, immediately before dispatch
    publish = {"build_run_id": build["id"], "requested_at": env.utcnow()}
    store.update(event="dispatching publish", stage="dispatching", publish=publish)
    try:
        publish["dispatch_exit"] = env.run(
            ["bash", str(HERE / "release.sh"), "publish", str(build["id"])], timeout=120
        )
    except (OSError, subprocess.SubprocessError) as error:
        publish["dispatch_exit"] = f"{type(error).__name__}: {error}"
    store.update(publish=publish)
    return finish_publish(env, store, sha, args)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--sha", help="Exact main commit; defaults to current main head")
    parser.add_argument(
        "--publish", action="store_true", help="Dispatch the npm publish (default: never)"
    )
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_ROOT / "ship")
    parser.add_argument("--sdk", type=Path, default=Path.home() / "Library/Android/sdk")
    parser.add_argument("--poll", type=int, default=30)
    parser.add_argument("--checks-timeout", type=int, default=3 * 3600)
    parser.add_argument("--acceptance-timeout", type=int, default=3 * 3600)
    parser.add_argument("--discover-timeout", type=int, default=300)
    parser.add_argument("--publish-timeout", type=int, default=3600)
    parser.add_argument("--verify-timeout", type=int, default=1800)
    args = parser.parse_args(argv)
    limits = [args.poll, args.checks_timeout, args.acceptance_timeout]
    limits += [args.discover_timeout, args.publish_timeout, args.verify_timeout]
    if any(value <= 0 or value > 24 * 3600 for value in limits):
        parser.error("Waits must be between 1 second and 24 hours")
    if args.sha and not SHA.fullmatch(args.sha):
        parser.error("Use the complete 40-character commit SHA")
    return args


def main(argv=None, env=None):
    args = parse_args(argv)
    try:
        return run_ship(args, env or Env())
    except ShipError as error:
        print(f"SHIP {type(error).__name__.upper()}: {error}", file=sys.stderr)
        return error.code
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}; rerun to resume", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    raise SystemExit(main())
