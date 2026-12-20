#!/usr/bin/env bash
# Only invoked by emulator-test.py on the dedicated disposable test AVD.
set -euo pipefail
version=$1
report_dir=$2
registry_args=()
if [[ -n ${4:-} ]]; then
  registry_args=("--registry=$4")
fi
# Keep the visible emulator useful while retaining a complete report.
exec > >(tee "$report_dir/report.txt") 2>&1
finish() {
  local result=$?
  printf '\nSUITE_EXIT=%s\n' "$result"
  printf '%s\n' "$result" >"$report_dir/exit.tmp"
  mv "$report_dir/exit.tmp" "$report_dir/exit.txt"
}
trap finish EXIT
export DEBIAN_FRONTEND=noninteractive
printf 'Android emulator release test: %s\n' "$version"
uname -m
getprop ro.build.version.release
printf 'API: '
getprop ro.build.version.sdk
printf 'Page size: '
/system/bin/getconf PAGESIZE
# Bootstrap has finished before the host injects this command.
apt_options=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Dpkg::Options::=--force-confold)
apt-get "${apt_options[@]}" update
# Match the README: upgrade the old APK bootstrap before installing current Node.
# Otherwise Node can link against symbols absent from the bootstrap's libc++.
apt-get "${apt_options[@]}" full-upgrade -y
apt-get "${apt_options[@]}" install -y openssl nodejs-lts
if [[ $(getprop ro.build.version.sdk) == 37 && -n ${5:-} ]]; then
  apt-get "${apt_options[@]}" install -y termux-api
fi
node --version
if [[ -n ${3:-} ]]; then
  npm install -g "npm@$3"
fi
npm --version
# This AVD is exclusively for package tests, not a user's environment.
npm uninstall -g codex-android
npm install -g --cache "$report_dir/npm-cache-first" "${registry_args[@]}" "codex-android@$version"
# Reject lifecycle hooks in the installed release, not just ignored execution.
node -e 'const p=require(process.argv[1]); for(const hook of ["preinstall","install","postinstall","prepare"]) if(p.scripts?.[hook]) throw new Error(`Unexpected npm hook: ${hook}`)' "$(npm root -g)/codex-android/package.json"
# Doctor runs before setup and must not create a settings directory or install tools.
if [[ -n ${4:-} ]]; then
  before_git=$(command -v git || true)
  before_rg=$(command -v rg || true)
  before_home=0
  [[ -d "$HOME/.codex-android" ]] && before_home=1
  doctor_status=0
  codex-android doctor --json > "$report_dir/doctor-before-setup.json" || doctor_status=$?
  [[ "$doctor_status" == 0 || "$doctor_status" == 1 ]]
  [[ "$(command -v git || true)" == "$before_git" ]]
  [[ "$(command -v rg || true)" == "$before_rg" ]]
  if [[ "$before_home" == 0 ]]; then test ! -d "$HOME/.codex-android"; fi
fi
# Exercise the actual npm-created command before any diagnostic can repair setup.
codex --version
if [[ -n ${4:-} ]]; then
  test -f "$HOME/.codex-android/AGENTS.md"
  export CODEX_ANDROID_EXPECT_INSTRUCTIONS=1
fi
codex-android doctor --json > "$report_dir/doctor.json"
node -e 'const r=require(process.argv[1]); if(r.formatVersion!==1 || r.exitCode!==0) process.exit(1)' "$report_dir/doctor.json"
bash "$report_dir/phone-test.sh" "$version"
if [[ -n ${4:-} ]]; then
  echo 'PASS: script-free installation completes setup on first launch'
else
  echo 'PASS: published release installs without lifecycle hooks'
fi

# Deterministic preservation test; no real account credentials are involved.
export CODEX_HOME="$HOME/.codex-android-emulator-test"
unset CODEX_ANDROID_USE_DAEMON
codex --version
printf 'preserve-settings\n' >"$CODEX_HOME/preservation-sentinel"
if [[ -n ${4:-} ]]; then
  printf 'User-owned Android instructions\n' >"$CODEX_HOME/AGENTS.md"
fi
npm uninstall -g codex-android
hash -r
if command -v codex >/dev/null 2>&1 || command -v codex-android >/dev/null 2>&1; then
  echo 'FAIL: codex command remained after uninstall'
  exit 1
fi
test "$(cat "$CODEX_HOME/preservation-sentinel")" = preserve-settings
npm install -g --cache "$report_dir/npm-cache-reinstall" "${registry_args[@]}" "codex-android@$version"
test "$(cat "$CODEX_HOME/preservation-sentinel")" = preserve-settings
codex-android doctor --json > "$report_dir/doctor.json"
node -e 'const r=require(process.argv[1]); if(r.formatVersion!==1 || r.exitCode!==0) process.exit(1)' "$report_dir/doctor.json"
if [[ -n ${4:-} ]]; then
  test "$(cat "$CODEX_HOME/AGENTS.md")" = 'User-owned Android instructions'
fi
bash "$report_dir/phone-test.sh" "$version"
for iteration in 1 2 3; do
  timeout --kill-after=5 30 codex --help >/dev/null
done
echo 'PASS: uninstall/reinstall preserves test settings; repeated startup works'
node "$report_dir/runtime-e2e.cjs"

# Real upgrade, after the fresh-install checks so their clean setup is unaffected:
# the previously published baseline seeds state in an isolated npm prefix and
# HOME, then the candidate is installed over it without uninstalling.
if [[ -n ${5:-} ]]; then
  baseline=$5
  if [[ -z ${4:-} ]]; then
    echo 'FAIL: upgrade test requires the candidate registry'
    exit 1
  fi
  if [[ "$baseline" == "$version" ]]; then
    echo 'FAIL: upgrade test requires two distinct package versions'
    exit 1
  fi
  printf 'UPGRADE_BASELINE=%s\nUPGRADE_CANDIDATE=%s\n' "$baseline" "$version"
  upgrade_root="$report_dir/upgrade"
  mkdir -p "$upgrade_root/prefix" "$upgrade_root/home"
  export HOME="$upgrade_root/home"
  export npm_config_prefix="$upgrade_root/prefix"
  export PATH="$upgrade_root/prefix/bin:$PATH"
  unset CODEX_HOME CODEX_ANDROID_EXPECT_INSTRUCTIONS
  hash -r
  package_root="$upgrade_root/prefix/lib/node_modules/codex-android"
  test "$(npm root -g)/codex-android" = "$package_root"
  export CODEX_ANDROID_PACKAGE_ROOT="$package_root"
  installed_version() {
    node -p 'require(process.argv[1]).version' "$package_root/package.json"
  }
  # The pinned baseline comes from the public registry, never the candidate's.
  npm install -g --cache "$upgrade_root/npm-cache-baseline" \
    --registry=https://registry.npmjs.org/ "codex-android@$baseline"
  test "$(installed_version)" = "$baseline"
  test "$(command -v codex)" = "$upgrade_root/prefix/bin/codex"
  codex --version
  node "$report_dir/runtime-e2e.cjs" seed "$upgrade_root" "$baseline"
  npm install -g --cache "$upgrade_root/npm-cache-candidate" "${registry_args[@]}" "codex-android@$version"
  hash -r
  test "$(installed_version)" = "$version"
  test "$(command -v codex)" = "$upgrade_root/prefix/bin/codex"
  node -e 'const p=require(process.argv[1]); for(const hook of ["preinstall","install","postinstall","prepare"]) if(p.scripts?.[hook]) throw new Error(`Unexpected npm hook: ${hook}`)' "$package_root/package.json"
  codex --version
  codex-android doctor --json > "$report_dir/doctor-upgrade.json"
  node -e 'const r=require(process.argv[1]); const p=r.checks.find(c=>c.id==="package"); if(r.formatVersion!==1 || r.exitCode!==0 || p?.detail!==process.argv[2]) process.exit(1)' "$report_dir/doctor-upgrade.json" "$version"
  node "$report_dir/runtime-e2e.cjs" verify "$upgrade_root" "$version"
  echo "PASS: real upgrade codex-android@$baseline -> codex-android@$version without uninstall"
fi
echo 'No live model requests or real-account login performed; synthetic credential persistence tested. Interactive/device lifecycle acceptance remains separate.'
