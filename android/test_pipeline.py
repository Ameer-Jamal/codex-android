"""Candidate provenance and integrity checks before local execution."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "pipeline", Path(__file__).with_name("pipeline-test.py")
)
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)


class PipelineTests(unittest.TestCase):
    def test_untrusted_or_incomplete_builds_are_rejected(self):
        build = {
            "conclusion": "success",
            "head_branch": "main",
            "event": "push",
            "path": ".github/workflows/android.yml",
            "head_sha": "a" * 40,
            "head_repository": {"full_name": pipeline.REPO},
        }
        pipeline.validate_build(build)
        for field, value in [
            ("event", "pull_request"),
            ("head_branch", "feature"),
            ("conclusion", "failure"),
            ("path", "other.yml"),
            ("head_repository", {"full_name": "untrusted/repo"}),
        ]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                pipeline.validate_build(dict(build, **{field: value}))

    def test_default_does_not_fall_back_to_an_older_build(self):
        with (
            patch("sys.argv", ["pipeline-test.py"]),
            patch.object(
                pipeline,
                "gh",
                side_effect=[json.dumps({"sha": "b" * 40}), '{"workflow_runs":[]}'],
            ) as api,
            self.assertRaisesRegex(ValueError, "Current main has no successful"),
        ):
            pipeline.main()
        self.assertEqual(api.call_count, 2)
        self.assertIn("head_sha=" + "b" * 40, api.call_args.args[1])

    def test_tampered_candidate_is_rejected(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "candidate.tgz").write_bytes(b"tampered")
            (root / "candidate.tgz.sha256").write_text("0" * 64)
            with self.assertRaisesRegex(ValueError, "checksum"):
                pipeline.verify_archive(root)

    def test_baseline_must_be_an_older_published_release(self):
        for latest in ["0.172.0-android.1", "0.172.0-android.2"]:
            with (
                self.subTest(latest=latest),
                patch.object(
                    pipeline, "resolve_latest", return_value={"version": latest}
                ),
                self.assertRaisesRegex(ValueError, "older"),
            ):
                pipeline.resolve_baseline("0.172.0-android.1")

    def test_mismatched_harness_cannot_post_acceptance(self):
        from types import SimpleNamespace

        build = {
            "conclusion": "success",
            "head_branch": "main",
            "event": "push",
            "path": ".github/workflows/android.yml",
            "head_sha": "a" * 40,
            "head_repository": {"full_name": pipeline.REPO},
        }
        with (
            patch("sys.argv", ["pipeline-test.py", "123"]),
            patch.object(pipeline, "gh", return_value=json.dumps(build)) as api,
            patch.object(
                pipeline.subprocess,
                "run",
                side_effect=[SimpleNamespace(stdout="b" * 40), SimpleNamespace(stdout="")],
            ),
            self.assertRaisesRegex(ValueError, "clean harness"),
        ):
            pipeline.main()
        api.assert_called_once()

    def test_acceptance_records_and_binds_candidate_digest_and_baseline(self):
        import hashlib
        import io
        import os
        import tarfile
        from types import SimpleNamespace

        version, baseline = "0.172.0-android.1", "0.170.0-android.2"
        with tempfile.TemporaryDirectory() as home:
            package = io.BytesIO()
            manifest = json.dumps({"name": "codex-android", "version": version}).encode()
            with tarfile.open(fileobj=package, mode="w:gz") as archive:
                item = tarfile.TarInfo("package/package.json")
                item.size = len(manifest)
                archive.addfile(item, io.BytesIO(manifest))
            digest = hashlib.sha256(package.getvalue()).hexdigest()
            build = {
                "conclusion": "success",
                "head_branch": "main",
                "event": "push",
                "path": ".github/workflows/android.yml",
                "head_sha": "a" * 40,
                "head_repository": {"full_name": pipeline.REPO},
                "html_url": "https://example.invalid/build",
            }
            statuses = []

            def gh(*args):
                if args[:2] == ("run", "download"):
                    target = Path(args[args.index("--dir") + 1])
                    name = f"codex-android-{version}.tgz"
                    (target / name).write_bytes(package.getvalue())
                    (target / (name + ".sha256")).write_text(f"{digest}  {name}\n")
                    return ""
                if "--method" in args:
                    statuses.append(
                        dict(arg.split("=", 1) for arg in args if "=" in arg)
                    )
                    return ""
                return json.dumps(build)

            commands = []

            def run(command, **kwargs):
                commands.append(command)
                output = "a" * 40 + "\n" if command[:2] == ["git", "rev-parse"] else ""
                return SimpleNamespace(stdout=output, returncode=0)

            with (
                patch.dict(os.environ, {"HOME": home}),
                patch("sys.argv", ["pipeline-test.py", "123"]),
                patch.object(pipeline, "gh", side_effect=gh),
                patch.object(pipeline.subprocess, "run", side_effect=run),
                patch.object(
                    pipeline,
                    "resolve_latest",
                    return_value={
                        "version": baseline,
                        "integrity": "sha512-synthetic",
                        "source": "https://registry.npmjs.org/codex-android/latest",
                    },
                ),
            ):
                self.assertEqual(pipeline.main(), 0)
            emulator = commands[-1]
            self.assertEqual(
                emulator[emulator.index("--upgrade-from") + 1], baseline
            )
            self.assertEqual(
                statuses[-1]["description"],
                f"Emulator passed; SHA256 {digest}; upgrade from {baseline}",
            )
            self.assertEqual(statuses[-1]["context"], "android/emulator-api37")
            record = json.loads(
                (
                    Path(home)
                    / ".codex/codex-android-release/emulator/pipeline-123-api37/result.json"
                ).read_text()
            )
            self.assertEqual(
                {k: record[k] for k in ["source", "sha256", "version", "baseline"]},
                {
                    "source": "a" * 40,
                    "sha256": digest,
                    "version": version,
                    "baseline": baseline,
                },
            )
