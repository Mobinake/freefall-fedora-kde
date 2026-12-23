use std::net::TcpListener;
use std::process::Command;

/// The menu entry runs the client with no arguments. Without --text it only
/// checks the connection: it must not build the real screen backends (on
/// Wayland that opens the screen-share dialog) before it even reaches the
/// brain. With no brain listening, the only error is the connection's.
#[test]
fn a_run_without_text_builds_no_screen_backend() {
    let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
    let out = Command::new(env!("CARGO_BIN_EXE_freefall-linux"))
        .args(["--brain", &format!("ws://127.0.0.1:{port}/v1/session")])
        .env_remove("DISPLAY")
        .env_remove("WAYLAND_DISPLAY")
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("cannot reach the brain"), "{stderr}");
    assert!(!stderr.contains("Freefall is sharing"), "{stderr}");
}

#[test]
fn events_json_bare_launch_emits_valid_jsonl_on_error() {
    let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
    let out = Command::new(env!("CARGO_BIN_EXE_freefall-linux"))
        .args(["--events-json", "--brain", &format!("ws://127.0.0.1:{port}/v1/session")])
        .env_remove("DISPLAY")
        .env_remove("WAYLAND_DISPLAY")
        .output()
        .unwrap();
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "stderr={stderr} stdout={stdout}");
    let lines: Vec<serde_json::Value> = stdout
        .lines()
        .map(|l| serde_json::from_str(l).unwrap_or_else(|e| panic!("non-JSON stdout line {l:?}: {e}")))
        .collect();
    assert_eq!(lines.len(), 2, "expected error + done: {lines:?}");
    assert_eq!(lines[0]["event"], "error");
    assert!(
        lines[0]["message"]
            .as_str()
            .unwrap_or_default()
            .contains("cannot reach the brain"),
        "{lines:?}"
    );
    assert_eq!(lines[1]["event"], "done");
    assert_eq!(lines[1]["exit_code"], 1);
}
