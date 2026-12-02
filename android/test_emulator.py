"""Verify emulator runner refuses unrelated devices before installing anything."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("emulator-test.py")


class EmulatorGuardTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        (self.root / "platform-tools").mkdir()
        tools = self.root / "cmdline-tools/latest"
        tools.mkdir(parents=True)
        (tools / "source.properties").write_text("Pkg.Revision=23.0\n")
        self.log = self.root / "calls"
        adb = self.root / "platform-tools/adb"
        adb.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            'with open(os.environ["EMU_CALLS"], "a") as out: out.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'print(os.environ.get("EMU_NAME", "Pixel_API_34"))\n'
        )
        adb.chmod(0o755)
        self.env = dict(os.environ, EMU_CALLS=str(self.log), HOME=str(self.root))

    def invoke(self, *args):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                *args,
                "--sdk",
                str(self.root),
                "--reports",
                str(self.root / "reports"),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_old_sdk_tools_are_rejected_before_android_17_launch(self):
        (self.root / "cmdline-tools/latest/source.properties").write_text(
            "Pkg.Revision=12.0\n"
        )
        result = self.invoke("0.160.0-android.4")
        self.assertEqual(result.returncode, 1)
        self.assertIn("tools 23+", result.stdout)
        self.assertFalse(self.log.exists())

    def test_physical_phone_is_rejected_without_adb_calls(self):
        result = self.invoke("0.160.0-android.4", "--serial", "phone123")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_other_avd_is_rejected_before_mutation(self):
        result = self.invoke("0.160.0-android.4")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["-s emulator-5580 get-state", "-s emulator-5580 emu avd name"],
        )

    def test_dedicated_avd_for_another_api_is_rejected_before_mutation(self):
        self.env["EMU_NAME"] = "Codex_Android_Test_API34"
        result = self.invoke("0.160.0-android.4", "--api", "37")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_invalid_npm_version_is_rejected_without_adb_calls(self):
        result = self.invoke("0.160.0-android.4", "--npm-version", "12;bad")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_invalid_version_is_rejected_without_adb_calls(self):
        result = self.invoke("latest;bad")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def candidate(self, version):
        import io
        import json
        import tarfile

        archive = self.root / f"codex-android-{version}.tgz"
        manifest = json.dumps({"name": "codex-android", "version": version}).encode()
        with tarfile.open(archive, "w:gz") as package:
            item = tarfile.TarInfo("package/package.json")
            item.size = len(manifest)
            package.addfile(item, io.BytesIO(manifest))
        return archive

    def test_upgrade_requires_a_candidate_package_without_adb_calls(self):
        result = self.invoke("0.172.0-android.1", "--upgrade-from", "0.170.0-android.2")
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires the --package", result.stderr)
        self.assertFalse(self.log.exists())

    def test_invalid_upgrade_baseline_is_rejected_without_adb_calls(self):
        archive = self.candidate("0.172.0-android.1")
        for baseline in ["latest", "0.170.0-android.2;bad"]:
            with self.subTest(baseline=baseline):
                result = self.invoke(
                    "--package", str(archive), "--upgrade-from", baseline
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse(self.log.exists())

    def test_upgrade_baseline_must_be_older_than_candidate_without_adb_calls(self):
        archive = self.candidate("0.172.0-android.1")
        for baseline in ["0.172.0-android.1", "0.172.0-android.2"]:
            with self.subTest(baseline=baseline):
                result = self.invoke(
                    "--package", str(archive), "--upgrade-from", baseline
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("must be older", result.stdout)
                self.assertFalse(self.log.exists())

    def test_upgrade_evidence_is_required_from_the_suite_report(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("emulator_driver", SCRIPT)
        driver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(driver)
        old, new = "0.170.0-android.2", "0.172.0-android.1"
        report = (
            f"UPGRADE_BASELINE={old}\nUPGRADE_CANDIDATE={new}\n"
            f"PASS: real upgrade codex-android@{old} -> codex-android@{new} without uninstall\n"
            "\nSUITE_EXIT=0\n"
        )
        self.assertTrue(driver.upgrade_passed(report, old, new))
        self.assertTrue(driver.upgrade_passed("SUITE_EXIT=0\n", None, new))
        self.assertFalse(driver.upgrade_passed("SUITE_EXIT=0\n", old, new))
        self.assertFalse(
            driver.upgrade_passed(report.replace(old, "0.169.0-android.1"), old, new)
        )
        self.assertFalse(
            driver.upgrade_passed(report.replace("SUITE_EXIT=0", "SUITE_EXIT=1"), old, new)
        )


class EmulatorSetupTests(unittest.TestCase):
    def test_diagnostic_timeout_still_stops_owned_emulator(self):
        import importlib.util
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        spec = importlib.util.spec_from_file_location("emulator_driver", SCRIPT)
        driver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(driver)
        process = Mock()
        with tempfile.TemporaryDirectory() as scratch:
            args = SimpleNamespace(
                reports=Path(scratch),
                version="0.160.0-android.4",
                sdk=Path(scratch),
                serial="emulator-5580",
                api=37,
                headless=True,
                reuse=False,
                keep_emulator=False,
            )
            with (
                patch.object(driver, "ensure_emulator", return_value=process),
                patch.object(
                    driver, "run", side_effect=subprocess.TimeoutExpired("adb", 15)
                ),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                driver.execute(args, "adb")
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=30)

    def test_cached_apk_checksum_mismatch_is_rejected_without_download(self):
        from unittest.mock import patch

        from emulator_support import official_termux

        with tempfile.TemporaryDirectory() as scratch:
            cache = Path(scratch)
            (cache / "termux-arm64.apk").write_bytes(b"tampered APK")
            with patch("emulator_support.urllib.request.urlopen") as download:
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    official_termux(cache)
                download.assert_not_called()

    def test_bootstrap_error_stops_before_terminal_dispatch(self):
        from unittest.mock import patch

        from emulator_support import wait_for_termux

        with patch("emulator_support.run") as run:
            run.side_effect = [
                subprocess.CompletedProcess([], 1, ""),
                subprocess.CompletedProcess(
                    [], 0, "Termux:TermuxInstaller: Bootstrap Error: Exit Code: 139"
                ),
            ]
            with self.assertRaisesRegex(ValueError, "before Codex installation"):
                wait_for_termux("adb", "emulator-5580", "/report")
        self.assertEqual(run.call_count, 2)

    def test_bootstrap_waits_for_a_focused_termux_terminal(self):
        from unittest.mock import patch

        from emulator_support import wait_for_termux

        calls = []

        def fake_run(adb, serial, *args, **kwargs):
            calls.append(args)
            if "run-as" in args:
                # First bootstrap check is not ready; the next is ready.
                code = 1 if len(calls) == 1 else 0
                return subprocess.CompletedProcess(args, code, "", "")
            if "dumpsys" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    "mCurrentFocus=Window{123 u0 com.termux/.app.TermuxActivity}",
                    "",
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        with (
            patch("emulator_support.run", side_effect=fake_run),
            patch("emulator_support.time.sleep") as sleep,
        ):
            wait_for_termux("adb", "emulator-5580", "/report")
            sleep.assert_called_once_with(3)
        self.assertEqual(sum("run-as" in call for call in calls), 2)


class TerminalProbeTests(unittest.TestCase):
    def test_retries_probe_when_focused_activity_has_no_ready_shell(self):
        from unittest.mock import patch
        from emulator_support import acknowledge_terminal_probe

        clock = [0]
        attempts = []

        def fake_run(adb, serial, *args, **kwargs):
            ready = len(attempts) >= 2
            return subprocess.CompletedProcess(
                args, 0 if ready else 1, "READY\n" if ready else "", ""
            )

        with (
            patch("emulator_support.run", side_effect=fake_run),
            patch(
                "emulator_support.dispatch",
                side_effect=lambda *args: attempts.append(args),
            ),
            patch("emulator_support.time.monotonic", side_effect=lambda: clock[0]),
            patch(
                "emulator_support.time.sleep",
                side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            ),
        ):
            acknowledge_terminal_probe(
                "adb", "emulator-5580", "/unique-run", timeout=20
            )
        self.assertEqual(len(attempts), 2)
        self.assertTrue(
            all(args[-1] == "bash /unique-run/ready.sh" for args in attempts)
        )

    def test_never_starts_suite_when_probe_does_not_acknowledge(self):
        from unittest.mock import patch
        from emulator_support import acknowledge_terminal_probe

        clock = [0]
        with (
            patch(
                "emulator_support.run",
                return_value=subprocess.CompletedProcess([], 1, "", ""),
            ),
            patch("emulator_support.dispatch") as dispatch,
            patch("emulator_support.time.monotonic", side_effect=lambda: clock[0]),
            patch(
                "emulator_support.time.sleep",
                side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "refusing to start tests"):
                acknowledge_terminal_probe(
                    "adb", "emulator-5580", "/unique-run", timeout=7
                )
        self.assertTrue(
            all(call.args[-1].endswith("/ready.sh") for call in dispatch.call_args_list)
        )


if __name__ == "__main__":
    unittest.main()
