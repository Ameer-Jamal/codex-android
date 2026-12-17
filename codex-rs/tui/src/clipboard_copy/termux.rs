//! Optional Termux:API clipboard bridge used as the Android native clipboard.
//!
//! The payload is written only to the bridge's stdin; it never appears in arguments or errors.
//! The bridge is located on `PATH` and never installed automatically. Its process group is
//! killed if it does not exit before the deadline, because Termux:API commands can wait
//! indefinitely when the companion app is missing.

use std::ffi::OsStr;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::path::PathBuf;
use std::process::Command;
use std::process::Stdio;
use std::time::Duration;
use std::time::Instant;

const PROGRAM: &str = "termux-clipboard-set";
/// Bounds the bridge so a missing Termux:API app cannot occupy the copy worker indefinitely.
// A cold Termux:API broadcast can take over five seconds on a busy emulator.
const TIMEOUT: Duration = Duration::from_secs(/*secs*/ 30);
const RECOVERY_HINT: &str = "use /export and choose \"Save to file\" instead";

#[cfg_attr(not(target_os = "android"), allow(dead_code))]
pub(super) fn copy(text: &str) -> Result<(), String> {
    let path = std::env::var_os("PATH").unwrap_or_default();
    let program = find_program(PROGRAM, &path).ok_or_else(unavailable_message)?;
    copy_with(Command::new(program), text, TIMEOUT)
}

fn unavailable_message() -> String {
    format!(
        "Termux:API clipboard bridge not found. Install the Termux:API app and run \
         `pkg install termux-api`, or {RECOVERY_HINT}"
    )
}

fn find_program(name: &str, path: &OsStr) -> Option<PathBuf> {
    std::env::split_paths(path)
        .filter(|dir| !dir.as_os_str().is_empty())
        .map(|dir| dir.join(name))
        .find(|candidate| is_executable(candidate))
}

fn is_executable(path: &Path) -> bool {
    std::fs::metadata(path)
        .is_ok_and(|metadata| metadata.is_file() && metadata.permissions().mode() & 0o111 != 0)
}

/// Run `command` with `text` on stdin, waiting at most `timeout` for it to exit.
fn copy_with(mut command: Command, text: &str, timeout: Duration) -> Result<(), String> {
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(/*pgroup*/ 0)
        .spawn()
        .map_err(|error| format!("could not start {PROGRAM}: {error}; {RECOVERY_HINT}"))?;
    let kill_group = |child: &mut std::process::Child| {
        // The bridge is a shell script; kill its helpers too so none keep the pipe open.
        if let Ok(pid) = libc::pid_t::try_from(child.id()) {
            // SAFETY: `kill` has no memory-safety preconditions; the group was created above.
            unsafe { libc::kill(-pid, libc::SIGKILL) };
        }
        let _ = child.kill();
        let _ = child.wait();
    };
    let Some(mut stdin) = child.stdin.take() else {
        kill_group(&mut child);
        return Err(format!("could not open {PROGRAM} input; {RECOVERY_HINT}"));
    };
    let input = text.as_bytes().to_vec();
    // A separate writer keeps a bridge that never reads from blocking the deadline.
    let writer = std::thread::spawn(move || stdin.write_all(&input));
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(/*millis*/ 20));
            }
            Ok(None) => {
                kill_group(&mut child);
                return Err(format!(
                    "{PROGRAM} did not finish within {}s; check that the Termux:API app is \
                     installed, or {RECOVERY_HINT}",
                    timeout.as_secs()
                ));
            }
            Err(error) => {
                kill_group(&mut child);
                return Err(format!(
                    "could not wait for {PROGRAM}: {error}; {RECOVERY_HINT}"
                ));
            }
        }
    };
    // A helper that outlived the bridge could still hold the pipe; never wait past the deadline.
    while !writer.is_finished() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(/*millis*/ 5));
    }
    if !writer.is_finished() {
        kill_group(&mut child);
        return Err(format!(
            "{PROGRAM} exited before reading the copy; {RECOVERY_HINT}"
        ));
    }
    let write_result = writer
        .join()
        .unwrap_or_else(|_| Err(std::io::Error::other("input writer panicked")));
    if !status.success() {
        return Err(format!("{PROGRAM} failed ({status}); {RECOVERY_HINT}"));
    }
    write_result
        .map_err(|error| format!("could not send copy to {PROGRAM}: {error}; {RECOVERY_HINT}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use pretty_assertions::assert_eq;

    const PAYLOAD: &str = "secret payload ✓\nline two";

    fn shell(script: &str) -> Command {
        let mut command = Command::new("/bin/sh");
        command.arg("-c").arg(script);
        command
    }

    #[test]
    fn success_sends_payload_on_stdin_only() {
        let dir = tempfile::tempdir().expect("tempdir");
        let output = dir.path().join("copied");
        let mut command = shell("cat > \"$1\"");
        command.arg("sh").arg(&output);

        assert_eq!(copy_with(command, PAYLOAD, TIMEOUT), Ok(()));
        assert_eq!(std::fs::read_to_string(output).expect("copied"), PAYLOAD);
    }

    #[test]
    fn nonzero_exit_reports_recovery_without_payload() {
        let error = copy_with(shell("cat >/dev/null; exit 3"), PAYLOAD, TIMEOUT)
            .expect_err("bridge failure");

        assert!(error.starts_with("termux-clipboard-set failed"), "{error}");
        assert!(error.contains("/export"), "{error}");
        assert!(!error.contains("secret"), "{error}");
    }

    #[test]
    fn hung_bridge_is_killed_at_deadline() {
        let started = Instant::now();
        let error = copy_with(shell("sleep 30"), PAYLOAD, Duration::from_millis(200))
            .expect_err("bridge timeout");

        assert!(started.elapsed() < Duration::from_secs(/*secs*/ 10));
        assert!(error.contains("did not finish"), "{error}");
        assert!(error.contains("/export"), "{error}");
        assert!(!error.contains("secret"), "{error}");
    }

    #[test]
    fn missing_bridge_spawn_failure_is_actionable() {
        let error = copy_with(
            Command::new("/nonexistent/termux-clipboard-set"),
            PAYLOAD,
            TIMEOUT,
        )
        .expect_err("spawn failure");

        assert!(
            error.starts_with("could not start termux-clipboard-set"),
            "{error}"
        );
        assert!(error.contains("/export"), "{error}");
    }

    #[test]
    fn finds_only_executable_bridge_on_path() {
        let empty = tempfile::tempdir().expect("tempdir");
        let bin = tempfile::tempdir().expect("tempdir");
        let program = bin.path().join(PROGRAM);
        std::fs::write(&program, "#!/bin/sh\n").expect("write");
        let path = std::env::join_paths([empty.path(), bin.path()]).expect("PATH");

        assert_eq!(find_program(PROGRAM, &path), None);
        std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        assert_eq!(find_program(PROGRAM, &path), Some(program));
        assert_eq!(find_program(PROGRAM, OsStr::new("")), None);
        assert!(unavailable_message().contains("pkg install termux-api"));
        assert!(unavailable_message().contains("/export"));
    }
}
