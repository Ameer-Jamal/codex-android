# Android maintenance

## Assessment before implementation

The input was an unzipped source archive without `.git`, commit history, or remotes.
All 8,926 source paths were inventoried and compared byte-for-byte with the
matching OpenAI `rust-v0.160.0` archive: 353 modified paths, 340 fork-only paths,
and one missing upstream path. The exact original path classification is retained
in `source-audit.json`; it records historical names, not active modules.

The upstream architecture includes the Rust CLI, core, TUI, app-server, state,
execution and sandboxing crates, MCP, authentication, PTY utilities, SDKs, Bazel,
and maintenance tooling. Standard goals and remote-control protocols are upstream
features, not evidence of VL ownership. They remain compatible with the baseline.
Normal upstream image support is preserved.

Android infrastructure includes the NDK ARM64 target, bundled C++ runtime,
checksum-pinned V8 archives and sandbox verification, short private socket paths,
Termux browser launching and clipboard handling, local MCP environment forwarding,
unsupported-lock handling, process start ticks, and approval-aware execution on
platforms without a desktop sandbox backend. Several of these adaptations were
already byte-identical to upstream, including PTY and TLS implementation files.

Removed fork infrastructure includes Vivling UI/runtime/assets, `vivling-core`,
`vivling-memory-agent`, `vendor/msa-core` and its index/embedding dependencies,
`fork-gate`, `/vivling`, `/vl`, `/loop`, `manage_loops`, VL SQLite migrations,
fleet identity channels and protocol extensions, VL release gates, macOS install
builds, multi-platform VL npm bootstrap logic, and VL release documentation.
Unrelated fork changes were restored directly from the same upstream release.
The missing upstream login identity module was restored. The unzipped input marked
most source files executable; executable bits were normalized to the matching
upstream archive so a later Git import does not create thousands of mode changes.

Risky mixed areas were the state runtime (VL migrations plus Android WAL fallback),
TUI orchestration (companions plus normal execution), app-server identity (fleet
experiments plus Android paths), and release launchers (remote daemon bootstrap
plus Termux runtime selection). No Android build or execution dependency on the
removed companion/index crates was found. Mechanical deletion/restoration is
necessarily larger than the usual change-size guidance; it is split conceptually
into upstream restoration and the remaining Android compatibility layer.

## Remaining delta

The existing 8 KiB model-message limits are retained independently of VL. Remote
and cached catalogs reject oversized entries; persistent instruction rendering
and Guardian policy consumption validate again. Upstream response-body-limit
tests remain complete (the fork had replaced one with an empty test). These
protections should be proposed upstream separately from Android compatibility.

- `android/build.sh`, `package.py`: one host-aware NDK build path and one local npm
  artifact, without registry publication or remote installers.
- `codex-cli/`: Android-only launcher/package metadata and Termux shebang repair.
- `codex-rs/.cargo/config.toml`, `core/Cargo.toml`: target-scoped Android linker
  flags and vendored OpenSSL. Compiler environment variables live in the build
  script rather than affecting every developer build.
- `scripts/fetch_rusty_v8_android.py`, `check_v8_sandbox.py`, bindgen patcher,
  `third_party/v8/android-artifacts.toml`: existing Android V8 supply chain.
  Historical upstream-fork URLs are retained only where they identify the pinned
  binary source. Changing their branding would break artifact resolution.
- `core/src/tools/{sandboxing,orchestrator}.rs`: retained approval-aware Android
  compatibility, with its existing regression coverage and deny-read guard.
- `arg0`, `message-history`, `rollout`, `execpolicy`, and app-server transport:
  retained unsupported advisory-lock handling. Rollout thread-writer coordination
  takes flock through `codex_keyring_store::file_lock` and keeps that fallback only
  for filesystems that reject flock. The installation ID (moved upstream to
  `runtime-agent-instance` in 0.170.0) always takes real shared/exclusive locks.
- `state/src/sqlite.rs`: Android WAL fallback isolated in the common SQLite pool
  opener, with full synchronization for rollback journals; normal migrations and schema stay upstream. This also covers logs,
  memories, history, and queue pools rather than duplicating their migration logic.
- `app-server-daemon`: Android runs the current installed executable, skips desktop
  installation/update staging, and reads `/proc/<pid>/stat` through `pid_android.rs`.
- `uds`: standard desktop directory names; a shorter fixed Android directory
  preserves ownership/mode checks and full-length hashed socket names.
- `rmcp-client`: only local Termux children inherit the existing compatibility
  environment allowlist; remote executors keep their own environment policy.
- `login`: `termux-open-url` on Android. TUI upstream update checks stop on Android.

Copyright and third-party notices remain. Crate names, CLI APIs, protocol shapes,
and upstream schemas retain upstream identity. Dependencies return to upstream
pins; libc remains required by the retained lock checks. No new Rust dependency
was introduced. The public npm package is `codex-android`, maintained with the public
`Ameer-Jamal/codex-android` repository. The workspace source package contains no
compiled runtime; publish only the complete tarball produced by the packager. Upstream publication and owner-specific issue automation
workflows were removed; reusable upstream build/test workflows remain.

## Synchronizing upstream

Record and verify the upstream release/commit in `upstream.json`. On the next
update, compare against that exact release first, then port the small retained
Android delta. Do not reapply the old entire VL fork diff. Keep generated app-server
and config schemas upstream unless a deliberate API change is required.

Prefer upstream replacements for advisory locking, configurable daemon socket
roots, SQLite journal policy, Android process identity, and browser integration.
Once upstream ships sandbox-enabled Android V8 artifacts, replace the fork mirrors
and retire the Android-specific V8 producer. Do not remove sandbox verification
as a workaround for unavailable artifacts.

Use a new Codex home: VL SQLite history and fleet-specific rollouts are not a
supported migration input. Source cleanup does not delete any user data.

The input archive had no Git history. The repository was initialized against the
verified upstream commit in `upstream.json`, preserving the working files and
upstream ancestry. `upstream` points to OpenAI Codex; `origin` points to
`Ameer-Jamal/codex-android`. The suggested `original/codex-vl` and
`YOUR_USERNAME/codex-android` URLs were placeholders and were not used.

## Publishing

Use GitHub Actions for native builds and registry uploads so large transfers do
not consume a maintainer's home connection. The Android ARM64 workflow builds,
checks, and stores the runtime package. After that run succeeds, dispatch
`android-publish.yml` on the same main commit with its `build_run_id`. The staging
workflow verifies the build's repository, workflow, commit, and success, checks
the package metadata, README, licenses, and checksum, then publishes it on npm after exact-artifact emulator acceptance.

Configure npm trusted publishing for `Ameer-Jamal/codex-android`, workflow
`android-publish.yml`, with direct `npm publish` allowed. Keep the package setting
requiring 2FA and disallowing bypass tokens. GitHub OIDC supplies short-lived
credentials; no npm secret or per-release browser approval is needed.

The publication workflow verifies the exact successful main build, package files
and checksum, then requires a successful `android/emulator-api37` commit status
whose full SHA-256 matches the artifact. It publishes to npm, verifies the
public registry tarball in the cloud, and creates a GitHub prerelease with the
identical package and checksum. A failed registry mirror can be retried with the
separate asset workflow without republishing npm. Every release needs a new version.

Two release gates fail closed before the npm OIDC upload; both are implemented
in `android/release_gates.py` and covered by `android/test_release_gates.py`:

1. **Scoped native checks.** An independent `native-gate` job, with only
   `contents: read` and `actions: read`, must pass before the `publish` job (the
   only job that can request an `id-token`) starts. It requires the newest
   `android-native-checks.yml` run for this repository's `main` branch at exactly
   `GITHUB_SHA` (push or dispatch, never a pull-request or merge-ref run, never
   another commit) to have succeeded, including its `scoped-native` job. A
   missing, failed, cancelled, in-progress or wrong-source run blocks
   publication; wait for the main push run or dispatch it on main.
2. **Fresh-install and real-upgrade emulator acceptance.** Immediately before
   `npm publish`, the `android/emulator-api37` status must read
   `Emulator passed; SHA256 <full digest>; upgrade from <baseline>`, where the
   digest is this artifact's and the baseline is npm's **current** `latest`
   and older than the candidate. If `latest` moved after the emulator run, or
   the status predates the upgrade test, publication fails; rerun
   `bash android/release.sh test BUILD_RUN_ID` and dispatch again. The gate
   reads only registry metadata; it downloads no package.

Local builds remain available with `bash android/build.sh`; publish only the
complete generated tarball, never the source-only `codex-cli/` directory.
Use staged publishing for local uploads if necessary, as direct approval can
expire during a slow transfer. Future releases must use a new package version.

After approval, create a GitHub prerelease for that version until device acceptance
is complete. Mirror the exact public registry package and checksum to the release.
For slow upload connections, create the GitHub prerelease first, then manually
dispatch `android-release-assets.yml` with the published npm version and the
verified cloud build's SHA-256. It downloads the public registry package, verifies the
supplied checksum, and attaches that identical package and checksum to the
existing release. It never publishes to npm or receives npm credentials.
Desktop regression workflows remain available for manual upstream audits;
Android builds and the retained dependency-security check run automatically.

## Android interactive server default

Starting with `0.160.0-android.4`, the npm launcher passes upstream's
`--no-daemon` by default. A physical Termux user confirmed embedded sessions work
but reported repeat failures attaching to a shared daemon socket. The underlying
daemon/socket recovery issue is not resolved; this default avoids that dependency
for normal interactive sessions, resume and fork without changing security
approvals. Explicit `--no-daemon` is not duplicated, and arguments after `--` stay
prompt text. Native Codex code and protocols remain unchanged.

For maintainer testing of shared-server commands or explicit remote endpoints,
`CODEX_ANDROID_USE_DAEMON=1 codex ...` leaves native arguments unchanged. This is
an experimental opt-in, not a supported Android daemon workflow. Stop live daemons
before resetting their settings directories.

## Release control without AI

No AI scheduler is needed. GitHub starts Android CI on every main-branch push.
Use the Actions page or the small control script below to run release steps.
The script needs Bash, GitHub CLI (`gh auth login`), Node/npm and repository access.
Build, publish and mirror commands transfer only metadata locally. The optional
`test` command downloads the candidate for local emulator acceptance.

```sh
bash android/release.sh status
bash android/release.sh build
bash android/release.sh watch BUILD_RUN_ID
```

Each dispatch prints its GitHub run URL. Copy the numeric run ID from that URL.
For a new package version, test the successful build and start publication:

```sh
bash android/release.sh test BUILD_RUN_ID
bash android/release.sh publish BUILD_RUN_ID
```

The publication workflow finishes npm publication and GitHub assets automatically,
without npm approval prompts. The `stage` command remains a compatibility alias
for `publish`; it no longer stages. Historical staged packages can still be
inspected/approved with the legacy commands. Do not republish an existing version.
The emulator test currently runs on the maintainer Mac; it is not automatically
started by the cloud build. Publication fails closed until its acceptance status
exists for the exact source and artifact. No AI scheduler is needed.

Rust registry/git dependencies, target outputs and pinned V8 artifacts are cached
between Android builds. Keys include Rust toolchain inputs, Cargo lock, NDK/build
configuration and V8 pins; Cargo still validates fingerprints and the locked build
and V8 verification still run. The first cache population remains a cold build.

## Phone release checks

Copy `android/phone-test.sh` to the phone and run it in Termux after installing
the release:

```sh
bash phone-test.sh 0.160.0-android.4
```

The optional version argument checks the npm package revision; native Codex
reports its upstream version separately. The script checks ARM64 Android/Node,
required tools, global package identity, PATH resolution, native startup and CLI
help parsing, automatic private home creation, and basic Termux workspace tools.
It uses a temporary Codex home and removes only its own temporary workspace.
It makes no model requests, reads no existing login files, and never installs or
uninstalls anything. It deliberately stays outside the npm package for now.

Exit status 0 means automatic checks passed; 1 means a check failed. This is not
full device acceptance. Complete the printed interactive checklist for actual
agent shell execution, edits, approvals, login, terminal handling, resume and
Android lifecycle behavior. Check `type codex` in the calling terminal separately
because a child Bash process cannot inspect its parent's aliases. Test both a
clean Termux device/profile (dependency setup) and an existing installation
(upgrade/reinstall preservation). Never delete an active Codex home to test reset.

Upstream updates are manual: the `upstream` Git remote and `upstream.json` record
the source baseline, but do not synchronize it automatically. Dependabot updates
individual dependencies, not the Codex source baseline. Review and port a chosen
upstream release, update its provenance, run Android validation, and publish a new
Android package revision before users receive that update.

## Unattended Android emulator tests

The default is Android 17 / API 37 with the standard ARM64 Google Play image. Android 17's decimal API metadata needs SDK command-line tools **23+**;
older tools can silently create an unusable `android-0` device. Update the tools
and ADB, then install the image using Android Studio's SDK Manager or:

```sh
~/Library/Android/sdk/cmdline-tools/latest/bin/sdkmanager 'cmdline-tools;latest' platform-tools
~/Library/Android/sdk/cmdline-tools/latest/bin/android sdk install 'system-images/android-37.0/google_apis_playstore/arm64-v8a'
```

The separate 16 KB Android 17 image currently fails before Codex installation:
the pinned official Termux APK’s bootstrap second stage exits with code 139.
The default uses the standard image; 16 KB acceptance remains unresolved.

From the repository root, run:

```sh
python3 android/emulator-test.py
```

Without a version argument, the runner resolves npm’s current `latest` once and
pins that exact version for the whole test. With `--package`, it reads the version
from the candidate itself. An explicit version remains available when reproducing
an older release or checking an expected candidate version.

The runner creates/starts the dedicated `Codex_Android_Test_API37` (or API34 with `--api 34`) AVD if needed,
uses 4 GB RAM and a fixed SwiftShader renderer on API 37, resets Termux for a clean installation, downloads a pinned official
ARM64 Termux v0.118.3 APK when absent, verifies its checksum, and waits for bootstrap and a terminal acknowledgement
automatically. Test files use the disposable app’s private storage.
It then installs Node.js/npm, tests the exact release, and writes a pass/fail report
under `~/.codex/codex-android-release/emulator/reports/`. No manual prompt, account
login or live model request is required. npm 12.2.0 is the default; use
`--npm-version 11.20.0` to test that version too.

To test a built candidate **before npm publication**, supply its tarball:

```sh
python3 android/emulator-test.py --package /absolute/path/codex-android-candidate.tgz
```

Use the complete cloud-built artifact, not the source-only `codex-cli/` directory.
The runner verifies the candidate name/version, serves its exact bytes through a
temporary loopback npm registry, and connects the emulator through ADB. This uses
the normal npm registry installation without publishing anything. The registry
and connection are removed afterward. Separate install caches prevent previous
test results from hiding installation problems. Both installs use the ordinary
command without script-permission flags. The suite rejects npm lifecycle hooks
in the installed manifest and invokes the npm-created `codex` command to complete
first-launch setup. Packaged launchers already contain the Termux interpreter path.
Local testing downloads are authorized separately from the release pipeline's
requirement to keep builds and publication transfers on GitHub.

Only the dedicated AVD matching the selected API is accepted. Physical phones and other AVD names are
rejected before installing/resetting packages. Do not store personal work or login
data in the test AVD: **default runs uninstall Termux and erase its app data**.
`--reuse` keeps the test Termux installation for faster runs; it cannot certify
clean dependency setup. The suite checks first launch, PATH/tools, native CLI and
configuration loading, and uninstall/reinstall preservation with a non-secret
sentinel. A deterministic local Responses fixture also exercises native shell execution,
file patching, tool-result round trips, persisted session resume, a transient
response failure without repeating the shell mutation, and the native JavaScript
helper with code mode explicitly enabled for its fixture. Its disposable
project explicitly uses full access; it does not certify sandbox enforcement or
interactive approval prompts. Tests run through the real Termux terminal, not as ADB's shell user.

With `--upgrade-from VERSION` (requires `--package`; the pipeline always passes
it), a real upgrade runs after those fresh-install and reinstall checks, so their
clean setup is unaffected. The exact, older baseline is installed from the
public npm registry into an isolated npm prefix and `HOME` inside the test
directory. `runtime-e2e.cjs seed` then uses the baseline itself to write an
identifiable setting (`model = "codex-android-upgrade-sentinel"` and the file
credential store) in the launcher's default `~/.codex-android`, save a synthetic
API key through native login, and persist a session from a mock-backed turn.
The candidate is installed from the loopback registry over the baseline
**without uninstalling**. The suite checks the installed version, launcher path,
lifecycle hooks and doctor package version; `runtime-e2e.cjs verify` checks that
settings and credential files are unchanged, `login status` succeeds through the
persisted store setting, and resuming the seeded session sends the persisted
model, the synthetic key and the baseline's history to the fixture. The runner
fails unless the report contains the matching
`PASS: real upgrade codex-android@BASELINE -> codex-android@CANDIDATE` line.
Only the loopback fixture receives the synthetic key; no live model request
or real credential is used.

Use `--headless` to run without a window; the pipeline command sets this automatically.
The SDK path can be overridden with `--sdk`; both `emulator` and this Mac's
`emulator-2` directory are supported. Missing SDK tools/system images produce a
clear setup error instead of silently downloading a new SDK. The runner is for
macOS/Unix with Python 3.11+, Android SDK and an ARM64 emulator-capable host.
A supplied `--termux-apk` must be an official debug APK verified by the caller;
the default download is checksum-pinned automatically.

The runner prevents concurrent runs sharing the same emulator serial, saves partial
reports on failure, and stops Termux on completion/timeout. An emulator started by
the runner is shut down afterward unless `--keep-emulator` is passed; an already
running test emulator stays open. Exit 0 means all automatic checks passed; nonzero
means setup or tests failed. Authenticated agent execution, interactive terminal,
upgrades across more than one release, Android/OEM lifecycle and physical-phone
acceptance remain separate checks.

The command can also be a CI job: nonzero exit status fails the job, and the
reports directory can be uploaded as an artifact. For pre-publication checks,
pass the complete artifact downloaded from the exact build being released.
This Mac can run it as a self-hosted GitHub Actions runner without an additional
hosting service. Runner registration is separate setup; it is not installed by
this script. GitHub-hosted ARM64 macOS runners do not support nested virtualization,
so they cannot directly replace this Mac’s accelerated Android emulator.

## Connect local emulator acceptance to GitHub

After the Android ARM64 build succeeds, run:

```sh
bash android/release.sh test
```

Without a run ID, this selects a successful build of **current main**, and fails
clearly if that commit has not finished building. An explicit numeric run ID is
also accepted to reproduce an older build. Package versions always come from
the candidate, so no manual version substitution is needed.

This command uses your existing `gh` login, verifies the run is a successful
Android workflow on this repository's main branch, downloads its candidate and
checks the SHA-256 sidecar. It resolves npm's current `latest` on the Mac
(metadata only), requires it to be an exact release older than the candidate,
and passes it as the upgrade baseline. It runs the clean Android 17 suite plus
the real upgrade without an emulator window and posts
`android/emulator-api37` as pending, success, failure or error on the **built
commit**, visible alongside its pipeline checks. The success description names
the full artifact SHA-256 and the baseline. The exact source, checksum,
candidate version, baseline version, baseline registry integrity and source, and
result are saved with the full local reports under
`~/.codex/codex-android-release/emulator/pipeline-RUN_ID-api37/`. The status links
to the source build; full emulator logs remain on the Mac.

Use `--api 34` for the older compatibility check; use `--no-status` for read-only
GitHub access. The publishing workflow requires a successful Android 17 status
for the exact main commit and verifies that its checksum matches the artifact.
After acceptance, `bash android/release.sh publish BUILD_RUN_ID` publishes using
the configured OIDC trusted publisher and mirrors the verified registry package
on GitHub. `stage` is a compatibility alias for `publish`. A failed emulator
check does not publish anything or alter npm tags.

This pull-based connection needs no continuously listening self-hosted runner,
paid service or AI schedule. Run it manually before releases. Scheduling the same
command with a specific new build ID is possible through macOS launchd; avoid
repeatedly downloading/testing an unchanged build. Your Mac must be awake, have
the SDK image installed and have an authenticated `gh` session.

## Scoped upstream native checks

`android-native-checks.yml` runs its `scoped-native` job on every pull request
targeting `main`, on every `main` push and on manual dispatch. It has no path
filters on purpose: `scoped-native` is a required pull-request context, and a
filtered-out run would never report it. Each main commit gets its own
concurrency group, so a later push does not cancel the run that publication
needs; superseded pull-request runs are still cancelled. Keep the job name
unchanged, because the branch rule and `android/release_gates.py` both use it.

Before scoped MCP tests, rebuild the current fixture rather than reusing an
executable from an older checkout:

```sh
cd codex-rs
cargo build -p codex-rmcp-client --bin test_stdio_server
```

Code-mode tests also need the matching `codex-code-mode-host`; use the verified
[V8 build setup](../third_party/v8/README.md). Run scoped native tests with a real
terminal profile and without a host `NO_COLOR` override. For example, from the
repository root:

```sh
env -u NO_COLOR TERM=xterm-256color COLORTERM=truecolor CARGO_BUILD_JOBS=2 \
  just test -p codex-core -p codex-tui -p codex-cli \
  -p codex-app-server-daemon -p codex-app-server --test-threads 2
```

Keep emulator acceptance separate from Rust compilation to reduce host resource
contention. Native fixture checks and emulator tests use synthetic responses;
they do not require a paid model request.

## Android OS API review on each upstream merge

Compare new upstream code as well as retained fork edits. Inventory new file-lock,
SQLite journal, Unix-socket, process identity, filesystem permission and sandbox
calls; check whether Android executes a real platform implementation. Rust 1.95
standard `File` locking returns Unsupported on Android before any syscall.
Use `codex_keyring_store::file_lock` for new file-lock operations, preserving
shared/exclusive semantics, genuine errors, ownership lifetimes and deadlines.
Do not bypass credential locking when Unsupported is returned.

`python3 android/check_file_locks.py` is a required source-pattern tripwire in
Android CI. Its reviewed exceptions retain existing explicit fallbacks. It is
not type analysis: differently named handles and newly introduced OS APIs still
need review. Extend the inventory deliberately; do not blanket-exempt new files.
The Android 17 acceptance suite must exercise synthetic credential save,
replacement, status and logout through the actual packaged native binary.
Browser/device-code host fixtures supplement this; they do not prove Android
browser interaction. Record physical-phone login separately before claiming it.

## Low-usage releases

Use a clean checkout of the exact merged main commit on the Mac with GitHub CLI access, Python 3.11+, npm and the Android SDK. Run `python3 android/ship.py --sha "$(git rev-parse HEAD)"` to wait for both main workflows and test their package. Add `--publish` only for an explicitly authorized release. The script waits locally without a model and verifies npm latest, the GitHub tag and both asset digests.

Keep the same SHA when resuming. Inspect `~/.codex/codex-android-release/ship/<sha>.json`. Once a dispatch is recorded, the runner only reconciles that publication. If the mirror fails, inspect the original workflow and npm before using the existing mirror recovery procedure. Never delete state to retry an uncertain publication.

The API 37 candidate upgrade test uses the disposable Codex_Android_Test_API37 AVD. It resets Termux there, installs the pinned Termux:API companion and tests a local two-turn response fixture without an account. It checks real pasted text for the latest reply and Markdown conversation, and saves screenshots for visual review. The personal AVD is separate. Screenshots alone do not certify font quality.

GitHub Actions runs the offline runner and clipboard tests through Python unittest discovery. Keep emulator and publication credentials off untrusted PR runners. For long tasks, use a single completion notification and consult only the failed step and its report.
