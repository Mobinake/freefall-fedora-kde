//! Wayland clipboard backend (`wl-paste` / `wl-copy`) with a strict safety
//! floor blocking KDE password-manager clipboard hints (`x-kde-passwordManagerHint`).
//!
//! Uses argv-only `Command::new(...)` (never a shell) and never logs clipboard text.

use std::io::Write;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Maximum number of Unicode characters returned by `clipboard.read`.
pub const MAX_CLIPBOARD_CHARS: usize = 4000;
/// KDE MIME hint marking clipboard items copied from a password manager.
pub const PASSWORD_HINT_MIME: &str = "x-kde-passwordmanagerhint";
const CMD_TIMEOUT: Duration = Duration::from_millis(500);

/// Result of a safe clipboard read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClipboardReadResult {
    pub text: String,
    pub truncated: bool,
    /// Character count of the returned `text` (at most [`MAX_CLIPBOARD_CHARS`]).
    pub chars: usize,
}

/// Result metadata of a clipboard write (never echoes clipboard contents).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClipboardWriteResult {
    pub chars: usize,
    pub bytes: usize,
}

/// Abstraction over `wl-paste` / `wl-copy` so safety rules are unit-tested
/// without touching the live desktop clipboard.
pub trait ClipboardRunner {
    fn list_types(&self) -> Result<String, String>;
    fn read_text(&self) -> Result<String, String>;
    fn write_text(&self, text: &str) -> Result<(), String>;
}

/// Real Wayland clipboard runner backed by `wl-paste` and `wl-copy`.
pub struct WlClipboardRunner;

fn run_with_timeout(program: &str, args: &[&str], stdin_bytes: Option<&[u8]>) -> Result<String, String> {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(if stdin_bytes.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        });
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("clipboard_unavailable: could not run {program}: {e}"))?;
    if let Some(bytes) = stdin_bytes
        && let Some(mut stdin) = child.stdin.take()
    {
        stdin
            .write_all(bytes)
            .map_err(|e| format!("clipboard_failed: could not write to {program}: {e}"))?;
    }
    let deadline = Instant::now() + CMD_TIMEOUT;
    loop {
        match child
            .try_wait()
            .map_err(|e| format!("clipboard_failed: waiting for {program}: {e}"))?
        {
            Some(status) => {
                let output = child
                    .wait_with_output()
                    .map_err(|e| format!("clipboard_failed: reading {program} output: {e}"))?;
                if !status.success() {
                    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                    let detail = if stderr.is_empty() {
                        format!("exit status {status}")
                    } else {
                        stderr
                    };
                    return Err(format!("clipboard_failed: {program}: {detail}"));
                }
                return String::from_utf8(output.stdout)
                    .map_err(|_| format!("clipboard_failed: {program} produced non-UTF-8 data"));
            }
            None if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("clipboard_failed: {program} timed out"));
            }
            None => std::thread::sleep(Duration::from_millis(5)),
        }
    }
}

impl ClipboardRunner for WlClipboardRunner {
    fn list_types(&self) -> Result<String, String> {
        run_with_timeout("wl-paste", &["--list-types"], None)
    }

    fn read_text(&self) -> Result<String, String> {
        run_with_timeout("wl-paste", &["--no-newline"], None)
    }

    fn write_text(&self, text: &str) -> Result<(), String> {
        run_with_timeout("wl-copy", &[], Some(text.as_bytes())).map(|_| ())
    }
}

/// Whether `wl-paste --list-types` output advertises a password-manager hint.
pub fn has_password_manager_hint(list_types_stdout: &str) -> bool {
    list_types_stdout
        .lines()
        .any(|line| line.trim().to_ascii_lowercase().contains(PASSWORD_HINT_MIME))
}

/// Truncate `text` to at most `max_chars` Unicode scalar values.
/// Returns `(truncated_text, was_truncated, returned_char_count)`.
pub fn truncate_chars(text: &str, max_chars: usize) -> (String, bool, usize) {
    let mut end_byte = text.len();
    let mut count = 0usize;
    let mut truncated = false;
    for (idx, _) in text.char_indices() {
        if count == max_chars {
            end_byte = idx;
            truncated = true;
            break;
        }
        count += 1;
    }
    if truncated {
        (text[..end_byte].to_string(), true, count)
    } else {
        (text.to_string(), false, count)
    }
}

/// Read clipboard text via `runner`, rejecting sensitive password-manager items
/// before reading content and capping output at [`MAX_CLIPBOARD_CHARS`].
pub fn read_with(runner: &dyn ClipboardRunner) -> Result<ClipboardReadResult, String> {
    let types = runner.list_types()?;
    if has_password_manager_hint(&types) {
        return Err("clipboard_sensitive: password manager clipboard content blocked".into());
    }
    let raw = runner.read_text()?;
    let (text, truncated, chars) = truncate_chars(&raw, MAX_CLIPBOARD_CHARS);
    Ok(ClipboardReadResult { text, truncated, chars })
}

/// Write UTF-8 text via `runner` and return character/byte counts.
pub fn write_with(runner: &dyn ClipboardRunner, text: &str) -> Result<ClipboardWriteResult, String> {
    runner.write_text(text)?;
    Ok(ClipboardWriteResult {
        chars: text.chars().count(),
        bytes: text.len(),
    })
}

/// Read clipboard text using `wl-paste` with the safety floor enabled.
pub fn read() -> Result<ClipboardReadResult, String> {
    read_with(&WlClipboardRunner)
}

/// Write UTF-8 text to the clipboard using `wl-copy`.
pub fn write(text: &str) -> Result<ClipboardWriteResult, String> {
    write_with(&WlClipboardRunner, text)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::{Cell, RefCell};

    struct FakeRunner {
        types: Result<String, String>,
        text: Result<String, String>,
        read_called: Cell<bool>,
        written: RefCell<Option<String>>,
        write_err: Option<String>,
    }

    impl FakeRunner {
        fn new(types: Result<&str, &str>, text: Result<&str, &str>) -> Self {
            Self {
                types: types.map(str::to_string).map_err(str::to_string),
                text: text.map(str::to_string).map_err(str::to_string),
                read_called: Cell::new(false),
                written: RefCell::new(None),
                write_err: None,
            }
        }
    }

    impl ClipboardRunner for FakeRunner {
        fn list_types(&self) -> Result<String, String> {
            self.types.clone()
        }

        fn read_text(&self) -> Result<String, String> {
            self.read_called.set(true);
            self.text.clone()
        }

        fn write_text(&self, text: &str) -> Result<(), String> {
            if let Some(err) = &self.write_err {
                return Err(err.clone());
            }
            *self.written.borrow_mut() = Some(text.to_string());
            Ok(())
        }
    }

    #[test]
    fn reads_and_writes_normal_utf8_clipboard() {
        let runner = FakeRunner::new(Ok("text/plain;charset=utf-8\n"), Ok("hola café"));
        let read = read_with(&runner).unwrap();
        assert_eq!(
            read,
            ClipboardReadResult {
                text: "hola café".into(),
                truncated: false,
                chars: 9,
            }
        );
        assert!(runner.read_called.get());

        let wrote = write_with(&runner, "hola café").unwrap();
        assert_eq!(wrote, ClipboardWriteResult { chars: 9, bytes: 10 });
        assert_eq!(runner.written.borrow().as_deref(), Some("hola café"));
    }

    #[test]
    fn blocks_password_manager_hint_without_reading_text() {
        for mime in [
            "text/plain\nx-kde-passwordManagerHint\n",
            "X-KDE-PASSWORDMANAGERHINT",
            "application/x-kde-passwordmanagerhint;charset=utf-8",
        ] {
            let runner = FakeRunner::new(Ok(mime), Ok("super-secret-password"));
            let err = read_with(&runner).unwrap_err();
            assert!(err.starts_with("clipboard_sensitive:"), "{err}");
            assert!(!err.contains("super-secret-password"));
            assert!(
                !runner.read_called.get(),
                "must never invoke wl-paste --no-newline on sensitive clipboard"
            );
        }
    }

    #[test]
    fn truncates_at_4000_unicode_chars() {
        let long: String = "é".repeat(4050);
        let runner = FakeRunner::new(Ok("text/plain\n"), Ok(&long));
        let res = read_with(&runner).unwrap();
        assert!(res.truncated);
        assert_eq!(res.chars, MAX_CLIPBOARD_CHARS);
        assert_eq!(res.text.chars().count(), MAX_CLIPBOARD_CHARS);

        let exact: String = "a".repeat(MAX_CLIPBOARD_CHARS);
        let (out, truncated, chars) = truncate_chars(&exact, MAX_CLIPBOARD_CHARS);
        assert!(!truncated);
        assert_eq!(chars, MAX_CLIPBOARD_CHARS);
        assert_eq!(out.len(), MAX_CLIPBOARD_CHARS);
    }

    #[test]
    fn propagates_missing_binary_errors() {
        let mut runner = FakeRunner::new(
            Err("clipboard_unavailable: could not run wl-paste: No such file or directory"),
            Ok("ignored"),
        );
        runner.write_err = Some("clipboard_unavailable: could not run wl-copy: No such file or directory".into());
        assert!(read_with(&runner).unwrap_err().contains("wl-paste"));
        assert!(!runner.read_called.get());
        assert!(write_with(&runner, "abc").unwrap_err().contains("wl-copy"));
    }
}
