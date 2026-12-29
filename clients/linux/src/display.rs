//! Which display server the session runs on, and which backends that means.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DisplayServer {
    X11,
    Wayland,
    /// No graphical session: the client refuses to start.
    None,
}

/// From the session environment. Wayland wins when both are set (XWayland
/// sessions export DISPLAY too, but X11 capture there sees only X clients).
pub fn detect(env: &dyn Fn(&str) -> Option<String>) -> DisplayServer {
    let set = |k: &str| env(k).is_some_and(|v| !v.is_empty());
    let kind = env("XDG_SESSION_TYPE").unwrap_or_default().to_ascii_lowercase();
    if kind == "wayland" || set("WAYLAND_DISPLAY") {
        DisplayServer::Wayland
    } else if kind == "x11" || set("DISPLAY") {
        DisplayServer::X11
    } else {
        DisplayServer::None
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BackendPlan {
    pub capture_full: &'static str,
    pub capture_private: &'static str,
    pub accessibility: &'static str,
    pub background_input: &'static str,
    pub drive_input: &'static str,
}

pub fn plan(server: DisplayServer) -> Option<BackendPlan> {
    match server {
        DisplayServer::X11 => Some(BackendPlan {
            capture_full: "x11-root",
            capture_private: "x11-composite-per-window",
            accessibility: "at-spi",
            background_input: "at-spi-actions",
            drive_input: "xtest",
        }),
        DisplayServer::Wayland => Some(BackendPlan {
            capture_full: "portal-screencast-monitor",
            capture_private: "portal-screencast-window",
            accessibility: "at-spi",
            background_input: "at-spi-actions",
            drive_input: "portal-remote-desktop",
        }),
        DisplayServer::None => None,
    }
}

/// Combined desktop aspect ratio above which a single stream is treated as a
/// spanned multi-monitor layout when monitor metadata is available.
pub const ULTRAWIDE_ASPECT_THRESHOLD: f64 = 2.5;

/// Whether `(width, height)` looks like a spanned multi-monitor desktop.
pub fn is_combined_desktop(width: f64, height: f64) -> bool {
    width > 0.0 && height > 0.0 && (width / height) > ULTRAWIDE_ASPECT_THRESHOLD
}

/// Union bounding box `[x, y, w, h]` covering all valid monitor rectangles.
pub fn union_bounds(monitors: &[[f64; 4]]) -> Option<[f64; 4]> {
    let mut iter = monitors
        .iter()
        .copied()
        .filter(|m| m.iter().all(|v| v.is_finite()) && m[2] > 0.0 && m[3] > 0.0);
    let first = iter.next()?;
    let (mut min_x, mut min_y, mut max_x, mut max_y) = (first[0], first[1], first[0] + first[2], first[1] + first[3]);
    for m in iter {
        min_x = min_x.min(m[0]);
        min_y = min_y.min(m[1]);
        max_x = max_x.max(m[0] + m[2]);
        max_y = max_y.max(m[1] + m[3]);
    }
    Some([min_x, min_y, max_x - min_x, max_y - min_y])
}

/// Intersect two `[x, y, w, h]` rectangles.
fn intersect_rect(a: [f64; 4], b: [f64; 4]) -> Option<[f64; 4]> {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    (x2 > x1 && y2 > y1).then_some([x1, y1, x2 - x1, y2 - y1])
}

/// Return the monitor containing global point `[x, y]`.
pub fn monitor_containing_point(monitors: &[[f64; 4]], point: [f64; 2]) -> Option<[f64; 4]> {
    let [px, py] = point;
    monitors
        .iter()
        .copied()
        .find(|m| m[2] > 0.0 && m[3] > 0.0 && px >= m[0] && px < m[0] + m[2] && py >= m[1] && py < m[1] + m[3])
}

/// Return the monitor with the largest overlap area with `window_rect`.
pub fn monitor_for_window(monitors: &[[f64; 4]], window_rect: [f64; 4]) -> Option<[f64; 4]> {
    monitors
        .iter()
        .copied()
        .filter_map(|m| {
            let inter = intersect_rect(m, window_rect)?;
            Some((inter[2] * inter[3], m))
        })
        .max_by(|a, b| a.0.total_cmp(&b.0))
        .map(|(_, m)| m)
}

/// Pick the active monitor clipped to `bounds`: cursor position first, then
/// active window geometry. Returns `None` when no monitor can be determined.
pub fn select_active_monitor(
    bounds: [f64; 4],
    monitors: &[[f64; 4]],
    cursor: Option<[f64; 2]>,
    active_window: Option<[f64; 4]>,
) -> Option<[f64; 4]> {
    let chosen = cursor
        .and_then(|pt| monitor_containing_point(monitors, pt))
        .or_else(|| active_window.and_then(|rect| monitor_for_window(monitors, rect)))?;
    intersect_rect(chosen, bounds)
}

/// Round a `[x, y, w, h]` rectangle to wire `FrameMeta.monitor_rect` integers.
pub fn rect_to_i64(rect: [f64; 4]) -> [i64; 4] {
    [
        rect[0].round() as i64,
        rect[1].round() as i64,
        rect[2].round() as i64,
        rect[3].round() as i64,
    ]
}

/// Whether `sub` is strictly smaller than `outer` along width or height.
pub fn is_strict_subrect(sub: [f64; 4], outer: [f64; 4]) -> bool {
    sub[2] + 0.5 < outer[2] || sub[3] + 0.5 < outer[3]
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let m: HashMap<String, String> = pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        move |k| m.get(k).cloned()
    }

    #[test]
    fn detects_the_session() {
        assert_eq!(
            detect(&env(&[("XDG_SESSION_TYPE", "wayland"), ("DISPLAY", ":0")])),
            DisplayServer::Wayland
        );
        assert_eq!(
            detect(&env(&[("WAYLAND_DISPLAY", "wayland-0"), ("DISPLAY", ":0")])),
            DisplayServer::Wayland
        );
        assert_eq!(detect(&env(&[("DISPLAY", ":0")])), DisplayServer::X11);
        assert_eq!(detect(&env(&[("XDG_SESSION_TYPE", "x11")])), DisplayServer::X11);
        assert_eq!(detect(&env(&[("DISPLAY", "")])), DisplayServer::None);
        assert_eq!(plan(DisplayServer::None), None);
        assert_eq!(
            plan(DisplayServer::Wayland).unwrap().capture_private,
            "portal-screencast-window"
        );
    }

    #[test]
    fn selects_active_monitor_by_cursor_then_window_and_falls_back_cleanly() {
        let left = [0.0, 0.0, 1920.0, 1080.0];
        let right = [1920.0, 0.0, 1920.0, 1080.0];
        let monitors = [left, right];
        let combined = union_bounds(&monitors).unwrap();
        assert_eq!(combined, [0.0, 0.0, 3840.0, 1080.0]);
        assert!(is_combined_desktop(3840.0, 1080.0));
        assert!(!is_combined_desktop(1920.0, 1080.0));
        assert!(!is_combined_desktop(2560.0, 1440.0));

        assert_eq!(
            select_active_monitor(
                combined,
                &monitors,
                Some([2400.0, 300.0]),
                Some([100.0, 100.0, 800.0, 600.0])
            ),
            Some(right)
        );
        assert_eq!(
            select_active_monitor(combined, &monitors, None, Some([1800.0, 100.0, 900.0, 600.0])),
            Some(right)
        );
        assert_eq!(select_active_monitor(combined, &monitors, None, None), None);
        assert_eq!(select_active_monitor(combined, &[], Some([200.0, 200.0]), None), None);
        assert!(is_strict_subrect(right, combined));
        assert!(!is_strict_subrect(combined, combined));
        assert_eq!(rect_to_i64(right), [1920, 0, 1920, 1080]);
    }
}
