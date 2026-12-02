"""Fail-closed publication gates shared by the release pipeline and its tests.

    release_gates.py native --repo OWNER/REPO --sha SHA
        Require a successful scoped native job from this repository's main
        branch at exactly SHA (not a pull-request run or an older commit).

    release_gates.py acceptance --repo OWNER/REPO --sha SHA --sha256 DIGEST --version V
        Require Android 17 emulator acceptance, including the real upgrade, for
        exactly this artifact and npm's *current* `latest` baseline.

Only metadata is fetched (GitHub API through `gh`, npm `latest` manifest).
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from emulator_version import check_upgrade_baseline, resolve_latest  # noqa: E402

NATIVE_WORKFLOW = ".github/workflows/android-native-checks.yml"
NATIVE_JOB = "scoped-native"
NATIVE_EVENTS = {"push", "workflow_dispatch"}
EMULATOR_CONTEXT = "android/emulator-api37"
VERSION = r"\d+\.\d+\.\d+-android\.\d+"
ACCEPTANCE = re.compile(
    rf"Emulator passed; SHA256 ([0-9a-f]{{64}}); upgrade from ({VERSION})"
)


class GateError(ValueError):
    pass


def acceptance_description(passed, digest, baseline):
    """Commit-status text binding the result to the artifact and baseline."""
    if passed:
        return f"Emulator passed; SHA256 {digest}; upgrade from {baseline}"
    return f"Emulator failed; SHA256 {digest[:16]}; upgrade from {baseline}"


def _main_run_for(run, repo, sha):
    return (
        run.get("path") == NATIVE_WORKFLOW
        and run.get("head_sha") == sha
        and run.get("head_branch") == "main"
        and run.get("event") in NATIVE_EVENTS
        and (run.get("repository") or {}).get("full_name") == repo
        and (run.get("head_repository") or {}).get("full_name") == repo
    )


def verify_native(runs, jobs_for, repo, sha):
    """Return the verified run. `jobs_for(run_id)` lists that run's latest jobs."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise GateError("Publication source must be an exact commit SHA")
    candidates = [run for run in runs if _main_run_for(run, repo, sha)]
    if not candidates:
        raise GateError(
            f"No scoped native run from {repo} main at {sha}; wait for or dispatch one"
        )
    # The newest main run for this commit decides: a later failure or an
    # in-progress re-run is not hidden by an older success.
    run = max(candidates, key=lambda item: item["id"])
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise GateError(
            f"Scoped native run {run['id']} is {run.get('status')}/{run.get('conclusion')}"
        )
    jobs = [job for job in jobs_for(run["id"]) if job.get("name") == NATIVE_JOB]
    if len(jobs) != 1:
        raise GateError(f"Run {run['id']} has no unique {NATIVE_JOB} job")
    job = jobs[0]
    if (
        job.get("head_sha") != sha
        or job.get("status") != "completed"
        or job.get("conclusion") != "success"
    ):
        raise GateError(f"{NATIVE_JOB} did not succeed for {sha} in run {run['id']}")
    return run


def verify_acceptance(statuses, digest, version, latest):
    """Return the accepted baseline; `latest` is npm's current latest version."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
        raise GateError("Artifact SHA-256 must be a full hex digest")
    status = next((s for s in statuses if s.get("context") == EMULATOR_CONTEXT), None)
    if not status or status.get("state") != "success":
        raise GateError("Exact source needs Android 17 emulator acceptance")
    match = ACCEPTANCE.fullmatch(status.get("description") or "")
    if not match:
        raise GateError(
            "Emulator acceptance lacks upgrade evidence; rerun android/release.sh test"
        )
    accepted_digest, baseline = match.groups()
    if accepted_digest != digest:
        raise GateError("Emulator must test this exact artifact")
    if baseline != latest:
        raise GateError(
            f"npm latest moved from tested baseline {baseline} to {latest}; "
            "retest the upgrade before publishing"
        )
    check_upgrade_baseline(baseline, version)
    return baseline


def gh_json(*args):
    output = subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    native = commands.add_parser("native")
    acceptance = commands.add_parser("acceptance")
    for command in [native, acceptance]:
        command.add_argument("--repo", required=True)
        command.add_argument("--sha", required=True)
    acceptance.add_argument("--sha256", required=True)
    acceptance.add_argument("--version", required=True)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("Invalid repository")
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("Invalid commit SHA")
    if args.command == "native":
        runs = gh_json(
            f"repos/{args.repo}/actions/workflows/android-native-checks.yml/runs"
            f"?head_sha={args.sha}&branch=main&per_page=100"
        )["workflow_runs"]
        run = verify_native(
            runs,
            lambda run_id: gh_json(
                f"repos/{args.repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
            )["jobs"],
            args.repo,
            args.sha,
        )
        print(f"Scoped native checks passed for {args.sha}: {run['html_url']}")
    else:
        statuses = gh_json(f"repos/{args.repo}/commits/{args.sha}/status?per_page=100")[
            "statuses"
        ]
        latest = resolve_latest()
        baseline = verify_acceptance(
            statuses, args.sha256, args.version, latest["version"]
        )
        print(
            f"Emulator acceptance for SHA-256 {args.sha256} upgraded from "
            f"codex-android@{baseline}, which is still npm latest"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError, KeyError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1) from None
