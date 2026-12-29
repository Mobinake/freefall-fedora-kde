//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends, TypedCheck};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, AxNode, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::brain::AxFocus;
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport, deadline_after};
use crate::typed::without_typed_text;

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Black out password manager windows in every frame (on by default;
    /// `--show-password-managers` turns it off).
    pub hide_password_managers: bool,
    /// Advertise the `draw` capability and emit overlay draw events (`--enable-draw`).
    pub enable_draw: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
            hide_password_managers: true,
            enable_draw: false,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

fn redact_cmd_for_log(line: &str) -> String {
    let cleaned = without_typed_text(line);
    cleaned.trim().chars().take(120).collect()
}

/// Classify an `open` target as URL vs app for `observed` protocol fields.
fn is_open_url(target: &str) -> bool {
    let lower = target.trim().to_ascii_lowercase();
    lower.starts_with("http://") || lower.starts_with("https://") || lower.starts_with("mailto:")
}

fn open_observed(requested: &str, opened: String) -> Value {
    if is_open_url(requested) || is_open_url(&opened) {
        json!({ "via": "open", "open": "url", "opened": opened })
    } else {
        json!({ "via": "open", "open": "app", "opened_app": &opened, "opened": opened })
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// Receives structured real-time session events (used by `--events-json`).
pub type EventSink = Box<dyn FnMut(LiveEvent)>;

/// Decides a brain `confirm.request` interactively (used by `--confirm-stdin`).
/// Implementations must fail closed (`false`) on EOF, error, mismatch, or timeout.
pub type ConfirmHandler = Box<dyn FnMut(&ConfirmRequest) -> bool>;

/// A real-time structured event emitted as JSONL when `--events-json` is active.
#[derive(Debug, Clone, PartialEq)]
pub enum LiveEvent {
    SessionCreated {
        session: String,
        brain: String,
        provider: Option<String>,
        decider: Option<String>,
        stt: Option<String>,
        verified: bool,
    },
    LabelUpdated {
        label: String,
        detail: Option<String>,
    },
    TaskUpdated {
        task_id: Value,
        state: String,
        title: String,
    },
    CommandResult {
        cmd_id: String,
        ok: bool,
        error: Option<String>,
    },
    Say {
        text: String,
    },
    SayPartial {
        text: String,
        withdrawn: bool,
    },
    Draw {
        verb: String,
        raw: String,
        args: Value,
        frame: Option<[u32; 2]>,
        region: Option<[f64; 4]>,
        element: Option<AxElement>,
    },
    InkDraw {
        shape: String,
        params: Value,
        color: Option<String>,
        ttl_ms: Option<u64>,
        frame: Option<[u32; 2]>,
        region: Option<[f64; 4]>,
    },
    ConfirmRequest {
        confirm_id: String,
        cmd_id: Option<String>,
        summary: String,
        countdown_s: f64,
    },
    ConsentRequired {
        recipients: Vec<String>,
        mode: String,
        private: Option<String>,
    },
    Error {
        code: Option<String>,
        message: String,
    },
    Stopped {
        reason: String,
    },
    LiveReady {
        mode: String,
    },
    TaskQueued {
        text: String,
        depth: usize,
    },
    TaskSteered {
        text: String,
        title: String,
    },
    LiveState {
        on: bool,
        provider: Option<String>,
        fps: Option<f64>,
        audio_rate: Option<u32>,
        error: Option<String>,
    },
    LiveTranscript {
        role: String,
        text: String,
        is_final: Option<bool>,
    },
    LiveActivity {
        who: String,
        active: bool,
        interrupted: Option<bool>,
    },
    VoiceOut {
        pcm_b64: String,
        sample_rate: u32,
    },
    TurnDone {
        ok: bool,
        error: Option<String>,
        actions: usize,
    },
    Done {
        exit_code: i32,
    },
}

impl LiveEvent {
    /// Serialize as a single compact JSON line (no trailing newline).
    pub fn to_json_line(&self) -> String {
        let value = match self {
            LiveEvent::SessionCreated {
                session,
                brain,
                provider,
                decider,
                stt,
                verified,
            } => json!({
                "event": "session.created",
                "session": session,
                "brain": brain,
                "provider": provider,
                "decider": decider,
                "stt": stt,
                "verified": verified,
            }),
            LiveEvent::LabelUpdated { label, detail } => json!({
                "event": "label.updated",
                "label": label,
                "detail": detail,
            }),
            LiveEvent::TaskUpdated { task_id, state, title } => json!({
                "event": "task.updated",
                "task_id": task_id,
                "state": state,
                "title": title,
            }),
            LiveEvent::CommandResult { cmd_id, ok, error } => json!({
                "event": "command.result",
                "cmd_id": cmd_id,
                "ok": ok,
                "error": error,
            }),
            LiveEvent::Say { text } => json!({
                "event": "say",
                "text": text,
            }),
            LiveEvent::SayPartial { text, withdrawn } => json!({
                "event": "say.partial",
                "text": text,
                "withdrawn": withdrawn,
            }),
            LiveEvent::Draw {
                verb,
                raw,
                args,
                frame,
                region,
                element,
            } => {
                let mut v = json!({
                    "event": "draw",
                    "verb": verb,
                    "raw": raw,
                    "args": args,
                });
                if let Some(frame) = frame {
                    v["frame"] = json!(frame);
                }
                if let Some(region) = region {
                    v["region"] = json!(region);
                }
                if let Some(element) = element {
                    v["element"] = json!(element);
                }
                v
            }
            LiveEvent::InkDraw {
                shape,
                params,
                color,
                ttl_ms,
                frame,
                region,
            } => {
                let mut v = json!({
                    "event": "ink.draw",
                    "shape": shape,
                    "params": params,
                });
                if let Some(color) = color {
                    v["color"] = json!(color);
                }
                if let Some(ttl_ms) = ttl_ms {
                    v["ttl_ms"] = json!(ttl_ms);
                }
                if let Some(frame) = frame {
                    v["frame"] = json!(frame);
                }
                if let Some(region) = region {
                    v["region"] = json!(region);
                }
                v
            }
            LiveEvent::ConfirmRequest {
                confirm_id,
                cmd_id,
                summary,
                countdown_s,
            } => json!({
                "event": "confirm.request",
                "confirm_id": confirm_id,
                "cmd_id": cmd_id,
                "summary": summary,
                "countdown_s": countdown_s,
            }),
            LiveEvent::ConsentRequired {
                recipients,
                mode,
                private,
            } => json!({
                "event": "consent.required",
                "recipients": recipients,
                "mode": mode,
                "private": private,
            }),
            LiveEvent::Error { code, message } => {
                let mut v = json!({
                    "event": "error",
                    "message": message,
                });
                if let Some(code) = code {
                    v["code"] = json!(code);
                }
                v
            }
            LiveEvent::Stopped { reason } => json!({
                "event": "stopped",
                "reason": reason,
            }),
            LiveEvent::LiveReady { mode } => json!({
                "event": "live.ready",
                "mode": mode,
            }),
            LiveEvent::TaskQueued { text, depth } => json!({
                "event": "task.queued",
                "text": text,
                "depth": depth,
            }),
            LiveEvent::TaskSteered { text, title } => json!({
                "event": "task.steered",
                "text": text,
                "title": title,
            }),
            LiveEvent::LiveState {
                on,
                provider,
                fps,
                audio_rate,
                error,
            } => {
                let mut v = json!({
                    "event": "live.state",
                    "on": on,
                });
                if let Some(provider) = provider {
                    v["provider"] = json!(provider);
                }
                if let Some(fps) = fps {
                    v["fps"] = json!(fps);
                }
                if let Some(audio_rate) = audio_rate {
                    v["audio_rate"] = json!(audio_rate);
                }
                if let Some(error) = error {
                    v["error"] = json!(error);
                }
                v
            }
            LiveEvent::LiveTranscript { role, text, is_final } => {
                let mut v = json!({
                    "event": "live.transcript",
                    "role": role,
                    "text": text,
                });
                if let Some(is_final) = is_final {
                    v["final"] = json!(is_final);
                }
                v
            }
            LiveEvent::LiveActivity {
                who,
                active,
                interrupted,
            } => {
                let mut v = json!({
                    "event": "live.activity",
                    "who": who,
                    "active": active,
                });
                if let Some(interrupted) = interrupted {
                    v["interrupted"] = json!(interrupted);
                }
                v
            }
            LiveEvent::VoiceOut { pcm_b64, sample_rate } => json!({
                "event": "voice.out",
                "pcm_b64": pcm_b64,
                "sample_rate": sample_rate,
            }),
            LiveEvent::TurnDone { ok, error, actions } => json!({
                "event": "turn.done",
                "ok": ok,
                "error": error,
                "actions": actions,
            }),
            LiveEvent::Done { exit_code } => json!({
                "event": "done",
                "exit_code": exit_code,
            }),
        };
        serde_json::to_string(&value).expect("LiveEvent serializes")
    }
}

/// Names the planner and users give the apps the real set shares, by the
/// process name a session binds (`--private`): the planner writes
/// `open "Calculator"` for the `CalculatorApp` it sees. Only decides whether
/// an `open` names the app already shared; it never widens what is shared.
const APP_NAMES: [(&str, &[&str]); 7] = [
    ("calculatorapp", &["calculator", "calc", "calculatrice"]),
    (
        "systemsettings",
        &["settings", "windows settings", "paramètres", "parametres"],
    ),
    (
        "explorer",
        &[
            "file explorer",
            "windows explorer",
            "explorateur de fichiers",
            "explorateur",
        ],
    ),
    ("notepad", &["bloc-notes", "bloc notes"]),
    ("gnome-calculator", &["calculator"]),
    ("gnome-text-editor", &["text editor"]),
    ("nautilus", &["files"]),
];

/// Whether `open "name"` names the app bound as `target`.
fn names_app(name: &str, target: &str) -> bool {
    let norm = |s: &str| {
        // `--private C:\Windows\System32\notepad.exe` is the app `notepad`.
        let s = s.trim().rsplit(['\\', '/']).next().unwrap_or_default().to_lowercase();
        let s = s.strip_suffix(".exe").unwrap_or(&s).to_string();
        s.strip_prefix("the ").unwrap_or(&s).trim().to_string()
    };
    let (name, target) = (norm(name), norm(target));
    name == target
        || APP_NAMES
            .iter()
            .any(|(process, names)| *process == target && names.contains(&name.as_str()))
}

/// A key name as the planner reads it: Return or Space, under any alias.
fn submit_key(key: &str) -> Option<&'static str> {
    match key {
        "return" | "enter" | "ret" | "↩" => Some("return"),
        "space" | "spacebar" => Some("space"),
        _ => None,
    }
}

/// Lines whose keys go into the focused field: typing, Return with any
/// modifiers (Ctrl+Return can submit a form), Space with Shift at most
/// (Ctrl+Space and Win+Space are shortcuts), pressed or held.
fn into_focused_field(line: &Line) -> bool {
    match line {
        Line::Type { .. } => true,
        Line::Press { keys } => {
            keys.iter().any(|k| submit_key(k) == Some("return"))
                || (keys.iter().any(|k| submit_key(k) == Some("space"))
                    && keys.iter().all(|k| submit_key(k) == Some("space") || k == "shift"))
        }
        Line::Hold { key } => submit_key(key).is_some(),
        _ => false,
    }
}

/// Typed text that leaves the field (Tab, backtab, Escape or another control
/// character but a line break) and then types or presses more.
fn leaves_field_then_types(line: &Line) -> bool {
    let Line::Type { text } = line else {
        return false;
    };
    let breaks = ['\n', '\r'];
    match text
        .char_indices()
        .find(|(_, ch)| ch.is_control() && !breaks.contains(ch))
    {
        Some((i, ch)) => text[i + ch.len_utf8()..]
            .chars()
            .any(|c| breaks.contains(&c) || !c.is_control()),
        None => false,
    }
}

fn parse_ax_point_query(env: &Envelope) -> Option<([i64; 2], Option<u32>)> {
    let arr = env.data.get("point")?.as_array()?;
    if arr.len() != 2 {
        return None;
    }
    let x = arr[0].as_i64()?;
    let y = arr[1].as_i64()?;
    let frame_seq = env
        .data
        .get("frame_seq")
        .and_then(Value::as_u64)
        .and_then(|v| u32::try_from(v).ok());
    Some(([x, y], frame_seq))
}

fn rects_overlap(a: [i64; 4], b: [i64; 4]) -> bool {
    if a[2] <= 0 || a[3] <= 0 || b[2] <= 0 || b[3] <= 0 {
        return false;
    }
    let a_right = a[0].saturating_add(a[2]);
    let a_bottom = a[1].saturating_add(a[3]);
    let b_right = b[0].saturating_add(b[2]);
    let b_bottom = b[1].saturating_add(b[3]);
    a[0] < b_right && a_right > b[0] && a[1] < b_bottom && a_bottom > b[1]
}

fn tree_has_secure_overlap(nodes: &[AxNode], target: TargetBinding, draw_rect: [i64; 4]) -> bool {
    nodes.iter().any(|n| {
        n.owner == Some(target)
            && ((n.secure && rects_overlap(draw_rect, n.rect))
                || tree_has_secure_overlap(&n.children, target, draw_rect))
    })
}

fn draw_bounding_rect(verb: &str, args: &Value, element: Option<&AxElement>) -> Option<[i64; 4]> {
    if let Some(el) = element {
        return Some([el.x, el.y, el.w, el.h]);
    }
    let gi = |k: &str| args.get(k).and_then(Value::as_i64);
    match verb {
        "box" | "highlight" | "ellipse" => Some([gi("x")?, gi("y")?, gi("w")?, gi("h")?]),
        "circle" => {
            let (x, y, r) = (gi("x")?, gi("y")?, gi("r")?);
            Some([
                x.saturating_sub(r),
                y.saturating_sub(r),
                r.saturating_mul(2),
                r.saturating_mul(2),
            ])
        }
        "line" | "arrow" => {
            let (x1, y1, x2, y2) = (gi("x1")?, gi("y1")?, gi("x2")?, gi("y2")?);
            let min_x = x1.min(x2);
            let min_y = y1.min(y2);
            let w = x1.abs_diff(x2).max(1) as i64;
            let h = y1.abs_diff(y2).max(1) as i64;
            Some([min_x, min_y, w, h])
        }
        "stroke" => {
            let pts = args.get("pts")?.as_array()?;
            let mut min_x = i64::MAX;
            let mut min_y = i64::MAX;
            let mut max_x = i64::MIN;
            let mut max_y = i64::MIN;
            for p in pts {
                let arr = p.as_array()?;
                let x = arr.first()?.as_i64()?;
                let y = arr.get(1)?.as_i64()?;
                min_x = min_x.min(x);
                min_y = min_y.min(y);
                max_x = max_x.max(x);
                max_y = max_y.max(y);
            }
            (min_x <= max_x).then(|| {
                [
                    min_x,
                    min_y,
                    max_x.saturating_sub(min_x).max(1),
                    max_y.saturating_sub(min_y).max(1),
                ]
            })
        }
        "pen" | "marker" => {
            let (mut cx, mut cy) = (gi("x")?, gi("y")?);
            let (mut min_x, mut min_y, mut max_x, mut max_y) = (cx, cy, cx, cy);
            for m in args.get("moves")?.as_array()? {
                let arr = m.as_array()?;
                cx = cx.saturating_add(arr.first()?.as_i64()?);
                cy = cy.saturating_add(arr.get(1)?.as_i64()?);
                min_x = min_x.min(cx);
                min_y = min_y.min(cy);
                max_x = max_x.max(cx);
                max_y = max_y.max(cy);
            }
            Some([
                min_x,
                min_y,
                max_x.saturating_sub(min_x).max(1),
                max_y.saturating_sub(min_y).max(1),
            ])
        }
        "step" | "label" | "card" | "text" | "answer" => Some([gi("x")?, gi("y")?, 1, 1]),
        _ => None,
    }
}

/// How long a subtle last-click feedback ring stays visible on captured frames.
pub const LAST_CLICK_RING_TTL: Duration = Duration::from_secs(10);

const KEEP_FRAMES: usize = 16;
const KEEP_TABLES: usize = 8;
/// How long after a command a focus read is sent again: the brain counts a
/// `client.state` focus only once it arrives 1.2 s after a line that may
/// have moved focus (`FOCUS_REPORT_LAG_S` in server/dispatch.py), plus room
/// for the result to reach it.
pub const FOCUS_SETTLE: Duration = Duration::from_millis(1500);

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// A posted line's `observed` with its typed-text read-back (public #3454):
/// `verified: true` when a fresh read showed the text, `verified: false` and
/// `unverified: <reason>` when the text went out but nothing showed that it
/// arrived. Absent when the line typed nothing the backend reads back.
fn typed_observed(mut observed: Value, check: Option<TypedCheck>) -> Value {
    match check {
        Some(TypedCheck::Verified) => observed["verified"] = json!(true),
        Some(TypedCheck::Unverified(why)) => {
            observed["verified"] = json!(false);
            observed["unverified"] = json!(why);
        }
        None => {}
    }
    observed
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

type ActiveTableCache = (String, Vec<AxElement>, Vec<AxElement>, [u32; 2], bool);

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    audio_seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    /// Only ax.query needs the mask, and it always uses the newest frame.
    last_keep: Option<Vec<[f64; 4]>>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    /// The last table sent, its gate-only rows (`privacy::gate_table`), and
    /// the frame size: the same again goes out as `unchanged`.
    last_table: Option<(Vec<AxElement>, Vec<AxElement>, [u32; 2])>,
    /// Last active-window table sent in full-screen Drive mode (includes app name).
    last_active_table: Option<ActiveTableCache>,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Successful Background actions not yet answered with a fresh frame (public #549).
    background_actions: u8,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// The last pixel click this client posted, with the frame it was in:
    /// a password field under it has focus for the `type` after it.
    clicked: Option<((i64, i64), Mapping)>,
    /// Global coordinates and time of the last executed pixel click, passed
    /// to capture backends so recent frames can draw a subtle feedback ring.
    last_click: Option<([f64; 2], Instant)>,
    /// The last element line acted on a password field (`focus #N`,
    /// `press #N`, a confirmed `type #N`).
    secure_focus: bool,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// Optional real-time structured event sink (`--events-json`).
    events: Option<EventSink>,
    /// Optional interactive confirmation handler (`--confirm-stdin`).
    confirm_handler: Option<ConfirmHandler>,
    /// Fast FNV-1a hash of the last sent JPEG frame (for adaptive dedup).
    last_frame_hash: Option<u64>,
    /// When the last frame was sent over the wire.
    last_frame_sent_at: Option<Instant>,
    /// When the last task start, steer, or executed command occurred (burst cadence).
    last_action_at: Option<Instant>,
    /// The id of the last command this client ran (`ax_focus.after_cmd`).
    last_ran: Option<String>,
    /// When it ran, and whether the focus read since was sent once that long
    /// ago that the brain counts it (`FOCUS_SETTLE`).
    last_ran_at: Option<Instant>,
    focus_settled: bool,
    /// The `ax_focus` of the last `client.state` sent (None: none, as before
    /// the first report).
    reported_focus: Option<AxFocus>,
    /// What [`Client::keep_alive`] read and did not act on, oldest first;
    /// `pump` hands it over before reading the socket again.
    unread: VecDeque<Result<Incoming, String>>,
    /// The hold reported in `client.state` while the Private-mode target has
    /// no window on screen: the reason and since when (public #3401).
    frames_held: Option<(String, f64)>,
}

/// `frames_held` while the Private-mode target has no window on screen. X11
/// and Windows list a minimized window and one on another desktop alike.
pub const WINDOW_AWAY: &str = "the window is minimized or on another desktop";

/// Messages `keep_alive` holds at most; past that it stops reading (TCP holds
/// the brain back) until `pump` catches up.
const KEEP_UNREAD: usize = 256;

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            audio_seq: 0,
            frames: VecDeque::new(),
            last_keep: None,
            guard,
            tables: VecDeque::new(),
            last_table: None,
            last_active_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            background_actions: 0,
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            monitor: None,
            clicked: None,
            last_click: None,
            secure_focus: false,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
            events: None,
            confirm_handler: None,
            last_frame_hash: None,
            last_frame_sent_at: None,
            last_action_at: None,
            last_ran: None,
            last_ran_at: None,
            focus_settled: true,
            reported_focus: None,
            unread: VecDeque::new(),
            frames_held: None,
        }
    }

    pub fn set_event_sink(&mut self, sink: EventSink) {
        self.events = Some(sink);
    }

    pub fn set_confirm_handler(&mut self, handler: ConfirmHandler) {
        self.confirm_handler = Some(handler);
    }

    pub fn emit_event(&mut self, event: LiveEvent) {
        if let Some(sink) = self.events.as_mut() {
            sink(event);
        }
    }

    /// Read the brain socket for up to `timeout` without acting on anything:
    /// reading is what answers the brain's keepalive pings (the WebSocket
    /// library sends the pong on its next read). What arrives is held for
    /// `pump`, so a wait outside the session loop (the consent question) keeps
    /// the session open and acts on nothing before the user said yes. Stops
    /// reading once the brain closed or the socket failed.
    pub fn keep_alive(&mut self, timeout: Duration) {
        if self.unread.len() >= KEEP_UNREAD || matches!(self.unread.back(), Some(Ok(Incoming::Closed)) | Some(Err(_))) {
            return;
        }
        match self.t.recv(timeout) {
            Ok(None) => {}
            Ok(Some(m)) => self.unread.push_back(Ok(m)),
            Err(e) => self.unread.push_back(Err(e)),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn record_action(&mut self) {
        if self.cfg.mode == Mode::Background {
            self.background_actions = self.background_actions.saturating_add(1);
        }
    }

    /// Successful Background actions since the last call, including those
    /// before a refusal (public #549: each gets a fresh frame).
    pub(crate) fn take_background_actions(&mut self) -> u8 {
        std::mem::take(&mut self.background_actions)
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() || self.b.ax.supports_active_window_table() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target or active window
        }
        if self.b.ax.supports_hit_test() {
            capabilities.push("ax.hit".to_string());
        }
        if target_app.is_none() && self.b.input.supports_open() {
            capabilities.push("open".to_string());
        }
        if self.cfg.enable_draw {
            capabilities.push("draw".to_string());
        }
        if self.b.input.supports_os_primitives() {
            for cap in ["media", "window", "clipboard"] {
                capabilities.push(cap.to_string());
            }
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let CaptureScope::Private { display, .. } = self.cfg.scope
            && let Some(index) = displays.iter().position(|d| d.id == display)
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        // No arithmetic that can panic (public #3210): a huge timeout does
        // not overflow the deadline, and the time left is zero, not a panic,
        // when the deadline passes between the check and the subtraction.
        let deadline = deadline_after(timeout);
        let left = || deadline.saturating_duration_since(Instant::now());
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(left()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(left()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.last_action_at = Some(Instant::now());
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    /// Send mid-flight steering feedback without cancelling the active task.
    pub fn send_steer(&mut self, text: &str) -> Result<(), String> {
        self.last_action_at = Some(Instant::now());
        self.send(ev::INPUT_STEER, &json!({ "text": text, "spoken": true }))
    }

    /// Start a direct Live Multimodal session on the brain.
    pub fn send_live_start(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        let mut data = serde_json::Map::new();
        if let Some(p) = provider.map(str::trim).filter(|p| !p.is_empty()) {
            data.insert("provider".into(), json!(p));
        }
        data.insert("speak".into(), json!(speak));
        self.send(ev::LIVE_START, &Value::Object(data))
    }

    /// Stop the active direct Live Multimodal session on the brain.
    pub fn send_live_stop(&mut self) -> Result<(), String> {
        self.send(ev::LIVE_STOP, &json!({}))
    }

    /// Send one base64-encoded PCM16 24 kHz mono audio chunk over the binary media socket.
    pub fn send_audio_chunk(&mut self, pcm_b64: &str) -> Result<(), String> {
        let pcm = base64_decode(pcm_b64)?;
        if pcm.is_empty() {
            return Ok(());
        }
        if pcm.len() % 2 != 0 {
            return Err("audio chunk must have even byte count for PCM16".into());
        }
        self.audio_seq = self.audio_seq.wrapping_add(1);
        self.t
            .send_binary(media::encode(MediaKind::AudioIn, self.now(), self.audio_seq, &pcm))
    }

    /// Elapsed time since the last task start, steer, or executed command.
    pub fn last_action_elapsed(&self) -> Option<Duration> {
        self.last_action_at.map(|t| t.elapsed())
    }

    /// Capture and send a frame only if its encoded bytes differ from the last
    /// sent frame or `max_unchanged_age` has elapsed.
    pub fn capture_if_changed(&mut self, max_unchanged_age: Duration) -> Result<bool, String> {
        self.capture_frame(Some(max_unchanged_age))
    }

    /// Clear per-turn action results and spoken output before starting a new
    /// turn on a persistent `--stdin-tasks` session.
    pub fn clear_turn_buffers(&mut self) {
        self.results.clear();
        self.said.clear();
        self.last_action_at = Some(Instant::now());
    }

    /// Cancel the currently running brain task without ending the session.
    /// Sends `computer.input.nack` with `scope: "cancel"` (any scope other than
    /// `"escape"` cancels only the active job on the server), clears queued
    /// commands, and releases held input while leaving `stopped` false.
    pub fn cancel_current_task(&mut self) -> Result<(), String> {
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: cancelled by the user".into()),
            observed: None,
        }));
        self.send(
            ev::INPUT_NACK,
            &json!({
                "scope": "cancel",
                "cmd_ids": cmd_ids,
                "released": released,
            }),
        )?;
        self.send_results()
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        self.capture_frame(None)
    }

    fn fnv1a_64(bytes: &[u8]) -> u64 {
        let mut h: u64 = 0xcbf29ce484222325;
        for &b in bytes {
            h ^= b as u64;
            h = h.wrapping_mul(0x100000001b3);
        }
        h
    }

    fn active_last_click(&mut self) -> Option<([f64; 2], Instant)> {
        match self.last_click {
            Some((pt, at)) if at.elapsed() < LAST_CLICK_RING_TTL => Some((pt, at)),
            Some(_) => {
                self.last_click = None;
                None
            }
            None => None,
        }
    }

    fn capture_frame(&mut self, dedup_max_age: Option<Duration>) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let mut plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                // Tell the brain at once: its last picture is old now. Its
                // settle waits 1.5 s after an action and the next turn
                // starts right after, so a later report came too late for
                // a window minimized just after a press (public #3401).
                if self.frames_held.is_none() {
                    self.frames_held = Some((WINDOW_AWAY.into(), self.now()));
                    let held = self.b.input.held();
                    self.send_state(held, Point { x: 0.0, y: 0.0 }, None)?;
                }
                return Ok(false);
            }
        };
        if self.cfg.hide_password_managers {
            // Read before the grab; the backend reads again after it (CapturePlan::hidden_after_grab).
            plan.hide = privacy::hidden_rects(
                &self.b.capture.password_manager_windows_for(plan.target_pid),
                plan.region,
            );
            plan.hide_password_managers = true;
        }
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        let last_click = self.active_last_click();
        self.b.capture.set_last_click(last_click);
        let frame = self.b.capture.grab(display, &plan)?;
        let monitor_rect = self.b.capture.last_monitor_rect();
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        let hash = Self::fnv1a_64(&frame.jpeg);
        if let Some(max_age) = dedup_max_age
            && self.last_frame_hash == Some(hash)
            && self.last_frame_sent_at.is_some_and(|t| t.elapsed() < max_age)
        {
            return Ok(false);
        }
        self.last_frame_hash = Some(hash);
        self.last_frame_sent_at = Some(Instant::now());
        if self.frames_held.take().is_some() {
            // The clear goes out before the frame: the brain counts only
            // frames that arrive after it as fresh.
            let held = self.b.input.held();
            self.send_state(held, Point { x: 0.0, y: 0.0 }, None)?;
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        // why: when a backend crops a combined multi-monitor desktop to one
        // monitor, coordinates and scale must match the cropped monitor rect.
        let effective_region = monitor_rect.map_or(plan.region, |m| m.map(|v| v as f64));
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / effective_region[2],
            changed_rect: frame.changed_rect,
            region: (private || monitor_rect.is_some()).then_some(effective_region),
            windows: plan.windows,
            captured: Some(captured),
            monitor_rect,
            os_state: self.b.input.os_state(),
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: effective_region,
                frame: size,
            },
        ));
        self.last_keep = plan.keep;
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, effective_region, size)?;
        } else if self.b.ax.supports_active_window_table() {
            self.send_active_window_table(seq, effective_region, size)?;
        }
        Ok(true)
    }

    fn send_active_window_table(&mut self, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let Ok(Some(active)) = self.b.ax.active_window_tree(region, size) else {
            return Ok(());
        };
        let read_t = Some(self.now());
        let (elements, table_truncated) = privacy::element_table(&active.nodes, active.binding, size);
        let truncated = active.truncated || table_truncated;
        let offscreen = privacy::gate_table(&active.nodes, active.binding, size, &elements);
        if self.last_active_table.as_ref()
            == Some(&(
                active.app_name.clone(),
                elements.clone(),
                offscreen.clone(),
                size,
                truncated,
            ))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    app: Some(active.app_name),
                    covered: None,
                    elements: None,
                    truncated: truncated.then_some(true),
                    unchanged: Some(true),
                    offscreen: None,
                    read_t,
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_active_table = Some((
            active.app_name.clone(),
            elements.clone(),
            offscreen.clone(),
            size,
            truncated,
        ));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                app: Some(active.app_name),
                covered: None,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
                offscreen: (!offscreen.is_empty()).then_some(offscreen),
                read_t,
            },
        )
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        let read_t = Some(self.now());
        self.report_focus(&tree, target)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        let offscreen = privacy::gate_table(&tree, target, size, &elements);
        if self.last_table.as_ref() == Some(&(elements.clone(), offscreen.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    app: None,
                    covered: None,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                    offscreen: None,
                    read_t,
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), offscreen.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                app: None,
                covered: None,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
                offscreen: (!offscreen.is_empty()).then_some(offscreen),
                read_t,
            },
        )
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.unread.pop_front() {
            Some(unread) => Some(unread?),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(bytes)) => {
                if let Ok((MediaKind::VoiceOut, _ts, _seq, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                {
                    self.emit_event(LiveEvent::VoiceOut {
                        pcm_b64: base64_encode(payload),
                        sample_rate: 24000,
                    });
                }
                return Ok(None);
            }
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        if let BrainEvent::AxQuery(q) = &event
            && let Ok(env) = serde_json::from_str::<Envelope>(&text)
            && let Some((point, frame_seq)) = parse_ax_point_query(&env)
        {
            self.handle_ax_hit_query(&q.query_id, point, frame_seq)?;
            return Ok(Some(event));
        }
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle_ax_hit_query(&mut self, query_id: &str, point: [i64; 2], frame_seq: Option<u32>) -> Result<(), String> {
        let app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mapping = match frame_seq {
            Some(seq) => self.frames.iter().find(|(s, _)| *s == seq).map(|(_, m)| *m),
            None => self.frames.back().map(|(_, m)| *m),
        };
        let Some(m) = mapping else {
            return self.send(
                ev::AX_RESULT,
                &json!({
                    "query_id": query_id,
                    "app": app,
                    "elements": [],
                }),
            );
        };
        let hit = if self.b.ax.supports_hit_test() {
            self.b.ax.hit_at(point, m.region, m.frame)
        } else {
            None
        };
        let mut payload = json!({
            "query_id": query_id,
            "app": app,
            "elements": [],
            "frame": m.frame,
        });
        if let Some(el) = hit {
            payload["hit"] = serde_json::to_value(el).expect("AxElement serializes");
        }
        self.send(ev::AX_RESULT, &payload)
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
                self.emit_event(LiveEvent::LabelUpdated {
                    label: l.label.clone(),
                    detail: l.detail.clone(),
                });
            }
            BrainEvent::InkDraw(d) => {
                let mapping = self.frames.back().map(|(_, m)| *m);
                self.emit_event(LiveEvent::InkDraw {
                    shape: d.shape.clone(),
                    params: d.params.clone(),
                    color: d.color.clone(),
                    ttl_ms: d.ttl_ms,
                    frame: mapping.map(|m| m.frame),
                    region: mapping.map(|m| m.region),
                });
            }
            BrainEvent::Say(s) => {
                self.said.push(s.text.clone());
                self.emit_event(LiveEvent::Say { text: s.text.clone() });
            }
            BrainEvent::SayPartial(sp) => {
                self.emit_event(LiveEvent::SayPartial {
                    text: sp.text.clone(),
                    withdrawn: sp.withdrawn.unwrap_or(false),
                });
            }
            BrainEvent::Error(e) => {
                let message = without_typed_text(&e.message);
                self.log
                    .push(without_typed_text(&format!("brain error {}: {}", e.code, e.message)));
                self.emit_event(LiveEvent::Error {
                    code: Some(e.code.clone()),
                    message,
                });
            }
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                let safe_summary = without_typed_text(&r.summary);
                self.emit_event(LiveEvent::ConfirmRequest {
                    confirm_id: r.confirm_id.clone(),
                    cmd_id: r.cmd_id.clone(),
                    summary: safe_summary,
                    countdown_s: r.countdown_s,
                });
                let approved = if self.stopped {
                    false
                } else if let Some(handler) = self.confirm_handler.as_mut() {
                    handler(r)
                } else {
                    self.cfg.confirm == ConfirmPolicy::Approve
                };
                // The summary is the line asked about: a typed value prints as its length.
                self.log
                    .push(without_typed_text(&format!("confirm {:?}: {}", approved, r.summary)));
                self.send(
                    ev::CONFIRM_REPLY,
                    &ConfirmReply {
                        confirm_id: r.confirm_id.clone(),
                        approved,
                    },
                )?;
            }
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements in Private mode; in full-screen
                // Drive mode expose only best-effort focused element metadata (no
                // unrelated app trees).
                let (elements, frame, windows) = match (self.binding(), self.frames.back()) {
                    (Some(target), Some((_, m))) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        let windows = self
                            .last_keep
                            .as_ref()
                            .map(|rects| rects.iter().map(|&r| m.mask_rect(r)).collect());
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame), windows)
                    }
                    (None, _) => (self.b.ax.focused_element().into_iter().collect(), None, None),
                    _ => (Vec::new(), None, None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                        windows,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(t) => self.emit_event(LiveEvent::TaskUpdated {
                task_id: t.task_id.clone(),
                state: t.state.clone(),
                title: t.title.clone(),
            }),
            BrainEvent::TaskSteered(s) => self.emit_event(LiveEvent::TaskSteered {
                text: s.text.clone(),
                title: s.title.clone().unwrap_or_default(),
            }),
            BrainEvent::LiveState(ls) => self.emit_event(LiveEvent::LiveState {
                on: ls.on,
                provider: ls.provider.clone(),
                fps: ls.fps,
                audio_rate: ls.audio_rate,
                error: ls.error.clone(),
            }),
            BrainEvent::LiveTranscript(lt) => self.emit_event(LiveEvent::LiveTranscript {
                role: lt.role.clone(),
                text: lt.text.clone(),
                is_final: lt.is_final,
            }),
            BrainEvent::LiveActivity(la) => self.emit_event(LiveEvent::LiveActivity {
                who: la.who.clone(),
                active: la.active,
                interrupted: la.interrupted,
            }),
            BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        for r in &results {
            self.emit_event(LiveEvent::CommandResult {
                cmd_id: r.cmd_id.clone(),
                ok: r.ok,
                error: r.error.clone(),
            });
        }
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        let outcome = self.run(c);
        self.last_action_at = Some(Instant::now());
        self.last_ran = Some(c.cmd_id.clone());
        self.last_ran_at = Some(Instant::now());
        self.focus_settled = false;
        let at = self.now();
        let summary = redact_cmd_for_log(&c.line);
        match outcome {
            Ok(observed) => {
                eprintln!("log: cmd {} {} -> ok=true", c.cmd_id, summary);
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: true,
                    at,
                    error: None,
                    observed: Some(observed),
                }
            }
            Err(error) => {
                eprintln!("log: cmd {} {} -> ok=false ({})", c.cmd_id, summary, error);
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: false,
                    at,
                    error: Some(error),
                    observed: None,
                }
            }
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if let Line::Draw {
            verb,
            raw,
            element_n,
            args,
        } = &line
        {
            return self.run_draw(c, verb, raw, *element_n, args);
        }
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        if let Some(op) = line.to_os_primitive() {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": [c.line] }));
            }
            return self.b.input.run_os_primitive(&op);
        }
        let mapping = if plan::needs_mapping(&line) {
            let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
            let mapping = self
                .frames
                .iter()
                .find(|(s, _)| *s == seq)
                .map(|(_, m)| *m)
                .ok_or("no_frame_mapping")?;
            Some(mapping)
        } else {
            None
        };
        let events = match mapping {
            Some(mapping) => plan::plan(&line, &mapping)?,
            None => plan::plan_unmapped(&line)?,
        };
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        // Fail closed: typing into a password field needs the user's yes on
        // this very line, whatever the brain could name. Nothing is typed;
        // the brain asks and sends the line again with `confirmed`.
        // Return submits the field and Space presses what has focus, so they
        // need the yes too; text that leaves the field with Tab and goes on
        // lands in a field this read never saw, so it needs one whatever the
        // focus (found in review).
        // On a frame this client no longer holds (or none named), those
        // lines stay refused even with the yes, as before keys and text ran
        // without their frame: credentials are only typed against the frame
        // the user saw. Keys and text into any other field still run.
        let frame_retained = c
            .frame_seq
            .or(c.seq)
            .is_some_and(|seq| self.frames.iter().any(|(s, _)| *s == seq));
        if mapping.is_none()
            && !frame_retained
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err("no_frame_mapping".into());
        }
        if c.confirmed != Some(true)
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err(privacy::SECURE_FIELD.into());
        }
        let via = self.post(&c.cmd_id, &events, target)?;
        if !matches!(
            line,
            Line::Move { .. } | Line::Release { .. } | Line::Scroll { dx: 0, dy: 0, .. }
        ) {
            self.record_action();
        }
        match line {
            Line::Click { x, y, .. } | Line::Double { x, y } => {
                let m = mapping.expect("click requires a frame mapping");
                self.clicked = Some(((x, y), m));
                if let Ok((gx, gy)) = m.to_global(x, y) {
                    self.last_click = Some(([gx, gy], Instant::now()));
                }
                self.secure_focus = false;
            }
            _ => {}
        }
        Ok(typed_observed(json!({ "via": via }), self.b.input.take_typed_check()))
    }

    fn run_draw(
        &mut self,
        c: &WireCommand,
        verb: &str,
        raw: &str,
        element_n: Option<u32>,
        args: &Value,
    ) -> Result<Value, String> {
        if !self.cfg.enable_draw {
            return Err(format!("bad_command: draw capability is disabled ({verb})"));
        }
        let mapping = match c.frame_seq.or(c.seq) {
            Some(seq) => self.frames.iter().find(|(s, _)| *s == seq).map(|(_, m)| *m),
            None => self.frames.back().map(|(_, m)| *m),
        };
        let resolved_element = if let Some(n) = element_n {
            let el = if let Some(r) = &c.element {
                if r.n != n {
                    return Err("bad_command: element id differs from the table reference".into());
                }
                let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
                table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?
            } else {
                let (_, table) = self.tables.back().ok_or("stale_target")?;
                table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?
            };
            if el.role == privacy::SECURE_ROLE {
                return Err("draw_secure_field".into());
            }
            if let (Some(target), Some(m)) = (self.binding(), mapping)
                && let Ok(tree) = self.b.ax.tree(target, m.region, m.frame)
            {
                let (now, _) = privacy::element_table(&tree, target, m.frame);
                if let Some(current) = now.into_iter().find(|e| {
                    e.n == Some(n)
                        || (e.role == el.role
                            && (e.title.as_ref(), e.label.as_ref(), e.id.as_ref())
                                == (el.title.as_ref(), el.label.as_ref(), el.id.as_ref())
                            && (e.x - el.x).abs() <= 2
                            && (e.y - el.y).abs() <= 2)
                }) {
                    if current.role == privacy::SECURE_ROLE {
                        return Err("draw_secure_field".into());
                    }
                    Some(current)
                } else {
                    Some(el)
                }
            } else {
                Some(el)
            }
        } else {
            None
        };

        if verb != "clear" && verb != "erase" {
            let draw_rect = draw_bounding_rect(verb, args, resolved_element.as_ref());
            if let Some(dr) = draw_rect {
                if let Some((_, table)) = self.tables.back()
                    && table
                        .iter()
                        .any(|el| el.role == privacy::SECURE_ROLE && rects_overlap(dr, [el.x, el.y, el.w, el.h]))
                {
                    return Err("draw_secure_field".into());
                }
                if let (Some(target), Some(m)) = (self.binding(), mapping)
                    && let Ok(tree) = self.b.ax.tree(target, m.region, m.frame)
                    && tree_has_secure_overlap(&tree, target, dr)
                {
                    return Err("draw_secure_field".into());
                }
                if self.binding().is_none() {
                    if let Some(el) = self.b.ax.focused_element()
                        && el.role == privacy::SECURE_ROLE
                    {
                        if (el.w > 0 && el.h > 0 && rects_overlap(dr, [el.x, el.y, el.w, el.h]))
                            || el.w <= 0
                            || el.h <= 0
                        {
                            return Err("draw_secure_field".into());
                        }
                    } else if self.b.ax.focused_is_password() == Some(true) {
                        return Err("draw_secure_field".into());
                    }
                }
            }
        }

        self.emit_event(LiveEvent::Draw {
            verb: verb.to_string(),
            raw: raw.to_string(),
            args: args.clone(),
            frame: mapping.map(|m| m.frame),
            region: mapping.map(|m| m.region),
            element: resolved_element,
        });
        Ok(json!({ "via": "overlay" }))
    }

    fn post(
        &mut self,
        cmd_id: &str,
        events: &[plan::PlannedEvent],
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.b.input.post(events, self.cfg.mode, target).inspect_err(|e| {
            // Part of the events may have gone out: let go of anything
            // the agent still holds before reporting the failure.
            let released = self.release_input();
            if !released.is_empty() {
                self.log.push(format!("released after a failed post: {released:?}"));
            }
            if self.cfg.platform.as_deref() == Some("windows")
                && self.cfg.mode == Mode::Background
                && e == "off_target_window"
                && let Some(hint) = refusal_hint(events)
            {
                self.refusals.push(InputRefusal {
                    cmd_id: cmd_id.to_string(),
                    hint,
                });
            }
        })
    }

    /// Whether keys would land in a password field of the bound target: the
    /// last element line focused one, it has keyboard focus, or the last
    /// click landed in one. Reads roles, frames and focus only (no value).
    /// Fails closed: a read that fails (a timeout, a dead bus) or no frame
    /// to read it for counts as a password field. Without a target (full-screen
    /// Drive mode) checks `Accessibility::focused_is_password` and fails
    /// closed when it returns `None`.
    fn types_into_secure(&mut self) -> bool {
        if self.secure_focus {
            return true;
        }
        let Some(target) = self.binding() else {
            return self.b.ax.focused_is_password().unwrap_or(true);
        };
        let (clicked, m) = match self.clicked {
            Some((p, m)) => (Some(p), m),
            None => match self.frames.back() {
                Some((_, m)) => (None, *m),
                None => return true,
            },
        };
        match self.b.ax.tree(target, m.region, m.frame) {
            Ok(tree) => privacy::types_into_secure(&tree, target, clicked),
            Err(e) => {
                self.log
                    .push(format!("focus read failed, counted as a password field: {e}"));
                true
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. A session with a target app refuses
    /// opening anything other than that app, and in Private scope the fork
    /// refuses `open` outright (never launches; dry-run still plans it).
    /// A full-screen session (Drive) delegates to the backend launcher when
    /// supported.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope {
            if !names_app(name, target) {
                return Err("off_target_app".into());
            }
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
            }
            return Err("bad_command: this client cannot open apps or folders yet".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        match self.b.input.open_target(name)? {
            Some(opened) => Ok(open_observed(name, opened)),
            None => Err("bad_command: this client cannot open apps or folders yet".into()),
        }
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        // A password row: every element line on it would focus it (`type #N`
        // focuses it before the keys), so in Background it is refused here,
        // before the `secure_field` check, whether or not the line carries the
        // yes: the user is never asked for a line that cannot run.
        let secure_row = current.role == privacy::SECURE_ROLE;
        if self.cfg.mode == Mode::Background && secure_row {
            return Err(privacy::SECURE_BACKGROUND_FOCUS.into());
        }
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = if self.b.ax.verify_read_back(target, &current, m.region, m.frame) {
            Some(json!({ "role": current.role, "title": current.title, "label": current.label }))
        } else {
            None
        };
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            let mut obs = json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")] });
            if let Some(rb) = read_back {
                obs["element"] = rb;
            }
            return Ok(obs);
        }
        // Focus moves to this element (or stays where it was if acting fails).
        self.clicked = None;
        let secure = current.role == privacy::SECURE_ROLE;
        if secure && let AxAction::Insert(text) = &action {
            // Never typed into without the user's yes on this line. With it:
            // AX focus, then the keys (a password field's value is never read
            // or set through accessibility).
            if c.confirmed != Some(true) {
                return Err(privacy::SECURE_FIELD.into());
            }
            self.b.ax.act(target, &current, &AxAction::Focus)?;
            self.secure_focus = true;
            let events = plan::plan(&Line::Type { text: text.clone() }, &m)?;
            let via = self.post(&c.cmd_id, &events, Some(target))?;
            self.record_action();
            let mut obs = json!({ "via": via });
            if let Some(rb) = read_back {
                obs["element"] = rb;
            }
            return Ok(obs);
        }
        let via = self.b.ax.act(target, &current, &action)?;
        self.secure_focus = secure;
        self.record_action();
        let mut obs = json!({ "via": via });
        if let Some(rb) = read_back {
            obs["element"] = rb;
        }
        Ok(obs)
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts && (!self.queue.is_empty() || !self.b.input.held().is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            ax_focus: self.reported_focus.clone(),
            frames_held: self.frames_held.as_ref().map(|(why, _)| why.clone()),
            frames_held_since: self.frames_held.as_ref().map(|(_, since)| *since),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// Tell the brain what has keyboard focus in the bound target, read from
    /// the tree of the frame just captured: `client.state` `ax_focus` with the
    /// element's role and name, never its value, and `after_cmd`, the last
    /// command run before the read (the brain ignores a report older than a
    /// line that may have moved focus). Sent when it changed, and once more
    /// on the first frame `FOCUS_SETTLE` after the last command: the brain
    /// does not count a report that arrives sooner after a line that may have
    /// moved focus, and would never get a later one. Without it the
    /// gate cannot tell what Space or Return would press, so every typed
    /// space asked and a headless client refused it (public #3003, #1966).
    /// A report without `ax_focus` (nothing of the target has focus) clears
    /// the brain's last one. The pointer is not tracked here: it is sent as
    /// (0, 0), which the brain does not read (a request's pointer comes with
    /// the request).
    fn report_focus(&mut self, tree: &[AxNode], target: TargetBinding) -> Result<(), String> {
        let focus = privacy::focused_element(tree, target).map(|(role, title)| AxFocus {
            role,
            title,
            context: None,
            after_cmd: self.last_ran.clone(),
            bundle: None,
        });
        let settled = self.last_ran_at.is_none_or(|t| t.elapsed() >= FOCUS_SETTLE);
        let resend = !self.focus_settled && settled && focus.is_some();
        if self.reported_focus == focus && !resend {
            return Ok(());
        }
        self.reported_focus = focus;
        self.focus_settled = settled;
        let held = self.b.input.held();
        self.send_state(held, Point { x: 0.0, y: 0.0 }, None)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

const B64_ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

pub(crate) fn base64_encode(input: &[u8]) -> String {
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as usize;
        let b1 = chunk.get(1).copied().unwrap_or(0) as usize;
        let b2 = chunk.get(2).copied().unwrap_or(0) as usize;
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(B64_ALPHABET[(n >> 18) & 0x3f] as char);
        out.push(B64_ALPHABET[(n >> 12) & 0x3f] as char);
        if chunk.len() > 1 {
            out.push(B64_ALPHABET[(n >> 6) & 0x3f] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(B64_ALPHABET[n & 0x3f] as char);
        } else {
            out.push('=');
        }
    }
    out
}

pub(crate) fn base64_decode(input: &str) -> Result<Vec<u8>, String> {
    let bytes = input.as_bytes();
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    if bytes.len() % 4 != 0 {
        return Err("invalid base64 length".into());
    }
    let val = |b: u8| -> Result<u8, String> {
        match b {
            b'A'..=b'Z' => Ok(b - b'A'),
            b'a'..=b'z' => Ok(b - b'a' + 26),
            b'0'..=b'9' => Ok(b - b'0' + 52),
            b'+' => Ok(62),
            b'/' => Ok(63),
            _ => Err("invalid base64 character".into()),
        }
    };
    let mut out = Vec::with_capacity((bytes.len() / 4) * 3);
    for (idx, chunk) in bytes.chunks_exact(4).enumerate() {
        let is_last = (idx + 1) * 4 == bytes.len();
        let pad = match (chunk[2], chunk[3]) {
            (b'=', b'=') => {
                if !is_last {
                    return Err("invalid base64 padding".into());
                }
                2
            }
            (_, b'=') => {
                if !is_last || chunk[2] == b'=' {
                    return Err("invalid base64 padding".into());
                }
                1
            }
            (b'=', _) => return Err("invalid base64 padding".into()),
            _ => 0,
        };
        let a = val(chunk[0])? as u32;
        let b = val(chunk[1])? as u32;
        let c = if pad == 2 { 0 } else { val(chunk[2])? as u32 };
        let d = if pad >= 1 { 0 } else { val(chunk[3])? as u32 };
        let n = (a << 18) | (b << 12) | (c << 6) | d;
        out.push((n >> 16) as u8);
        if pad < 2 {
            out.push(((n >> 8) & 0xff) as u8);
        }
        if pad == 0 {
            out.push((n & 0xff) as u8);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_typed_lines_read_back_is_named_in_observed() {
        let base = || json!({ "via": "pid-events" });
        assert_eq!(typed_observed(base(), None), base());
        assert_eq!(
            typed_observed(base(), Some(TypedCheck::Verified)),
            json!({ "via": "pid-events", "verified": true })
        );
        assert_eq!(
            typed_observed(base(), Some(TypedCheck::Unverified("read_failed"))),
            json!({ "via": "pid-events", "verified": false, "unverified": "read_failed" })
        );
    }

    #[test]
    fn an_open_names_the_shared_app_by_its_process_or_its_everyday_name() {
        // On a Windows test machine: --private CalculatorApp, and the planner wrote open "Calculator".
        assert!(names_app("Calculator", "CalculatorApp"));
        assert!(names_app("calculatrice", "CalculatorApp"));
        assert!(names_app("the Settings", "SystemSettings"));
        assert!(names_app("File Explorer", "explorer"));
        assert!(names_app("Bloc-notes", "notepad"));
        assert!(names_app("notepad.exe", "Notepad"));
        assert!(names_app(" NOTEPAD ", "notepad.exe"));
        assert!(
            names_app("Notepad", r"C:\Windows\System32\notepad.exe"),
            "--private as a path"
        );
        // Never another app, and never the other way round.
        assert!(!names_app("Calculator", "notepad"));
        assert!(!names_app("CalculatorApp", "calculator"));
        assert!(!names_app("Settings", "explorer"));
        assert!(!names_app("", "notepad"));
    }

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    // Public #3210: Client::start never panics on its deadline arithmetic.
    fn client(token: Option<&str>) -> (Client<crate::transport::MemTransport>, crate::transport::MemTransport) {
        let (transport, brain) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.owner_token = token.map(str::to_string);
        (Client::new(cfg, transport, backends), brain)
    }

    fn created(brain: &mut crate::transport::MemTransport) {
        let body = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &body))
            .unwrap();
    }

    #[test]
    fn start_with_the_longest_timeout_does_not_overflow() {
        let (mut c, mut brain) = client(None);
        created(&mut brain);
        let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| c.start(Duration::MAX)));
        assert!(got.is_ok(), "start panicked on Duration::MAX");
        assert_eq!(got.unwrap().unwrap().session, "s_1");
    }

    #[test]
    fn start_with_a_passed_deadline_returns_an_error() {
        for token in [None, Some("t0ken")] {
            let (mut c, _brain) = client(token);
            let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| c.start(Duration::ZERO)));
            let err = got.expect("start panicked").expect_err("no session.created arrived");
            assert!(err.contains("no session.created"), "{err}");
        }
    }

    #[test]
    fn start_with_a_silent_brain_returns_an_error_after_its_timeout() {
        let (mut c, _brain) = client(None);
        let t0 = Instant::now();
        let err = c.start(Duration::from_millis(30)).expect_err("nothing was sent");
        assert!(err.contains("no session.created"), "{err}");
        assert!(t0.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn live_events_serialize_as_single_escaped_json_lines() {
        let ev = LiveEvent::Say {
            text: "line 1\n\"quoted\" \\ á".into(),
        };
        let line = ev.to_json_line();
        assert!(!line.contains('\n'), "must stay single-line JSONL: {line}");
        let parsed: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(parsed["event"], "say");
        assert_eq!(parsed["text"], "line 1\n\"quoted\" \\ á");

        let err_local = LiveEvent::Error {
            code: None,
            message: "boom".into(),
        };
        let parsed: Value = serde_json::from_str(&err_local.to_json_line()).unwrap();
        assert_eq!(parsed, json!({"event": "error", "message": "boom"}));

        let err_brain = LiveEvent::Error {
            code: Some("missing_key".into()),
            message: "no key".into(),
        };
        let parsed: Value = serde_json::from_str(&err_brain.to_json_line()).unwrap();
        assert_eq!(
            parsed,
            json!({"event": "error", "code": "missing_key", "message": "no key"})
        );

        let ready = LiveEvent::LiveReady { mode: "drive".into() };
        assert_eq!(
            serde_json::from_str::<Value>(&ready.to_json_line()).unwrap(),
            json!({"event": "live.ready", "mode": "drive"})
        );

        let turn_done = LiveEvent::TurnDone {
            ok: false,
            error: Some("cancelled".into()),
            actions: 3,
        };
        assert_eq!(
            serde_json::from_str::<Value>(&turn_done.to_json_line()).unwrap(),
            json!({"event": "turn.done", "ok": false, "error": "cancelled", "actions": 3})
        );
    }

    #[test]
    fn cancel_current_task_sends_cancel_nack_without_stopping_session() {
        use crate::fakes;
        use crate::transport::mem_pair;

        let (transport, mut brain) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends(None).0);
        let created = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap(); // drain session.create

        c.queue.push_back(WireCommand {
            cmd_id: "c_1".into(),
            line: "wait 5000".into(),
            mode: Some(Mode::DryRun),
            target: None,
            frame_seq: None,
            seq: None,
            element: None,
            confirmed: None,
            activate: None,
        });
        c.wake = Some(Instant::now() + Duration::from_secs(5));
        c.results.push(CommandResult {
            cmd_id: "c_prev".into(),
            ok: true,
            at: 0.1,
            error: None,
            observed: None,
        });
        c.said.push("hi".into());

        c.cancel_current_task().unwrap();
        assert!(!c.stopped(), "cancel must keep the live session open");
        assert!(c.queue.is_empty());
        assert!(c.wake.is_none());

        let Some(Incoming::Text(nack_raw)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected computer.input.nack");
        };
        let nack: Value = serde_json::from_str(&nack_raw).unwrap();
        assert_eq!(nack["type"], ev::INPUT_NACK);
        assert_eq!(nack["data"]["scope"], "cancel");
        assert_eq!(nack["data"]["cmd_ids"], json!(["c_1"]));
        assert_eq!(nack["data"]["released"], json!([]));

        let Some(Incoming::Text(res_raw)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected computer.command.results");
        };
        let res: Value = serde_json::from_str(&res_raw).unwrap();
        assert_eq!(res["type"], ev::COMMAND_RESULTS);
        assert_eq!(res["data"]["results"][0]["cmd_id"], "c_1");
        assert_eq!(res["data"]["results"][0]["ok"], false);

        c.clear_turn_buffers();
        assert!(c.results.is_empty());
        assert!(c.said.is_empty());
    }

    #[test]
    fn confirm_handler_replies_with_decision_and_emits_redacted_summary() {
        use crate::fakes;
        use crate::transport::mem_pair;
        use std::cell::RefCell;
        use std::rc::Rc;

        let (transport, mut brain) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends(None).0);
        let events = Rc::new(RefCell::new(Vec::new()));
        let events_log = events.clone();
        c.set_event_sink(Box::new(move |ev| events_log.borrow_mut().push(ev)));
        c.set_confirm_handler(Box::new(|req| req.confirm_id == "k_yes"));
        let created = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap(); // drain session.create

        for (i, id) in [(2, "k_yes"), (3, "k_no")] {
            let req = json!({
                "confirm_id": id,
                "cmd_id": format!("c_{i}"),
                "summary": "type \"secret123\"",
                "countdown_s": 5.0
            });
            brain
                .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 1.0, i, &req))
                .unwrap();
            c.pump(Duration::from_secs(1)).unwrap();
            let Some(Incoming::Text(reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
                panic!("expected confirm.reply");
            };
            let v: Value = serde_json::from_str(&reply).unwrap();
            assert_eq!(v["type"], ev::CONFIRM_REPLY);
            assert_eq!(v["data"]["confirm_id"], id);
            assert_eq!(v["data"]["approved"], id == "k_yes");
        }
        let logged = events.borrow();
        assert_eq!(logged.len(), 2);
        match &logged[0] {
            LiveEvent::ConfirmRequest {
                confirm_id, summary, ..
            } => {
                assert_eq!(confirm_id, "k_yes");
                assert_eq!(summary, "type [typed 9 chars]");
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn fullscreen_drive_uses_focused_is_password_and_fails_closed_on_none() {
        use crate::backend::{Accessibility, AxAction};
        use crate::fakes;
        use crate::privacy::AxNode;
        use crate::protocol::AxElement;
        use crate::transport::mem_pair;

        struct FocusAx(Option<bool>);

        impl Accessibility for FocusAx {
            fn tree(
                &mut self,
                _target: TargetBinding,
                _region: [f64; 4],
                _frame: [u32; 2],
            ) -> Result<Vec<AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _target: TargetBinding,
                _element: &AxElement,
                _action: &AxAction,
            ) -> Result<&'static str, String> {
                Err("no_target_app".into())
            }
            fn focused_is_password(&mut self) -> Option<bool> {
                self.0
            }
        }

        let make_client = |focus: Option<bool>| {
            let (transport, _brain) = mem_pair();
            let mut backends = fakes::backends(None).0;
            backends.ax = Box::new(FocusAx(focus));
            let mut cfg = ClientConfig::new("test");
            cfg.mode = Mode::Drive;
            cfg.drive_consent = true;
            cfg.scope = CaptureScope::FullScreen { display: 1 };
            let mut c = Client::new(cfg, transport, backends);
            c.frames.push_back((
                1,
                Mapping {
                    region: [0.0, 0.0, 100.0, 100.0],
                    frame: [100, 100],
                },
            ));
            c
        };
        let cmd = |id: &str, line: &str, confirmed: Option<bool>| WireCommand {
            cmd_id: id.into(),
            line: line.into(),
            seq: Some(1),
            frame_seq: Some(1),
            mode: Some(Mode::Drive),
            target: None,
            confirmed,
            element: None,
            activate: None,
        };

        // Not a password field: typing and submitting return work without secure_field.
        let mut c = make_client(Some(false));
        assert!(c.run(&cmd("c1", r#"type "hello""#, None)).is_ok());
        assert!(c.run(&cmd("c2", "press return", None)).is_ok());

        // Password field focused: blocked until confirmed: true.
        let mut c = make_client(Some(true));
        assert_eq!(
            c.run(&cmd("c3", r#"type "secret""#, None)).unwrap_err(),
            privacy::SECURE_FIELD
        );
        assert!(c.run(&cmd("c4", r#"type "secret""#, Some(true))).is_ok());

        // Accessibility unavailable (None): fails closed to secure_field.
        let mut c = make_client(None);
        assert_eq!(
            c.run(&cmd("c5", r#"type "secret""#, None)).unwrap_err(),
            privacy::SECURE_FIELD
        );
    }

    #[test]
    fn open_observed_classifies_apps_and_urls() {
        assert_eq!(
            open_observed("Brave", "Brave Web Browser".into()),
            json!({
                "via": "open",
                "open": "app",
                "opened_app": "Brave Web Browser",
                "opened": "Brave Web Browser"
            })
        );
        assert_eq!(
            open_observed("https://example.com", "https://example.com".into()),
            json!({
                "via": "open",
                "open": "url",
                "opened": "https://example.com"
            })
        );
        assert_eq!(
            open_observed("renfe.es", "https://renfe.es".into()),
            json!({
                "via": "open",
                "open": "url",
                "opened": "https://renfe.es"
            })
        );
        assert_eq!(
            open_observed("mailto:user@example.com", "mailto:user@example.com".into()),
            json!({
                "via": "open",
                "open": "url",
                "opened": "mailto:user@example.com"
            })
        );
    }

    #[test]
    fn open_capability_and_command_respect_private_mode_and_dry_run() {
        use crate::backend::Input;
        use crate::fakes;
        use crate::plan::PlannedEvent;
        use crate::transport::mem_pair;
        use std::cell::RefCell;
        use std::rc::Rc;

        struct OpenInput(Rc<RefCell<Vec<String>>>);
        impl Input for OpenInput {
            fn name(&self) -> &'static str {
                "fake-open"
            }
            fn supports_open(&self) -> bool {
                true
            }
            fn open_target(&mut self, target: &str) -> Result<Option<String>, String> {
                self.0.borrow_mut().push(target.to_string());
                Ok(Some(format!("opened:{target}")))
            }
            fn post(
                &mut self,
                _events: &[PlannedEvent],
                _mode: Mode,
                _target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                Ok("fake")
            }
        }

        let make = |mode: Mode, scope: CaptureScope, log: Rc<RefCell<Vec<String>>>| {
            let (transport, mut brain) = mem_pair();
            let mut backends = fakes::backends(scope.binding()).0;
            backends.input = Box::new(OpenInput(log));
            let mut cfg = ClientConfig::new("freefall-linux/0.3");
            cfg.mode = mode;
            cfg.drive_consent = mode == Mode::Drive;
            cfg.scope = scope;
            let mut c = Client::new(cfg, transport, backends);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            let Some(Incoming::Text(raw)) = brain.recv(Duration::from_secs(1)).unwrap() else {
                panic!("expected session.create");
            };
            let create: Value = serde_json::from_str(&raw).unwrap();
            (c, create)
        };

        let log = Rc::new(RefCell::new(Vec::new()));
        let (mut c, create) = make(Mode::Drive, CaptureScope::FullScreen { display: 1 }, log.clone());
        let caps = create["data"]["capabilities"].as_array().unwrap();
        assert!(
            caps.iter().any(|v| v == "open"),
            "full-screen drive advertises open: {caps:?}"
        );
        let res = c
            .run(&WireCommand {
                cmd_id: "c1".into(),
                line: r#"open "Telegram""#.into(),
                seq: Some(1),
                frame_seq: Some(1),
                mode: Some(Mode::Drive),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(
            res,
            json!({
                "via": "open",
                "open": "app",
                "opened_app": "opened:Telegram",
                "opened": "opened:Telegram"
            })
        );
        assert_eq!(log.borrow().as_slice(), &["Telegram".to_string()]);

        let res_url = c
            .run(&WireCommand {
                cmd_id: "c1b".into(),
                line: r#"open "https://example.com""#.into(),
                seq: Some(1),
                frame_seq: Some(1),
                mode: Some(Mode::Drive),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(
            res_url,
            json!({
                "via": "open",
                "open": "url",
                "opened": "opened:https://example.com"
            })
        );
        assert!(res_url.get("opened_app").is_none());

        // Dry-run plans open without calling launcher.
        let log_dry = Rc::new(RefCell::new(Vec::new()));
        let (mut c_dry, _) = make(Mode::DryRun, CaptureScope::FullScreen { display: 1 }, log_dry.clone());
        let res_dry = c_dry
            .run(&WireCommand {
                cmd_id: "c2".into(),
                line: r#"open "Telegram""#.into(),
                seq: Some(1),
                frame_seq: Some(1),
                mode: Some(Mode::DryRun),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(res_dry, json!({"via": "dry-run", "planned": ["open"]}));
        assert!(log_dry.borrow().is_empty());

        // Private mode never advertises open and refuses launching even matching target.
        let target = TargetBinding {
            pid: 4242,
            start_time: 1,
        };
        let log_priv = Rc::new(RefCell::new(Vec::new()));
        let (mut c_priv, create_priv) = make(
            Mode::Background,
            CaptureScope::Private {
                display: 1,
                name: "FixtureApp".into(),
                binding: target,
            },
            log_priv.clone(),
        );
        let priv_caps = create_priv["data"]["capabilities"].as_array().unwrap();
        assert!(
            !priv_caps.iter().any(|v| v == "open"),
            "private mode must not advertise open: {priv_caps:?}"
        );
        assert!(
            c_priv
                .run(&WireCommand {
                    cmd_id: "c3".into(),
                    line: r#"open "FixtureApp""#.into(),
                    seq: Some(1),
                    frame_seq: Some(1),
                    mode: Some(Mode::Background),
                    target: None,
                    element: None,
                    confirmed: None,
                    activate: None,
                })
                .is_err()
        );
        assert!(log_priv.borrow().is_empty());
    }

    #[test]
    fn send_steer_and_task_steered_event_work_without_stopping() {
        use crate::fakes;
        use crate::transport::mem_pair;
        use std::cell::RefCell;
        use std::rc::Rc;

        let (transport, mut brain) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends(None).0);
        let events = Rc::new(RefCell::new(Vec::new()));
        let ev_log = events.clone();
        c.set_event_sink(Box::new(move |ev| ev_log.borrow_mut().push(ev)));

        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session": "s_1", "brain": "test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();

        c.send_steer("salgo de Madrid").unwrap();
        assert!(!c.stopped());
        assert!(c.last_action_elapsed().is_some());
        let Some(Incoming::Text(raw)) = brain.recv(Duration::from_millis(200)).unwrap() else {
            panic!("expected input.steer frame");
        };
        let v: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(v["type"], "input.steer");
        assert_eq!(v["data"], json!({"text": "salgo de Madrid", "spoken": true}));

        let steered = json!({
            "type": "task.steered",
            "id": "e_steer",
            "session": "s_1",
            "ts": 1.5,
            "data": {"text": "salgo de Madrid", "title": "Madrid"}
        });
        brain.send_text(steered.to_string()).unwrap();
        assert!(matches!(
            c.pump(Duration::from_millis(200)).unwrap(),
            Some(BrainEvent::TaskSteered(_))
        ));
        let logged = events.borrow();
        assert_eq!(
            logged.as_slice(),
            &[LiveEvent::TaskSteered {
                text: "salgo de Madrid".into(),
                title: "Madrid".into(),
            }]
        );
        let parsed: Value = serde_json::from_str(&logged[0].to_json_line()).unwrap();
        assert_eq!(
            parsed,
            json!({"event": "task.steered", "text": "salgo de Madrid", "title": "Madrid"})
        );
    }

    #[test]
    fn capture_if_changed_skips_identical_frames_within_heartbeat() {
        use crate::fakes;
        use crate::transport::mem_pair;

        let (transport, mut brain) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends(None).0);
        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session": "s_1", "brain": "test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();

        assert!(c.capture_once().unwrap());
        let _ = brain.recv(Duration::from_millis(100)).unwrap(); // binary frame
        let _ = brain.recv(Duration::from_millis(100)).unwrap(); // frame meta

        assert!(
            !c.capture_if_changed(Duration::from_millis(1500)).unwrap(),
            "byte-identical frame inside heartbeat window must be skipped"
        );
        assert!(
            c.capture_if_changed(Duration::ZERO).unwrap(),
            "frame past heartbeat window must be sent even if unchanged"
        );
    }

    #[test]
    fn fullscreen_ax_query_returns_focused_element_from_backend() {
        use crate::backend::{Accessibility, AxAction};
        use crate::fakes;
        use crate::privacy::AxNode;
        use crate::transport::mem_pair;

        struct FocusedAx(AxElement);
        impl Accessibility for FocusedAx {
            fn tree(
                &mut self,
                _target: TargetBinding,
                _region: [f64; 4],
                _frame: [u32; 2],
            ) -> Result<Vec<AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _target: TargetBinding,
                _element: &AxElement,
                _action: &AxAction,
            ) -> Result<&'static str, String> {
                Err("no_target_app".into())
            }
            fn focused_element(&mut self) -> Option<AxElement> {
                Some(self.0.clone())
            }
        }

        let (transport, mut brain) = mem_pair();
        let mut backends = fakes::backends(None).0;
        let search_bar = AxElement {
            role: "field".into(),
            title: Some("Search or enter address".into()),
            x: 10,
            y: 10,
            w: 400,
            h: 32,
            ..Default::default()
        };
        backends.ax = Box::new(FocusedAx(search_bar.clone()));
        let mut c = Client::new(ClientConfig::new("test"), transport, backends);
        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session": "s_1", "brain": "test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();
        assert!(c.capture_once().unwrap());
        let _ = brain.recv(Duration::from_millis(100)).unwrap();
        let _ = brain.recv(Duration::from_millis(100)).unwrap();

        brain
            .send_text(encode(ev::AX_QUERY, Some("s_1"), 1.0, 2, &json!({"query_id": "q_1"})))
            .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let Some(Incoming::Text(raw)) = brain.recv(Duration::from_millis(200)).unwrap() else {
            panic!("expected ax.result");
        };
        let v: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(v["type"], ev::AX_RESULT);
        assert_eq!(v["data"]["elements"][0]["role"], "field");
        assert_eq!(v["data"]["elements"][0]["title"], "Search or enter address");
    }

    #[test]
    fn draw_capability_and_guide_mode_handling() {
        use crate::fakes;
        use crate::transport::mem_pair;
        use std::cell::RefCell;
        use std::rc::Rc;

        // Without enable_draw, draw capability is omitted and draw commands fail with bad_command.
        let (transport, mut brain) = mem_pair();
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.mode = Mode::Guide;
        let mut c = Client::new(cfg, transport, fakes::backends(None).0);
        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session": "s_1", "brain": "test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let Some(Incoming::Text(raw)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected session.create");
        };
        let create: Value = serde_json::from_str(&raw).unwrap();
        let caps = create["data"]["capabilities"].as_array().unwrap();
        assert!(!caps.iter().any(|v| v == "draw"), "disabled by default: {caps:?}");
        let err = c
            .run(&WireCommand {
                cmd_id: "d1".into(),
                line: "circle 100 100 20".into(),
                seq: None,
                frame_seq: None,
                mode: Some(Mode::Guide),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap_err();
        assert!(err.starts_with("bad_command"), "{err}");

        // With enable_draw in Guide mode, capability is advertised and LiveEvent::Draw is emitted.
        let (transport, mut brain) = mem_pair();
        let events = Rc::new(RefCell::new(Vec::new()));
        let ev_log = events.clone();
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.mode = Mode::Guide;
        cfg.enable_draw = true;
        let mut c = Client::new(cfg, transport, fakes::backends(None).0);
        c.set_event_sink(Box::new(move |ev| ev_log.borrow_mut().push(ev)));
        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session": "s_1", "brain": "test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let Some(Incoming::Text(raw)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected session.create");
        };
        let create: Value = serde_json::from_str(&raw).unwrap();
        let caps = create["data"]["capabilities"].as_array().unwrap();
        assert!(caps.iter().any(|v| v == "draw"), "missing draw cap: {caps:?}");

        c.frames.push_back((
            1,
            Mapping {
                region: [0.0, 0.0, 1280.0, 800.0],
                frame: [1280, 800],
            },
        ));
        let res = c
            .run(&WireCommand {
                cmd_id: "d2".into(),
                line: r#"circle 200 300 40 "Settings" color=blue"#.into(),
                seq: Some(1),
                frame_seq: Some(1),
                mode: Some(Mode::Guide),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(res, json!({"via": "overlay"}));
        let logged = events.borrow();
        assert!(matches!(
            &logged[0],
            LiveEvent::Draw { verb, frame: Some([1280, 800]), .. } if verb == "circle"
        ));
    }

    #[test]
    fn draw_refuses_secure_password_fields_with_draw_secure_field() {
        use crate::backend::{Accessibility, AxAction};
        use crate::fakes;
        use crate::transport::mem_pair;

        struct SecureAx;
        impl Accessibility for SecureAx {
            fn tree(
                &mut self,
                _target: TargetBinding,
                _region: [f64; 4],
                _frame: [u32; 2],
            ) -> Result<Vec<AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _target: TargetBinding,
                _element: &AxElement,
                _action: &AxAction,
            ) -> Result<&'static str, String> {
                Err("no_target_app".into())
            }
            fn focused_element(&mut self) -> Option<AxElement> {
                Some(AxElement {
                    role: privacy::SECURE_ROLE.into(),
                    x: 100,
                    y: 200,
                    w: 220,
                    h: 36,
                    ..Default::default()
                })
            }
        }

        let (transport, _brain) = mem_pair();
        let mut backends = fakes::backends(None).0;
        backends.ax = Box::new(SecureAx);
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.mode = Mode::Guide;
        cfg.enable_draw = true;
        let mut c = Client::new(cfg, transport, backends);
        c.frames.push_back((
            1,
            Mapping {
                region: [0.0, 0.0, 1280.0, 800.0],
                frame: [1280, 800],
            },
        ));
        c.tables.push_back((
            "t1".into(),
            vec![AxElement {
                n: Some(1),
                role: privacy::SECURE_ROLE.into(),
                x: 100,
                y: 200,
                w: 220,
                h: 36,
                ..Default::default()
            }],
        ));

        let cmd = |line: &str, el: Option<ElementRef>| WireCommand {
            cmd_id: "d".into(),
            line: line.into(),
            seq: Some(1),
            frame_seq: Some(1),
            mode: Some(Mode::Guide),
            target: None,
            element: el,
            confirmed: None,
            activate: None,
        };

        // Overlapping coordinates refused.
        assert_eq!(
            c.run(&cmd("box 110 205 100 20", None)).unwrap_err(),
            "draw_secure_field"
        );
        // Targeting #1 refused.
        assert_eq!(
            c.run(&cmd(
                "circle #1",
                Some(ElementRef {
                    table: "t1".into(),
                    n: 1
                })
            ))
            .unwrap_err(),
            "draw_secure_field"
        );
        // Non-overlapping coordinates and clear are allowed.
        assert!(c.run(&cmd("circle 600 600 30", None)).is_ok());
        assert!(c.run(&cmd("clear", None)).is_ok());
    }

    #[test]
    fn live_audio_bridge_encodes_audio_in_and_decodes_voice_out_and_live_events() {
        use crate::fakes;
        use crate::transport::mem_pair;
        use std::sync::{Arc, Mutex};

        let pcm = vec![0x11u8, 0x22, 0x33, 0x44];
        let b64 = base64_encode(&pcm);
        assert_eq!(base64_decode(&b64).unwrap(), pcm);
        assert!(base64_decode("abc").is_err());
        assert!(base64_decode("ab=d").is_err());

        let (transport, mut brain) = mem_pair();
        let backends = fakes::backends(None).0;
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, transport, backends);
        let events = Arc::new(Mutex::new(Vec::new()));
        let sink = events.clone();
        c.set_event_sink(Box::new(move |ev| sink.lock().unwrap().push(ev)));

        c.send_live_start(Some("gemini-live:gemini-live-1"), true).unwrap();
        let start_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected text, got {other:?}"),
        };
        assert_eq!(start_msg["type"], ev::LIVE_START);
        assert_eq!(start_msg["data"]["provider"], "gemini-live:gemini-live-1");
        assert_eq!(start_msg["data"]["speak"], true);

        c.send_audio_chunk(&b64).unwrap();
        let audio_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Binary(b) => b,
            other => panic!("expected binary, got {other:?}"),
        };
        let (kind, _ts, _seq, payload) = media::decode(&audio_msg).unwrap();
        assert_eq!(kind, MediaKind::AudioIn);
        assert_eq!(payload, pcm.as_slice());

        assert!(c.send_audio_chunk(&base64_encode(&[1u8])).is_err());

        c.send_live_stop().unwrap();
        let stop_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected text, got {other:?}"),
        };
        assert_eq!(stop_msg["type"], ev::LIVE_STOP);

        // Brain sends VoiceOut binary frame + live.state / live.transcript / live.activity
        let voice_bytes = vec![0x55u8, 0x66, 0x77, 0x88];
        brain
            .send_binary(media::encode(MediaKind::VoiceOut, 0.5, 1, &voice_bytes))
            .unwrap();
        assert!(c.pump(Duration::from_millis(50)).unwrap().is_none());

        brain
            .send_text(encode(
                ev::LIVE_STATE,
                Some("s_1"),
                1.0,
                1,
                &json!({"on": true, "provider": "gemini-live:gemini-live-1", "audio_rate": 24000}),
            ))
            .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();

        brain
            .send_text(encode(
                ev::LIVE_TRANSCRIPT,
                Some("s_1"),
                1.1,
                2,
                &json!({"role": "agent", "text": "Hello", "final": true}),
            ))
            .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();

        brain
            .send_text(encode(
                ev::LIVE_ACTIVITY,
                Some("s_1"),
                1.2,
                3,
                &json!({"who": "user", "active": true}),
            ))
            .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();

        let captured = events.lock().unwrap();
        assert!(captured.iter().any(|e| matches!(
            e,
            LiveEvent::VoiceOut { pcm_b64, sample_rate: 24000 } if pcm_b64 == &base64_encode(&voice_bytes)
        )));
        assert!(captured.iter().any(|e| matches!(
            e,
            LiveEvent::LiveState {
                on: true,
                audio_rate: Some(24000),
                ..
            }
        )));
        assert!(captured.iter().any(|e| matches!(
            e,
            LiveEvent::LiveTranscript { role, text, is_final: Some(true) } if role == "agent" && text == "Hello"
        )));
        assert!(captured.iter().any(|e| matches!(
            e,
            LiveEvent::LiveActivity { who, active: true, .. } if who == "user"
        )));
    }

    #[test]
    fn active_window_table_advertises_ax_elements_in_fullscreen_but_run_element_refuses() {
        use crate::backend::Accessibility;
        use crate::fakes;
        use crate::transport::mem_pair;

        struct ActiveAx;
        impl Accessibility for ActiveAx {
            fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
                Err("no_target_app".into())
            }
            fn supports_active_window_table(&self) -> bool {
                true
            }
            fn active_window_tree(
                &mut self,
                _region: [f64; 4],
                _frame: [u32; 2],
            ) -> Result<Option<crate::backend::ActiveWindowTree>, String> {
                let binding = TargetBinding {
                    pid: 42,
                    start_time: 99,
                };
                let root = AxNode {
                    role: "window".into(),
                    title: Some("Browser".into()),
                    enabled: true,
                    owner: Some(binding),
                    rect: [0, 0, 1280, 800],
                    children: vec![AxNode {
                        role: "button".into(),
                        title: Some("Settings".into()),
                        enabled: true,
                        owner: Some(binding),
                        rect: [100, 100, 80, 32],
                        ..Default::default()
                    }],
                    ..Default::default()
                };
                Ok(Some(crate::backend::ActiveWindowTree {
                    binding,
                    app_name: "Firefox".into(),
                    nodes: vec![root],
                    truncated: true,
                }))
            }
            fn supports_hit_test(&self) -> bool {
                true
            }
            fn hit_at(&mut self, point: [i64; 2], _region: [f64; 4], _frame: [u32; 2]) -> Option<AxElement> {
                if point == [120, 110] {
                    Some(AxElement {
                        role: "button".into(),
                        title: Some("Settings".into()),
                        x: 100,
                        y: 100,
                        w: 80,
                        h: 32,
                        ..Default::default()
                    })
                } else {
                    None
                }
            }
        }

        let (transport, mut brain) = mem_pair();
        let mut backends = fakes::backends(None).0;
        backends.ax = Box::new(ActiveAx);
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, transport, backends);
        created(&mut brain);
        c.start(Duration::from_millis(50)).unwrap();

        let create_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected session.create, got {other:?}"),
        };
        let caps = create_msg["data"]["capabilities"].as_array().unwrap();
        assert!(caps.contains(&json!("ax.elements")));
        assert!(caps.contains(&json!("ax.hit")));

        assert!(c.capture_once().unwrap());
        // Drain binary frame + frame.meta, then verify ax.elements carries app name and truncated flag.
        let mut saw_table = false;
        while let Ok(Some(msg)) = brain.recv(Duration::from_millis(10)) {
            if let Incoming::Text(t) = msg {
                let v: Value = serde_json::from_str(&t).unwrap();
                if v["type"] == ev::AX_ELEMENTS {
                    assert_eq!(v["data"]["app"], "Firefox");
                    assert_eq!(v["data"]["truncated"], true);
                    assert_eq!(v["data"]["elements"].as_array().unwrap().len(), 1);
                    saw_table = true;
                }
            }
        }
        assert!(saw_table);

        // ax.query with point/frame_seq returns hit element when matched and omits hit otherwise.
        brain
            .send_text(
                json!({
                    "type": ev::AX_QUERY,
                    "id": "q1",
                    "session": "s_1",
                    "ts": 1.0,
                    "data": { "query_id": "ax_hit_1", "point": [120, 110], "frame_seq": 1 }
                })
                .to_string(),
            )
            .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let hit_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected ax.result, got {other:?}"),
        };
        assert_eq!(hit_msg["type"], ev::AX_RESULT);
        assert_eq!(hit_msg["data"]["frame"], json!([1280, 800]));
        assert_eq!(hit_msg["data"]["hit"]["role"], "button");
        assert_eq!(hit_msg["data"]["hit"]["title"], "Settings");

        brain
            .send_text(
                json!({
                    "type": ev::AX_QUERY,
                    "id": "q2",
                    "session": "s_1",
                    "ts": 1.0,
                    "data": { "query_id": "ax_hit_2", "point": [10, 10], "frame_seq": 1 }
                })
                .to_string(),
            )
            .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let miss_msg = match brain.recv(Duration::from_millis(50)).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected ax.result, got {other:?}"),
        };
        assert_eq!(miss_msg["type"], ev::AX_RESULT);
        assert_eq!(miss_msg["data"]["frame"], json!([1280, 800]));
        assert!(miss_msg["data"].get("hit").is_none());

        // FullScreen mode MUST still refuse #N element lines with no_target_app.
        let cmd = WireCommand {
            cmd_id: "c1".into(),
            line: "press #1".into(),
            seq: Some(1),
            frame_seq: Some(1),
            mode: Some(Mode::Drive),
            target: None,
            element: Some(ElementRef {
                table: "t1".into(),
                n: 1,
            }),
            confirmed: None,
            activate: None,
        };
        assert_eq!(c.run(&cmd).unwrap_err(), "no_target_app");
    }

    #[test]
    fn phase2_wires_changed_rect_os_state_read_t_capabilities_and_os_primitives() {
        use crate::backend::{Capture, Frame, Input, OsPrimitive};
        use crate::fakes;
        use crate::plan::PlannedEvent;
        use crate::privacy::CapturePlan;
        use crate::transport::mem_pair;
        use std::cell::RefCell;
        use std::rc::Rc;

        struct DiffCapture(Option<Vec<i64>>);
        impl Capture for DiffCapture {
            fn displays(&self) -> Vec<DisplayInfo> {
                vec![DisplayInfo {
                    id: 1,
                    width_pt: 1280.0,
                    height_pt: 720.0,
                    scale: 1.0,
                    origin: [0.0, 0.0],
                }]
            }
            fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
                (display == 1).then_some([0.0, 0.0, 1280.0, 720.0])
            }
            fn windows(&self) -> Vec<crate::privacy::WindowInfo> {
                Vec::new()
            }
            fn grab(&mut self, _display: u32, _plan: &CapturePlan) -> Result<Frame, String> {
                Ok(Frame {
                    jpeg: vec![0xff, 0xd8, 0xff, 0xd9],
                    width: 1280,
                    height: 720,
                    owner: None,
                    changed_rect: self.0.clone(),
                })
            }
        }

        struct OsInput {
            enabled: bool,
            calls: Rc<RefCell<Vec<OsPrimitive>>>,
        }
        impl Input for OsInput {
            fn name(&self) -> &'static str {
                "fake-os"
            }
            fn supports_os_primitives(&self) -> bool {
                self.enabled
            }
            fn os_state(&mut self) -> Option<OsState> {
                self.enabled.then(|| OsState {
                    active_window: Some(ActiveWindowState {
                        title: "Browser".into(),
                        wm_class: "firefox".into(),
                        pid: Some(4242),
                    }),
                    media: vec![MediaPlayerState {
                        player: "firefox".into(),
                        status: "Playing".into(),
                        title: Some("Demo".into()),
                    }],
                    audio_active: Some(true),
                })
            }
            fn run_os_primitive(&mut self, op: &OsPrimitive) -> Result<Value, String> {
                self.calls.borrow_mut().push(op.clone());
                Ok(json!({ "via": "os-fake", "ok": true }))
            }
            fn post(
                &mut self,
                _events: &[PlannedEvent],
                _mode: Mode,
                _target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                Ok("fake")
            }
        }

        let make = |mode: Mode, enabled: bool, changed_rect: Option<Vec<i64>>| {
            let calls = Rc::new(RefCell::new(Vec::new()));
            let (transport, mut brain) = mem_pair();
            let mut backends = fakes::backends(None).0;
            backends.capture = Box::new(DiffCapture(changed_rect));
            backends.input = Box::new(OsInput {
                enabled,
                calls: calls.clone(),
            });
            let mut cfg = ClientConfig::new("freefall-linux/0.3");
            cfg.mode = mode;
            cfg.drive_consent = mode == Mode::Drive;
            let mut c = Client::new(cfg, transport, backends);
            created(&mut brain);
            c.start(Duration::from_millis(50)).unwrap();
            let Some(Incoming::Text(raw)) = brain.recv(Duration::from_millis(50)).unwrap() else {
                panic!("expected session.create");
            };
            let create: Value = serde_json::from_str(&raw).unwrap();
            (c, brain, create, calls)
        };

        // Capabilities omitted when supports_os_primitives() is false.
        let (_c_off, _brain_off, create_off, _) = make(Mode::Drive, false, Some(vec![]));
        let caps_off = create_off["data"]["capabilities"].as_array().unwrap();
        for cap in ["media", "window", "clipboard"] {
            assert!(!caps_off.contains(&json!(cap)), "unexpected cap {cap}: {caps_off:?}");
        }

        // Capabilities advertised, changed_rect and os_state populated in FrameMeta.
        let (mut c, mut brain, create, calls) = make(Mode::Drive, true, Some(vec![32, 40, 16, 16]));
        let caps = create["data"]["capabilities"].as_array().unwrap();
        for cap in ["media", "window", "clipboard"] {
            assert!(caps.contains(&json!(cap)), "missing cap {cap}: {caps:?}");
        }
        assert!(c.capture_once().unwrap());
        let mut saw_meta = false;
        while let Ok(Some(msg)) = brain.recv(Duration::from_millis(20)) {
            if let Incoming::Text(t) = msg {
                let v: Value = serde_json::from_str(&t).unwrap();
                if v["type"] == ev::FRAME_META {
                    assert_eq!(v["data"]["changed_rect"], json!([32, 40, 16, 16]));
                    assert_eq!(v["data"]["os_state"]["active_window"]["wm_class"], "firefox");
                    assert_eq!(v["data"]["os_state"]["media"][0]["status"], "Playing");
                    assert_eq!(v["data"]["os_state"]["audio_active"], true);
                    saw_meta = true;
                }
            }
        }
        assert!(saw_meta, "expected FrameMeta message");

        // Live OS primitive dispatches to backend without requiring frame mapping.
        let res = c
            .run(&WireCommand {
                cmd_id: "os1".into(),
                line: r#"media.pause "firefox""#.into(),
                seq: None,
                frame_seq: None,
                mode: Some(Mode::Drive),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(res, json!({ "via": "os-fake", "ok": true }));
        assert_eq!(
            calls.borrow().as_slice(),
            &[OsPrimitive::MediaPause {
                player: Some("firefox".into())
            }]
        );

        // Dry-run plans OS primitive without calling backend.
        let (mut c_dry, _brain_dry, _create_dry, calls_dry) = make(Mode::DryRun, true, Some(vec![]));
        let res_dry = c_dry
            .run(&WireCommand {
                cmd_id: "os2".into(),
                line: "window.list".into(),
                seq: None,
                frame_seq: None,
                mode: Some(Mode::DryRun),
                target: None,
                element: None,
                confirmed: None,
                activate: None,
            })
            .unwrap();
        assert_eq!(res_dry, json!({ "via": "dry-run", "planned": ["window.list"] }));
        assert!(calls_dry.borrow().is_empty());

        // Active-window AxElements stamps read_t on both full and unchanged tables.
        let (transport, mut brain) = mem_pair();
        let target = TargetBinding { pid: 7, start_time: 11 };
        let mut backends = fakes::backends(Some(target)).0;
        backends.input = Box::new(OsInput {
            enabled: true,
            calls: Rc::new(RefCell::new(Vec::new())),
        });
        let mut cfg = ClientConfig::new("freefall-linux/0.3");
        cfg.scope = CaptureScope::Private {
            display: 1,
            name: "FixtureApp".into(),
            binding: target,
        };
        let mut c_priv = Client::new(cfg, transport, backends);
        created(&mut brain);
        c_priv.start(Duration::from_millis(50)).unwrap();
        let _ = brain.recv(Duration::from_millis(50)).unwrap();
        let mut read_ts = Vec::new();
        for _ in 0..2 {
            assert!(c_priv.capture_once().unwrap());
            while let Ok(Some(msg)) = brain.recv(Duration::from_millis(20)) {
                if let Incoming::Text(t) = msg {
                    let v: Value = serde_json::from_str(&t).unwrap();
                    if v["type"] == ev::AX_ELEMENTS {
                        read_ts.push(v["data"]["read_t"].as_f64());
                    }
                }
            }
        }
        assert_eq!(read_ts.len(), 2, "expected full + unchanged AX_ELEMENTS");
        assert!(read_ts.iter().all(Option::is_some), "read_t missing: {read_ts:?}");
    }
}
