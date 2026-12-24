//! The core's `Accessibility` over AT-SPI: read the bound target's tree, and
//! act on its elements without the pointer (Action, Component.GrabFocus,
//! EditableText). Generic over the D-Bus seam so it is tested on any OS.

use std::collections::{HashSet, VecDeque};

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{AxNode, ProcessProbe, SECURE_ROLE, TargetBinding};
use freefall_client_core::protocol::AxElement;

use crate::atspi::{self, Listed, NodeInfo, ObjRef, PRESS_ACTIONS, Source};

/// ATSPI_STATE_ACTIVE in AtspiStateType (bit 0 is ATSPI_STATE_INVALID).
const STATE_ACTIVE: u32 = 1;
const FOCUS_MAX_DEPTH: usize = 24;
const FOCUS_MAX_NODES_TOTAL: usize = 1200;

fn is_password_node(info: &NodeInfo) -> bool {
    info.role == atspi::ROLE_PASSWORD_TEXT || info.role_name.eq_ignore_ascii_case("password text")
}

fn is_focused(info: &NodeInfo) -> bool {
    atspi::has_state(&info.states, atspi::state::FOCUSED)
}

fn is_focused_password(info: &NodeInfo) -> bool {
    is_focused(info) && is_password_node(info)
}

fn focus_priority(norm_role: &str) -> u8 {
    match norm_role {
        "field" | "terminal" | "combobox" | "button" | "link" | "tab" | "menuitem" | "checkbox" | "radio"
        | "slider" | "cell" | "row" => 2,
        "window" | "group" => 0,
        _ => 1,
    }
}

fn node_to_focused_element(info: &NodeInfo) -> AxElement {
    let [x, y, w, h] = info.extents.unwrap_or([0, 0, 0, 0]);
    if is_password_node(info) {
        return AxElement {
            role: SECURE_ROLE.to_string(),
            x: x as i64,
            y: y as i64,
            w: w as i64,
            h: h as i64,
            ..Default::default()
        };
    }
    let (norm, _) = atspi::role(&info.role_name);
    let enabled = atspi::has_state(&info.states, atspi::state::ENABLED)
        || atspi::has_state(&info.states, atspi::state::SENSITIVE);
    AxElement {
        role: norm.to_string(),
        title: (!info.name.trim().is_empty()).then(|| info.name.clone()),
        label: (!info.description.trim().is_empty()).then(|| info.description.clone()),
        enabled: (!enabled).then_some(false),
        x: x as i64,
        y: y as i64,
        w: w as i64,
        h: h as i64,
        ..Default::default()
    }
}

fn should_recurse(info: &NodeInfo) -> bool {
    info.role_name.eq_ignore_ascii_case("application")
        || atspi::has_state(&info.states, atspi::state::SHOWING)
        || atspi::has_state(&info.states, STATE_ACTIVE)
        || is_focused(info)
}

/// Check whether the currently focused accessible on the desktop is a password
/// field using a bounded BFS that prioritizes active windows. Reads roles and
/// states only — never reads text values. Returns `Err` if traversal is
/// truncated or encounters errors on an active/showing subtree so callers fail
/// closed.
pub fn focused_is_password<S: Source>(src: &mut S) -> Result<bool, String> {
    focused_is_password_bounded(src, FOCUS_MAX_DEPTH, FOCUS_MAX_NODES_TOTAL)
}

/// Inspect the currently focused accessible on the desktop (roles, names,
/// descriptions, states, and extents only — never text values). Password fields
/// always take priority and return `SECURE_ROLE` with no title or label.
pub fn focused_element<S: Source>(src: &mut S) -> Result<Option<AxElement>, String> {
    scan_focus_bounded(src, FOCUS_MAX_DEPTH, FOCUS_MAX_NODES_TOTAL)
}

fn focused_is_password_bounded<S: Source>(src: &mut S, max_depth: usize, max_nodes: usize) -> Result<bool, String> {
    scan_focus_bounded(src, max_depth, max_nodes).map(|el| el.is_some_and(|e| e.role == SECURE_ROLE))
}

fn scan_focus_bounded<S: Source>(src: &mut S, max_depth: usize, max_nodes: usize) -> Result<Option<AxElement>, String> {
    let apps = src.apps()?;
    let mut visited: HashSet<(String, String)> = HashSet::new();
    let mut queue: VecDeque<(ObjRef, usize)> = VecDeque::new();
    let mut inactive_windows = Vec::new();
    let mut incomplete = false;
    let mut best_focused: Option<(u8, usize, AxElement)> = None;

    let mut consider = |info: &NodeInfo, depth: usize| {
        if !is_focused(info) || info.role_name.eq_ignore_ascii_case("application") {
            return;
        }
        let el = node_to_focused_element(info);
        let prio = focus_priority(&el.role);
        let replace = match &best_focused {
            None => true,
            Some((bp, bd, _)) => (prio, depth) >= (*bp, *bd),
        };
        if replace {
            best_focused = Some((prio, depth, el));
        }
    };

    'apps: for app in apps {
        let app_key = (app.bus.clone(), app.path.clone());
        if visited.contains(&app_key) {
            continue;
        }
        if visited.len() >= max_nodes {
            incomplete = true;
            break;
        }
        visited.insert(app_key);

        let Ok(children) = src.children(&app) else {
            incomplete = true;
            continue;
        };
        for win in children {
            let key = (win.bus.clone(), win.path.clone());
            if visited.contains(&key) {
                continue;
            }
            if max_depth == 0 || visited.len() >= max_nodes {
                incomplete = true;
                break 'apps;
            }
            visited.insert(key);

            let Ok(info) = src.info(&win) else {
                incomplete = true;
                continue;
            };
            if is_focused_password(&info) {
                return Ok(Some(node_to_focused_element(&info)));
            }
            consider(&info, 1);
            if should_recurse(&info) {
                if atspi::has_state(&info.states, STATE_ACTIVE) {
                    queue.push_back((win, 1));
                } else {
                    inactive_windows.push((win, 1));
                }
            }
        }
    }
    if queue.is_empty() {
        queue.extend(inactive_windows);
    }

    'bfs: while let Some((node, depth)) = queue.pop_front() {
        let Ok(children) = src.children(&node) else {
            incomplete = true;
            continue;
        };
        if depth >= max_depth {
            if children
                .iter()
                .any(|c| !visited.contains(&(c.bus.clone(), c.path.clone())))
            {
                incomplete = true;
            }
            continue;
        }
        for child in children {
            let key = (child.bus.clone(), child.path.clone());
            if visited.contains(&key) {
                continue;
            }
            if visited.len() >= max_nodes {
                incomplete = true;
                break 'bfs;
            }
            visited.insert(key);

            let Ok(info) = src.info(&child) else {
                incomplete = true;
                continue;
            };
            if is_focused_password(&info) {
                return Ok(Some(node_to_focused_element(&info)));
            }
            consider(&info, depth + 1);
            if should_recurse(&info) {
                queue.push_back((child, depth + 1));
            }
        }
    }

    if incomplete {
        return Err("focused accessibility check incomplete".into());
    }
    Ok(best_focused.map(|(_, _, el)| el))
}

pub struct AtspiAx<S: Source> {
    pub src: S,
    probe: Box<dyn ProcessProbe>,
    /// Objects behind the last tree read (the session re-reads right before acting).
    listed: Vec<Listed>,
    last_target: Option<TargetBinding>,
}

impl<S: Source> AtspiAx<S> {
    pub fn new(src: S, probe: Box<dyn ProcessProbe>) -> Self {
        AtspiAx {
            src,
            probe,
            listed: Vec::new(),
            last_target: None,
        }
    }
}

impl<S: Source> Accessibility for AtspiAx<S> {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        let (roots, listed) = atspi::read_tree(&mut self.src, target, self.probe.as_ref(), region, frame)?;
        self.listed = listed;
        self.last_target = Some(target);
        Ok(roots)
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        if self.last_target != Some(target) || self.probe.start_time(target.pid) != Some(target.start_time) {
            return Err("stale_target".into());
        }
        let rect = [element.x, element.y, element.w, element.h];
        let found = atspi::find(
            &self.listed,
            &element.role,
            element.title.as_ref(),
            element.label.as_ref(),
            rect,
        )
        .ok_or("stale_target")?
        .obj
        .clone();
        if element.role == SECURE_ROLE {
            // A password field: focus only. Its text is never read or set
            // through AT-SPI; the session types keys after the user's yes.
            return match action {
                AxAction::Press | AxAction::Focus => self.src.grab_focus(&found).map(|_| "ax-focus"),
                AxAction::Insert(_) => Err("bad_command: a password field is never typed into by element".into()),
            };
        }
        match action {
            AxAction::Press => self.src.do_action(&found, &PRESS_ACTIONS).map(|_| "ax-press"),
            AxAction::Focus => self.src.grab_focus(&found).map(|_| "ax-focus"),
            AxAction::Insert(text) => self.src.insert_text(&found, text).map(|_| "ax-insert"),
        }
    }

    fn focused_is_password(&mut self) -> Option<bool> {
        focused_is_password(&mut self.src).ok()
    }

    fn focused_element(&mut self) -> Option<AxElement> {
        focused_element(&mut self.src).ok().flatten()
    }
}

/// Full-screen Drive accessibility seam: checks only the focused element
/// (redacting password fields to role and frame only) and never reads full
/// application trees.
#[cfg(target_os = "linux")]
pub struct AtspiFocusOnly {
    src: crate::atspi_dbus::DbusSource,
}

#[cfg(target_os = "linux")]
impl AtspiFocusOnly {
    pub fn new(src: crate::atspi_dbus::DbusSource) -> Self {
        AtspiFocusOnly { src }
    }
}

#[cfg(target_os = "linux")]
impl Accessibility for AtspiFocusOnly {
    fn tree(&mut self, _target: TargetBinding, _region: [f64; 4], _frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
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
        self.src.focused_is_password().ok()
    }

    fn focused_element(&mut self) -> Option<AxElement> {
        self.src.focused_element().ok().flatten()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::atspi::tests::{Alive, FakeBus, obj};
    use freefall_client_core::privacy::element_table;
    use std::collections::HashMap;

    #[test]
    fn acts_on_the_listed_object_and_refuses_stale_ones() {
        let target = TargetBinding { pid: 10, start_time: 7 };
        let mut ax = AtspiAx::new(FakeBus::fixture(), Box::new(Alive(HashMap::from([(10, 7)]))));
        let region = [100.0, 100.0, 400.0, 300.0];
        let roots = ax.tree(target, region, [400, 300]).unwrap();
        let (table, _) = element_table(&roots, target, [400, 300]);
        let go = table.iter().find(|e| e.title.as_deref() == Some("Go")).unwrap().clone();
        let name = table
            .iter()
            .find(|e| e.title.as_deref() == Some("Name"))
            .unwrap()
            .clone();
        assert_eq!(ax.act(target, &go, &AxAction::Press), Ok("ax-press"));
        assert_eq!(ax.act(target, &name, &AxAction::Focus), Ok("ax-focus"));
        assert_eq!(ax.act(target, &name, &AxAction::Insert("hi".into())), Ok("ax-insert"));
        assert_eq!(
            ax.src.acted,
            vec![
                ("press".into(), obj(":1.5", "/go")),
                ("focus".into(), obj(":1.5", "/name")),
                ("insert hi".into(), obj(":1.5", "/name"))
            ]
        );
        let mut moved = go.clone();
        moved.x += 5;
        assert_eq!(ax.act(target, &moved, &AxAction::Press), Err("stale_target".into()));
        let other = TargetBinding { pid: 20, start_time: 9 };
        assert_eq!(ax.act(other, &go, &AxAction::Press), Err("stale_target".into()));
        // A password field is listed by role and frame only: focus and
        // press only focus it; it is never typed into through AT-SPI (the
        // session posts keys after the user's yes).
        let pw = table.iter().find(|e| e.role == "password").unwrap().clone();
        assert_eq!((pw.title.as_ref(), pw.value.as_ref()), (None, None));
        ax.src.acted.clear();
        assert_eq!(ax.act(target, &pw, &AxAction::Focus), Ok("ax-focus"));
        assert_eq!(ax.act(target, &pw, &AxAction::Press), Ok("ax-focus"));
        assert!(ax.act(target, &pw, &AxAction::Insert("x".into())).is_err());
        assert_eq!(
            ax.src.acted,
            vec![
                ("focus".into(), obj(":1.5", "/pw")),
                ("focus".into(), obj(":1.5", "/pw"))
            ]
        );
        // The old named row is not there.
        let named = AxElement {
            role: "field".into(),
            title: Some("Password".into()),
            ..pw
        };
        assert_eq!(
            ax.act(target, &named, &AxAction::Insert("x".into())),
            Err("stale_target".into())
        );
    }

    #[test]
    fn focused_is_password_detects_focused_password_fields_without_reading_text() {
        let mut bus = FakeBus::fixture();
        assert_eq!(focused_is_password(&mut bus), Ok(false));

        // Focus a password field by role (and mark its window active).
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        assert_eq!(focused_is_password(&mut bus), Ok(true));

        // Also detect by role_name even if numeric role is unrecognized.
        let pw = bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap();
        pw.0.role = 0;
        pw.0.role_name = "Password Text".into();
        assert_eq!(focused_is_password(&mut bus), Ok(true));

        // Focusing a non-password field returns Ok(false).
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] &= !(1 << atspi::state::FOCUSED);
        bus.nodes.get_mut(&obj(":1.5", "/name")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        assert_eq!(focused_is_password(&mut bus), Ok(false));

        // Registry error propagates as Err (caller maps .ok() -> None -> fail closed).
        struct FailingRegistry;
        impl Source for FailingRegistry {
            fn apps(&mut self) -> Result<Vec<ObjRef>, String> {
                Err("bus unavailable".into())
            }
            fn pid(&mut self, _bus: &str) -> Option<u32> {
                None
            }
            fn info(&mut self, _obj: &ObjRef) -> Result<NodeInfo, String> {
                Err("unreachable".into())
            }
            fn children(&mut self, _obj: &ObjRef) -> Result<Vec<ObjRef>, String> {
                Err("unreachable".into())
            }
            fn text(&mut self, _obj: &ObjRef, _max: i32) -> Option<String> {
                None
            }
            fn do_action(&mut self, _obj: &ObjRef, _preferred: &[&str]) -> Result<(), String> {
                Err("unreachable".into())
            }
            fn grab_focus(&mut self, _obj: &ObjRef) -> Result<(), String> {
                Err("unreachable".into())
            }
            fn insert_text(&mut self, _obj: &ObjRef, _text: &str) -> Result<(), String> {
                Err("unreachable".into())
            }
        }
        assert!(focused_is_password(&mut FailingRegistry).is_err());
    }

    fn single_app_bus() -> FakeBus {
        let mut b = FakeBus::default();
        b.pids.insert(":1.5".into(), 10);
        b.add(
            obj(":1.5", "/org/a11y/atspi/accessible/root"),
            "application",
            75,
            "browser",
            [0, 0, 0, 0],
            vec![obj(":1.5", "/w")],
            None,
        );
        b
    }

    #[test]
    fn focused_is_password_fails_closed_when_depth_exceeded() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Window",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/p1")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        bus.add(
            obj(":1.5", "/p1"),
            "panel",
            39,
            "P1",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/p2")],
            None,
        );
        bus.add(
            obj(":1.5", "/p2"),
            "panel",
            39,
            "P2",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/pw")],
            None,
        );
        bus.add(
            obj(":1.5", "/pw"),
            "password text",
            atspi::ROLE_PASSWORD_TEXT,
            "Password",
            [0, 0, 200, 24],
            vec![],
            Some("secret"),
        );
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;

        assert!(focused_is_password_bounded(&mut bus, 3, 100).is_err());
        assert_eq!(focused_is_password_bounded(&mut bus, 4, 100), Ok(true));
    }

    #[test]
    fn focused_is_password_fails_closed_when_node_budget_exceeded() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Window",
            [0, 0, 800, 600],
            vec![
                obj(":1.5", "/n1"),
                obj(":1.5", "/n2"),
                obj(":1.5", "/n3"),
                obj(":1.5", "/pw"),
            ],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        for name in ["/n1", "/n2", "/n3"] {
            bus.add(obj(":1.5", name), "label", 29, name, [0, 0, 10, 10], vec![], None);
        }
        bus.add(
            obj(":1.5", "/pw"),
            "password text",
            atspi::ROLE_PASSWORD_TEXT,
            "Password",
            [0, 0, 200, 24],
            vec![],
            Some("secret"),
        );
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;

        assert!(focused_is_password_bounded(&mut bus, 10, 4).is_err());
        assert_eq!(focused_is_password_bounded(&mut bus, 10, 10), Ok(true));
    }

    #[test]
    fn focused_is_password_deduplicates_cyclic_graphs() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Window",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/a")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        bus.add(
            obj(":1.5", "/a"),
            "panel",
            39,
            "A",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/b")],
            None,
        );
        bus.add(
            obj(":1.5", "/b"),
            "panel",
            39,
            "B",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/a"), obj(":1.5", "/w"), obj(":1.5", "/target")],
            None,
        );
        bus.add(
            obj(":1.5", "/target"),
            "text",
            61,
            "Target",
            [0, 0, 200, 24],
            vec![],
            None,
        );

        // 5 unique nodes (root, w, a, b, target): budget of 6 completes without looping or starving.
        assert_eq!(focused_is_password_bounded(&mut bus, 10, 6), Ok(false));

        // Focused non-password node inside cyclic graph returns Ok(false).
        bus.nodes.get_mut(&obj(":1.5", "/target")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        assert_eq!(focused_is_password_bounded(&mut bus, 10, 6), Ok(false));

        // Focused password node inside cyclic graph returns Ok(true).
        let target = bus.nodes.get_mut(&obj(":1.5", "/target")).unwrap();
        target.0.role = atspi::ROLE_PASSWORD_TEXT;
        target.0.role_name = "password text".into();
        assert_eq!(focused_is_password_bounded(&mut bus, 10, 6), Ok(true));
    }

    #[test]
    fn focused_is_password_fails_closed_on_active_child_info_error() {
        let mut bus = FakeBus::fixture();
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        // Remove `/name` from `nodes` while keeping it in `/w`'s children so `src.info()` fails.
        bus.nodes.remove(&obj(":1.5", "/name"));
        assert!(focused_is_password(&mut bus).is_err());

        // Still returns Ok(true) if a focused password sibling is reached despite the error.
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        assert_eq!(focused_is_password(&mut bus), Ok(true));
    }

    #[test]
    fn focused_is_password_prunes_hidden_subtrees() {
        let mut bus = FakeBus::fixture();
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        // `/hidden` lacks SHOWING/ACTIVE/FOCUSED, so removing its child must not trigger fail-closed.
        bus.nodes.remove(&obj(":1.5", "/secret"));
        assert_eq!(focused_is_password(&mut bus), Ok(false));
    }

    #[test]
    fn focused_is_password_finds_password_inside_focused_container() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Browser",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/doc")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |=
            (1 << STATE_ACTIVE) | (1 << atspi::state::FOCUSED);
        bus.add(
            obj(":1.5", "/doc"),
            "document web",
            92,
            "Login",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/pw")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/doc")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        bus.add(
            obj(":1.5", "/pw"),
            "password text",
            atspi::ROLE_PASSWORD_TEXT,
            "Password",
            [0, 0, 200, 24],
            vec![],
            Some("secret"),
        );
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;

        assert_eq!(focused_is_password(&mut bus), Ok(true));
    }

    #[test]
    fn focused_is_password_ignores_inactive_windows_when_active_window_exists() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Active",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/name")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |= 1 << STATE_ACTIVE;
        bus.add(
            obj(":1.5", "/name"),
            "text",
            61,
            "Name",
            [0, 0, 200, 24],
            vec![],
            Some("Ada"),
        );
        bus.nodes.get_mut(&obj(":1.5", "/name")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;

        // Background app with a missing child and more nodes than `max_nodes`.
        bus.pids.insert(":1.9".into(), 20);
        bus.add(
            obj(":1.9", "/org/a11y/atspi/accessible/root"),
            "application",
            75,
            "background",
            [0, 0, 0, 0],
            vec![obj(":1.9", "/bg")],
            None,
        );
        let mut bg_children = vec![obj(":1.9", "/bg/missing")];
        for i in 0..20 {
            let path = format!("/bg/n{i}");
            bg_children.push(obj(":1.9", &path));
            bus.add(obj(":1.9", &path), "label", 29, "bg", [0, 0, 10, 10], vec![], None);
        }
        bus.add(
            obj(":1.9", "/bg"),
            "frame",
            23,
            "Background",
            [0, 0, 800, 600],
            bg_children,
            None,
        );

        assert_eq!(focused_is_password_bounded(&mut bus, 10, 8), Ok(false));

        // When no window is marked STATE_ACTIVE, fall back to inactive windows (fail closed).
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] &= !(1 << STATE_ACTIVE);
        assert!(focused_is_password_bounded(&mut bus, 10, 8).is_err());
    }

    #[test]
    fn focused_element_returns_focused_control_and_redacts_password_fields() {
        let mut bus = single_app_bus();
        bus.add(
            obj(":1.5", "/w"),
            "frame",
            23,
            "Browser",
            [0, 0, 800, 600],
            vec![obj(":1.5", "/search"), obj(":1.5", "/pw")],
            None,
        );
        bus.nodes.get_mut(&obj(":1.5", "/w")).unwrap().0.states[0] |=
            (1 << STATE_ACTIVE) | (1 << atspi::state::FOCUSED);
        bus.add(
            obj(":1.5", "/search"),
            "entry",
            77,
            "Search or enter address",
            [10, 20, 400, 32],
            vec![],
            Some("renfe"),
        );
        bus.nodes.get_mut(&obj(":1.5", "/search")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        bus.add(
            obj(":1.5", "/pw"),
            "password text",
            atspi::ROLE_PASSWORD_TEXT,
            "Password",
            [10, 60, 200, 24],
            vec![],
            Some("supersecret"),
        );

        let el = focused_element(&mut bus)
            .unwrap()
            .expect("expected focused search entry");
        assert_eq!(el.role, "field");
        assert_eq!(el.title.as_deref(), Some("Search or enter address"));
        assert_eq!(el.value, None, "must never read text values during focus check");
        assert_eq!((el.x, el.y, el.w, el.h), (10, 20, 400, 32));

        // Password field takes priority and exposes role + frame only.
        bus.nodes.get_mut(&obj(":1.5", "/pw")).unwrap().0.states[0] |= 1 << atspi::state::FOCUSED;
        let pw = focused_element(&mut bus)
            .unwrap()
            .expect("expected focused password field");
        assert_eq!(pw.role, SECURE_ROLE);
        assert_eq!(pw.title, None);
        assert_eq!(pw.label, None);
        assert_eq!(pw.value, None);
        assert_eq!((pw.x, pw.y, pw.w, pw.h), (10, 60, 200, 24));
    }
}
