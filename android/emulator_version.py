"""Resolve a test version once, then keep the entire emulator run pinned to it."""

import json
import re
import subprocess

from emulator_registry import read_manifest

RELEASE_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)-android\.(\d+)")
LATEST_URL = "https://registry.npmjs.org/codex-android/latest"


def release_order(version):
    """Sortable key for an exact Android release version."""
    match = isinstance(version, str) and RELEASE_VERSION.fullmatch(version)
    if not match:
        raise ValueError("Expected an exact Android release version")
    return tuple(int(part) for part in match.groups())


def resolve_latest():
    """Return npm's current `latest` release metadata; never downloads a package."""
    # Use the host's normal HTTPS trust store. Some macOS Python installations
    # have no CA bundle, and this metadata is required for release acceptance.
    body = subprocess.check_output(
        [
            "curl", "--disable", "--fail", "--silent", "--show-error",
            "--max-time", "30", "--max-filesize", "1048576", LATEST_URL,
        ],
        timeout=35,
    )
    if len(body) > 1024 * 1024:
        raise ValueError("Registry metadata exceeded the size limit")
    metadata = json.loads(body)
    if metadata.get("name") != "codex-android":
        raise ValueError("Registry returned a different package")
    version = metadata.get("version")
    release_order(version)
    dist = metadata.get("dist") if isinstance(metadata.get("dist"), dict) else {}
    return {"version": version, "integrity": dist.get("integrity"), "source": LATEST_URL}


def resolve_version(version=None, archive=None):
    if archive:
        detected = read_manifest(archive).get("version")
        if version and version != detected:
            raise ValueError("Candidate version does not match the requested version")
        version = detected
    elif version is None:
        version = resolve_latest()["version"]
    release_order(version)
    return version


def check_upgrade_baseline(baseline, candidate):
    """A real upgrade needs an exact, distinct, older published baseline."""
    if release_order(baseline) >= release_order(candidate):
        raise ValueError(
            f"Upgrade baseline {baseline} must be older than candidate {candidate}"
        )
    return baseline
