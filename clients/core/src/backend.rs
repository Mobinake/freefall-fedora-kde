//! The OS seams. Each client implements these for its platform; `fakes`
//! implements them for tests on any OS.

use crate::plan::PlannedEvent;
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding, WindowInfo};
use crate::protocol::{AxElement, DisplayInfo, Mode, OsState};

/// One encoded frame.
#[derive(Debug, Clone)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    pub width: u32,
    pub height: u32,
    /// The process the pixels came from: Some(binding) for a Private-mode
    /// frame built only from that process's windows, None for full screen.
    pub owner: Option<TargetBinding>,
    /// Dirty region `[x, y, w, h]` in final frame pixels, `Some(vec![])` when
    /// unchanged, or `None` when unknown (first frame or dimension change).
    pub changed_rect: Option<Vec<i64>>,
}

/// Native OS primitive dispatched without posting HID pointer/keyboard events.
#[derive(Debug, Clone, PartialEq)]
pub enum OsPrimitive {
    MediaPlay { player: Option<String> },
    MediaPause { player: Option<String> },
    MediaNext { player: Option<String> },
    MediaPrevious { player: Option<String> },
    MediaSeek { seconds: f64, player: Option<String> },
    WindowList,
    WindowFocus { query: String },
    ClipboardRead,
    ClipboardWrite { text: String },
}

pub trait Capture {
    /// Re-read the display layout before bounds are used for a frame
    /// (#748). Default: no-op for backends that already read live
    /// coordinates (X11) or cannot change (portal snapshots). The session
    /// calls this at the top of every capture cycle.
    fn refresh(&mut self) {}
    fn displays(&self) -> Vec<DisplayInfo>;
    /// `[x, y, w, h]` of a display in global points.
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]>;
    /// Top-level windows with their owning process (for Private mode).
    fn windows(&self) -> Vec<WindowInfo>;
    /// On-screen windows of password managers (`privacy::is_password_manager`),
    /// `[x, y, w, h]` in global points: `grab` blacks them out when the plan
    /// lists them. Default: none, for a backend that cannot list windows
    /// (the Wayland portal hands over finished frames).
    fn password_manager_windows(&self) -> Vec<[f64; 4]> {
        Vec::new()
    }
    /// Private mode: password manager windows when only `target_pid`'s own
    /// windows can cover its vaults. Default: same as `password_manager_windows`.
    fn password_manager_windows_for(&self, _target_pid: Option<u32>) -> Vec<[f64; 4]> {
        self.password_manager_windows()
    }
    /// Capture what `plan` allows: its region, masked to `plan.keep` when set,
    /// with `plan.hide` blacked out (`privacy::black_out`) before encoding.
    /// Windows: Windows.Graphics.Capture (per window in Private mode).
    /// Linux: X11 per-window capture, or the ScreenCast portal on Wayland.
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String>;
    /// Active captured monitor rectangle `[x, y, w, h]` in global coordinates
    /// for the most recent `grab`, when cropped from a multi-monitor desktop.
    fn last_monitor_rect(&self) -> Option<[i64; 4]> {
        None
    }
    /// Pass the last executed click `(global_xy, timestamp)` so capture
    /// backends can draw a subtle feedback ring for spatial self-correction.
    fn set_last_click(&mut self, _click: Option<([f64; 2], std::time::Instant)>) {}
}

/// Bounded read-only element tree for the active foreground window.
#[derive(Debug, Clone)]
pub struct ActiveWindowTree {
    pub binding: TargetBinding,
    pub app_name: String,
    pub nodes: Vec<AxNode>,
    /// True when traversal stopped early due to budget, node, element, or depth cap.
    pub truncated: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub enum AxAction {
    Press,
    Focus,
    Insert(String),
}

pub trait Accessibility {
    /// The bound target's accessibility tree, rects in pixels of the frame
    /// that shows `region` at `frame` size. Reads only that process.
    /// Windows: UI Automation. Linux: AT-SPI.
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String>;
    /// Act on an element without the pointer (invoke, focus, set value).
    /// Returns the `observed.via` value: ax-press, ax-focus, ax-insert, ax-value.
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String>;
    /// Full-screen Drive focus check: returns `Some(true)` if the focused
    /// accessible is a password field, `Some(false)` if accessibility is
    /// reachable and no password field is focused, or `None` if unavailable
    /// (caller fails closed to secure).
    fn focused_is_password(&mut self) -> Option<bool> {
        None
    }
    /// Best-effort focused element metadata for full-screen Drive mode
    /// (e.g. search/entry bars for safety gating). Password fields must
    /// report `privacy::SECURE_ROLE` with no title or value.
    fn focused_element(&mut self) -> Option<AxElement> {
        None
    }
    /// Whether this backend can supply a bounded read-only element table for
    /// the active foreground application in full-screen Drive mode.
    fn supports_active_window_table(&self) -> bool {
        false
    }
    /// Best-effort read-only element tree for the currently active foreground
    /// application in full-screen Drive mode, or `Ok(None)` when unavailable
    /// or no active window could be resolved.
    fn active_window_tree(&mut self, _region: [f64; 4], _frame: [u32; 2]) -> Result<Option<ActiveWindowTree>, String> {
        Ok(None)
    }
    /// Whether this backend can answer `ax.query` point hit-test requests
    /// (advertised as the `ax.hit` capability).
    fn supports_hit_test(&self) -> bool {
        false
    }
    /// Best-effort accessibility hit test at frame pixel `point` within the
    /// active/bound window. Must return `None` on PID or geometry mismatch and
    /// redact password fields to `privacy::SECURE_ROLE` with no title/label/value.
    fn hit_at(&mut self, _point: [i64; 2], _region: [f64; 4], _frame: [u32; 2]) -> Option<AxElement> {
        None
    }
    /// Optional read-back gate for `run_element`: returns `true` when the
    /// backend confirms (or cannot disconfirm) that `element` belongs to
    /// `target` at its validated geometry.
    fn verify_read_back(
        &mut self,
        _target: TargetBinding,
        _element: &AxElement,
        _region: [f64; 4],
        _frame: [u32; 2],
    ) -> bool {
        true
    }
}

/// Platform launcher for opening desktop applications or validated HTTP(S) URLs.
pub trait Launcher: Send {
    /// Open `target` (an app name or HTTP(S) URL) and return the human-readable
    /// name or normalized URL that was launched.
    fn open(&self, target: &str) -> Result<String, String>;
}

/// What a typed text line's read-back told (`observed.verified`, public #3454).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TypedCheck {
    /// A fresh read of the target control shows the typed text.
    Verified,
    /// The text went out, but nothing showed that it arrived; the reason is
    /// `observed.unverified` (a short code, never field or typed text).
    Unverified(&'static str),
}

pub trait Input {
    /// `input_backend` in session.create.
    fn name(&self) -> &'static str;
    /// Whether this client can handle `open "App"` / `open "https://..."`.
    fn supports_open(&self) -> bool {
        false
    }
    /// Open an app or URL target. Returns `Ok(None)` when the backend has no
    /// launcher configured, `Ok(Some(opened))` on success.
    fn open_target(&mut self, _target: &str) -> Result<Option<String>, String> {
        Ok(None)
    }
    /// Whether this client exposes native OS primitives (`media.*`, `window.*`,
    /// `clipboard.*`).
    fn supports_os_primitives(&self) -> bool {
        false
    }
    /// Compact OS context (active window, MPRIS2 media players, audio output
    /// activity) attached to `FrameMeta.os_state`. Never includes clipboard text.
    fn os_state(&mut self) -> Option<OsState> {
        None
    }
    /// Execute a native OS primitive and return its JSON `observed` payload.
    fn run_os_primitive(&mut self, _op: &OsPrimitive) -> Result<serde_json::Value, String> {
        Err("unsupported".into())
    }
    /// The read-back of the text the last `post` typed: `None` when it typed
    /// none, when the target is a password field (never read), or when this
    /// backend does not read typed text back. Taken once per post.
    fn take_typed_check(&mut self) -> Option<TypedCheck> {
        None
    }
    /// Post events. Background mode delivers to `target` only (no pointer
    /// takeover); drive mode posts system input. Returns `observed.via`.
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String>;
    /// Keys and buttons the agent holds down now (`plan::Held::names`). A
    /// backend that posts system input tracks them, leaves them out of its
    /// "user holds a modifier" check, and lets go of them in `release_all`.
    fn held(&self) -> Vec<String> {
        Vec::new()
    }
    /// Let go of everything the agent holds; returns what was released. The
    /// session calls it on Esc twice, user takeover, a failed post, `release
    /// all` and exit. A backend whose post fails part way through also
    /// releases before returning the error.
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        Ok(Vec::new())
    }
    /// Let go as a stop does (Esc twice, takeover, a failed post, exit): a
    /// held mouse button first goes back to where it went down
    /// (`Held::let_go_events`), so the control it was dragged onto does not
    /// fire. Backends that hold a button override it.
    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_all()
    }
}

/// Every OS seam a client needs, boxed so the session is OS-neutral.
pub struct Backends {
    pub capture: Box<dyn Capture>,
    pub ax: Box<dyn Accessibility>,
    pub input: Box<dyn Input>,
    pub probe: Box<dyn ProcessProbe>,
}
