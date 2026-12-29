//! Best-effort visible window geometry query on KDE Plasma Wayland for
//! password-manager blackout (`PortalCapture`).
//!
//! Queries `org.kde.KWin /Scripting` with an ephemeral JS script (falling back
//! to `kdotool` when available) under a strict 150 ms budget and a 250 ms
//! cache so capture frames are never stalled. Never logs window titles or
//! captions.

use freefall_client_core::privacy::{is_password_manager, visible_vaults};

#[cfg(target_os = "linux")]
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
#[cfg(target_os = "linux")]
use std::sync::{Mutex, mpsc};
#[cfg(target_os = "linux")]
use std::time::{Duration, Instant};

#[cfg(target_os = "linux")]
const QUERY_TIMEOUT: Duration = Duration::from_millis(150);
#[cfg(target_os = "linux")]
const CACHE_TTL: Duration = Duration::from_millis(250);

/// One visible top-level window reported by KWin on KDE Wayland.
#[derive(Debug, Clone, PartialEq)]
pub struct KWinWindow {
    pub resource_class: String,
    pub caption: String,
    /// Logical `[x, y, width, height]` in compositor global coordinates.
    pub rect: [f64; 4],
    /// Process ID reported by KWin, when available.
    pub pid: Option<u32>,
    /// Whether this window is currently focused/active in KWin.
    pub active: bool,
    /// Output scale factor of the screen hosting this window, when reported.
    pub scale: Option<f64>,
}

/// Whether `w` belongs to a password manager or system keyring dialog.
///
/// Checks `freefall_client_core::privacy::is_password_manager` against the
/// full `resource_class` and, for reverse-DNS Wayland app IDs such as
/// `org.keepassxc.KeePassXC`, against non-empty dot-separated segments.
pub fn is_password_manager_window(w: &KWinWindow) -> bool {
    if is_password_manager(&w.resource_class, &w.caption) {
        return true;
    }
    w.resource_class.contains('.')
        && w.resource_class
            .split('.')
            .any(|seg| !seg.is_empty() && is_password_manager(seg, &w.caption))
}

/// Logical `[x, y, w, h]` rectangles of password manager windows to black out.
///
/// When `stacked_bottom_to_top` is true (`workspace.stackingOrder`), opaque
/// windows stacked above a vault hide the covered region just like X11.
pub fn visible_password_manager_logical_rects(windows: &[KWinWindow], stacked_bottom_to_top: bool) -> Vec<[f64; 4]> {
    let valid = |w: &KWinWindow| w.rect.iter().all(|v| v.is_finite()) && w.rect[2] > 0.0 && w.rect[3] > 0.0;
    if !stacked_bottom_to_top {
        return windows
            .iter()
            .filter(|w| valid(w) && is_password_manager_window(w))
            .map(|w| w.rect)
            .collect();
    }
    let front_to_back: Vec<&KWinWindow> = windows.iter().rev().collect();
    visible_vaults(
        &front_to_back,
        |w| valid(w) && is_password_manager_window(w),
        |w| valid(w),
        |w| w.rect,
    )
}

/// Map matching password-manager windows from logical `bounds` (`[x, y, w, h]`)
/// into frame pixel rectangles `[x, y, w, h]` clamped to `frame_size`.
pub fn password_manager_rects(windows: &[KWinWindow], bounds: [f64; 4], frame_size: [u32; 2]) -> Vec<[i32; 4]> {
    if !bounds.iter().all(|v| v.is_finite())
        || bounds[2] <= 0.0
        || bounds[3] <= 0.0
        || frame_size[0] == 0
        || frame_size[1] == 0
    {
        return Vec::new();
    }
    let sx = frame_size[0] as f64 / bounds[2];
    let sy = frame_size[1] as f64 / bounds[3];
    let fw = frame_size[0] as i64;
    let fh = frame_size[1] as i64;

    let mut out = Vec::new();
    for w in windows {
        if !w.rect.iter().all(|v| v.is_finite()) || w.rect[2] <= 0.0 || w.rect[3] <= 0.0 {
            continue;
        }
        if !is_password_manager_window(w) {
            continue;
        }
        let x1 = w.rect[0].max(bounds[0]);
        let y1 = w.rect[1].max(bounds[1]);
        let x2 = (w.rect[0] + w.rect[2]).min(bounds[0] + bounds[2]);
        let y2 = (w.rect[1] + w.rect[3]).min(bounds[1] + bounds[3]);
        if x2 <= x1 || y2 <= y1 {
            continue;
        }
        // Round outward so no edge pixel of a hidden window survives scaling.
        let px0 = (((x1 - bounds[0]) * sx).floor() as i64).clamp(0, fw);
        let py0 = (((y1 - bounds[1]) * sy).floor() as i64).clamp(0, fh);
        let px1 = (((x2 - bounds[0]) * sx).ceil() as i64).clamp(0, fw);
        let py1 = (((y2 - bounds[1]) * sy).ceil() as i64).clamp(0, fh);
        let pw = px1 - px0;
        let ph = py1 - py0;
        if pw > 0 && ph > 0 {
            out.push([px0 as i32, py0 as i32, pw as i32, ph as i32]);
        }
    }
    out
}

/// Whether the current session looks like KDE Plasma on Wayland.
pub fn is_kde_desktop(xdg_current_desktop: Option<&str>, wayland_display: Option<&str>) -> bool {
    let has_wayland = wayland_display.is_some_and(|v| !v.trim().is_empty());
    let has_kde = xdg_current_desktop.is_some_and(|v| {
        v.split(':').any(|part| part.trim().eq_ignore_ascii_case("KDE")) || v.to_ascii_uppercase().contains("KDE")
    });
    has_wayland && has_kde
}

// ------------------------------------------------------------------ pure parsers

/// Parse JSON payload emitted by the KWin script:
/// `{"stacked":true,"windows":[{"resourceClass":"...","caption":"...","rect":[x,y,w,h]}]}`.
/// Also accepts a bare JSON array `[{"resourceClass":...}]`.
pub fn parse_kwin_json(input: &str) -> Result<(Vec<KWinWindow>, bool), String> {
    let mut p = JsonParser::new(input);
    p.skip_ws();
    if p.peek() == Some(b'[') {
        let windows = p.parse_window_array()?;
        return Ok((windows, true));
    }
    p.expect(b'{')?;
    let mut stacked = true;
    let mut windows = Vec::new();
    p.skip_ws();
    if p.peek() != Some(b'}') {
        loop {
            let key = p.parse_string()?;
            p.skip_ws();
            p.expect(b':')?;
            p.skip_ws();
            match key.as_str() {
                "stacked" => stacked = p.parse_bool()?,
                "windows" => windows = p.parse_window_array()?,
                _ => p.skip_value()?,
            }
            p.skip_ws();
            match p.peek() {
                Some(b',') => {
                    p.advance();
                    p.skip_ws();
                }
                Some(b'}') => break,
                _ => return Err("unexpected token in KWin JSON object".into()),
            }
        }
    }
    p.expect(b'}')?;
    Ok((windows, stacked))
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(s: &'a str) -> Self {
        Self {
            bytes: s.as_bytes(),
            pos: 0,
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn advance(&mut self) {
        self.pos += 1;
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.peek() {
            if matches!(b, b' ' | b'\t' | b'\r' | b'\n') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn expect(&mut self, ch: u8) -> Result<(), String> {
        self.skip_ws();
        if self.peek() == Some(ch) {
            self.pos += 1;
            Ok(())
        } else {
            Err(format!("expected '{}'", ch as char))
        }
    }

    fn parse_bool(&mut self) -> Result<bool, String> {
        self.skip_ws();
        if self.bytes[self.pos..].starts_with(b"true") {
            self.pos += 4;
            Ok(true)
        } else if self.bytes[self.pos..].starts_with(b"false") {
            self.pos += 5;
            Ok(false)
        } else {
            Err("expected boolean".into())
        }
    }

    fn parse_f64(&mut self) -> Result<f64, String> {
        self.skip_ws();
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        while let Some(b) = self.peek() {
            if b.is_ascii_digit() || matches!(b, b'.' | b'e' | b'E' | b'+' | b'-') {
                self.pos += 1;
            } else {
                break;
            }
        }
        if self.pos == start {
            return Err("expected number".into());
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|e| e.to_string())?;
        s.parse::<f64>().map_err(|e| e.to_string())
    }

    fn parse_string(&mut self) -> Result<String, String> {
        self.expect(b'"')?;
        let mut out = String::new();
        while let Some(b) = self.peek() {
            self.pos += 1;
            match b {
                b'"' => return Ok(out),
                b'\\' => {
                    let esc = self.peek().ok_or("unterminated JSON escape")?;
                    self.pos += 1;
                    match esc {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{0008}'),
                        b'f' => out.push('\u{000c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let code = self.parse_hex4()?;
                            if (0xD800..=0xDBFF).contains(&code)
                                && self.bytes.get(self.pos..self.pos + 2) == Some(b"\\u")
                            {
                                self.pos += 2;
                                let low = self.parse_hex4()?;
                                if (0xDC00..=0xDFFF).contains(&low) {
                                    let cp = 0x10000 + (((code as u32 - 0xD800) << 10) | (low as u32 - 0xDC00));
                                    if let Some(ch) = char::from_u32(cp) {
                                        out.push(ch);
                                    }
                                    continue;
                                }
                            }
                            if let Some(ch) = char::from_u32(code as u32) {
                                out.push(ch);
                            }
                        }
                        other => return Err(format!("invalid JSON escape \\{}", other as char)),
                    }
                }
                _ => {
                    let start = self.pos - 1;
                    while let Some(nb) = self.peek() {
                        if nb == b'"' || nb == b'\\' {
                            break;
                        }
                        self.pos += 1;
                    }
                    let slice = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|e| e.to_string())?;
                    out.push_str(slice);
                }
            }
        }
        Err("unterminated JSON string".into())
    }

    fn parse_hex4(&mut self) -> Result<u16, String> {
        if self.pos + 4 > self.bytes.len() {
            return Err("truncated \\u escape".into());
        }
        let hex = std::str::from_utf8(&self.bytes[self.pos..self.pos + 4]).map_err(|e| e.to_string())?;
        self.pos += 4;
        u16::from_str_radix(hex, 16).map_err(|e| e.to_string())
    }

    fn parse_rect(&mut self) -> Result<[f64; 4], String> {
        self.expect(b'[')?;
        let mut rect = [0.0; 4];
        for (i, slot) in rect.iter_mut().enumerate() {
            *slot = self.parse_f64()?;
            self.skip_ws();
            if i < 3 {
                self.expect(b',')?;
            }
        }
        self.expect(b']')?;
        Ok(rect)
    }

    fn parse_window_array(&mut self) -> Result<Vec<KWinWindow>, String> {
        self.expect(b'[')?;
        let mut out = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.advance();
            return Ok(out);
        }
        loop {
            out.push(self.parse_window()?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.advance();
                    self.skip_ws();
                }
                Some(b']') => {
                    self.advance();
                    break;
                }
                _ => return Err("expected ',' or ']' in window array".into()),
            }
        }
        Ok(out)
    }

    fn parse_window(&mut self) -> Result<KWinWindow, String> {
        self.expect(b'{')?;
        let mut resource_class = String::new();
        let mut caption = String::new();
        let mut rect = [0.0; 4];
        let mut pid = None;
        let mut active = false;
        let mut scale = None;
        self.skip_ws();
        if self.peek() != Some(b'}') {
            loop {
                let key = self.parse_string()?;
                self.skip_ws();
                self.expect(b':')?;
                self.skip_ws();
                match key.as_str() {
                    "resourceClass" => resource_class = self.parse_string()?,
                    "caption" => caption = self.parse_string()?,
                    "rect" => rect = self.parse_rect()?,
                    "pid" => {
                        if self.bytes[self.pos..].starts_with(b"null") {
                            self.pos += 4;
                        } else {
                            let v = self.parse_f64()?;
                            if v.is_finite() && v > 0.0 && v <= u32::MAX as f64 {
                                pid = Some(v as u32);
                            }
                        }
                    }
                    "active" => active = self.parse_bool()?,
                    "scale" => {
                        if self.bytes[self.pos..].starts_with(b"null") {
                            self.pos += 4;
                        } else {
                            let v = self.parse_f64()?;
                            if v.is_finite() && v > 0.0 {
                                scale = Some(v);
                            }
                        }
                    }
                    _ => self.skip_value()?,
                }
                self.skip_ws();
                match self.peek() {
                    Some(b',') => {
                        self.advance();
                        self.skip_ws();
                    }
                    Some(b'}') => break,
                    _ => return Err("expected ',' or '}' in window object".into()),
                }
            }
        }
        self.expect(b'}')?;
        Ok(KWinWindow {
            resource_class,
            caption,
            rect,
            pid,
            active,
            scale,
        })
    }

    fn skip_value(&mut self) -> Result<(), String> {
        self.skip_ws();
        match self.peek() {
            Some(b'"') => {
                let _ = self.parse_string()?;
                Ok(())
            }
            Some(b'{') => {
                self.advance();
                self.skip_ws();
                if self.peek() == Some(b'}') {
                    self.advance();
                    return Ok(());
                }
                loop {
                    let _ = self.parse_string()?;
                    self.expect(b':')?;
                    self.skip_value()?;
                    self.skip_ws();
                    match self.peek() {
                        Some(b',') => self.advance(),
                        Some(b'}') => {
                            self.advance();
                            return Ok(());
                        }
                        _ => return Err("invalid JSON object".into()),
                    }
                }
            }
            Some(b'[') => {
                self.advance();
                self.skip_ws();
                if self.peek() == Some(b']') {
                    self.advance();
                    return Ok(());
                }
                loop {
                    self.skip_value()?;
                    self.skip_ws();
                    match self.peek() {
                        Some(b',') => self.advance(),
                        Some(b']') => {
                            self.advance();
                            return Ok(());
                        }
                        _ => return Err("invalid JSON array".into()),
                    }
                }
            }
            Some(b't' | b'f') => {
                let _ = self.parse_bool()?;
                Ok(())
            }
            Some(b'n') if self.bytes[self.pos..].starts_with(b"null") => {
                self.pos += 4;
                Ok(())
            }
            Some(b'-' | b'0'..=b'9') => {
                let _ = self.parse_f64()?;
                Ok(())
            }
            _ => Err("unexpected JSON token".into()),
        }
    }
}

/// Active monitor layout reported by KWin on KDE Plasma Wayland.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct KWinMonitorContext {
    /// Output screen rectangles `[x, y, w, h]` in logical global coordinates.
    pub screens: Vec<[f64; 4]>,
    /// Global cursor position `[x, y]` if reported.
    pub cursor: Option<[f64; 2]>,
    /// Focused/active window geometry `[x, y, w, h]` if reported.
    pub active_window: Option<[f64; 4]>,
}

/// Parse JSON payload emitted by the KWin active-monitor query script:
/// `{"screens":[[x,y,w,h],...],"cursor":[x,y],"activeWindow":[x,y,w,h]}`.
pub fn parse_kwin_monitor_json(input: &str) -> Result<KWinMonitorContext, String> {
    let mut p = JsonParser::new(input);
    p.expect(b'{')?;
    let mut ctx = KWinMonitorContext::default();
    p.skip_ws();
    if p.peek() != Some(b'}') {
        loop {
            let key = p.parse_string()?;
            p.skip_ws();
            p.expect(b':')?;
            p.skip_ws();
            match key.as_str() {
                "screens" => {
                    p.expect(b'[')?;
                    p.skip_ws();
                    if p.peek() != Some(b']') {
                        loop {
                            let r = p.parse_rect()?;
                            if r.iter().all(|v| v.is_finite()) && r[2] > 0.0 && r[3] > 0.0 {
                                ctx.screens.push(r);
                            }
                            p.skip_ws();
                            match p.peek() {
                                Some(b',') => {
                                    p.advance();
                                    p.skip_ws();
                                }
                                Some(b']') => break,
                                _ => return Err("expected ',' or ']' in screens array".into()),
                            }
                        }
                    }
                    p.expect(b']')?;
                }
                "cursor" => {
                    if p.bytes[p.pos..].starts_with(b"null") {
                        p.pos += 4;
                    } else {
                        p.expect(b'[')?;
                        let x = p.parse_f64()?;
                        p.expect(b',')?;
                        let y = p.parse_f64()?;
                        p.expect(b']')?;
                        if x.is_finite() && y.is_finite() {
                            ctx.cursor = Some([x, y]);
                        }
                    }
                }
                "activeWindow" => {
                    if p.bytes[p.pos..].starts_with(b"null") {
                        p.pos += 4;
                    } else {
                        let r = p.parse_rect()?;
                        if r.iter().all(|v| v.is_finite()) && r[2] > 0.0 && r[3] > 0.0 {
                            ctx.active_window = Some(r);
                        }
                    }
                }
                _ => p.skip_value()?,
            }
            p.skip_ws();
            match p.peek() {
                Some(b',') => {
                    p.advance();
                    p.skip_ws();
                }
                Some(b'}') => break,
                _ => return Err("unexpected token in KWin monitor JSON object".into()),
            }
        }
    }
    p.expect(b'}')?;
    Ok(ctx)
}

/// Parse `kdotool getwindowgeometry <id>` output (`Position: X,Y` + `Geometry: WxH`).
pub fn parse_kdotool_geometry(output: &str) -> Option<[f64; 4]> {
    let mut pos: Option<[f64; 2]> = None;
    let mut size: Option<[f64; 2]> = None;
    for line in output.lines() {
        let line = line.trim();
        if let Some(rest) = line.strip_prefix("Position:") {
            let coords = rest.trim().split(' ').next().unwrap_or("");
            if let Some((x, y)) = coords.split_once(',')
                && let (Ok(x), Ok(y)) = (x.trim().parse::<f64>(), y.trim().parse::<f64>())
            {
                pos = Some([x, y]);
            }
        } else if let Some(rest) = line.strip_prefix("Geometry:") {
            let dims = rest.trim().split(' ').next().unwrap_or("");
            if let Some((w, h)) = dims.split_once('x')
                && let (Ok(w), Ok(h)) = (w.trim().parse::<f64>(), h.trim().parse::<f64>())
            {
                size = Some([w, h]);
            }
        }
    }
    let ([x, y], [w, h]) = (pos?, size?);
    (w > 0.0 && h > 0.0).then_some([x, y, w, h])
}

// ------------------------------------------------------------------ Linux runtime query

#[cfg(target_os = "linux")]
mod linux_query {
    use super::*;
    use std::fs::OpenOptions;
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    use std::path::PathBuf;
    use zbus::blocking::Connection;

    const KWIN_DEST: &str = "org.kde.KWin";
    const KWIN_SCRIPTING_PATH: &str = "/Scripting";
    const KWIN_SCRIPTING_IFACE: &str = "org.kde.kwin.Scripting";
    const KWIN_SCRIPT_IFACE: &str = "org.kde.kwin.Script";
    const REPORT_PATH: &str = "/FreefallKWinWindows";
    const REPORT_IFACE: &str = "ai.freefall.KWinWindows";

    struct CachedQuery {
        at: Instant,
        rects: Vec<[f64; 4]>,
    }

    static CACHE: Mutex<Option<CachedQuery>> = Mutex::new(None);
    static LOGGED_FAILURE: AtomicBool = AtomicBool::new(false);
    static SCRIPT_SEQ: AtomicU64 = AtomicU64::new(0);

    struct ReportReceiver {
        tx: Mutex<Option<mpsc::Sender<String>>>,
    }

    #[zbus::interface(name = "ai.freefall.KWinWindows")]
    impl ReportReceiver {
        #[zbus(name = "Report")]
        fn report(&self, payload: String) {
            if let Ok(mut guard) = self.tx.lock()
                && let Some(tx) = guard.take()
            {
                let _ = tx.send(payload);
            }
        }
    }

    struct ScriptGuard<'a> {
        conn: &'a Connection,
        plugin_name: String,
        path: PathBuf,
    }

    impl Drop for ScriptGuard<'_> {
        fn drop(&mut self) {
            let _ = self.conn.call_method(
                Some(KWIN_DEST),
                KWIN_SCRIPTING_PATH,
                Some(KWIN_SCRIPTING_IFACE),
                "unloadScript",
                &(self.plugin_name.as_str(),),
            );
            let _ = std::fs::remove_file(&self.path);
        }
    }

    fn log_failure_once(err: &str) {
        if !LOGGED_FAILURE.swap(true, Ordering::Relaxed) {
            eprintln!("freefall-linux: KDE Wayland window query failed ({err}); continuing without KWin blackout");
        }
    }

    fn runtime_script_path(seq: u64) -> PathBuf {
        let dir = std::env::var_os("XDG_RUNTIME_DIR")
            .map(PathBuf::from)
            .filter(|p| p.is_dir())
            .unwrap_or_else(std::env::temp_dir);
        dir.join(format!("freefall-kwin-windows-{}-{seq}.js", std::process::id()))
    }

    fn build_kwin_script(dest: &str) -> String {
        format!(
            r#"(function () {{
    var stacked = (typeof workspace.stackingOrder !== "undefined" && workspace.stackingOrder) ? true : false;
    var wins = stacked ? workspace.stackingOrder : (typeof workspace.windowList === "function" ? workspace.windowList() : []);
    var curDesk = workspace.currentDesktop;
    var curAct = workspace.currentActivity;
    var aw = workspace.activeWindow || workspace.activeClient || null;
    var out = [];
    for (var i = 0; i < wins.length; i++) {{
        var w = wins[i];
        if (!w || w.deleted || w.minimized) continue;
        if (typeof w.opacity === "number" && w.opacity <= 0) continue;
        if (!w.onAllDesktops && w.desktops && w.desktops.length > 0 && curDesk) {{
            var onDesk = false;
            for (var d = 0; d < w.desktops.length; d++) {{
                if (w.desktops[d] === curDesk) {{ onDesk = true; break; }}
            }}
            if (!onDesk) continue;
        }}
        if (w.activities && w.activities.length > 0 && curAct) {{
            var onAct = false;
            for (var a = 0; a < w.activities.length; a++) {{
                if (w.activities[a] === curAct) {{ onAct = true; break; }}
            }}
            if (!onAct) continue;
        }}
        var g = w.frameGeometry || w.bufferGeometry || w.clientGeometry;
        if (!g || g.width <= 0 || g.height <= 0) continue;
        out.push({{
            resourceClass: String(w.resourceClass || ""),
            caption: String(w.caption || ""),
            rect: [Number(g.x || 0), Number(g.y || 0), Number(g.width || 0), Number(g.height || 0)],
            pid: (typeof w.pid === "number" && w.pid > 0) ? Math.floor(w.pid) : null,
            active: (aw && w === aw) ? true : false,
            scale: (w.output && typeof w.output.scale === "number" && w.output.scale > 0) ? Number(w.output.scale) : null
        }});
    }}
    callDBus("{dest}", "{REPORT_PATH}", "{REPORT_IFACE}", "Report", JSON.stringify({{stacked: stacked, windows: out}}));
}})();
"#
        )
    }

    fn query_windows_via_kwin_dbus(started: Instant) -> Result<(Vec<KWinWindow>, bool), String> {
        let conn = zbus::blocking::connection::Builder::session()
            .map_err(|e| e.to_string())?
            .method_timeout(QUERY_TIMEOUT)
            .build()
            .map_err(|e| e.to_string())?;
        let unique = conn
            .unique_name()
            .ok_or_else(|| "no session bus unique name".to_string())?
            .to_string();
        if !unique
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, ':' | '.' | '_' | '-'))
        {
            return Err("unexpected D-Bus unique name format".into());
        }
        let (tx, rx) = mpsc::channel();
        conn.object_server()
            .at(
                REPORT_PATH,
                ReportReceiver {
                    tx: Mutex::new(Some(tx)),
                },
            )
            .map_err(|e| e.to_string())?;

        let seq = SCRIPT_SEQ.fetch_add(1, Ordering::Relaxed);
        let plugin_name = format!("freefall_pw_{}_{seq}", std::process::id());
        let path = runtime_script_path(seq);
        let _ = std::fs::remove_file(&path);
        {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&path)
                .map_err(|e| e.to_string())?;
            file.write_all(build_kwin_script(&unique).as_bytes())
                .map_err(|e| e.to_string())?;
        }

        let guard = ScriptGuard {
            conn: &conn,
            plugin_name: plugin_name.clone(),
            path: path.clone(),
        };
        let path_str = path.to_str().ok_or_else(|| "non-UTF-8 runtime path".to_string())?;

        let _ = conn.call_method(
            Some(KWIN_DEST),
            KWIN_SCRIPTING_PATH,
            Some(KWIN_SCRIPTING_IFACE),
            "unloadScript",
            &(plugin_name.as_str(),),
        );

        let script_id: i32 = conn
            .call_method(
                Some(KWIN_DEST),
                KWIN_SCRIPTING_PATH,
                Some(KWIN_SCRIPTING_IFACE),
                "loadScript",
                &(path_str, plugin_name.as_str()),
            )
            .map_err(|e| e.to_string())?
            .body()
            .deserialize()
            .map_err(|e| e.to_string())?;
        if script_id < 0 {
            return Err("KWin rejected script load".into());
        }

        let script_path = format!("/Scripting/Script{script_id}");
        conn.call_method(
            Some(KWIN_DEST),
            script_path.as_str(),
            Some(KWIN_SCRIPT_IFACE),
            "run",
            &(),
        )
        .map_err(|e| e.to_string())?;

        let remaining = QUERY_TIMEOUT.saturating_sub(started.elapsed());
        let payload = rx
            .recv_timeout(remaining)
            .map_err(|_| "KWin window query timed out".to_string())?;
        drop(guard);

        parse_kwin_json(&payload)
    }

    fn query_via_kwin_dbus(started: Instant) -> Result<Vec<[f64; 4]>, String> {
        let (windows, stacked) = query_windows_via_kwin_dbus(started)?;
        Ok(visible_password_manager_logical_rects(&windows, stacked))
    }

    struct CachedAllWindows {
        at: Instant,
        windows: Vec<KWinWindow>,
    }

    static ALL_WINDOWS_CACHE: Mutex<Option<CachedAllWindows>> = Mutex::new(None);

    pub fn query_all_windows() -> Vec<KWinWindow> {
        let xdg = std::env::var("XDG_CURRENT_DESKTOP").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        if !is_kde_desktop(xdg.as_deref(), wayland.as_deref()) {
            return Vec::new();
        }
        if let Ok(guard) = ALL_WINDOWS_CACHE.lock()
            && let Some(cached) = guard.as_ref()
            && cached.at.elapsed() < CACHE_TTL
        {
            return cached.windows.clone();
        }
        let started = Instant::now();
        let windows = match query_windows_via_kwin_dbus(started) {
            Ok((wins, _)) => wins,
            Err(err) => {
                log_failure_once(&err);
                Vec::new()
            }
        };
        if let Ok(mut guard) = ALL_WINDOWS_CACHE.lock() {
            *guard = Some(CachedAllWindows {
                at: Instant::now(),
                windows: windows.clone(),
            });
        }
        windows
    }

    fn run_kdotool(args: &[&str], deadline: Instant) -> Result<String, String> {
        let mut child = std::process::Command::new("kdotool")
            .args(args)
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        loop {
            if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                let output = child.wait_with_output().map_err(|e| e.to_string())?;
                if !status.success() {
                    return Err("kdotool failed".into());
                }
                return String::from_utf8(output.stdout).map_err(|e| e.to_string());
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                return Err("kdotool timed out".into());
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    fn query_via_kdotool(started: Instant) -> Result<Vec<[f64; 4]>, String> {
        let deadline = started + QUERY_TIMEOUT;
        let ids_raw = run_kdotool(&["search", "--all", ""], deadline)?;
        let mut windows = Vec::new();
        for id in ids_raw.lines().map(str::trim).filter(|s| !s.is_empty()) {
            if Instant::now() >= deadline {
                return Err("kdotool timed out".into());
            }
            let class_name = run_kdotool(&["getwindowclassname", id], deadline)?;
            let caption = run_kdotool(&["getwindowname", id], deadline)?;
            let geom_raw = run_kdotool(&["getwindowgeometry", id], deadline)?;
            if let Some(rect) = parse_kdotool_geometry(&geom_raw) {
                windows.push(KWinWindow {
                    resource_class: class_name.trim().to_string(),
                    caption: caption.trim().to_string(),
                    rect,
                    pid: None,
                    active: false,
                    scale: None,
                });
            }
        }
        Ok(visible_password_manager_logical_rects(&windows, false))
    }

    struct CachedMonitorQuery {
        at: Instant,
        ctx: Option<KWinMonitorContext>,
    }

    static MONITOR_CACHE: Mutex<Option<CachedMonitorQuery>> = Mutex::new(None);
    static LOGGED_MONITOR_FAILURE: AtomicBool = AtomicBool::new(false);

    fn log_monitor_failure_once(err: &str) {
        if !LOGGED_MONITOR_FAILURE.swap(true, Ordering::Relaxed) {
            eprintln!("freefall-linux: KDE Wayland monitor query failed ({err}); falling back to full frame");
        }
    }

    fn build_kwin_monitor_script(dest: &str) -> String {
        format!(
            r#"(function () {{
    var screens = [];
    var rawScreens = workspace.screens || [];
    for (var i = 0; i < rawScreens.length; i++) {{
        var s = rawScreens[i];
        var g = s && s.geometry;
        if (!g || g.width <= 0 || g.height <= 0) continue;
        screens.push([Number(g.x || 0), Number(g.y || 0), Number(g.width || 0), Number(g.height || 0)]);
    }}
    var cp = workspace.cursorPos;
    var cursor = (cp && typeof cp.x === "number" && typeof cp.y === "number") ? [Number(cp.x), Number(cp.y)] : null;
    var aw = workspace.activeWindow || workspace.activeClient;
    var activeWindow = null;
    if (aw) {{
        var ag = aw.frameGeometry || aw.bufferGeometry || aw.clientGeometry;
        if (ag && ag.width > 0 && ag.height > 0) {{
            activeWindow = [Number(ag.x || 0), Number(ag.y || 0), Number(ag.width || 0), Number(ag.height || 0)];
        }}
    }}
    callDBus("{dest}", "{REPORT_PATH}", "{REPORT_IFACE}", "Report", JSON.stringify({{screens: screens, cursor: cursor, activeWindow: activeWindow}}));
}})();
"#
        )
    }

    fn query_monitors_via_kwin_dbus(started: Instant) -> Result<KWinMonitorContext, String> {
        let conn = zbus::blocking::connection::Builder::session()
            .map_err(|e| e.to_string())?
            .method_timeout(QUERY_TIMEOUT)
            .build()
            .map_err(|e| e.to_string())?;
        let unique = conn
            .unique_name()
            .ok_or_else(|| "no session bus unique name".to_string())?
            .to_string();
        if !unique
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, ':' | '.' | '_' | '-'))
        {
            return Err("unexpected D-Bus unique name format".into());
        }
        let (tx, rx) = mpsc::channel();
        conn.object_server()
            .at(
                REPORT_PATH,
                ReportReceiver {
                    tx: Mutex::new(Some(tx)),
                },
            )
            .map_err(|e| e.to_string())?;

        let seq = SCRIPT_SEQ.fetch_add(1, Ordering::Relaxed);
        let plugin_name = format!("freefall_mon_{}_{seq}", std::process::id());
        let path = runtime_script_path(seq);
        let _ = std::fs::remove_file(&path);
        {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&path)
                .map_err(|e| e.to_string())?;
            file.write_all(build_kwin_monitor_script(&unique).as_bytes())
                .map_err(|e| e.to_string())?;
        }

        let guard = ScriptGuard {
            conn: &conn,
            plugin_name: plugin_name.clone(),
            path: path.clone(),
        };
        let path_str = path.to_str().ok_or_else(|| "non-UTF-8 runtime path".to_string())?;

        let _ = conn.call_method(
            Some(KWIN_DEST),
            KWIN_SCRIPTING_PATH,
            Some(KWIN_SCRIPTING_IFACE),
            "unloadScript",
            &(plugin_name.as_str(),),
        );

        let script_id: i32 = conn
            .call_method(
                Some(KWIN_DEST),
                KWIN_SCRIPTING_PATH,
                Some(KWIN_SCRIPTING_IFACE),
                "loadScript",
                &(path_str, plugin_name.as_str()),
            )
            .map_err(|e| e.to_string())?
            .body()
            .deserialize()
            .map_err(|e| e.to_string())?;
        if script_id < 0 {
            return Err("KWin rejected monitor script load".into());
        }

        let script_path = format!("/Scripting/Script{script_id}");
        conn.call_method(
            Some(KWIN_DEST),
            script_path.as_str(),
            Some(KWIN_SCRIPT_IFACE),
            "run",
            &(),
        )
        .map_err(|e| e.to_string())?;

        let remaining = QUERY_TIMEOUT.saturating_sub(started.elapsed());
        let payload = rx
            .recv_timeout(remaining)
            .map_err(|_| "KWin monitor query timed out".to_string())?;
        drop(guard);

        parse_kwin_monitor_json(&payload)
    }

    pub fn query_active_monitor_context() -> Option<KWinMonitorContext> {
        let xdg = std::env::var("XDG_CURRENT_DESKTOP").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        if !is_kde_desktop(xdg.as_deref(), wayland.as_deref()) {
            return None;
        }
        if let Ok(guard) = MONITOR_CACHE.lock()
            && let Some(cached) = guard.as_ref()
            && cached.at.elapsed() < CACHE_TTL
        {
            return cached.ctx.clone();
        }
        let started = Instant::now();
        let ctx = match query_monitors_via_kwin_dbus(started) {
            Ok(c) => Some(c),
            Err(err) => {
                log_monitor_failure_once(&err);
                None
            }
        };
        if let Ok(mut guard) = MONITOR_CACHE.lock() {
            *guard = Some(CachedMonitorQuery {
                at: Instant::now(),
                ctx: ctx.clone(),
            });
        }
        ctx
    }

    pub fn query_password_manager_logical_rects() -> Vec<[f64; 4]> {
        let xdg = std::env::var("XDG_CURRENT_DESKTOP").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        if !is_kde_desktop(xdg.as_deref(), wayland.as_deref()) {
            return Vec::new();
        }
        if let Ok(guard) = CACHE.lock()
            && let Some(cached) = guard.as_ref()
            && cached.at.elapsed() < CACHE_TTL
        {
            return cached.rects.clone();
        }

        let started = Instant::now();
        let rects = match query_via_kwin_dbus(started) {
            Ok(rects) => rects,
            Err(dbus_err) => {
                if started.elapsed() < QUERY_TIMEOUT {
                    match query_via_kdotool(started) {
                        Ok(rects) => rects,
                        Err(_) => {
                            log_failure_once(&dbus_err);
                            Vec::new()
                        }
                    }
                } else {
                    log_failure_once(&dbus_err);
                    Vec::new()
                }
            }
        };

        if let Ok(mut guard) = CACHE.lock() {
            *guard = Some(CachedQuery {
                at: Instant::now(),
                rects: rects.clone(),
            });
        }
        rects
    }
}

/// Query visible password-manager windows in compositor global logical
/// coordinates on KDE Plasma Wayland (cached 250 ms, <= 150 ms budget).
#[cfg(target_os = "linux")]
pub fn query_password_manager_logical_rects() -> Vec<[f64; 4]> {
    linux_query::query_password_manager_logical_rects()
}

#[cfg(not(target_os = "linux"))]
pub fn query_password_manager_logical_rects() -> Vec<[f64; 4]> {
    Vec::new()
}

/// Query KWin screens, cursor position, and active window geometry on KDE
/// Plasma Wayland (cached 250 ms, <= 150 ms budget).
#[cfg(target_os = "linux")]
pub fn query_active_monitor_context() -> Option<KWinMonitorContext> {
    linux_query::query_active_monitor_context()
}

#[cfg(not(target_os = "linux"))]
pub fn query_active_monitor_context() -> Option<KWinMonitorContext> {
    None
}

/// Query all visible KWin windows (including `pid` and `active` flags) on KDE
/// Plasma Wayland (cached 250 ms, <= 150 ms budget).
#[cfg(target_os = "linux")]
pub fn query_all_windows() -> Vec<KWinWindow> {
    linux_query::query_all_windows()
}

#[cfg(not(target_os = "linux"))]
pub fn query_all_windows() -> Vec<KWinWindow> {
    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn win(resource_class: &str, caption: &str, rect: [f64; 4]) -> KWinWindow {
        KWinWindow {
            resource_class: resource_class.into(),
            caption: caption.into(),
            rect,
            pid: None,
            active: false,
            scale: None,
        }
    }

    #[test]
    fn maps_password_managers_and_clamps_to_hidpi_frame_bounds() {
        let windows = vec![
            win(
                "org.keepassxc.KeePassXC",
                "Passwords - KeePassXC",
                [100.5, 50.25, 400.0, 300.0],
            ),
            win("Bitwarden", "Bitwarden", [-20.0, 100.0, 220.0, 200.0]),
            win("kwalletd6", "KDE Wallet", [1800.0, 900.0, 300.0, 300.0]),
            win("firefox", "Bitwarden - Mozilla Firefox", [0.0, 0.0, 800.0, 600.0]),
            win("1password", "1Password", [2500.0, 0.0, 300.0, 200.0]),
        ];
        // 1920x1080 logical monitor rendered into 2880x1620 (1.5x fractional scaling).
        let rects = password_manager_rects(&windows, [0.0, 0.0, 1920.0, 1080.0], [2880, 1620]);
        assert_eq!(
            rects,
            vec![
                // x: floor(100.5*1.5)=150 .. ceil(500.5*1.5)=751 => w=601
                // y: floor(50.25*1.5)=75 .. ceil(350.25*1.5)=526 => h=451
                [150, 75, 601, 451],
                // Clamped at x=0; width=200*1.5=300
                [0, 150, 300, 300],
                // Clamped to frame bottom-right (2880, 1620)
                [2700, 1350, 180, 270],
            ]
        );
    }

    #[test]
    fn stacking_order_occludes_covered_password_manager_parts() {
        let windows = vec![
            win("keepassxc", "KeePassXC", [0.0, 0.0, 400.0, 300.0]),
            win("org.kde.kate", "notes.txt - Kate", [200.0, 0.0, 500.0, 400.0]),
        ];
        assert_eq!(
            visible_password_manager_logical_rects(&windows, true),
            vec![[0.0, 0.0, 200.0, 300.0]]
        );
        assert_eq!(
            visible_password_manager_logical_rects(&windows, false),
            vec![[0.0, 0.0, 400.0, 300.0]]
        );
    }

    #[test]
    fn detects_kde_wayland_sessions_only() {
        assert!(is_kde_desktop(Some("KDE"), Some("wayland-0")));
        assert!(is_kde_desktop(Some("plasma:KDE"), Some("wayland-1")));
        assert!(!is_kde_desktop(Some("GNOME"), Some("wayland-0")));
        assert!(!is_kde_desktop(Some("KDE"), None));
        assert!(!is_kde_desktop(Some("KDE"), Some("")));
    }

    #[test]
    fn parses_kwin_json_with_escapes_and_floats() {
        let raw = r#"{
            "stacked": true,
            "windows": [
                {"resourceClass": "kwalletd6", "caption": "KDE \"Wallet\"\nPrompt", "rect": [10.5, 20, 300.25, 200], "pid": 4242, "active": false, "scale": 1.5},
                {"resourceClass": "org.kde.konsole", "caption": "Shell \u00e1", "rect": [0, 0, 800, 600], "pid": null, "active": true, "scale": null, "extra": {"ignored": [1, 2]}}
            ]
        }"#;
        let (windows, stacked) = parse_kwin_json(raw).unwrap();
        assert!(stacked);
        assert_eq!(windows.len(), 2);
        assert_eq!(windows[0].resource_class, "kwalletd6");
        assert_eq!(windows[0].caption, "KDE \"Wallet\"\nPrompt");
        assert_eq!(windows[0].rect, [10.5, 20.0, 300.25, 200.0]);
        assert_eq!(windows[0].pid, Some(4242));
        assert!(!windows[0].active);
        assert_eq!(windows[0].scale, Some(1.5));
        assert_eq!(windows[1].caption, "Shell \u{00e1}");
        assert_eq!(windows[1].pid, None);
        assert!(windows[1].active);
        assert_eq!(windows[1].scale, None);
    }

    #[test]
    fn parses_kdotool_geometry_output() {
        let out = "Window 123\n  Position: 120,80 (screen: 0)\n  Geometry: 450x320\n";
        assert_eq!(parse_kdotool_geometry(out), Some([120.0, 80.0, 450.0, 320.0]));
        assert_eq!(parse_kdotool_geometry("Position: 0,0\nGeometry: 0x100\n"), None);
    }

    #[test]
    fn parses_kwin_monitor_json() {
        let raw = r#"{"screens":[[0,0,1920,1080],[1920,0,2560,1440]],"cursor":[2100.5,400],"activeWindow":[1960,40,1200,800]}"#;
        let ctx = parse_kwin_monitor_json(raw).unwrap();
        assert_eq!(
            ctx.screens,
            vec![[0.0, 0.0, 1920.0, 1080.0], [1920.0, 0.0, 2560.0, 1440.0]]
        );
        assert_eq!(ctx.cursor, Some([2100.5, 400.0]));
        assert_eq!(ctx.active_window, Some([1960.0, 40.0, 1200.0, 800.0]));

        let empty = parse_kwin_monitor_json(r#"{"screens":[],"cursor":null,"activeWindow":null}"#).unwrap();
        assert!(empty.screens.is_empty());
        assert_eq!(empty.cursor, None);
        assert_eq!(empty.active_window, None);
    }
}
