"""Offline tests for the Termux clipboard regression; a fake ADB device, no external calls."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import clipboard_e2e  # noqa: E402
import emulator_support  # noqa: E402

SCRIPT = Path(__file__).with_name("clipboard_e2e.py")
VERSION = "0.175.0-android.2"
TERMUX = clipboard_e2e.TERMUX


def dumpsys(package, certificate):
    return (
        f"Packages:\n  Package [{package}] (1a2b):\n    versionName=0.118.3\n"
        f"    signatures=PackageSignatures{{9d5d version:3, signatures:[{certificate}], past signatures:[]}}\n"
    )


class FakeDevice:
    """Simulates the AVD, the Termux terminal, the codex TUI and the Android clipboard."""

    def __init__(self):
        self.avd = "Codex_Android_Test_API37"
        self.sdk = "37"
        self.packages = {"com.termux", "com.termux.api"}
        self.certificates = {"com.termux": "abc123", "com.termux.api": "abc123"}
        self.executables = {
            f"{TERMUX}/usr/bin/{name}"
            for name in ["bash", "node", "termux-clipboard-set", "termux-clipboard-get"]
        }
        self.files = {
            clipboard_e2e.PACKAGE_JSON: json.dumps({"name": "codex-android", "version": VERSION})
        }
        self.pushed = {}
        self.calls = []
        self.typed = ""
        self.clipboard = "stale clipboard from an earlier run"
        self.remote = None
        self.state = "shell"  # shell | tui | picker:<command> | suspended | capture:<label>
        self.capture = ""
        self.copy_fails = False
        self.export_fails = False
        self.copy_extra = ""
        self.extra_request = False

    def __call__(self, adb, serial, *args, timeout=60, check=True):
        self.calls.append(list(args))
        code, out = self.handle(list(args))
        if check and code:
            raise subprocess.CalledProcessError(code, args, out, "fake failure")
        return subprocess.CompletedProcess(args, code, out, "")

    def replies(self):
        return json.loads(self.files[f"{self.remote}/replies.json"])["replies"]

    def record(self, prompt):
        path = f"{self.remote}/requests.jsonl"
        index = self.files.get(path, "").count("\n")
        history = [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}]
        if index:
            history.insert(0, {"role": "assistant", "content": [{"text": self.replies()[0]}]})
        line = json.dumps({"input": history, "authorization": False}) + "\n"
        self.files[path] = self.files.get(path, "") + line * (2 if self.extra_request else 1)

    def line(self, text):
        if self.state.startswith("capture:"):
            self.capture += "\r"
            return
        if self.state == "shell" or self.state == "suspended":
            if text.endswith("/ready.sh"):
                self.remote = text.split()[1].rsplit("/", 1)[0]
                self.files[f"{self.remote}/ready.txt"] = "READY\n"
            elif self.state == "shell" and text == f"bash {self.remote}/start.sh":
                self.files[f"{self.remote}/fixture.pid"] = "4242\n"
                self.files[f"{self.remote}/fixture.log"] = "fixture ok\n"
                self.state = "tui"
            elif self.state == "suspended" and text.startswith(f"bash {self.remote}/paste.sh "):
                self.state = "capture:" + text.split()[-1]
                self.capture = ""
            elif self.state == "suspended" and text == "fg":
                self.state = "tui"
            return
        if self.state == "tui":
            if text in ("/copy", "/export"):
                self.state = "picker:" + text
            elif text == "/quit":
                self.state = "shell"
            elif text:
                self.record(text)
            return
        if self.state.startswith("picker:") and text == "":
            command = self.state.split(":", 1)[1]
            prompts = [
                json.loads(line)["input"][-1]["content"][0]["text"]
                for line in self.files[f"{self.remote}/requests.jsonl"].splitlines()
            ]
            if command == "/copy" and not self.copy_fails:
                self.clipboard = self.replies()[1] + self.copy_extra
            elif command == "/export" and not self.export_fails:
                replies = self.replies()
                self.clipboard = "\n\n".join(
                    [f"## User\n\n{prompts[0]}", f"## Codex\n\n{replies[0]}",
                     f"## User\n\n{prompts[1]}", f"## Codex\n\n{replies[1]}"]
                )
            self.state = "tui"

    def handle(self, args):
        joined = " ".join(args)
        if args == ["get-state"]:
            return 0, "device\n"
        if args == ["emu", "avd", "name"]:
            return 0, f"{self.avd}\nOK\n"
        if args[:1] == ["push"]:
            self.pushed[args[2]] = Path(args[1]).read_text()
            return 0, ""
        if args[:1] == ["logcat"]:
            return 0, ""
        if args[0] != "shell":
            return 0, ""
        command = args[1:]
        if command == ["getprop", "ro.build.version.sdk"]:
            return 0, self.sdk + "\n"
        if command == ["getprop", "sys.boot_completed"]:
            return 0, "1\n"
        if command[:3] == ["pm", "list", "packages"]:
            return 0, "".join(f"package:{name}\n" for name in sorted(self.packages))
        if command[:2] == ["dumpsys", "package"]:
            return 0, dumpsys(command[2], self.certificates[command[2]])
        if command[:2] == ["dumpsys", "window"]:
            return 0, "  mCurrentFocus=Window{1 u0 com.termux/com.termux.app.TermuxActivity}\n"
        if command[:2] == ["input", "text"]:
            self.typed += command[2].replace("%s", " ")
            return 0, ""
        if command == ["input", "keyevent", "66"]:
            text, self.typed = self.typed, ""
            self.line(text)
            return 0, ""
        if command[:2] == ["input", "keycombination"]:
            combination = tuple(command[2:])
            if combination == clipboard_e2e.CTRL_Z and self.state == "tui":
                self.state = "suspended"
            elif combination == clipboard_e2e.TERMUX_PASTE and self.state.startswith("capture:"):
                self.capture += self.clipboard.replace("\n", "\r")
            elif combination == clipboard_e2e.CTRL_D and self.state.startswith("capture:"):
                label = self.state.split(":", 1)[1]
                self.files[f"{self.remote}/paste-{label}.txt"] = self.capture.replace("\r", "\n")
                self.files[f"{self.remote}/paste-{label}.done"] = "done\n"
                self.state = "suspended"
            return 0, ""
        if command[:2] == ["run-as", "com.termux"]:
            return self.termux(command[2:])
        return 0, ""

    def termux(self, command):
        if command[:2] == ["test", "-x"]:
            path = command[2]
            if path.startswith("files/"):  # relative to the Termux data directory
                path = f"{TERMUX.rsplit('/', 1)[0]}/{path}"
            return (0 if path in self.executables else 1), ""
        if command[0] == "cat":
            return (0, self.files[command[1]]) if command[1] in self.files else (1, "")
        if command[0] == "cp":
            self.files[command[2]] = self.pushed[command[1]]
            return 0, ""
        if command[:2] == ["rm", "-rf"]:
            self.files = {k: v for k, v in self.files.items() if not k.startswith(command[2])}
        return 0, ""

    def inputs(self):
        return [call for call in self.calls if call[:2] in (["shell", "input"],)]


class ClipboardRunTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.scratch)
        self.device = FakeDevice()
        self.shots = []
        for target, value in [
            (emulator_support, "run"),
        ]:
            patcher = mock.patch.object(target, value, self.device)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in [
            mock.patch("time.sleep"),
            mock.patch.object(clipboard_e2e, "screenshot_bytes", self.screenshot),
            mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")),
            mock.patch("socket.socket", side_effect=AssertionError("network")),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.args = argparse.Namespace(
            version=VERSION,
            serial="emulator-5580",
            reports=self.scratch,
            startup_wait=1,
            render_wait=1,
            clipboard_wait=1,
            timeout=1,
        )

    def screenshot(self, adb, serial):
        self.shots.append(self.device.state)
        return b"\x89PNG\r\n\x1a\nfake"

    def execute(self):
        with mock.patch("sys.stdout") as stdout:
            code = clipboard_e2e.execute(self.args, Path("/fake/adb"))
        self.output = "".join(call.args[0] for call in stdout.write.call_args_list)
        return code

    def run_dir(self):
        (directory,) = self.scratch.iterdir()
        return directory

    def assert_cleaned_up(self):
        remote = self.device.remote
        self.assertFalse(any(path.startswith(remote) for path in self.device.files))
        self.assertIn(["shell", "run-as", "com.termux", "kill", "4242"], self.device.calls)
        self.assertIn(["shell", "am", "force-stop", "com.termux"], self.device.calls)

    def test_both_payloads_pasted_and_distinct(self):
        self.assertEqual(self.execute(), 0, self.output)
        directory = self.run_dir()
        copy = (directory / "paste-copy.txt").read_text()
        export = (directory / "paste-export.txt").read_text()
        self.assertIn("CLIP_TWO_", copy)
        self.assertNotIn("CLIP_ONE_", copy)
        self.assertIn("CLIP_ONE_", export)
        self.assertIn("CLIP_TWO_", export)
        self.assertNotEqual(copy, export)
        self.assertIn("PASS: /copy whole reply", (directory / "summary.txt").read_text())
        for name in ["turn1-narrow-heading-table.png", "turn2-narrow-heading-table.png"]:
            self.assertTrue((directory / name).read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(len((directory / "requests.jsonl").read_text().splitlines()), 2)
        # Actual Android paste through Termux, with the TUI suspended both times.
        pastes = [c for c in self.device.calls if c[3:] == list(clipboard_e2e.TERMUX_PASTE)]
        self.assertEqual(len(pastes), 2)
        self.assert_cleaned_up()

    def test_isolated_home_and_local_fixture_scripts(self):
        self.assertEqual(self.execute(), 0, self.output)
        start = next(v for k, v in self.device.pushed.items() if k.endswith("start.sh"))
        self.assertIn('export HOME="$dir/home" CODEX_HOME="$dir/codex-home"', start)
        self.assertIn('base_url = "http://127.0.0.1:$port/v1"', start)
        self.assertIn("requires_openai_auth = false", start)
        self.assertNotIn("login", start)
        fixture = next(v for k, v in self.device.pushed.items() if k.endswith("fixture.cjs"))
        self.assertIn('server.listen(0, "127.0.0.1"', fixture)
        self.assertNotRegex(fixture, r"https?://")

    def test_copy_failure_leaves_stale_clipboard(self):
        self.device.copy_fails = True
        self.assertEqual(self.execute(), 1)
        self.assertIn("/copy paste is not the whole latest reply", self.output)
        self.assert_cleaned_up()

    def test_copy_with_extra_content_fails(self):
        self.device.copy_extra = "\nunexpected trailer"
        self.assertEqual(self.execute(), 1)
        self.assertIn("/copy paste is not the whole latest reply", self.output)

    def test_export_failure_keeps_copy_payload(self):
        self.device.export_fails = True
        self.assertEqual(self.execute(), 1)
        self.assertIn("identical to /copy", self.output)
        self.assertIn("missing transcript content", self.output)

    def test_unexpected_extra_model_request_fails(self):
        self.device.extra_request = True
        self.assertEqual(self.execute(), 1)
        self.assertIn("model requests, expected 2", self.output)

    def test_tui_that_never_reaches_fixture_times_out_and_cleans_up(self):
        original = self.device.record
        self.device.record = lambda prompt: None
        with self.assertRaisesRegex(ValueError, "did not receive turn 1"):
            self.execute()
        self.device.record = original
        self.assert_cleaned_up()

    def test_other_avd_is_refused_before_any_mutation(self):
        self.device.avd = "Pixel_API_37"
        with self.assertRaisesRegex(ValueError, "Codex_Android_Test_API37"):
            self.execute()
        self.assertEqual(self.device.calls, [["get-state"], ["emu", "avd", "name"]])

    def test_dedicated_api34_avd_is_refused(self):
        self.device.avd = "Codex_Android_Test_API34"
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(len(self.device.calls), 2)

    def test_wrong_api_level_is_refused(self):
        self.device.sdk = "34"
        with self.assertRaisesRegex(ValueError, "API 37 required"):
            self.execute()
        self.assertFalse(self.device.inputs())

    def assert_prerequisite_failure(self, expected):
        self.assertEqual(self.execute(), 1)
        report = (self.run_dir() / "prerequisites.txt").read_text()
        self.assertIn(expected, report)
        self.assertFalse(self.device.inputs())
        self.assertFalse(self.device.pushed)
        return report

    def test_missing_termux_api_app_reported(self):
        self.device.packages.discard("com.termux.api")
        report = self.assert_prerequisite_failure("MISSING: Termux:API app")
        self.assertIn("OK: Termux app", report)

    def test_mismatched_termux_api_signature_reported(self):
        self.device.certificates["com.termux.api"] = "fff999"
        self.assert_prerequisite_failure("signed differently")

    def test_missing_termux_api_tools_reported(self):
        self.device.executables.discard(f"{TERMUX}/usr/bin/termux-clipboard-set")
        self.assert_prerequisite_failure("MISSING: termux-clipboard-set: missing; run `pkg install termux-api`")

    def test_wrong_installed_candidate_reported(self):
        self.device.files[clipboard_e2e.PACKAGE_JSON] = json.dumps({"version": "0.1.0-android.1"})
        self.assert_prerequisite_failure("found 0.1.0-android.1")

    def test_missing_termux_reports_every_prerequisite(self):
        self.device.packages.clear()
        report = self.assert_prerequisite_failure("MISSING: Termux app")
        self.assertIn("MISSING: Termux:API app", report)


class VerifyTests(unittest.TestCase):
    nonce = "0123456789ab"

    def requests(self):
        prompts, replies = clipboard_e2e.fixture(self.nonce)
        return [
            {"input": [{"text": prompts[0]}], "authorization": False},
            {"input": [{"text": replies[0]}, {"text": prompts[1]}], "authorization": False},
        ]

    def test_export_requires_complete_ordered_replies(self):
        prompts, replies = clipboard_e2e.fixture(self.nonce)
        for text in (self.export().replace("bullet one", "missing"),
                     "\n".join([prompts[1], replies[1], prompts[0], replies[0]])):
            errors = clipboard_e2e.verify(replies[1], text, self.requests(), self.nonce)
            self.assertIn("/export omitted or reordered chat content", errors)

    def export(self):
        prompts, replies = clipboard_e2e.fixture(self.nonce)
        return "\n".join([prompts[0], replies[0], prompts[1], replies[1]])

    def test_terminal_paste_artifacts_are_normalized(self):
        _, replies = clipboard_e2e.fixture(self.nonce)
        pasted = "\x1b[200~" + replies[1].replace("\n", "\r") + "\x1b[201~\r\n"
        self.assertEqual(clipboard_e2e.verify(pasted, self.export(), self.requests(), self.nonce), [])

    def test_stale_run_contents_fail(self):
        _, old = clipboard_e2e.fixture("ffffffffffff")
        failures = clipboard_e2e.verify(old[1], self.export(), self.requests(), self.nonce)
        self.assertTrue(any("not the whole latest reply" in f for f in failures))

    def test_empty_payloads_fail(self):
        failures = clipboard_e2e.verify("", "", self.requests(), self.nonce)
        self.assertIn("/copy paste is empty; the Termux:API copy or paste failed", failures)
        self.assertIn("/export paste is empty; the Termux:API copy or paste failed", failures)

    def test_credentials_in_requests_fail(self):
        requests = self.requests()
        requests[0]["authorization"] = True
        _, replies = clipboard_e2e.fixture(self.nonce)
        failures = clipboard_e2e.verify(replies[1], self.export(), requests, self.nonce)
        self.assertIn("a fixture request carried credentials; no login is allowed", failures)

    def test_signature_parsing_is_scoped_to_package(self):
        text = dumpsys("com.termux", "aaa") + dumpsys("com.termux.api", "bbb")
        self.assertEqual(clipboard_e2e.signatures(text, "com.termux"), {"aaa"})
        self.assertEqual(clipboard_e2e.signatures(text, "com.termux.api"), {"bbb"})
        self.assertIsNone(clipboard_e2e.signatures("nothing", "com.termux"))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_fixture_script_is_valid_javascript(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "fixture.cjs"
            script.write_text(clipboard_e2e.FIXTURE_JS)
            result = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("bash"), "bash not installed")
    def test_generated_shell_scripts_parse(self):
        for script in [clipboard_e2e.start_script("/x"), clipboard_e2e.paste_script("/x")]:
            result = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


class CliGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "platform-tools").mkdir()
        self.log = self.root / "calls"
        adb = self.root / "platform-tools/adb"
        adb.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            'with open(os.environ["EMU_CALLS"], "a") as out: out.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'print(os.environ.get("EMU_NAME", "Pixel_API_37"))\n'
        )
        adb.chmod(0o755)
        self.env = dict(os.environ, EMU_CALLS=str(self.log), HOME=str(self.root))

    def invoke(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args, "--sdk", str(self.root), "--reports", str(self.root / "reports")],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_physical_phone_rejected_without_adb_calls(self):
        result = self.invoke(VERSION, "--serial", "phone123")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_odd_emulator_port_rejected_without_adb_calls(self):
        result = self.invoke(VERSION, "--serial", "emulator-5581")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_invalid_version_rejected_without_adb_calls(self):
        result = self.invoke("latest;reboot")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_other_avd_rejected_through_cli(self):
        result = self.invoke(VERSION)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing to modify any AVD except Codex_Android_Test_API37", result.stdout)
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["-s emulator-5580 get-state", "-s emulator-5580 emu avd name"],
        )


if __name__ == "__main__":
    unittest.main()
