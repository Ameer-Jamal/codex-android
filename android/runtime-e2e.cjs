// Real Android executable, deterministic local Responses fixture; no account/model.
//
//   node runtime-e2e.cjs                     full fresh-install runtime suite
//   node runtime-e2e.cjs seed STATE VERSION  upgrade: seed state with the baseline
//   node runtime-e2e.cjs verify STATE VERSION upgrade: verify it with the candidate
//
// Seed/verify use the launcher's default Codex home under the caller's (isolated)
// HOME and require CODEX_ANDROID_PACKAGE_ROOT, the installed package directory.
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");

const RELEASE_VERSION = /^\d+\.\d+\.\d+-android\.\d+$/;
// Synthetic, non-secret values. They only ever reach the loopback fixture.
const UPGRADE_KEY = "sk-android-upgrade-synthetic-not-a-real-key";
const UPGRADE_MODEL = "codex-android-upgrade-sentinel";
const UPGRADE_SEED_PROMPT = "Android upgrade fixture seed turn";
const UPGRADE_SEED_REPLY = "ANDROID_UPGRADE_SEED_COMPLETE";
const UPGRADE_RESUME_REPLY = "ANDROID_UPGRADE_RESUME_COMPLETE";

// Serve scripted Responses items over SSE. `respond(body, req)` returns an
// item, or null after writing its own (error) response.
async function startFixture(respond) {
  const server = http.createServer(async (req, res) => {
    if (!req.url.endsWith("/responses")) {
      res.writeHead(404).end();
      return;
    }
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString());
    const reply = respond(body, req, res);
    if (!reply) return;
    const { item, id } = reply;
    const events = [
      { type: "response.created", response: { id } },
      { type: "response.output_item.done", item },
      {
        type: "response.completed",
        response: {
          id,
          usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 },
        },
      },
    ];
    res.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Connection": "close",
    });
    res.end(
      events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(""),
    );
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return server;
}

function providerConfig(server, requiresAuth = false) {
  return [
    "-c",
    'model_provider="android_fixture"',
    "-c",
    `model_providers.android_fixture={name="Android fixture",base_url="http://127.0.0.1:${server.address().port}/v1",wire_api="responses",requires_openai_auth=${requiresAuth},supports_websockets=false}`,
    "-c",
    "analytics.enabled=false",
  ];
}

// Run the npm-created `codex` command; `env` overrides the inherited environment
// (an undefined value removes the variable).
// `input: null` leaves stdin closed, as for non-interactive `codex exec`.
async function runCodex(args, { cwd, env, input = "", timeout = 90000 }) {
  const childEnv = { ...process.env };
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete childEnv[key];
    else childEnv[key] = value;
  }
  const child = spawn("codex", args, {
    cwd,
    env: childEnv,
    stdio: [input === null ? "ignore" : "pipe", "pipe", "pipe"],
  });
  let out = "",
    err = "";
  child.stdout.on("data", (chunk) => {
    out += chunk;
  });
  child.stderr.on("data", (chunk) => {
    err += chunk;
  });
  const timer = setTimeout(() => child.kill("SIGKILL"), timeout);
  if (input !== null) {
    child.stdin.on("error", () => {});
    child.stdin.end(input);
  }
  try {
    const code = await new Promise((resolve, reject) => {
      child.once("error", reject);
      child.once("close", resolve);
    });
    return { code, out, err };
  } finally {
    clearTimeout(timer);
  }
}

function events(out) {
  return out
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line));
}

async function fullSuite() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "codex-runtime-e2e-"));
  const home = path.join(root, "home");
  const project = path.join(root, "project");
  fs.mkdirSync(project);
  const requests = [];
  let transientInjected = false;
  const tools = [
    {
      type: "function_call",
      call_id: "shell-test",
      name: "exec_command",
      arguments: JSON.stringify({
        cmd: "printf 'android-shell-ok\\n' >> shell.txt; cat shell.txt",
      }),
    },
    {
      type: "custom_tool_call",
      call_id: "patch-test",
      name: "apply_patch",
      input:
        "*** Begin Patch\n*** Add File: edited.txt\n+android-patch-ok\n*** End Patch",
    },
    {
      type: "message",
      role: "assistant",
      id: "done",
      content: [{ type: "output_text", text: "ANDROID_E2E_COMPLETE" }],
    },
    {
      type: "message",
      role: "assistant",
      id: "resumed",
      content: [{ type: "output_text", text: "ANDROID_RESUME_COMPLETE" }],
    },
  ];
  tools.push(
    {
      type: "custom_tool_call",
      call_id: "js-test",
      name: "exec",
      input: 'text("ANDROID_JS_RUNTIME_OK");',
    },
    {
      type: "message",
      role: "assistant",
      id: "js-done",
      content: [{ type: "output_text", text: "ANDROID_JS_COMPLETE" }],
    },
  );
  const server = await startFixture((body, req, res) => {
    // Drop one tool-result submission with a retryable server failure. The
    // subsequent retry must preserve the result without executing the shell twice.
    if (requests.length === 1 && !transientInjected) {
      transientInjected = true;
      res
        .writeHead(503, { "Retry-After": "0" })
        .end("temporary fixture failure");
      return null;
    }
    requests.push(body);
    const item = tools[requests.length - 1];
    if (!item) {
      res.writeHead(500).end("unexpected extra request");
      return null;
    }
    return { item, id: `response-${requests.length}` };
  });
  const config = providerConfig(server);
  async function invoke(args, extra = []) {
    // Full access is explicit ONLY for this disposable fixture project. This does
    // not change launcher defaults or claim Android sandbox enforcement coverage.
    const { code, out, err } = await runCodex(
      [
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-s",
        "danger-full-access",
        ...config,
        ...extra,
        ...args,
      ],
      {
        cwd: project,
        env: { CODEX_HOME: home, CODEX_ANDROID_USE_DAEMON: "" },
        input: null,
      },
    );
    assert.equal(code, 0, err.slice(-4000));
    return events(out);
  }
  try {
    // API-key, browser and device-code login all use save_auth/lock_for_write.
    // Exercise that native persistence path on Android, never a real account.
    const authHome = path.join(root, "credential-test-home");
    fs.mkdirSync(authHome);
    async function authCommand(args, input = "") {
      const { code, err } = await runCodex(
        ["-c", 'cli_auth_credentials_store="file"', ...args],
        { cwd: project, env: { CODEX_HOME: authHome }, input, timeout: 30000 },
      );
      assert.equal(code, 0, `Credential operation failed: ${err.slice(-1000)}`);
    }
    for (const key of [
      "sk-android-e2e-synthetic-first",
      "sk-android-e2e-synthetic-replacement",
    ]) {
      await authCommand(["login", "--with-api-key"], `${key}\n`);
      const saved = JSON.parse(
        fs.readFileSync(path.join(authHome, "auth.json"), "utf8"),
      );
      assert.equal(saved.OPENAI_API_KEY, key, "credential did not persist");
      await authCommand(["login", "status"]);
    }
    await authCommand(["logout"]);
    assert.equal(fs.existsSync(path.join(authHome, "auth.json")), false);
    console.log(
      "PASS: native credential locking, save, replacement, status and logout (synthetic credentials only)",
    );
    const first = await invoke(["Android fixture first turn"]);
    if (process.env.CODEX_ANDROID_EXPECT_INSTRUCTIONS === "1") {
      assert(
        JSON.stringify(requests[0].input).includes(
          "Codex for Android environment",
        ),
        "Android global guidance missing from native model context",
      );
    }
    assert.equal(
      fs.readFileSync(path.join(project, "shell.txt"), "utf8"),
      "android-shell-ok\n",
    );
    assert.equal(
      fs.readFileSync(path.join(project, "edited.txt"), "utf8"),
      "android-patch-ok\n",
    );
    assert(first.some((event) => event.item?.text === "ANDROID_E2E_COMPLETE"));
    for (const [index, callId] of [
      [1, "shell-test"],
      [2, "patch-test"],
    ]) {
      assert(
        requests[index].input.some(
          (item) =>
            item.call_id === callId &&
            ["function_call_output", "custom_tool_call_output"].includes(
              item.type,
            ),
        ),
        `missing tool result: ${callId}`,
      );
    }
    const thread = first.find(
      (event) => event.type === "thread.started",
    )?.thread_id;
    assert(thread, "session identifier missing");
    const resumed = await invoke([
      "resume",
      thread,
      "Android fixture resume turn",
    ]);
    assert(
      resumed.some(
        (event) =>
          event.type === "thread.started" && event.thread_id === thread,
      ),
      "resume created a different session",
    );
    assert(
      resumed.some((event) => event.item?.text === "ANDROID_RESUME_COMPLETE"),
    );
    assert(
      JSON.stringify(requests[3].input).includes("ANDROID_E2E_COMPLETE"),
      "prior response missing from resumed context",
    );
    const javascript = await invoke(
      ["Android JavaScript fixture turn"],
      ["-c", "features.code_mode=true"],
    );
    assert(
      javascript.some((event) => event.item?.text === "ANDROID_JS_COMPLETE"),
    );
    const jsResult = requests[5].input.find(
      (item) =>
        item.call_id === "js-test" && item.type === "custom_tool_call_output",
    );
    assert(
      jsResult && JSON.stringify(jsResult).includes("ANDROID_JS_RUNTIME_OK"),
      "native JavaScript helper did not execute",
    );
    assert.equal(requests.length, 6);
    assert.equal(transientInjected, true);
    console.log(
      "PASS: native exec, shell, file patch, tool-result round trips, persisted session, resume, native JavaScript helper and transient network retry",
    );
  } finally {
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(root, { recursive: true, force: true });
  }
}

// ---- Real upgrade: baseline seeds state, candidate must load and resume it ----

function sha256(file) {
  return crypto
    .createHash("sha256")
    .update(fs.readFileSync(file))
    .digest("hex");
}

function upgradeContext(stateDir, version) {
  assert.match(
    version || "",
    RELEASE_VERSION,
    "exact release version required",
  );
  assert.equal(
    process.env.CODEX_HOME,
    undefined,
    "upgrade fixture must use the launcher's default Codex home",
  );
  const packageRoot = process.env.CODEX_ANDROID_PACKAGE_ROOT;
  assert(packageRoot, "CODEX_ANDROID_PACKAGE_ROOT is required");
  const manifest = JSON.parse(
    fs.readFileSync(path.join(packageRoot, "package.json"), "utf8"),
  );
  assert.equal(manifest.name, "codex-android");
  assert.equal(manifest.version, version, "installed package version mismatch");
  // The command on PATH must be this package's launcher, not a stale install.
  const launcher = (process.env.PATH || "")
    .split(path.delimiter)
    .map((dir) => path.join(dir, "codex"))
    .find((file) => fs.existsSync(file));
  assert(launcher, "codex is not on PATH");
  assert.equal(
    fs.realpathSync(launcher),
    fs.realpathSync(path.join(packageRoot, "bin/codex.js")),
    "codex on PATH is not the installed package under test",
  );
  const home = path.join(os.homedir(), ".codex-android");
  return {
    home,
    project: path.join(stateDir, "project"),
    statePath: path.join(stateDir, "upgrade-state.json"),
    auth: path.join(home, "auth.json"),
    config: path.join(home, "config.toml"),
    env: { CODEX_HOME: undefined, CODEX_ANDROID_USE_DAEMON: "" },
  };
}

function findRollout(dir, thread) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const found = findRollout(file, thread);
      if (found) return found;
    } else if (entry.name.endsWith(".jsonl") && entry.name.includes(thread)) {
      return file;
    }
  }
  return null;
}

// One mock-backed turn; returns the exec events and the recorded requests.
async function upgradeTurn(context, args, reply) {
  const requests = [];
  const server = await startFixture((body, req, res) => {
    requests.push({ body, authorization: req.headers.authorization });
    if (requests.length > 1) {
      res.writeHead(500).end("unexpected extra request");
      return null;
    }
    return {
      id: `upgrade-${reply}`,
      item: {
        type: "message",
        role: "assistant",
        id: reply,
        content: [{ type: "output_text", text: reply }],
      },
    };
  });
  try {
    // Disposable fixture project; no tool calls are scripted.
    const { code, out, err } = await runCodex(
      [
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-s",
        "danger-full-access",
        ...providerConfig(server, true),
        ...args,
      ],
      { cwd: context.project, env: context.env, input: null },
    );
    assert.equal(code, 0, err.slice(-4000));
    const turn = events(out);
    assert(
      turn.some((event) => event.item?.text === reply),
      `missing fixture reply ${reply}`,
    );
    assert.equal(requests.length, 1, "expected exactly one model request");
    const [request] = requests;
    assert.equal(
      request.body.model,
      UPGRADE_MODEL,
      "persisted model setting was not loaded",
    );
    assert.equal(
      request.authorization,
      `Bearer ${UPGRADE_KEY}`,
      "persisted synthetic credential was not used",
    );
    return { turn, request };
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

async function seedUpgrade(stateDir, version) {
  const context = upgradeContext(stateDir, version);
  assert(!fs.existsSync(context.statePath), "upgrade state already seeded");
  for (const file of [context.auth, context.config]) {
    assert(!fs.existsSync(file), `baseline home is not fresh: ${file}`);
  }
  fs.mkdirSync(context.project, { recursive: true });
  fs.mkdirSync(context.home, { recursive: true, mode: 0o700 });
  fs.writeFileSync(
    context.config,
    [
      "# Synthetic codex-android upgrade fixture settings; safe to delete.",
      `model = "${UPGRADE_MODEL}"`,
      'cli_auth_credentials_store = "file"',
      "",
    ].join("\n"),
  );
  // Saved by the baseline's own native credential code, from its config.
  const login = await runCodex(["login", "--with-api-key"], {
    cwd: context.project,
    env: context.env,
    input: `${UPGRADE_KEY}\n`,
    timeout: 30000,
  });
  assert.equal(
    login.code,
    0,
    `baseline login failed: ${login.err.slice(-1000)}`,
  );
  assert.equal(
    JSON.parse(fs.readFileSync(context.auth, "utf8")).OPENAI_API_KEY,
    UPGRADE_KEY,
    "baseline did not persist the synthetic credential",
  );
  const { turn } = await upgradeTurn(
    context,
    [UPGRADE_SEED_PROMPT],
    UPGRADE_SEED_REPLY,
  );
  const thread = turn.find(
    (event) => event.type === "thread.started",
  )?.thread_id;
  assert(thread, "baseline session identifier missing");
  const rollout = findRollout(path.join(context.home, "sessions"), thread);
  assert(rollout, "baseline did not persist its session");
  const state = {
    baseline: version,
    thread,
    rollout: path.relative(context.home, rollout),
    authSha256: sha256(context.auth),
    configSha256: sha256(context.config),
  };
  fs.writeFileSync(context.statePath, JSON.stringify(state, null, 2) + "\n");
  console.log(
    `PASS: baseline codex-android@${version} seeded synthetic file credential, setting and session ${thread}`,
  );
}

async function verifyUpgrade(stateDir, version) {
  const context = upgradeContext(stateDir, version);
  const state = JSON.parse(fs.readFileSync(context.statePath, "utf8"));
  assert.match(state.baseline || "", RELEASE_VERSION);
  assert.notEqual(
    state.baseline,
    version,
    "upgrade needs two distinct versions",
  );
  assert.equal(sha256(context.config), state.configSha256, "settings changed");
  assert.equal(sha256(context.auth), state.authSha256, "credential changed");
  assert(
    fs.existsSync(path.join(context.home, state.rollout)),
    "seeded session missing after upgrade",
  );
  // No -c override: the credential store is selected by the persisted setting.
  const status = await runCodex(["login", "status"], {
    cwd: context.project,
    env: context.env,
    timeout: 30000,
  });
  assert.equal(
    status.code,
    0,
    `candidate did not load the seeded credential: ${status.err.slice(-1000)}`,
  );
  const { turn, request } = await upgradeTurn(
    context,
    ["resume", state.thread, "Android upgrade fixture resume turn"],
    UPGRADE_RESUME_REPLY,
  );
  assert(
    turn.some(
      (event) =>
        event.type === "thread.started" && event.thread_id === state.thread,
    ),
    "resume created a different session",
  );
  const history = JSON.stringify(request.body.input);
  assert(
    history.includes(UPGRADE_SEED_PROMPT) &&
      history.includes(UPGRADE_SEED_REPLY),
    "baseline session history missing from resumed context",
  );
  console.log(
    `PASS: upgrade codex-android@${state.baseline} -> codex-android@${version} loaded setting and synthetic credential and resumed session ${state.thread}`,
  );
}

async function main(argv) {
  const [mode, stateDir, version] = argv;
  if (mode === undefined) return fullSuite();
  assert(
    stateDir && path.isAbsolute(stateDir),
    "absolute state directory required",
  );
  if (mode === "seed") return seedUpgrade(stateDir, version);
  if (mode === "verify") return verifyUpgrade(stateDir, version);
  throw new Error(`Unknown mode: ${mode}`);
}

main(process.argv.slice(2)).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
