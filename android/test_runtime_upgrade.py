"""Upgrade seed/verify paths of runtime-e2e.cjs against a fake native `codex`.

The fake honours only what the fixture relies on: the launcher's default home,
config.toml settings, the file credential store, the loopback Responses
provider and persisted/resumable sessions. Real binaries are covered on the
Android 17 emulator; this checks that the fixture fails when state is lost.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).with_name("runtime-e2e.cjs")
OLD, NEW = "0.170.0-android.2", "0.172.0-android.1"

FAKE_CODEX = r'''
import json, os, re, sys, urllib.request, uuid
from pathlib import Path

home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex-android")
home.mkdir(parents=True, exist_ok=True)
args, overrides = [], []
argv = iter(sys.argv[1:])
for arg in argv:
    if arg == "-c":
        overrides.append(next(argv))
    elif arg == "-s":
        next(argv)
    elif arg not in ("--json", "--skip-git-repo-check", "--no-daemon"):
        args.append(arg)
config = (home / "config.toml").read_text() if (home / "config.toml").exists() else ""
if os.environ.get("FAKE_IGNORE_CONFIG"):
    config = ""
file_store = 'cli_auth_credentials_store = "file"' in config
auth = home / "auth.json"
if args[:2] == ["login", "--with-api-key"]:
    assert file_store, "file credential store not configured"
    auth.write_text(json.dumps({"OPENAI_API_KEY": sys.stdin.read().strip()}))
    sys.exit(0)
if args == ["login", "status"]:
    sys.exit(0 if file_store and auth.exists() else 1)
assert args[0] == "exec", args
provider = next(o for o in overrides if o.startswith("model_providers."))
base = re.search(r'base_url="([^"]+)"', provider).group(1)
model = re.search(r'^model = "([^"]+)"', config, re.M)
sessions = home / "sessions/2026"
sessions.mkdir(parents=True, exist_ok=True)
if args[1] == "resume":
    thread, prompt = args[2], args[3]
    history = [json.loads(l) for l in (sessions / f"rollout-{thread}.jsonl").read_text().splitlines()]
    if os.environ.get("FAKE_NEW_THREAD"):
        thread = str(uuid.uuid4())
else:
    thread, prompt, history = str(uuid.uuid4()), args[1], []
history.append({"role": "user", "content": prompt})
headers = {"Content-Type": "application/json"}
if "requires_openai_auth=true" in provider and auth.exists():
    headers["Authorization"] = "Bearer " + json.loads(auth.read_text())["OPENAI_API_KEY"]
body = {"model": model.group(1) if model else "default-model", "input": history}
request = urllib.request.Request(base + "/responses", json.dumps(body).encode(), headers)
with urllib.request.urlopen(request, timeout=30) as response:
    stream = response.read().decode()
item = next(
    e["item"] for e in (json.loads(l[6:]) for l in stream.splitlines() if l.startswith("data: "))
    if e["type"] == "response.output_item.done"
)
text = item["content"][0]["text"]
history.append({"role": "assistant", "content": text})
(sessions / f"rollout-{thread}.jsonl").write_text("".join(json.dumps(h) + "\n" for h in history))
print(json.dumps({"type": "thread.started", "thread_id": thread}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
'''


def loopback_available():
    try:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
        return True
    except PermissionError:
        return False


@unittest.skipUnless(shutil.which("node"), "node is required")
class RuntimeUpgradeGuardTests(unittest.TestCase):
    """Guards that fail before any loopback fixture is started."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.state = self.root / "upgrade"
        self.state.mkdir()
        self.package = self.root / "prefix/lib/node_modules/codex-android"
        (self.package / "bin").mkdir(parents=True)
        launcher = self.package / "bin/codex.js"
        launcher.write_text(f"#!{sys.executable}\n{FAKE_CODEX}")
        launcher.chmod(0o755)
        (self.root / "prefix/bin").mkdir()
        (self.root / "prefix/bin/codex").symlink_to(launcher)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            key: value for key, value in os.environ.items() if key != "CODEX_HOME"
        }
        self.env.update(
            HOME=str(self.home),
            PATH=f"{self.root / 'prefix/bin'}{os.pathsep}{os.environ['PATH']}",
            CODEX_ANDROID_PACKAGE_ROOT=str(self.package),
        )

    def install(self, version):
        (self.package / "package.json").write_text(
            json.dumps({"name": "codex-android", "version": version})
        )

    def fixture(self, mode, version, **env):
        return subprocess.run(
            ["node", str(FIXTURE), mode, str(self.state), version],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def test_explicit_codex_home_is_rejected(self):
        self.install(OLD)
        result = self.fixture("seed", OLD, CODEX_HOME=str(self.root / "other"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("default Codex home", result.stderr)

    def test_stale_command_on_path_is_rejected(self):
        self.install(OLD)
        stale = self.root / "stale"
        stale.mkdir()
        (stale / "codex").write_text("#!/bin/sh\nexit 0\n")
        (stale / "codex").chmod(0o755)
        result = self.fixture(
            "seed", OLD, PATH=f"{stale}{os.pathsep}{self.env['PATH']}"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not the installed package under test", result.stderr)
        self.assertFalse((self.home / ".codex-android").exists())

    def test_relative_state_directory_is_rejected(self):
        self.install(OLD)
        result = subprocess.run(
            ["node", str(FIXTURE), "seed", "relative", OLD],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absolute state directory", result.stderr)


@unittest.skipUnless(loopback_available(), "loopback binding is not permitted here")
class RuntimeUpgradeFixtureTests(RuntimeUpgradeGuardTests):
    """Seed with the baseline, upgrade in place, verify with the candidate."""

    def seed(self):
        self.install(OLD)
        result = self.fixture("seed", OLD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"PASS: baseline codex-android@{OLD} seeded", result.stdout)
        codex_home = self.home / ".codex-android"
        self.assertIn(
            "sk-android-upgrade-synthetic",
            (codex_home / "auth.json").read_text(),
        )
        self.assertIn("codex-android-upgrade-sentinel", (codex_home / "config.toml").read_text())

    def test_upgrade_loads_setting_credential_and_resumes_session(self):
        self.seed()
        self.install(NEW)
        result = self.fixture("verify", NEW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"PASS: upgrade codex-android@{OLD} -> codex-android@{NEW}", result.stdout
        )

    def test_same_version_is_not_an_upgrade(self):
        self.seed()
        result = self.fixture("verify", OLD)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("two distinct versions", result.stderr)

    def test_installed_package_must_be_the_candidate(self):
        self.seed()
        result = self.fixture("verify", NEW)  # package.json still reports OLD
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installed package version mismatch", result.stderr)

    def test_lost_credential_fails(self):
        self.seed()
        self.install(NEW)
        (self.home / ".codex-android/auth.json").unlink()
        result = self.fixture("verify", NEW)
        self.assertNotEqual(result.returncode, 0)

    def test_ignored_setting_fails(self):
        self.seed()
        self.install(NEW)
        result = self.fixture("verify", NEW, FAKE_IGNORE_CONFIG="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("candidate did not load the seeded credential", result.stderr)

    def test_resume_into_a_new_session_fails(self):
        self.seed()
        self.install(NEW)
        result = self.fixture("verify", NEW, FAKE_NEW_THREAD="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("resume created a different session", result.stderr)

    def test_reseeding_an_existing_home_is_rejected(self):
        self.seed()
        (self.state / "upgrade-state.json").unlink()
        result = self.fixture("seed", OLD)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("baseline home is not fresh", result.stderr)


if __name__ == "__main__":
    unittest.main()
