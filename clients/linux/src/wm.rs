//! Unified window manager queries and focus control with strict privacy
//! exclusions for keyrings, authentication prompts, and password managers.
//!
//! Never logs window titles or captions.

use freefall_client_core::privacy::is_password_manager;
use freefall_client_core::protocol::ActiveWindowState;

use crate::kwin_windows::KWinWindow;

const ALWAYS_EXCLUDED_SUBSTRINGS: &[&str] = &["kwallet", "kwalletd", "polkit", "pinentry"];

/// One top-level window exposed to `window.list` / `window.focus`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WmWindow {
    pub title: String,
    pub wm_class: String,
    pub pid: Option<u32>,
    pub active: bool,
}

impl WmWindow {
    pub fn to_active_state(&self) -> ActiveWindowState {
        ActiveWindowState {
            title: self.title.clone(),
            wm_class: self.wm_class.clone(),
            pid: self.pid,
        }
    }
}

/// Whether a window must be excluded from `active_window`, `list_windows`, and
/// `focus_window` results.
pub fn is_excluded_window(wm_class: &str, title: &str) -> bool {
    let class_l = wm_class.to_ascii_lowercase();
    let title_l = title.to_ascii_lowercase();
    if ALWAYS_EXCLUDED_SUBSTRINGS
        .iter()
        .any(|pat| class_l.contains(pat) || title_l.contains(pat))
    {
        return true;
    }
    if is_password_manager(wm_class, title) {
        return true;
    }
    wm_class.contains('.')
        && wm_class
            .split('.')
            .any(|seg| !seg.is_empty() && is_password_manager(seg, title))
}

/// Convert raw KWin window records into `WmWindow` items (unfiltered).
pub fn from_kwin_windows(windows: &[KWinWindow]) -> Vec<WmWindow> {
    windows
        .iter()
        .map(|w| WmWindow {
            title: w.caption.clone(),
            wm_class: w.resource_class.clone(),
            pid: w.pid,
            active: w.active,
        })
        .collect()
}

/// Return all non-excluded windows in order.
pub fn filter_windows(windows: &[WmWindow]) -> Vec<WmWindow> {
    windows
        .iter()
        .filter(|w| !is_excluded_window(&w.wm_class, &w.title))
        .cloned()
        .collect()
}

/// Active foreground window metadata from the window manager, excluding
/// password managers, keyrings, auth prompts, and Freefall itself.
#[derive(Debug, Clone, PartialEq)]
pub struct ActiveWindowHint {
    pub pid: Option<u32>,
    /// Compositor logical `[x, y, w, h]` (`frameGeometry`), when valid.
    pub frame_geometry: Option<[f64; 4]>,
    /// Output scale factor (defaults to `1.0` when unavailable).
    pub scale: f64,
}

/// Tri-state lookup separating an excluded/own active window (which must fail
/// closed and never fall back to scanning background apps) from an unavailable
/// window manager (X11 or non-KDE session).
#[derive(Debug, Clone, PartialEq)]
pub enum ActiveWindowLookup {
    Hint(ActiveWindowHint),
    Excluded,
    Unavailable,
}

fn valid_frame_geometry(rect: [f64; 4]) -> Option<[f64; 4]> {
    (rect.iter().all(|v| v.is_finite()) && rect[2] > 0.0 && rect[3] > 0.0).then_some(rect)
}

fn normalize_scale(scale: Option<f64>) -> f64 {
    scale.filter(|s| s.is_finite() && *s > 0.0).unwrap_or(1.0)
}

/// Resolve the active foreground window hint from KWin windows, strictly
/// excluding `own_pid` and restricted windows via [`is_excluded_window`].
pub fn active_window_lookup_from(windows: &[KWinWindow], own_pid: u32) -> ActiveWindowLookup {
    if windows.is_empty() {
        return ActiveWindowLookup::Unavailable;
    }
    let Some(active) = windows.iter().find(|w| w.active) else {
        return ActiveWindowLookup::Unavailable;
    };
    if active.pid == Some(own_pid) || is_excluded_window(&active.resource_class, &active.caption) {
        return ActiveWindowLookup::Excluded;
    }
    ActiveWindowLookup::Hint(ActiveWindowHint {
        pid: active.pid,
        frame_geometry: valid_frame_geometry(active.rect),
        scale: normalize_scale(active.scale),
    })
}

/// Return the active window hint when allowed and available.
pub fn active_window_hint_from(windows: &[KWinWindow], own_pid: u32) -> Option<ActiveWindowHint> {
    match active_window_lookup_from(windows, own_pid) {
        ActiveWindowLookup::Hint(hint) => Some(hint),
        ActiveWindowLookup::Excluded | ActiveWindowLookup::Unavailable => None,
    }
}

/// Return the active window state if and only if an active window exists and is
/// not excluded.
pub fn active_window_from(windows: &[WmWindow]) -> Option<ActiveWindowState> {
    let active = windows.iter().find(|w| w.active)?;
    if is_excluded_window(&active.wm_class, &active.title) {
        return None;
    }
    Some(active.to_active_state())
}

fn focus_score(query_l: &str, w: &WmWindow) -> i32 {
    let class_l = w.wm_class.trim().to_ascii_lowercase();
    let title_l = w.title.trim().to_ascii_lowercase();
    if !class_l.is_empty() && class_l == query_l {
        return 100;
    }
    if !title_l.is_empty() && title_l == query_l {
        return 95;
    }
    if class_l.contains('.') && class_l.split('.').any(|seg| seg == query_l) {
        return 90;
    }
    if !class_l.is_empty() && class_l.contains(query_l) {
        return 75;
    }
    if !title_l.is_empty() && title_l.contains(query_l) {
        return 60;
    }
    0
}

/// Select the best window matching `query`, returning `Err("window_excluded: ...")`
/// if the best match is a restricted window and `Err("window_not_found: ...")`
/// if no window matches.
pub fn match_focus_target<'a>(windows: &'a [WmWindow], query: &str) -> Result<&'a WmWindow, String> {
    let trimmed = query.trim();
    if trimmed.is_empty() {
        return Err("bad_command: window.focus requires a non-empty query".into());
    }
    let query_l = trimmed.to_ascii_lowercase();
    let best = windows
        .iter()
        .filter_map(|w| {
            let score = focus_score(&query_l, w);
            (score > 0).then_some((score, w))
        })
        .max_by(|(sa, a), (sb, b)| {
            sa.cmp(sb)
                .then_with(|| b.active.cmp(&a.active))
                .then_with(|| b.wm_class.len().cmp(&a.wm_class.len()))
        })
        .map(|(_, w)| w);

    let Some(target) = best else {
        return Err(format!("window_not_found: no window matches {trimmed:?}"));
    };
    if is_excluded_window(&target.wm_class, &target.title) {
        let label = if target.wm_class.trim().is_empty() {
            "restricted"
        } else {
            target.wm_class.trim()
        };
        return Err(format!("window_excluded: refusing to focus {label}"));
    }
    Ok(target)
}

#[cfg(target_os = "linux")]
mod linux_wm {
    use super::*;
    use crate::kwin_windows;
    use zbus::blocking::Connection;
    use zbus::zvariant::{OwnedValue, Value};

    const KWIN_DEST: &str = "org.kde.KWin";
    const RUNNER_PATH: &str = "/WindowsRunner";
    const RUNNER_IFACE: &str = "org.kde.krunner1";

    fn fetch_all_windows() -> Vec<WmWindow> {
        let xdg = std::env::var("XDG_CURRENT_DESKTOP").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        if kwin_windows::is_kde_desktop(xdg.as_deref(), wayland.as_deref()) {
            let wins = kwin_windows::query_all_windows();
            if !wins.is_empty() {
                return from_kwin_windows(&wins);
            }
        }
        Vec::new()
    }

    pub fn list_windows() -> Vec<WmWindow> {
        filter_windows(&fetch_all_windows())
    }

    pub fn active_window() -> Option<ActiveWindowState> {
        active_window_from(&fetch_all_windows())
    }

    pub fn active_window_lookup(own_pid: u32) -> ActiveWindowLookup {
        let xdg = std::env::var("XDG_CURRENT_DESKTOP").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        if !kwin_windows::is_kde_desktop(xdg.as_deref(), wayland.as_deref()) {
            return ActiveWindowLookup::Unavailable;
        }
        let wins = kwin_windows::query_all_windows();
        active_window_lookup_from(&wins, own_pid)
    }

    fn value_to_f64(v: &Value<'_>) -> Option<f64> {
        match v {
            Value::F64(f) => Some(*f),
            Value::I32(i) => Some(*i as f64),
            Value::U32(u) => Some(*u as f64),
            _ => None,
        }
    }

    fn decode_runner_matches(val: &OwnedValue) -> Vec<(String, String, String, f64)> {
        let Ok(arr) = zbus::zvariant::Array::try_from(val.clone()) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for item in arr.iter() {
            let Ok(st) = zbus::zvariant::Structure::try_from(item) else {
                continue;
            };
            let fields = st.fields();
            if fields.len() < 5 {
                continue;
            }
            let (Some(id), Some(title), Some(icon)) = (
                match &fields[0] {
                    Value::Str(s) => Some(s.as_str().to_string()),
                    _ => None,
                },
                match &fields[1] {
                    Value::Str(s) => Some(s.as_str().to_string()),
                    _ => None,
                },
                match &fields[2] {
                    Value::Str(s) => Some(s.as_str().to_string()),
                    _ => None,
                },
            ) else {
                continue;
            };
            let relevance = value_to_f64(&fields[4]).unwrap_or(0.0);
            out.push((id, title, icon, relevance));
        }
        out
    }

    fn activate_via_krunner(target: &WmWindow) -> Result<(), String> {
        let conn = Connection::session().map_err(|e| format!("wm_unavailable: {e}"))?;
        let mut queries = Vec::new();
        for q in [target.title.trim(), target.wm_class.trim()] {
            if !q.is_empty() && !queries.contains(&q) {
                queries.push(q);
            }
        }
        let target_class_l = target.wm_class.trim().to_ascii_lowercase();
        let target_title_l = target.title.trim().to_ascii_lowercase();

        for q in queries {
            let Ok(reply) = conn.call_method(Some(KWIN_DEST), RUNNER_PATH, Some(RUNNER_IFACE), "Match", &(q,)) else {
                continue;
            };
            let Ok(body) = reply.body().deserialize::<OwnedValue>() else {
                continue;
            };
            let matches = decode_runner_matches(&body);
            let best = matches
                .into_iter()
                .filter(|(id, title, icon, _)| !id.is_empty() && !is_excluded_window(icon, title))
                .filter_map(|(id, title, icon, rel)| {
                    let icon_l = icon.trim().to_ascii_lowercase();
                    let title_l = title.trim().to_ascii_lowercase();
                    let class_hit = !target_class_l.is_empty()
                        && !icon_l.is_empty()
                        && (icon_l == target_class_l
                            || target_class_l.split('.').any(|seg| seg == icon_l)
                            || icon_l.split('.').any(|seg| seg == target_class_l));
                    let title_hit = !target_title_l.is_empty() && title_l == target_title_l;
                    let tier = if class_hit && title_hit {
                        300
                    } else if class_hit {
                        200
                    } else if title_hit {
                        150
                    } else {
                        return None;
                    };
                    Some((tier, rel, id))
                })
                .max_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));
            if let Some((_, _, id)) = best {
                conn.call_method(
                    Some(KWIN_DEST),
                    RUNNER_PATH,
                    Some(RUNNER_IFACE),
                    "Run",
                    &(id.as_str(), ""),
                )
                .map_err(|e| format!("window_focus_failed: {e}"))?;
                return Ok(());
            }
        }
        Err(format!("window_not_found: could not activate {}", target.wm_class))
    }

    pub fn focus_window(query: &str) -> Result<WmWindow, String> {
        let all = fetch_all_windows();
        let target = match_focus_target(&all, query)?.clone();
        activate_via_krunner(&target)?;
        Ok(target)
    }
}

/// List visible non-excluded top-level windows.
pub fn list_windows() -> Vec<WmWindow> {
    #[cfg(target_os = "linux")]
    {
        linux_wm::list_windows()
    }
    #[cfg(not(target_os = "linux"))]
    {
        Vec::new()
    }
}

/// Return the currently active window if it is not excluded.
pub fn active_window() -> Option<ActiveWindowState> {
    #[cfg(target_os = "linux")]
    {
        linux_wm::active_window()
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}

/// Resolve the active foreground window hint for AT-SPI O(1) PID lookup and
/// Wayland/HiDPI geometry correction, distinguishing excluded windows from an
/// unavailable window manager.
pub fn active_window_lookup(own_pid: u32) -> ActiveWindowLookup {
    #[cfg(target_os = "linux")]
    {
        linux_wm::active_window_lookup(own_pid)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = own_pid;
        ActiveWindowLookup::Unavailable
    }
}

/// Return the active foreground window hint if available and allowed.
pub fn active_window_hint(own_pid: u32) -> Option<ActiveWindowHint> {
    match active_window_lookup(own_pid) {
        ActiveWindowLookup::Hint(hint) => Some(hint),
        ActiveWindowLookup::Excluded | ActiveWindowLookup::Unavailable => None,
    }
}

/// Focus a matching non-excluded window via KWin `WindowsRunner`.
pub fn focus_window(query: &str) -> Result<WmWindow, String> {
    #[cfg(target_os = "linux")]
    {
        linux_wm::focus_window(query)
    }
    #[cfg(not(target_os = "linux"))]
    {
        Err(format!("window_not_found: no window matches {query:?}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn win(wm_class: &str, title: &str, pid: Option<u32>, active: bool) -> WmWindow {
        WmWindow {
            title: title.into(),
            wm_class: wm_class.into(),
            pid,
            active,
        }
    }

    #[test]
    fn excludes_keyrings_auth_agents_pinentry_and_password_managers() {
        for (class, title) in [
            ("kwalletd6", "KDE Wallet"),
            ("org.kde.kwalletmanager", "KWalletManager"),
            ("polkit-kde-authentication-agent-1", "Authentication Required"),
            ("pinentry-qt", "Passphrase"),
            ("org.keepassxc.KeePassXC", "Passwords - KeePassXC"),
            ("keepassxc", "KeePassXC"),
            ("Bitwarden", "Bitwarden"),
            ("1password", "1Password"),
        ] {
            assert!(is_excluded_window(class, title), "expected excluded: {class} / {title}");
        }
        assert!(!is_excluded_window("org.kde.konsole", "bash — Konsole"));
        assert!(!is_excluded_window("firefox", "Docs — Mozilla Firefox"));
    }

    #[test]
    fn filters_active_window_and_window_list() {
        let with_vault_active = vec![
            win("org.kde.konsole", "Terminal", Some(100), false),
            win("kwalletd6", "Unlock Wallet", Some(200), true),
            win("polkit-kde-authentication-agent-1", "Auth", Some(300), false),
            win("pinentry-qt", "Pinentry", Some(400), false),
            win("org.keepassxc.KeePassXC", "Vault", Some(500), false),
        ];
        assert_eq!(active_window_from(&with_vault_active), None);
        assert_eq!(
            filter_windows(&with_vault_active),
            vec![win("org.kde.konsole", "Terminal", Some(100), false)]
        );

        let with_normal_active = vec![
            win("org.kde.konsole", "Terminal", Some(100), true),
            win("org.keepassxc.KeePassXC", "Vault", Some(500), false),
        ];
        assert_eq!(
            active_window_from(&with_normal_active),
            Some(ActiveWindowState {
                title: "Terminal".into(),
                wm_class: "org.kde.konsole".into(),
                pid: Some(100),
            })
        );
    }

    #[test]
    fn matches_focus_query_and_rejects_excluded_or_missing() {
        let windows = vec![
            win("org.kde.konsole", "Shell — Konsole", Some(100), false),
            win("org.kde.dolphin", "Documents — Dolphin", Some(101), true),
            win("kwalletd6", "KDE Wallet", Some(200), false),
            win("org.keepassxc.KeePassXC", "Vault - KeePassXC", Some(300), false),
        ];
        assert_eq!(
            match_focus_target(&windows, "konsole").unwrap().wm_class,
            "org.kde.konsole"
        );
        assert_eq!(
            match_focus_target(&windows, "Documents").unwrap().wm_class,
            "org.kde.dolphin"
        );
        assert!(
            match_focus_target(&windows, "kwallet")
                .unwrap_err()
                .starts_with("window_excluded:")
        );
        assert!(
            match_focus_target(&windows, "keepassxc")
                .unwrap_err()
                .starts_with("window_excluded:")
        );
        assert!(
            match_focus_target(&windows, "blender")
                .unwrap_err()
                .starts_with("window_not_found:")
        );
        assert!(
            match_focus_target(&windows, "   ")
                .unwrap_err()
                .starts_with("bad_command:")
        );
    }

    #[test]
    fn active_window_lookup_excludes_own_pid_and_restricted_windows() {
        let kwin = |class: &str, caption: &str, rect: [f64; 4], pid: Option<u32>, active: bool, scale: Option<f64>| {
            KWinWindow {
                resource_class: class.into(),
                caption: caption.into(),
                rect,
                pid,
                active,
                scale,
            }
        };
        assert_eq!(active_window_lookup_from(&[], 999), ActiveWindowLookup::Unavailable);
        assert_eq!(
            active_window_lookup_from(
                &[kwin(
                    "org.kde.kate",
                    "Doc",
                    [0.0, 0.0, 800.0, 600.0],
                    Some(10),
                    false,
                    None
                )],
                999
            ),
            ActiveWindowLookup::Unavailable
        );
        assert_eq!(
            active_window_lookup_from(
                &[kwin(
                    "freefall",
                    "Freefall",
                    [0.0, 0.0, 200.0, 50.0],
                    Some(999),
                    true,
                    Some(1.5)
                )],
                999
            ),
            ActiveWindowLookup::Excluded
        );
        assert_eq!(
            active_window_lookup_from(
                &[kwin(
                    "org.keepassxc.KeePassXC",
                    "Vault",
                    [0.0, 0.0, 500.0, 400.0],
                    Some(10),
                    true,
                    Some(1.5)
                )],
                999
            ),
            ActiveWindowLookup::Excluded
        );
        assert_eq!(
            active_window_lookup_from(
                &[kwin(
                    "org.kde.kate",
                    "Doc",
                    [120.0, 80.0, 800.0, 600.0],
                    Some(42),
                    true,
                    Some(1.5)
                )],
                999
            ),
            ActiveWindowLookup::Hint(ActiveWindowHint {
                pid: Some(42),
                frame_geometry: Some([120.0, 80.0, 800.0, 600.0]),
                scale: 1.5,
            })
        );
    }
}
