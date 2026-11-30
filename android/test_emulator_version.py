"""Check automatic version resolution without launching or resetting an emulator."""

import json
import unittest
from unittest.mock import patch

from emulator_version import check_upgrade_baseline, resolve_latest, resolve_version


class PublishedVersionTests(unittest.TestCase):
    def test_latest_is_resolved_from_small_registry_metadata(self):
        body = json.dumps(
            {"name": "codex-android", "version": "0.160.0-android.8"}
        ).encode()
        with patch(
            "emulator_version.subprocess.check_output", return_value=body
        ) as request:
            self.assertEqual(resolve_version(), "0.160.0-android.8")
            self.assertEqual(
                request.call_args.args[0][-1],
                "https://registry.npmjs.org/codex-android/latest",
            )
            request.assert_called_once()

    def test_explicit_version_does_not_query_registry(self):
        with patch("emulator_version.subprocess.check_output") as request:
            self.assertEqual(resolve_version("0.160.0-android.4"), "0.160.0-android.4")
            request.assert_not_called()

    def test_wrong_registry_package_is_rejected(self):
        with (
            patch(
                "emulator_version.subprocess.check_output",
                return_value=b'{"name":"other","version":"0.160.0-android.4"}',
            ),
            self.assertRaisesRegex(ValueError, "different package"),
        ):
            resolve_version()

    def test_latest_metadata_records_exact_baseline_and_integrity(self):
        body = json.dumps(
            {
                "name": "codex-android",
                "version": "0.170.0-android.2",
                "dist": {"integrity": "sha512-synthetic"},
            }
        ).encode()
        with patch(
            "emulator_version.subprocess.check_output", return_value=body
        ):
            self.assertEqual(
                resolve_latest(),
                {
                    "version": "0.170.0-android.2",
                    "integrity": "sha512-synthetic",
                    "source": "https://registry.npmjs.org/codex-android/latest",
                },
            )

    def test_non_exact_latest_is_rejected(self):
        body = b'{"name":"codex-android","version":"latest"}'
        with (
            patch(
                "emulator_version.subprocess.check_output",
                return_value=body,
            ),
            self.assertRaisesRegex(ValueError, "exact Android release"),
        ):
            resolve_latest()

    def test_upgrade_baseline_must_be_older_and_distinct(self):
        self.assertEqual(
            check_upgrade_baseline("0.170.0-android.9", "0.172.0-android.1"),
            "0.170.0-android.9",
        )
        # Numeric, not lexical, ordering.
        check_upgrade_baseline("0.172.0-android.9", "0.172.0-android.10")
        for baseline in ["0.172.0-android.1", "0.172.0-android.2", "0.173.0-android.0"]:
            with self.subTest(baseline=baseline), self.assertRaises(ValueError):
                check_upgrade_baseline(baseline, "0.172.0-android.1")


if __name__ == "__main__":
    unittest.main()
