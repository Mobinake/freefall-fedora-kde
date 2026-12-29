//! Freefall client for Linux.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Linux backends:
//!
//! - X11 ([`x11`]): full screen from the root window (the default); Private
//!   mode pastes only the bound process's own window pixmaps (Composite,
//!   `_NET_WM_PID` plus the /proc start time) onto a black frame, and fails
//!   closed: a window shows only after the Damage extension reports the app
//!   drew into it. Drive-mode input with XTest. Esc twice from XInput2 raw events.
//! - Wayland ([`portal_dbus`]): the ScreenCast portal (monitor source for full
//!   screen, window source for Private mode) with frames from PipeWire
//!   (`pipewire` feature); the user's choice is remembered with a restore
//!   token ([`restore`]); drive-mode input through the RemoteDesktop portal;
//!   the GlobalShortcuts portal binds a stop shortcut that stops everything.
//! - A stop on any desktop ([`stopfile`]): `freefall-linux stop` or SIGUSR1,
//!   for desktops that bind no stop shortcut (GNOME without an app id or
//!   before 48, Hyprland).
//! - Accessibility on both ([`atspi`], [`ax`], [`atspi_dbus`]): AT-SPI over
//!   D-Bus, only the target's own connections (pid plus start time), checked
//!   again for every bus name met while walking. Background mode acts through
//!   Action, EditableText and Component.GrabFocus, never the pointer. Password
//!   text is never read: the field is listed by role and frame only, and only
//!   focused by element. Full-screen sessions do not touch AT-SPI at all.
//!
//! `platform: "linux"` in session.create comes from the client name (core
//! `platform_of`). User input reaches the session through the core runner's
//! `RunHooks.user_events`; acting modes are refused without a working stop
//! monitor.
//!
//! Everything OS-specific is behind `cfg(target_os = "linux")`; the rules
//! (pixels, ownership, paint tracking, the AT-SPI walk, key maps, event
//! mapping, portal parsing) are pure and tested on any OS.

pub mod atspi;
pub mod ax;
pub mod clipboard;
pub mod display;
pub mod eis;
pub mod evdev_monitor;
pub mod frames;
pub mod input;
pub mod keysyms;
pub mod kwin_windows;
pub mod launcher;
pub mod monitor;
pub mod mpris;
pub mod pixels;
pub mod portal;
pub mod proc;
pub mod restore;
pub mod stopfile;
pub mod target;
pub mod windows;
pub mod wm;

#[cfg(target_os = "linux")]
pub mod atspi_dbus;
#[cfg(target_os = "linux")]
pub mod gpu;
#[cfg(target_os = "linux")]
pub mod portal_dbus;
#[cfg(all(target_os = "linux", feature = "pipewire"))]
pub mod pw;
#[cfg(target_os = "linux")]
pub mod x11;

use freefall_client_core::backend::Backends;
use freefall_client_core::consent::{self, Gate};
use freefall_client_core::fakes;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{
    self, Args, ConfirmHandler, FAKE_TARGET, LiveEvent, RunHooks, RunIo, StdinCommand, TaskSignal,
};
use freefall_client_core::session::UserMonitor;
use std::collections::VecDeque;
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::time::{Duration, Instant};

use crate::monitor::{ChannelMonitor, StopMethods};

pub const CLIENT_NAME: &str = concat!(
    "freefall-linux/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown before the first frame: what is shared, with whom, and how to stop
/// (the methods that are active in this run).
pub fn disclosure(a: &Args, stops: &StopMethods) -> String {
    let what = match &a.private {
        Some(name) => format!("only the windows of {name} (Private mode)"),
        None => "your full screen (display 1)".into(),
    };
    format!(
        "Freefall is sharing {what} with the brain at {} until this run ends. {}",
        a.brain,
        stops.sentence()
    )
}

/// The real backends for one run, with the app instance `--private` resolved
/// to and the user-input monitor (None when none could start).
pub struct Real {
    pub backends: Backends,
    pub target: Option<TargetBinding>,
    pub monitor: Option<ChannelMonitor>,
    /// Why no monitor started; folded into the "needs a way to stop" refusal
    /// so a portal error (for example "An app id is required") is visible.
    pub monitor_error: Option<String>,
    /// What can stop this run, printed at its start.
    pub stops: StopMethods,
}

/// Acting modes need a way for the user to stop the agent.
pub fn require_monitor(mode: Mode, monitor: Option<ChannelMonitor>) -> Result<ChannelMonitor, String> {
    match monitor {
        Some(m) => Ok(m),
        None if mode.posts_nothing() => Ok(ChannelMonitor::idle()),
        None => Err(format!(
            "{} mode needs a way to stop the agent (Esc twice on X11, a bound stop shortcut on Wayland, \
             or `freefall-linux stop`), and none is available",
            mode.as_str()
        )),
    }
}

/// Start the stop that needs nothing from the desktop (`stopfile`): the
/// stop file, and SIGUSR1 when `signal`. It runs next to Esc twice or the
/// stop shortcut, and alone where those did not start (public #820, #2392).
pub fn add_stop_file(
    path: Option<std::path::PathBuf>,
    signal: bool,
    stops: &mut StopMethods,
    monitors: &mut Vec<ChannelMonitor>,
) {
    let Some(path) = path else {
        stops
            .missing
            .push("`freefall-linux stop`: no home folder for the stop file".into());
        return;
    };
    let (m, tx) = ChannelMonitor::new();
    match stopfile::watch(path.clone(), signal, tx) {
        Ok(()) => {
            stops.stop_file = Some(path);
            stops.signal_pid = signal.then(std::process::id);
            monitors.push(m);
        }
        Err(err) => stops.missing.push(format!("`freefall-linux stop`: {err}")),
    }
}

/// The monitor over every stop that started, and, when none did, why.
pub fn joined(monitors: Vec<ChannelMonitor>, stops: &StopMethods) -> (Option<ChannelMonitor>, Option<String>) {
    match ChannelMonitor::join(monitors) {
        Some(m) => (Some(m), None),
        None => (None, (!stops.missing.is_empty()).then(|| stops.missing.join("; "))),
    }
}

/// The refusal with why the stop monitor did not start (public #906): the
/// portal's own words, such as "An app id is required", instead of only
/// "none is available".
pub fn with_cause(why: String, cause: Option<String>) -> String {
    match cause {
        Some(c) => format!("{why}: {c}"),
        None => why,
    }
}

/// The Linux client's own flag, after the shared ones in `--help`.
pub const MAX_WIDTH_USAGE: &str = "       [--max-width N]  scale screenshots down to at most N px wide (default 1920; \
     1280 helps a slow model on this computer, public #1225)";

/// JPEG quality flag for VLM frame encoding.
pub const JPEG_QUALITY_USAGE: &str =
    "       [--jpeg-quality N]  JPEG encoding quality from 50 to 95 (default 85; env FREEFALL_JPEG_QUALITY)";

/// Active-monitor auto-crop flag for combined multi-monitor desktops.
pub const ACTIVE_MONITOR_ONLY_USAGE: &str = "       [--active-monitor-only[=BOOL]|--no-active-monitor-only]  crop combined multi-monitor frames to the active monitor (default true; env FREEFALL_ACTIVE_MONITOR_ONLY)";

/// Structured real-time output flag for GUI launchers.
pub const EVENTS_JSON_USAGE: &str =
    "       [--events-json]  emit one JSON event object per line on stdout (diagnostics on stderr)";

/// Interactive stdin control flag for GUI launchers.
pub const CONFIRM_STDIN_USAGE: &str =
    "       [--confirm-stdin]  read consent/confirm/stop JSONL commands from stdin (fail-closed)";

/// Opt-in Drive mode consent flag for GUI launchers (requires `--confirm-stdin`).
pub const DRIVE_CONSENT_USAGE: &str =
    "       [--drive-consent]  allow --mode drive with interactive consent (requires --confirm-stdin)";

/// Persistent multi-turn live session flag for GUI launchers.
pub const STDIN_TASKS_USAGE: &str = "       [--stdin-tasks]  keep one session open for task/cancel/quit JSONL commands (requires --events-json and --confirm-stdin)";

/// Pointer speed preset flag for drive mode.
pub const MOUSE_SPEED_USAGE: &str =
    "       [--mouse-speed fast|balanced|deliberate]  pointer motion speed in drive mode (default fast)";

/// Opt-in Wayland physical input takeover and double-Esc monitor flag.
pub const EVDEV_TAKEOVER_USAGE: &str =
    "       [--evdev-takeover]  watch physical /dev/input/event* on Wayland for user takeover and Esc twice (opt-in)";

/// Enable overlay drawing capability (`draw`) and emit overlay JSONL events.
pub const ENABLE_DRAW_USAGE: &str =
    "       [--enable-draw]     advertise the `draw` capability and emit overlay draw events";

/// `freefall-linux stop`, after the flags in `--help`.
pub const STOP_USAGE: &str = "freefall-linux stop     stop the running client on any desktop (or kill -USR1 <pid>)";

/// Smallest and largest `--max-width`.
pub const MAX_WIDTH_RANGE: std::ops::RangeInclusive<u32> = 320..=7680;

/// Smallest and largest `--jpeg-quality`.
pub const JPEG_QUALITY_RANGE: std::ops::RangeInclusive<u8> = pixels::JPEG_QUALITY_MIN..=pixels::JPEG_QUALITY_MAX;

/// Linux-specific CLI flags stripped before `runner::parse_args`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LinuxFlags {
    pub max_width: Option<u32>,
    pub jpeg_quality: Option<u8>,
    pub active_monitor_only: Option<bool>,
    pub events_json: bool,
    pub confirm_stdin: bool,
    pub drive_consent: bool,
    pub stdin_tasks: bool,
    pub mouse_speed: input::MouseSpeed,
    pub evdev_takeover: bool,
    pub enable_draw: bool,
}

fn parse_jpeg_quality(value: &str, source: &str) -> Result<u8, String> {
    value
        .trim()
        .parse::<u8>()
        .ok()
        .filter(|q| JPEG_QUALITY_RANGE.contains(q))
        .ok_or_else(|| {
            format!(
                "{source} must be a number from {} to {}",
                JPEG_QUALITY_RANGE.start(),
                JPEG_QUALITY_RANGE.end()
            )
        })
}

fn parse_bool_flag(value: &str, source: &str) -> Result<bool, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        _ => Err(format!("{source} must be true or false")),
    }
}

/// Resolve effective JPEG quality from CLI flag and `FREEFALL_JPEG_QUALITY`.
pub fn resolve_jpeg_quality(cli: Option<u8>, env: Option<&str>) -> Result<u8, String> {
    if let Some(q) = cli {
        return Ok(q.clamp(*JPEG_QUALITY_RANGE.start(), *JPEG_QUALITY_RANGE.end()));
    }
    match env {
        Some(raw) if !raw.trim().is_empty() => parse_jpeg_quality(raw, "FREEFALL_JPEG_QUALITY"),
        _ => Ok(pixels::JPEG_QUALITY),
    }
}

/// Resolve effective active-monitor crop setting from CLI flag and
/// `FREEFALL_ACTIVE_MONITOR_ONLY` (default `true`).
pub fn resolve_active_monitor_only(cli: Option<bool>, env: Option<&str>) -> Result<bool, String> {
    if let Some(v) = cli {
        return Ok(v);
    }
    match env {
        Some(raw) if !raw.trim().is_empty() => parse_bool_flag(raw, "FREEFALL_ACTIVE_MONITOR_ONLY"),
        _ => Ok(true),
    }
}

/// Take Linux-specific flags (`--max-width N`, `--jpeg-quality N`,
/// `--active-monitor-only`, `--events-json`, `--confirm-stdin`,
/// `--drive-consent`, `--stdin-tasks`, `--mouse-speed ...`) out of `args`
/// before passing the rest to the shared parser.
pub fn take_linux_flags(args: Vec<String>) -> Result<(Vec<String>, LinuxFlags), String> {
    let mut rest = Vec::with_capacity(args.len());
    let mut flags = LinuxFlags::default();
    let mut it = args.into_iter();
    while let Some(arg) = it.next() {
        if let Some(value) = arg.strip_prefix("--jpeg-quality=") {
            flags.jpeg_quality = Some(parse_jpeg_quality(value, "--jpeg-quality")?);
            continue;
        }
        if let Some(value) = arg.strip_prefix("--active-monitor-only=") {
            flags.active_monitor_only = Some(parse_bool_flag(value, "--active-monitor-only")?);
            continue;
        }
        match arg.as_str() {
            "--max-width" => {
                let value = it.next().ok_or("--max-width needs a value")?;
                let w: u32 = value
                    .parse()
                    .ok()
                    .filter(|w| MAX_WIDTH_RANGE.contains(w))
                    .ok_or_else(|| {
                        format!(
                            "--max-width must be a number from {} to {}",
                            MAX_WIDTH_RANGE.start(),
                            MAX_WIDTH_RANGE.end()
                        )
                    })?;
                flags.max_width = Some(w);
            }
            "--jpeg-quality" => {
                let value = it.next().ok_or("--jpeg-quality needs a value")?;
                flags.jpeg_quality = Some(parse_jpeg_quality(&value, "--jpeg-quality")?);
            }
            "--active-monitor-only" => flags.active_monitor_only = Some(true),
            "--no-active-monitor-only" => flags.active_monitor_only = Some(false),
            "--mouse-speed" => {
                let value = it.next().ok_or("--mouse-speed needs a value")?;
                flags.mouse_speed =
                    input::MouseSpeed::parse(&value).ok_or("--mouse-speed must be fast, balanced, or deliberate")?;
            }
            "--events-json" => flags.events_json = true,
            "--confirm-stdin" => flags.confirm_stdin = true,
            "--drive-consent" => flags.drive_consent = true,
            "--stdin-tasks" => flags.stdin_tasks = true,
            "--evdev-takeover" => flags.evdev_takeover = true,
            "--enable-draw" => flags.enable_draw = true,
            _ => rest.push(arg),
        }
    }
    Ok((rest, flags))
}

/// Validate cross-flag safety requirements for Linux GUI launcher flags.
pub fn validate_linux_flags(flags: &LinuxFlags) -> Result<(), String> {
    if flags.drive_consent && !flags.confirm_stdin {
        return Err("--drive-consent requires --confirm-stdin".into());
    }
    if flags.stdin_tasks && (!flags.events_json || !flags.confirm_stdin) {
        return Err("--stdin-tasks requires both --events-json and --confirm-stdin".into());
    }
    Ok(())
}

/// Take `--max-width N` out of the arguments (the shared parser does not know
/// it): the rest, and the width when given.
pub fn take_max_width(args: Vec<String>) -> Result<(Vec<String>, Option<u32>), String> {
    let (rest, flags) = take_linux_flags(args)?;
    Ok((rest, flags.max_width))
}

#[derive(Default)]
struct StdinState {
    consent: Option<bool>,
    confirms: VecDeque<(String, bool)>,
    tasks: VecDeque<TaskSignal>,
    stop: bool,
    quit: bool,
    closed: bool,
    invalid_seq: u64,
}

impl StdinState {
    /// Apply one decoded line. Returns `true` when the line asked to stop.
    fn feed_line(&mut self, line: &str) -> Result<bool, String> {
        match runner::parse_stdin_command(line) {
            Ok(StdinCommand::Consent { approved }) => {
                self.consent = Some(approved);
                Ok(false)
            }
            Ok(StdinCommand::Confirm { confirm_id, approved }) => {
                self.confirms.push_back((confirm_id, approved));
                Ok(false)
            }
            Ok(StdinCommand::Task { text, queue }) => {
                let sig = if queue {
                    TaskSignal::TaskQueued(text)
                } else {
                    TaskSignal::Task(text)
                };
                self.tasks.push_back(sig);
                Ok(false)
            }
            Ok(StdinCommand::Steer { text }) => {
                self.tasks.push_back(TaskSignal::Steer(text));
                Ok(false)
            }
            Ok(StdinCommand::LiveStart { provider, speak }) => {
                self.tasks.push_back(TaskSignal::LiveStart { provider, speak });
                Ok(false)
            }
            Ok(StdinCommand::LiveStop) => {
                self.tasks.push_back(TaskSignal::LiveStop);
                Ok(false)
            }
            Ok(StdinCommand::AudioChunk { pcm_b64 }) => {
                self.tasks.push_back(TaskSignal::AudioChunk { pcm_b64 });
                Ok(false)
            }
            Ok(StdinCommand::Cancel) => {
                self.tasks.push_back(TaskSignal::Cancel);
                Ok(false)
            }
            Ok(StdinCommand::Quit) => {
                self.quit = true;
                self.tasks.push_back(TaskSignal::Quit);
                Ok(false)
            }
            Ok(StdinCommand::Stop) => {
                self.stop = true;
                Ok(true)
            }
            Err(err) => {
                self.invalid_seq += 1;
                Err(err)
            }
        }
    }

    fn take_task_signal(&mut self) -> TaskSignal {
        if let Some(sig) = self.tasks.pop_front() {
            return sig;
        }
        if self.closed {
            return TaskSignal::Eof;
        }
        TaskSignal::None
    }

    fn take_consent(&mut self, start_invalid: u64) -> Option<bool> {
        if self.stop || self.quit || self.invalid_seq != start_invalid {
            return Some(false);
        }
        if let Some(approved) = self.consent.take() {
            return Some(approved);
        }
        self.closed.then_some(false)
    }

    fn take_confirm(&mut self, confirm_id: &str, start_invalid: u64) -> Option<bool> {
        if self.stop || self.quit || self.invalid_seq != start_invalid {
            return Some(false);
        }
        if let Some((id, approved)) = self.confirms.pop_front() {
            return Some(id == confirm_id && approved);
        }
        self.closed.then_some(false)
    }
}

#[derive(Clone)]
struct StdinControl {
    shared: Arc<(Mutex<StdinState>, Condvar)>,
    stop_flag: Arc<AtomicBool>,
}

impl StdinControl {
    fn spawn(stop_tx: mpsc::Sender<monitor::Signal>) -> Self {
        let shared = Arc::new((Mutex::new(StdinState::default()), Condvar::new()));
        let stop_flag = Arc::new(AtomicBool::new(false));
        let reader_shared = shared.clone();
        let reader_flag = stop_flag.clone();
        let _ = std::thread::Builder::new()
            .name("freefall-stdin-ctl".into())
            .spawn(move || {
                let stdin = std::io::stdin();
                let mut reader = stdin.lock();
                let mut line = String::new();
                loop {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) | Err(_) => {
                            let (lock, cv) = &*reader_shared;
                            if let Ok(mut state) = lock.lock() {
                                state.closed = true;
                                cv.notify_all();
                            }
                            break;
                        }
                        Ok(_) => {
                            if line.trim().is_empty() {
                                continue;
                            }
                            let (lock, cv) = &*reader_shared;
                            let mut should_stop = false;
                            if let Ok(mut state) = lock.lock() {
                                match state.feed_line(&line) {
                                    Ok(stop) => should_stop = stop,
                                    Err(err) => eprintln!("warning: ignoring invalid stdin command: {err}"),
                                }
                                cv.notify_all();
                            }
                            if should_stop {
                                reader_flag.store(true, Ordering::Release);
                                let _ = stop_tx.send(monitor::Signal::Stop);
                            }
                        }
                    }
                }
            });
        StdinControl { shared, stop_flag }
    }

    fn wait_consent(&self, idle: &mut dyn FnMut()) -> bool {
        let (lock, cv) = &*self.shared;
        let Ok(mut state) = lock.lock() else {
            return false;
        };
        let start_invalid = state.invalid_seq;
        loop {
            if let Some(approved) = state.take_consent(start_invalid) {
                return approved;
            }
            let (guard, timeout) = match cv.wait_timeout(state, Duration::from_millis(250)) {
                Ok(res) => res,
                Err(_) => return false,
            };
            if timeout.timed_out() {
                drop(guard);
                idle();
                state = match lock.lock() {
                    Ok(g) => g,
                    Err(_) => return false,
                };
            } else {
                state = guard;
            }
        }
    }

    fn wait_confirm(&self, confirm_id: &str, countdown_s: f64) -> bool {
        let secs = if countdown_s.is_finite() {
            countdown_s.clamp(0.0, 300.0)
        } else {
            0.0
        };
        let deadline = Instant::now() + Duration::from_secs_f64(secs);
        let (lock, cv) = &*self.shared;
        let Ok(mut state) = lock.lock() else {
            return false;
        };
        let start_invalid = state.invalid_seq;
        loop {
            if let Some(approved) = state.take_confirm(confirm_id, start_invalid) {
                return approved;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return false;
            }
            state = match cv.wait_timeout(state, remaining) {
                Ok((mut guard, timeout)) => {
                    if timeout.timed_out() {
                        return guard.take_confirm(confirm_id, start_invalid).unwrap_or(false);
                    }
                    guard
                }
                Err(_) => return false,
            };
        }
    }

    fn consent_gate(&self, yes: bool, sharing: String) -> Gate {
        let ctl = self.clone();
        Gate::new(
            consent::default_path(),
            yes,
            Box::new(move |_, idle| Some(if ctl.wait_consent(idle) { "y" } else { "n" }.to_string())),
        )
        .sharing(sharing)
    }

    fn confirm_handler(&self) -> ConfirmHandler {
        let ctl = self.clone();
        Box::new(move |req| ctl.wait_confirm(&req.confirm_id, req.countdown_s))
    }

    fn task_source(&self) -> Box<dyn FnMut() -> TaskSignal> {
        let ctl = self.clone();
        Box::new(move || {
            let (lock, _) = &*ctl.shared;
            let Ok(mut state) = lock.lock() else {
                return TaskSignal::Eof;
            };
            state.take_task_signal()
        })
    }

    fn stop_reason(&self) -> Box<dyn Fn() -> &'static str> {
        let flag = self.stop_flag.clone();
        Box::new(move || {
            if flag.load(Ordering::Acquire) {
                "stopped via stdin"
            } else {
                "Esc pressed twice"
            }
        })
    }
}

fn emit_json(ev: &LiveEvent) {
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    let _ = writeln!(out, "{}", ev.to_json_line());
    let _ = out.flush();
}

/// Run against the brain with the real Linux backends.
pub fn run_real(a: &Args, output: impl FnMut(String)) -> Result<(), String> {
    run_real_with_io(
        a,
        RunIo::default(),
        None,
        None,
        input::MouseSpeed::default(),
        false,
        output,
    )
}

fn run_real_with_io(
    a: &Args,
    io: RunIo,
    stdin_ctl: Option<&StdinControl>,
    stdin_monitor: Option<ChannelMonitor>,
    mouse_speed: input::MouseSpeed,
    evdev_takeover: bool,
    mut output: impl FnMut(String),
) -> Result<(), String> {
    let real = real_backends_with_options(a.mode, a.private.as_deref(), mouse_speed, evdev_takeover)?;
    // Plainly, before anything acts: what stops this run, and what is missing.
    for line in real.stops.lines() {
        output(line);
    }
    // Check desktop stop methods before adding stdin stop so --confirm-stdin
    // never weakens the acting-mode stop requirement.
    let monitor = require_monitor(a.mode, real.monitor).map_err(|why| with_cause(why, real.monitor_error))?;
    let monitor = match stdin_monitor {
        Some(sm) => ChannelMonitor::join(vec![monitor, sm]).expect("joining two monitors"),
        None => monitor,
    };
    let consent = match stdin_ctl {
        Some(ctl) => ctl.consent_gate(a.yes, disclosure(a, &real.stops)),
        None => Gate::terminal(a.yes).sharing(disclosure(a, &real.stops)),
    };
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: real.target.unwrap_or(FAKE_TARGET),
        user_events: user_monitor(monitor),
        // What is shared, printed once the user said yes.
        consent: Some(consent),
        owner_token: None,
    };
    runner::run_with_io(CLIENT_NAME, a, real.backends, hooks, io, output)
}

/// The core's `UserMonitor`: the session polls it between brain messages and
/// before every command.
pub fn user_monitor(mut monitor: ChannelMonitor) -> UserMonitor {
    Box::new(move || monitor.drain())
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Linux backends (Linux only).
pub fn main() -> i32 {
    let raw_args: Vec<String> = std::env::args().skip(1).collect();
    if raw_args.first().map(String::as_str) == Some("stop") {
        return stop_command(&raw_args[1..], stopfile::default_path(), &mut |line| println!("{line}"));
    }
    let want_json_on_early_err = raw_args.iter().any(|a| a == "--events-json");
    let (args, flags) = match take_linux_flags(raw_args) {
        Ok(split) => split,
        Err(e) => {
            eprintln!("{e}");
            if want_json_on_early_err {
                emit_json(&LiveEvent::Error { code: None, message: e });
                emit_json(&LiveEvent::Done { exit_code: 2 });
            }
            return 2;
        }
    };
    if !args.iter().any(|x| x == "--help" || x == "-h")
        && let Err(e) = validate_linux_flags(&flags)
    {
        eprintln!("{e}");
        if flags.events_json {
            emit_json(&LiveEvent::Error { code: None, message: e });
            emit_json(&LiveEvent::Done { exit_code: 2 });
        }
        return 2;
    }
    if let Some(width) = flags.max_width {
        pixels::set_frame_width(width);
    }
    let is_help_flag = args.iter().any(|x| x == "--help" || x == "-h");
    if !is_help_flag {
        let jpeg_env = std::env::var("FREEFALL_JPEG_QUALITY").ok();
        match resolve_jpeg_quality(flags.jpeg_quality, jpeg_env.as_deref()) {
            Ok(q) => pixels::set_jpeg_quality(q),
            Err(e) => {
                eprintln!("{e}");
                if flags.events_json {
                    emit_json(&LiveEvent::Error { code: None, message: e });
                    emit_json(&LiveEvent::Done { exit_code: 2 });
                }
                return 2;
            }
        }
        let active_env = std::env::var("FREEFALL_ACTIVE_MONITOR_ONLY").ok();
        match resolve_active_monitor_only(flags.active_monitor_only, active_env.as_deref()) {
            Ok(enabled) => pixels::set_active_monitor_only(enabled),
            Err(e) => {
                eprintln!("{e}");
                if flags.events_json {
                    emit_json(&LiveEvent::Error { code: None, message: e });
                    emit_json(&LiveEvent::Done { exit_code: 2 });
                }
                return 2;
            }
        }
    }
    let allow_drive = flags.drive_consent && flags.confirm_stdin;
    let mut a = match runner::parse_args_with_options(&args, allow_drive) {
        Ok(a) => a,
        Err(e) if e == runner::USAGE => {
            println!("{e}");
            println!("{MAX_WIDTH_USAGE}");
            println!("{JPEG_QUALITY_USAGE}");
            println!("{ACTIVE_MONITOR_ONLY_USAGE}");
            println!("{EVENTS_JSON_USAGE}");
            println!("{CONFIRM_STDIN_USAGE}");
            println!("{DRIVE_CONSENT_USAGE}");
            println!("{STDIN_TASKS_USAGE}");
            println!("{MOUSE_SPEED_USAGE}");
            println!("{EVDEV_TAKEOVER_USAGE}");
            println!("{ENABLE_DRAW_USAGE}");
            println!("{STOP_USAGE}");
            return 0;
        }
        Err(e) => {
            eprintln!("{e}");
            let is_help = e.starts_with("usage:") || e.contains("\nusage:");
            if is_help {
                eprintln!("{MAX_WIDTH_USAGE}");
                eprintln!("{JPEG_QUALITY_USAGE}");
                eprintln!("{ACTIVE_MONITOR_ONLY_USAGE}");
                eprintln!("{EVENTS_JSON_USAGE}");
                eprintln!("{CONFIRM_STDIN_USAGE}");
                eprintln!("{DRIVE_CONSENT_USAGE}");
                eprintln!("{STDIN_TASKS_USAGE}");
                eprintln!("{MOUSE_SPEED_USAGE}");
                eprintln!("{EVDEV_TAKEOVER_USAGE}");
                eprintln!("{ENABLE_DRAW_USAGE}");
                eprintln!("{STOP_USAGE}");
            }
            if flags.events_json {
                emit_json(&LiveEvent::Error { code: None, message: e });
                emit_json(&LiveEvent::Done { exit_code: 2 });
            }
            return 2;
        }
    };
    a.drive_consent = allow_drive;
    a.stdin_tasks = flags.stdin_tasks;
    let saw_error = Arc::new(AtomicBool::new(false));
    let mut io = RunIo {
        enable_draw: flags.enable_draw,
        ..RunIo::default()
    };
    if flags.events_json {
        let saw_error = saw_error.clone();
        io.events = Some(Box::new(move |ev| {
            if matches!(ev, LiveEvent::Error { .. }) {
                saw_error.store(true, Ordering::Release);
            }
            emit_json(&ev);
        }));
    }
    let (stdin_ctl, stdin_monitor) = if flags.confirm_stdin {
        let (monitor, tx) = ChannelMonitor::new();
        let ctl = StdinControl::spawn(tx);
        io.confirm = Some(ctl.confirm_handler());
        io.stop_reason = Some(ctl.stop_reason());
        if flags.stdin_tasks {
            io.task_source = Some(ctl.task_source());
        }
        (Some(ctl), Some(monitor))
    } else {
        (None, None)
    };
    let print = |line: String| {
        if flags.events_json {
            eprintln!("{line}");
        } else {
            println!("{line}");
        }
    };
    // A bare run (no --text and no --stdin-tasks) only checks the connection:
    // it builds no screen backend at all (on Wayland that would open the
    // screen-share dialog and a PipeWire stream), so the fake ones stand in.
    let result = if a.fake || (a.text.is_none() && !a.stdin_tasks) {
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        let mut hooks = RunHooks::fake();
        if let Some(monitor) = stdin_monitor {
            hooks.user_events = user_monitor(monitor);
        }
        runner::run_with_io(CLIENT_NAME, &a, backends, hooks, io, print)
    } else {
        run_real_with_io(
            &a,
            io,
            stdin_ctl.as_ref(),
            stdin_monitor,
            flags.mouse_speed,
            flags.evdev_takeover,
            print,
        )
    };
    let err_msg = result.as_ref().err().cloned();
    let code = runner::exit_code(result);
    if flags.events_json {
        if let Some(message) = err_msg
            && !saw_error.load(Ordering::Acquire)
        {
            emit_json(&LiveEvent::Error { code: None, message });
        }
        emit_json(&LiveEvent::Done { exit_code: code });
    }
    code
}

/// `freefall-linux stop`: ask the running client to stop everything, from
/// another terminal or a key bound in the desktop's own settings.
pub fn stop_command(rest: &[String], path: Option<std::path::PathBuf>, output: &mut dyn FnMut(String)) -> i32 {
    if !rest.is_empty() {
        eprintln!("usage: freefall-linux stop");
        return 2;
    }
    let Some(path) = path else {
        eprintln!("error: no home folder, so there is no stop file");
        return 1;
    };
    match stopfile::request_stop(&path) {
        Ok(()) => {
            output(format!(
                "asked the running Freefall to stop (it checks {} every {} ms)",
                path.display(),
                stopfile::POLL.as_millis()
            ));
            0
        }
        Err(err) => {
            eprintln!("error: {err}");
            1
        }
    }
}

/// The Linux backends for this session.
pub fn real_backends(mode: Mode, private: Option<&str>) -> Result<Real, String> {
    real_backends_with_options(mode, private, input::MouseSpeed::default(), false)
}

/// The Linux backends for this session with an explicit pointer speed preset.
pub fn real_backends_with_speed(
    mode: Mode,
    private: Option<&str>,
    mouse_speed: input::MouseSpeed,
) -> Result<Real, String> {
    real_backends_with_options(mode, private, mouse_speed, false)
}

/// The Linux backends for this session with explicit pointer speed and opt-in
/// Wayland evdev physical takeover flags.
pub fn real_backends_with_options(
    mode: Mode,
    private: Option<&str>,
    mouse_speed: input::MouseSpeed,
    evdev_takeover: bool,
) -> Result<Real, String> {
    #[cfg(target_os = "linux")]
    {
        linux::build(mode, private, mouse_speed, evdev_takeover)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (mode, private, mouse_speed, evdev_takeover);
        Err("the real Linux backends run on Linux only; use --fake here".into())
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use freefall_client_core::backend::{Accessibility, AxAction, Input, Launcher};
    use freefall_client_core::plan::PlannedEvent;
    use freefall_client_core::privacy::{AxNode, ProcessProbe};
    use freefall_client_core::protocol::AxElement;

    use crate::display::{self, DisplayServer};
    use crate::proc::ProcProbe;
    use crate::target::{self, Candidate};

    /// Decorates any Linux `Input` backend with the shell-free desktop/URL
    /// launcher and native OS primitives (MPRIS2, WM, clipboard).
    struct LaunchableInput {
        inner: Box<dyn Input>,
        launcher: Box<dyn Launcher>,
        os_state_cache: Option<(Instant, Option<freefall_client_core::protocol::OsState>)>,
    }

    const OS_STATE_TTL: Duration = Duration::from_millis(300);

    impl Input for LaunchableInput {
        fn name(&self) -> &'static str {
            self.inner.name()
        }
        fn supports_open(&self) -> bool {
            true
        }
        fn open_target(&mut self, target: &str) -> Result<Option<String>, String> {
            self.os_state_cache = None;
            self.launcher.open(target).map(Some)
        }
        fn supports_os_primitives(&self) -> bool {
            true
        }
        fn os_state(&mut self) -> Option<freefall_client_core::protocol::OsState> {
            if let Some((at, ref cached)) = self.os_state_cache
                && at.elapsed() < OS_STATE_TTL
            {
                return cached.clone();
            }
            let state = freefall_client_core::protocol::OsState {
                active_window: wm::active_window(),
                media: mpris::list_players(),
                audio_active: mpris::audio_active(),
            };
            let result = if state.active_window.is_none() && state.media.is_empty() && state.audio_active.is_none() {
                None
            } else {
                Some(state)
            };
            self.os_state_cache = Some((Instant::now(), result.clone()));
            result
        }
        fn run_os_primitive(
            &mut self,
            op: &freefall_client_core::backend::OsPrimitive,
        ) -> Result<serde_json::Value, String> {
            use freefall_client_core::backend::OsPrimitive;
            use serde_json::json;
            match op {
                OsPrimitive::MediaPlay { player } => {
                    let p = mpris::play(player.as_deref())?;
                    self.os_state_cache = None;
                    Ok(json!({"via": "mpris", "action": "play", "player": p}))
                }
                OsPrimitive::MediaPause { player } => {
                    let p = mpris::pause(player.as_deref())?;
                    self.os_state_cache = None;
                    Ok(json!({"via": "mpris", "action": "pause", "player": p}))
                }
                OsPrimitive::MediaNext { player } => {
                    let p = mpris::next(player.as_deref())?;
                    self.os_state_cache = None;
                    Ok(json!({"via": "mpris", "action": "next", "player": p}))
                }
                OsPrimitive::MediaPrevious { player } => {
                    let p = mpris::previous(player.as_deref())?;
                    self.os_state_cache = None;
                    Ok(json!({"via": "mpris", "action": "previous", "player": p}))
                }
                OsPrimitive::MediaSeek { seconds, player } => {
                    let p = mpris::seek(*seconds, player.as_deref())?;
                    self.os_state_cache = None;
                    Ok(json!({"via": "mpris", "action": "seek", "player": p, "seconds": seconds}))
                }
                OsPrimitive::WindowList => {
                    let windows: Vec<serde_json::Value> = wm::list_windows()
                        .into_iter()
                        .map(|w| {
                            json!({
                                "title": w.title,
                                "wm_class": w.wm_class,
                                "pid": w.pid,
                                "active": w.active,
                            })
                        })
                        .collect();
                    Ok(json!({"via": "wm", "windows": windows}))
                }
                OsPrimitive::WindowFocus { query } => {
                    let w = wm::focus_window(query)?;
                    self.os_state_cache = None;
                    Ok(json!({
                        "via": "wm",
                        "focused": {
                            "title": w.title,
                            "wm_class": w.wm_class,
                            "pid": w.pid,
                        }
                    }))
                }
                OsPrimitive::ClipboardRead => {
                    let r = clipboard::read()?;
                    Ok(json!({
                        "via": "clipboard",
                        "text": r.text,
                        "truncated": r.truncated,
                        "chars": r.chars,
                    }))
                }
                OsPrimitive::ClipboardWrite { text } => {
                    let r = clipboard::write(text)?;
                    Ok(json!({
                        "via": "clipboard",
                        "chars": r.chars,
                        "bytes": r.bytes,
                    }))
                }
            }
        }
        fn post(
            &mut self,
            events: &[PlannedEvent],
            mode: Mode,
            target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            self.inner.post(events, mode, target)
        }
        fn held(&self) -> Vec<String> {
            self.inner.held()
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            self.inner.release_all()
        }
        fn let_go(&mut self) -> Result<Vec<String>, String> {
            self.inner.let_go()
        }
    }

    /// How long `--private NAME` waits for the app to register on the AT-SPI
    /// bus after `DbusSource::connect` turned accessibility on, and how often
    /// it looks (see [`target::resolve_waiting`]).
    const REGISTER_WAIT: std::time::Duration = std::time::Duration::from_secs(5);
    const REGISTER_POLL: std::time::Duration = std::time::Duration::from_millis(250);

    fn atspi_candidates(src: &mut atspi_dbus::DbusSource, probe: &ProcProbe) -> Vec<Candidate> {
        src.app_names()
            .into_iter()
            .filter_map(|(pid, name)| {
                let start_time = probe.start_time(pid)?;
                let mut names = crate::proc::names(pid);
                names.push(name);
                Some(Candidate {
                    binding: TargetBinding { pid, start_time },
                    names,
                })
            })
            .collect()
    }

    pub fn build(
        mode: Mode,
        private: Option<&str>,
        mouse_speed: input::MouseSpeed,
        evdev_takeover: bool,
    ) -> Result<Real, String> {
        let server = display::detect(&|k| std::env::var(k).ok());
        let probe = ProcProbe;
        let (keys_monitor, tx) = ChannelMonitor::new();
        let mut stops = StopMethods::default();
        let mut monitors = Vec::new();
        // AT-SPI is required in Private mode. In full-screen Drive mode, try
        // connecting in focus-only mode so password-field detection works
        // without reading full application trees; fall back to NoAccessibility
        // (fail-closed) when the bus is unavailable.
        let mut atspi = match private {
            Some(_) => Some(
                atspi_dbus::DbusSource::connect()
                    .map_err(|err| format!("Private mode needs the AT-SPI bus (at-spi2-core): {err}"))?,
            ),
            None if mode == Mode::Drive => atspi_dbus::DbusSource::connect().ok(),
            None => None,
        };
        match server {
            DisplayServer::None => Err("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)".into()),
            DisplayServer::X11 => {
                let x = x11::X11::connect()?;
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        let mut candidates = x.candidates(&probe);
                        candidates.extend(atspi_candidates(a, &probe));
                        candidates
                    })?),
                    _ => None,
                };
                let capture = x11::X11Capture::new(x, target)?;
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(LaunchableInput {
                        inner: Box::new(x11::XTestInput::new(x11::X11::connect()?)?),
                        launcher: Box::new(launcher::LinuxLauncher),
                        os_state_cache: None,
                    })
                } else {
                    Box::new(input::ElementsOnly)
                };
                match x11::start_monitor(tx) {
                    Ok(()) => {
                        stops.esc_twice = true;
                        monitors.push(keys_monitor);
                    }
                    Err(err) => stops.missing.push(format!("Esc twice: {err}")),
                }
                add_stop_file(stopfile::default_path(), true, &mut stops, &mut monitors);
                let (monitor, monitor_error) = joined(monitors, &stops);
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi, private.is_some()),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                    stops,
                })
            }
            DisplayServer::Wayland => {
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        atspi_candidates(a, &probe)
                    })?),
                    _ => None,
                };
                // The window token is kept per --private name (`restore`).
                let window_for = private.filter(|_| target.is_some());
                let mut session = portal_dbus::Portal::connect()?.start(window_for, mode == Mode::Drive)?;
                let frames = frame_source(
                    session.fd.take().ok_or("no PipeWire remote")?,
                    &session.stream,
                    target.is_some(),
                )?;
                let session = std::rc::Rc::new(session);
                let capture = portal_dbus::PortalCapture::new(session.clone(), frames, target)?;
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(LaunchableInput {
                        inner: Box::new(portal_dbus::RemoteInput::new(session, target.is_some(), mouse_speed)),
                        launcher: Box::new(launcher::LinuxLauncher),
                        os_state_cache: None,
                    })
                } else {
                    Box::new(input::ElementsOnly)
                };
                // The stop shortcut where the compositor binds one; the stop
                // file and SIGUSR1 everywhere (GNOME without an app id or
                // before 48, Hyprland). With neither, acting modes are refused.
                match portal_dbus::start_shortcut_monitor(tx) {
                    Ok(keys) => {
                        stops.shortcut = Some(keys);
                        monitors.push(keys_monitor);
                    }
                    Err(err) => stops.missing.push(format!("the stop shortcut: {err}")),
                }
                if evdev_takeover {
                    let (evdev_monitor, evdev_tx) = ChannelMonitor::new();
                    match evdev_monitor::start_monitor(evdev_tx) {
                        Ok(()) => {
                            stops.esc_twice = true;
                            monitors.push(evdev_monitor);
                        }
                        Err(err) => stops.missing.push(format!("physical takeover (evdev): {err}")),
                    }
                }
                add_stop_file(stopfile::default_path(), true, &mut stops, &mut monitors);
                let (monitor, monitor_error) = joined(monitors, &stops);
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi, private.is_some()),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                    stops,
                })
            }
        }
    }

    fn ax_backend(atspi: Option<atspi_dbus::DbusSource>, is_private: bool) -> Box<dyn Accessibility> {
        match (atspi, is_private) {
            (Some(src), true) => Box::new(ax::AtspiAx::new(src, Box::new(ProcProbe))),
            (Some(src), false) => Box::new(ax::AtspiActiveWindow::new(src, Box::new(ProcProbe))),
            (None, _) => Box::new(NoAccessibility),
        }
    }

    /// Full screen: no target, so no app's tree is ever read.
    struct NoAccessibility;

    impl Accessibility for NoAccessibility {
        fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
            Err("no_target_app".into())
        }
    }

    #[cfg(feature = "pipewire")]
    fn frame_source(
        fd: zbus::zvariant::OwnedFd,
        stream: &crate::portal::Stream,
        private: bool,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Ok(Box::new(pw::PipeWireFrames::start(fd, stream, private)?))
    }

    #[cfg(not(feature = "pipewire"))]
    fn frame_source(
        _fd: zbus::zvariant::OwnedFd,
        _stream: &crate::portal::Stream,
        _private: bool,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Err("this build has no PipeWire support (Wayland capture); rebuild with --features pipewire".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::protocol::platform_of;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn max_width_is_taken_out_before_the_shared_parser() {
        // public #1225: a slow local model answers with smaller screenshots.
        let (rest, width) = take_max_width(s(&["--mode", "guide", "--max-width", "1280", "--text", "hi"])).unwrap();
        assert_eq!(rest, s(&["--mode", "guide", "--text", "hi"]));
        assert_eq!(width, Some(1280));
        assert!(runner::parse_args(&rest).is_ok(), "the shared parser never sees it");
        let (rest, width) = take_max_width(s(&["--fake"])).unwrap();
        assert_eq!((rest, width), (s(&["--fake"]), None));
        // The last one wins, as for the shared flags.
        assert_eq!(
            take_max_width(s(&["--max-width", "800", "--max-width", "960"]))
                .unwrap()
                .1,
            Some(960)
        );
        for bad in [
            &["--max-width"][..],
            &["--max-width", "0"],
            &["--max-width", "100"],
            &["--max-width", "wide"],
        ] {
            assert!(take_max_width(s(bad)).is_err(), "{bad:?}");
        }
        assert!(MAX_WIDTH_USAGE.contains("--max-width"));
    }

    #[test]
    fn linux_flags_strip_events_json_and_confirm_stdin() {
        let (rest, flags) = take_linux_flags(s(&[
            "--events-json",
            "--mode",
            "guide",
            "--confirm-stdin",
            "--drive-consent",
            "--stdin-tasks",
            "--max-width",
            "1280",
            "--jpeg-quality",
            "90",
            "--no-active-monitor-only",
            "--mouse-speed",
            "balanced",
            "--evdev-takeover",
            "--enable-draw",
            "--text",
            "hi",
        ]))
        .unwrap();
        assert_eq!(rest, s(&["--mode", "guide", "--text", "hi"]));
        assert_eq!(
            flags,
            LinuxFlags {
                max_width: Some(1280),
                jpeg_quality: Some(90),
                active_monitor_only: Some(false),
                events_json: true,
                confirm_stdin: true,
                drive_consent: true,
                stdin_tasks: true,
                mouse_speed: input::MouseSpeed::Balanced,
                evdev_takeover: true,
                enable_draw: true,
            }
        );
        assert!(validate_linux_flags(&flags).is_ok());
        assert!(runner::parse_args(&rest).is_ok());
        assert!(take_linux_flags(s(&["--mouse-speed", "deliberate"])).is_ok());
        assert!(take_linux_flags(s(&["--mouse-speed", "turbo"])).is_err());
        assert!(take_linux_flags(s(&["--mouse-speed"])).is_err());
        assert_eq!(
            take_linux_flags(s(&["--jpeg-quality=75"])).unwrap().1.jpeg_quality,
            Some(75)
        );
        assert!(take_linux_flags(s(&["--jpeg-quality", "49"])).is_err());
        assert!(take_linux_flags(s(&["--jpeg-quality", "96"])).is_err());
        assert!(take_linux_flags(s(&["--jpeg-quality"])).is_err());
        assert_eq!(
            take_linux_flags(s(&["--active-monitor-only"]))
                .unwrap()
                .1
                .active_monitor_only,
            Some(true)
        );
        assert_eq!(
            take_linux_flags(s(&["--active-monitor-only=false"]))
                .unwrap()
                .1
                .active_monitor_only,
            Some(false)
        );
        assert!(take_linux_flags(s(&["--active-monitor-only=maybe"])).is_err());
        assert_eq!(resolve_jpeg_quality(None, None), Ok(85));
        assert_eq!(resolve_jpeg_quality(None, Some("92")), Ok(92));
        assert_eq!(resolve_jpeg_quality(Some(70), Some("92")), Ok(70));
        assert!(resolve_jpeg_quality(None, Some("40")).is_err());
        assert_eq!(resolve_active_monitor_only(None, None), Ok(true));
        assert_eq!(resolve_active_monitor_only(None, Some("false")), Ok(false));
        assert_eq!(resolve_active_monitor_only(None, Some("0")), Ok(false));
        assert_eq!(resolve_active_monitor_only(Some(true), Some("false")), Ok(true));
        assert!(resolve_active_monitor_only(None, Some("invalid")).is_err());
        let (rest, flags) = take_linux_flags(s(&["--fake"])).unwrap();
        assert_eq!(rest, s(&["--fake"]));
        assert_eq!(flags, LinuxFlags::default());
        assert!(JPEG_QUALITY_USAGE.contains("--jpeg-quality"));
        assert!(ACTIVE_MONITOR_ONLY_USAGE.contains("--active-monitor-only"));
        assert!(EVENTS_JSON_USAGE.contains("--events-json"));
        assert!(CONFIRM_STDIN_USAGE.contains("--confirm-stdin"));
        assert!(DRIVE_CONSENT_USAGE.contains("--drive-consent"));
        assert!(STDIN_TASKS_USAGE.contains("--stdin-tasks"));
        assert!(MOUSE_SPEED_USAGE.contains("--mouse-speed"));
        assert!(EVDEV_TAKEOVER_USAGE.contains("--evdev-takeover"));
    }

    #[test]
    fn drive_consent_and_stdin_tasks_fail_closed_without_required_flags() {
        let no_confirm = LinuxFlags {
            drive_consent: true,
            ..LinuxFlags::default()
        };
        assert!(
            validate_linux_flags(&no_confirm)
                .unwrap_err()
                .contains("--confirm-stdin")
        );

        let with_confirm = LinuxFlags {
            drive_consent: true,
            confirm_stdin: true,
            ..LinuxFlags::default()
        };
        assert!(validate_linux_flags(&with_confirm).is_ok());
        let mut a = runner::parse_args_with_options(&s(&["--mode", "drive"]), true).unwrap();
        a.drive_consent = with_confirm.drive_consent && with_confirm.confirm_stdin;
        assert_eq!(a.mode, Mode::Drive);
        assert!(a.drive_consent);
        assert!(runner::parse_args(&s(&["--mode", "drive"])).is_err());

        for missing in [
            LinuxFlags {
                stdin_tasks: true,
                events_json: true,
                confirm_stdin: false,
                ..LinuxFlags::default()
            },
            LinuxFlags {
                stdin_tasks: true,
                events_json: false,
                confirm_stdin: true,
                ..LinuxFlags::default()
            },
            LinuxFlags {
                stdin_tasks: true,
                events_json: false,
                confirm_stdin: false,
                ..LinuxFlags::default()
            },
        ] {
            assert!(validate_linux_flags(&missing).is_err(), "{missing:?}");
        }
    }

    #[test]
    fn stdin_state_queues_tasks_cancel_quit_and_eof() {
        let mut st = StdinState::default();
        assert_eq!(st.take_task_signal(), TaskSignal::None);
        assert_eq!(st.feed_line(r#"{"op":"task","text":"open files"}"#), Ok(false));
        assert_eq!(
            st.feed_line(r#"{"op":"task","text":"then search","queue":true}"#),
            Ok(false)
        );
        assert_eq!(st.feed_line(r#"{"op":"steer","text":"from Madrid"}"#), Ok(false));
        assert_eq!(
            st.feed_line(r#"{"op":"live.start","provider":"gemini-live:gemini-live-1","speak":true}"#),
            Ok(false)
        );
        assert_eq!(st.feed_line(r#"{"op":"audio.chunk","pcm_b64":"AAECAw=="}"#), Ok(false));
        assert_eq!(st.feed_line(r#"{"op":"live.stop"}"#), Ok(false));
        assert_eq!(st.feed_line(r#"{"op":"cancel"}"#), Ok(false));
        assert_eq!(st.feed_line(r#"{"op":"quit"}"#), Ok(false));
        assert!(!st.stop);
        assert_eq!(st.take_consent(0), Some(false), "quit denies pending consent");
        assert_eq!(st.take_confirm("k_1", 0), Some(false), "quit denies pending confirm");
        assert_eq!(st.take_task_signal(), TaskSignal::Task("open files".into()));
        assert_eq!(st.take_task_signal(), TaskSignal::TaskQueued("then search".into()));
        assert_eq!(st.take_task_signal(), TaskSignal::Steer("from Madrid".into()));
        assert_eq!(
            st.take_task_signal(),
            TaskSignal::LiveStart {
                provider: Some("gemini-live:gemini-live-1".into()),
                speak: true,
            }
        );
        assert_eq!(
            st.take_task_signal(),
            TaskSignal::AudioChunk {
                pcm_b64: "AAECAw==".into(),
            }
        );
        assert_eq!(st.take_task_signal(), TaskSignal::LiveStop);
        assert_eq!(st.take_task_signal(), TaskSignal::Cancel);
        assert_eq!(st.take_task_signal(), TaskSignal::Quit);
        st.closed = true;
        assert_eq!(st.take_task_signal(), TaskSignal::Eof);
    }

    #[test]
    fn stdin_state_fails_closed_on_eof_invalid_mismatch_and_stop() {
        let mut st = StdinState::default();
        assert_eq!(st.take_consent(0), None);
        assert_eq!(st.feed_line(r#"{"op":"consent","approved":true}"#), Ok(false));
        st.closed = true;
        assert_eq!(
            st.take_consent(0),
            Some(true),
            "already-received approval survives clean EOF"
        );
        assert_eq!(st.take_consent(0), Some(false), "EOF without pending consent denies");

        let mut st = StdinState::default();
        assert_eq!(st.take_confirm("k_1", 0), None);
        assert!(st.feed_line("{broken").is_err());
        assert_eq!(st.take_confirm("k_1", 0), Some(false), "invalid JSON fails closed");

        let mut st = StdinState::default();
        let inv = st.invalid_seq;
        assert_eq!(
            st.feed_line(r#"{"op":"confirm","confirm_id":"k_other","approved":true}"#),
            Ok(false)
        );
        assert_eq!(st.take_confirm("k_1", inv), Some(false), "mismatched id fails closed");

        let mut st = StdinState::default();
        assert_eq!(
            st.feed_line(r#"{"op":"confirm","confirm_id":"k_1","approved":true}"#),
            Ok(false)
        );
        assert_eq!(st.take_confirm("k_1", 0), Some(true));

        let mut st = StdinState::default();
        assert_eq!(st.feed_line(r#"{"op":"stop"}"#), Ok(true));
        assert_eq!(st.take_consent(0), Some(false));
        assert_eq!(st.take_confirm("k_1", 0), Some(false));
    }

    #[test]
    fn the_frame_width_defaults_to_1920_and_follows_the_flag() {
        assert_eq!(pixels::MAX_FRAME_WIDTH, 1920);
        let before = pixels::frame_width();
        pixels::set_frame_width(1280);
        let canvas = pixels::Canvas::black(1920, 1080);
        let fitted = canvas.fit_width(pixels::frame_width());
        assert_eq!((fitted.width, fitted.height), (1280, 720), "exact bilinear resize");
        pixels::set_frame_width(before);
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-linux/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn disclosure_platform_and_the_stop_monitor_rule() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        let x11 = StopMethods {
            esc_twice: true,
            ..Default::default()
        };
        assert!(disclosure(&full, &x11).contains("full screen") && disclosure(&full, &x11).contains("Esc twice"));
        let private = runner::parse_args(&["--private".to_string(), "gedit".to_string()]).unwrap();
        assert!(disclosure(&private, &x11).contains("only the windows of gedit"));
        // Wayland without a bound shortcut names only what works.
        let file_only = StopMethods {
            stop_file: Some("/h/.freefall/stop".into()),
            ..Default::default()
        };
        let d = disclosure(&private, &file_only);
        assert!(d.contains("freefall-linux stop") && !d.contains("Esc twice"), "{d}");
        assert_eq!(platform_of(CLIENT_NAME), Some("linux"));
        assert!(require_monitor(Mode::DryRun, None).is_ok());
        assert!(require_monitor(Mode::Guide, None).is_ok());
        assert!(
            require_monitor(Mode::Background, None)
                .unwrap_err()
                .contains("stop the agent")
        );
        assert!(require_monitor(Mode::Background, Some(ChannelMonitor::new().0)).is_ok());
        // public #906: the portal's reason reaches the refusal.
        let why = require_monitor(Mode::Background, None).unwrap_err();
        let full = with_cause(why.clone(), Some("An app id is required".into()));
        assert!(
            full.starts_with(&why) && full.ends_with(": An app id is required"),
            "{full}"
        );
        assert_eq!(with_cause(why.clone(), None), why);
        let (m, tx) = ChannelMonitor::new();
        let mut poll = user_monitor(m);
        tx.send(monitor::Signal::Stop).unwrap();
        let events = poll();
        assert_eq!(events.len(), 2, "a stop reaches the session as Esc twice");
        assert!(poll().is_empty());
        #[cfg(not(target_os = "linux"))]
        assert!(real_backends(Mode::DryRun, None).err().unwrap().contains("Linux only"));
    }

    use freefall_client_core::Client;
    use freefall_client_core::transport::MemTransport;

    fn scratch(name: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("freefall-linux-stop-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        d
    }

    /// A Background session on the fake backends, with `monitor` as its
    /// user monitor.
    fn background_client(monitor: ChannelMonitor) -> (Client<MemTransport>, MemTransport) {
        use freefall_client_core::ClientConfig;
        use freefall_client_core::transport::{Transport, mem_pair};
        let (client_end, mut brain) = mem_pair();
        let created = r#"{"type":"session.created","id":"e","session":"s_1","ts":1.0,"data":{"session":"s_1","brain":"freefall/0.3"}}"#;
        brain.send_text(created.into()).unwrap();
        let mut cfg = ClientConfig::new(CLIENT_NAME);
        cfg.mode = Mode::Background;
        let mut c = Client::new(cfg, client_end, fakes::backends(Some(FAKE_TARGET)).0);
        c.set_user_monitor(user_monitor(monitor));
        c.start(std::time::Duration::from_secs(1)).unwrap();
        (c, brain)
    }

    fn stops_within(c: &mut Client<MemTransport>) -> bool {
        use freefall_client_core::safety::Decision;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while std::time::Instant::now() < deadline {
            if c.poll_user().unwrap() == Decision::KillAll {
                return c.stopped();
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        false
    }

    #[test]
    fn without_a_stop_shortcut_background_mode_runs_and_freefall_linux_stop_stops_it() {
        // public #820, #2392: no shortcut bound (an app id is required, or
        // Hyprland bound no keys). The stop file alone is a way to stop.
        let d = scratch("file");
        let path = d.join(".freefall").join(stopfile::FILE);
        let mut stops = StopMethods::default();
        stops
            .missing
            .push("the stop shortcut: the compositor bound no keys to the stop shortcut".into());
        let mut monitors = Vec::new();
        add_stop_file(Some(path.clone()), false, &mut stops, &mut monitors);
        assert_eq!(stops.stop_file.as_deref(), Some(path.as_path()));
        let lines = stops.lines();
        assert!(lines[0].contains("freefall-linux stop"), "{lines:?}");
        assert!(
            lines[1].contains("bound no keys"),
            "the missing shortcut is named: {lines:?}"
        );
        let (monitor, error) = joined(monitors, &stops);
        assert_eq!(error, None);
        let monitor = require_monitor(Mode::Background, monitor).expect("Background mode is allowed");
        let (mut c, _brain) = background_client(monitor);
        assert_eq!(c.poll_user().unwrap(), freefall_client_core::safety::Decision::Ignore);
        let mut out = Vec::new();
        assert_eq!(stop_command(&[], Some(path.clone()), &mut |l| out.push(l)), 0);
        assert!(out[0].starts_with("asked the running Freefall to stop"), "{out:?}");
        assert!(stops_within(&mut c), "the stop file stops everything");
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn esc_twice_still_stops_next_to_the_stop_file() {
        let d = scratch("esc");
        let (keys, keys_tx) = ChannelMonitor::new();
        let mut stops = StopMethods {
            esc_twice: true,
            ..Default::default()
        };
        let mut monitors = vec![keys];
        add_stop_file(Some(d.join(stopfile::FILE)), false, &mut stops, &mut monitors);
        let (mut c, _brain) = background_client(require_monitor(Mode::Background, joined(monitors, &stops).0).unwrap());
        let esc = monitor::from_raw(monitor::XI_RAW_KEY_PRESS, 9, 3, &[9], &[], 0.1).unwrap();
        keys_tx.send(monitor::Signal::User(esc)).unwrap();
        keys_tx.send(monitor::Signal::User(esc)).unwrap();
        assert!(stops_within(&mut c), "Esc twice");
        // The shortcut or X11 side dying is a stop too, as before.
        let (keys, keys_tx) = ChannelMonitor::new();
        let mut monitors = vec![keys];
        add_stop_file(Some(d.join(stopfile::FILE)), false, &mut stops, &mut monitors);
        let (mut c, _brain) = background_client(require_monitor(Mode::Background, joined(monitors, &stops).0).unwrap());
        drop(keys_tx);
        assert!(stops_within(&mut c), "a dead key monitor stops everything");
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn with_no_stop_at_all_background_is_still_refused_with_every_reason() {
        let mut stops = StopMethods::default();
        stops.missing.push("the stop shortcut: An app id is required".into());
        add_stop_file(None, false, &mut stops, &mut Vec::new());
        let (monitor, error) = joined(Vec::new(), &stops);
        let why = require_monitor(Mode::Background, monitor).unwrap_err();
        let full = with_cause(why, error);
        assert!(
            full.contains("An app id is required") && full.contains("no home folder"),
            "{full}"
        );
        assert_eq!(stops.lines()[0], "stop: no way to stop the agent is active");
        assert_eq!(stop_command(&["now".into()], None, &mut |_| {}), 2);
        assert_eq!(stop_command(&[], None, &mut |_| {}), 1);
    }

    #[test]
    fn a_dry_run_without_a_stop_monitor_keeps_running() {
        use freefall_client_core::safety::Decision;
        use freefall_client_core::transport::{Transport, mem_pair};
        use freefall_client_core::{Client, ClientConfig};
        use std::time::Duration;

        // Wayland without GlobalShortcuts, or a cancelled bind dialog: no monitor.
        for mode in [Mode::DryRun, Mode::Guide] {
            let (client_end, mut brain) = mem_pair();
            let created = r#"{"type":"session.created","id":"e","session":"s_1","ts":1.0,"data":{"session":"s_1","brain":"freefall/0.2"}}"#;
            brain.send_text(created.into()).unwrap();
            let mut cfg = ClientConfig::new(CLIENT_NAME);
            cfg.mode = mode;
            let mut c = Client::new(cfg, client_end, fakes::backends(None).0);
            c.set_user_monitor(user_monitor(require_monitor(mode, None).unwrap()));
            c.start(Duration::from_secs(1)).unwrap();
            for frame in 1..=3 {
                assert_eq!(
                    c.poll_user().unwrap(),
                    Decision::Ignore,
                    "{} poll {frame}",
                    mode.as_str()
                );
                assert!(c.capture_once().unwrap(), "{} frame {frame} sent", mode.as_str());
            }
            assert!(!c.stopped());
        }
    }
}
