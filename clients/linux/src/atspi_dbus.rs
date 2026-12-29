//! The AT-SPI bus over zbus (Linux only): the registry's applications, the
//! pid behind each connection, and per-object Accessible, Component, Text,
//! Action and EditableText calls. The walk rules live in `atspi`.
//!
//! Never run on real Linux by its author: cross-checked from macOS; the Xvfb
//! end-to-end test exercises it against at-spi2-core and a GTK app.

use std::collections::HashMap;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde::de::DeserializeOwned;
use zbus::blocking::Connection;
use zbus::zvariant::{DynamicType, OwnedObjectPath, OwnedValue, Type, Value};

use crate::atspi::{NodeInfo, ObjRef, Source, has_state, press_action_index, role_name_hint, state};

const REGISTRY: &str = "org.a11y.atspi.Registry";
const ROOT: &str = "/org/a11y/atspi/accessible/root";
const CACHE_PATH: &str = "/org/a11y/atspi/cache";
const CACHE_IFACE: &str = "org.a11y.atspi.Cache";
const ACCESSIBLE: &str = "org.a11y.atspi.Accessible";
const APPLICATION: &str = "org.a11y.atspi.Application";
const COMPONENT: &str = "org.a11y.atspi.Component";
const TEXT: &str = "org.a11y.atspi.Text";
const EDITABLE: &str = "org.a11y.atspi.EditableText";
const ACTION: &str = "org.a11y.atspi.Action";
/// ATSPI_COORD_TYPE_SCREEN.
const COORD_SCREEN: u32 = 0;
/// A busy application must not stall the client.
const CALL_TIMEOUT: Duration = Duration::from_millis(1500);
/// Safety bound for the per-walk cache if `info()` is called without `apps()`.
const WALK_CACHE_TTL: Duration = Duration::from_millis(250);

type CacheObjRef = (String, OwnedObjectPath);
type CacheItemV2 = (
    CacheObjRef,
    CacheObjRef,
    CacheObjRef,
    i32,
    i32,
    Vec<String>,
    String,
    u32,
    String,
    Vec<u32>,
);
type CacheItemV1 = (
    CacheObjRef,
    CacheObjRef,
    Vec<CacheObjRef>,
    Vec<String>,
    String,
    u32,
    String,
    Vec<u32>,
);

#[derive(Debug, Clone)]
struct CachedNode {
    role: u32,
    name: String,
    description: String,
    states: Vec<u32>,
    interfaces: Vec<String>,
}

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("at-spi: {err}")
}

/// The length AT-SPI's EditableText.InsertText counts for `text`. The spec
/// says UTF-8 bytes and GTK follows that. Qt's bridge passes the length to
/// QString instead, so it counts UTF-16 code units and a byte length can
/// read past the end of the string (inserting NULs or crashing the app).
fn insert_length(text: &str, toolkit_name: impl FnOnce() -> Result<String, String>) -> Result<i32, String> {
    // Only ASCII has the same UTF-8 and UTF-16 length. Otherwise a failed
    // lookup must stop the insert before we risk sending Qt a byte count.
    let count = if text.is_ascii() {
        text.len()
    } else {
        const UNKNOWN: &str = "bad_command: unknown toolkit for non-ASCII text";
        let name = toolkit_name().map_err(|err| format!("{UNKNOWN} ({err})"))?;
        let name = name.trim();
        if name.is_empty() || name.eq_ignore_ascii_case("unknown") {
            return Err(UNKNOWN.into());
        }
        if name.eq_ignore_ascii_case("qt") {
            text.encode_utf16().count()
        } else {
            text.len()
        }
    };
    i32::try_from(count).map_err(|_| "bad_command: text too long".into())
}

pub struct DbusSource {
    address: String,
    conn: Connection,
    /// Optional secondary connection with a tight per-call timeout for
    /// active-window walks so a single slow D-Bus peer cannot exceed budget.
    walk_conn: Option<Connection>,
    walk_timeout: Option<Duration>,
    walk_cache: HashMap<String, Option<HashMap<String, CachedNode>>>,
    walk_cache_at: Instant,
}

impl DbusSource {
    /// Connect to the accessibility bus (its address comes from the session
    /// bus), turning toolkit accessibility on for apps that wait for it.
    /// Used in Private mode (an element table of the bound target) and
    /// best-effort in full-screen Drive mode (focused password check only).
    pub fn connect() -> Result<DbusSource, String> {
        let session = Connection::session().map_err(e)?;
        // org.a11y.Status.IsEnabled = true: GTK4 and Qt only expose their
        // trees once an assistive technology is announced. Best effort.
        let _ = session.call_method(
            Some("org.a11y.Bus"),
            "/org/a11y/bus",
            Some("org.freedesktop.DBus.Properties"),
            "Set",
            &("org.a11y.Status", "IsEnabled", Value::from(true)),
        );
        let address: String = session
            .call_method(
                Some("org.a11y.Bus"),
                "/org/a11y/bus",
                Some("org.a11y.Bus"),
                "GetAddress",
                &(),
            )
            .map_err(e)?
            .body()
            .deserialize()
            .map_err(e)?;
        let conn = zbus::blocking::connection::Builder::address(address.as_str())
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        Ok(DbusSource {
            address,
            conn,
            walk_conn: None,
            walk_timeout: None,
            walk_cache: HashMap::new(),
            walk_cache_at: Instant::now(),
        })
    }

    fn active_conn(&self) -> &Connection {
        if self.walk_timeout.is_some()
            && let Some(ref wc) = self.walk_conn
        {
            return wc;
        }
        &self.conn
    }

    fn call<B, R>(&self, dest: &str, path: &str, iface: &str, method: &str, body: &B) -> Result<R, String>
    where
        B: Serialize + DynamicType,
        R: DeserializeOwned + Type,
    {
        self.active_conn()
            .call_method(Some(dest), path, Some(iface), method, body)
            .map_err(e)?
            .body()
            .deserialize::<R>()
            .map_err(e)
    }

    fn prop<T>(&self, dest: &str, path: &str, iface: &str, name: &str) -> Result<T, String>
    where
        T: TryFrom<OwnedValue>,
        T::Error: std::fmt::Display,
    {
        let v: OwnedValue = self.call(dest, path, "org.freedesktop.DBus.Properties", "Get", &(iface, name))?;
        T::try_from(v).map_err(e)
    }

    fn accessible_props(&self, dest: &str, path: &str) -> (String, String) {
        if let Ok(props) = self.call::<_, HashMap<String, OwnedValue>>(
            dest,
            path,
            "org.freedesktop.DBus.Properties",
            "GetAll",
            &(ACCESSIBLE,),
        ) {
            return extract_accessible_props(props);
        }
        (
            self.prop(dest, path, ACCESSIBLE, "Name").unwrap_or_default(),
            self.prop(dest, path, ACCESSIBLE, "Description").unwrap_or_default(),
        )
    }

    fn load_bus_cache(&self, bus: &str) -> Option<HashMap<String, CachedNode>> {
        let reply = self
            .active_conn()
            .call_method(Some(bus), CACHE_PATH, Some(CACHE_IFACE), "GetItems", &())
            .ok()?;
        let body = reply.body();
        if let Ok(items) = body.deserialize::<Vec<CacheItemV2>>() {
            return Some(index_cache_v2(bus, items));
        }
        if let Ok(items) = body.deserialize::<Vec<CacheItemV1>>() {
            return Some(index_cache_v1(bus, items));
        }
        None
    }

    fn extents_if_visible(&self, bus: &str, path: &str, interfaces: &[String], states: &[u32]) -> Option<[i32; 4]> {
        let has_component = interfaces.iter().any(|i| i == COMPONENT);
        if !has_component {
            return None;
        }
        // why: unshowing and unfocused subtrees are pruned by Walk::node / ax.rs,
        // so skipping Component.GetExtents on them avoids unnecessary D-Bus IPC.
        if !has_state(states, state::SHOWING) && !has_state(states, state::FOCUSED) {
            return None;
        }
        self.call::<_, (i32, i32, i32, i32)>(bus, path, COMPONENT, "GetExtents", &(COORD_SCREEN,))
            .ok()
            .map(|(x, y, w, h)| [x, y, w, h])
    }

    /// Application names for `--private`, with each application's pid.
    pub fn app_names(&mut self) -> Vec<(u32, String)> {
        let mut out = Vec::new();
        for app in self.apps().unwrap_or_default() {
            if let (Some(pid), Some(name)) = (
                self.pid(&app.bus),
                self.prop::<String>(&app.bus, &app.path, ACCESSIBLE, "Name").ok(),
            ) {
                out.push((pid, name));
            }
        }
        out
    }

    /// Check whether the currently focused accessible on the desktop is a
    /// password field (reads roles and states only, never text values).
    pub fn focused_is_password(&mut self) -> Result<bool, String> {
        crate::ax::focused_is_password(self)
    }

    /// Return best-effort metadata for the currently focused accessible on the
    /// desktop (never reads text values; password fields expose role and frame only).
    pub fn focused_element(&mut self) -> Result<Option<freefall_client_core::protocol::AxElement>, String> {
        crate::ax::focused_element(self)
    }
}

impl Source for DbusSource {
    fn apps(&mut self) -> Result<Vec<ObjRef>, String> {
        // why: refresh the per-walk AT-SPI Cache.GetItems snapshot at the start
        // of every tree or focus walk so stale widgets/states are never reused.
        self.walk_cache.clear();
        self.walk_cache_at = Instant::now();
        let kids: Vec<(String, OwnedObjectPath)> = self.call(REGISTRY, ROOT, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn pid(&mut self, bus: &str) -> Option<u32> {
        self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            &(bus,),
        )
        .ok()
    }

    fn info(&mut self, o: &ObjRef) -> Result<NodeInfo, String> {
        if self.walk_cache_at.elapsed() > WALK_CACHE_TTL {
            self.walk_cache.clear();
            self.walk_cache_at = Instant::now();
        }
        let (b, p) = (o.bus.as_str(), o.path.as_str());
        if !self.walk_cache.contains_key(b) {
            let loaded = self.load_bus_cache(b);
            self.walk_cache.insert(o.bus.clone(), loaded);
        }
        if let Some(Some(map)) = self.walk_cache.get(b)
            && let Some(cached) = map.get(p).cloned()
        {
            let role_name = match role_name_hint(cached.role) {
                "" => self.call(b, p, ACCESSIBLE, "GetRoleName", &()).unwrap_or_default(),
                hint => hint.to_string(),
            };
            let extents = self.extents_if_visible(b, p, &cached.interfaces, &cached.states);
            return Ok(NodeInfo {
                role: cached.role,
                role_name,
                name: cached.name,
                description: cached.description,
                states: cached.states,
                interfaces: cached.interfaces,
                extents,
            });
        }
        let interfaces: Vec<String> = self.call(b, p, ACCESSIBLE, "GetInterfaces", &())?;
        let states: Vec<u32> = self.call(b, p, ACCESSIBLE, "GetState", &())?;
        let extents = self.extents_if_visible(b, p, &interfaces, &states);
        let role: u32 = self.call(b, p, ACCESSIBLE, "GetRole", &())?;
        let role_name: String = self.call(b, p, ACCESSIBLE, "GetRoleName", &())?;
        let (name, description) = self.accessible_props(b, p);
        Ok(NodeInfo {
            role,
            role_name,
            name,
            description,
            states,
            interfaces,
            extents,
        })
    }

    fn children(&mut self, o: &ObjRef) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(&o.bus, &o.path, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn text(&mut self, o: &ObjRef, max: i32) -> Option<String> {
        self.call(&o.bus, &o.path, TEXT, "GetText", &(0i32, max)).ok()
    }

    fn do_action(&mut self, o: &ObjRef, preferred: &[&str]) -> Result<(), String> {
        // The count and one name at a time, never GetActions: Ubuntu 22.04's
        // at-spi2-atk aborts the application on it (press_action_index).
        let count: i32 = self.prop(&o.bus, &o.path, ACTION, "NActions")?;
        if count <= 0 {
            return Err("bad_command: the element has no action".into());
        }
        // GetName(i) is the untranslated name `preferred` holds (#1142);
        // GetLocalizedName(i), in the desktop's language, only when it fails.
        let untranslated = |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetName", &(i,)).ok() };
        let localized =
            |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetLocalizedName", &(i,)).ok() };
        // Only a known press-like action: the first action of an unknown
        // element could do anything (delete, expand, open a menu).
        let index = press_action_index(count as usize, untranslated, localized, preferred)
            .ok_or("bad_command: the element has no press action (click, press, activate, toggle, jump or open)")?;
        let ok: bool = self.call(&o.bus, &o.path, ACTION, "DoAction", &(index,))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the action was refused".into())
        }
    }

    fn grab_focus(&mut self, o: &ObjRef) -> Result<(), String> {
        let ok: bool = self.call(&o.bus, &o.path, COMPONENT, "GrabFocus", &())?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: focus was refused".into())
        }
    }

    fn insert_text(&mut self, o: &ObjRef, text: &str) -> Result<(), String> {
        let caret: i32 = self.prop(&o.bus, &o.path, TEXT, "CaretOffset").unwrap_or(-1);
        let position = if caret >= 0 {
            caret
        } else {
            self.prop(&o.bus, &o.path, TEXT, "CharacterCount").unwrap_or(0)
        };
        let length = insert_length(text, || self.prop(&o.bus, ROOT, APPLICATION, "ToolkitName"))?;
        let ok: bool = self.call(&o.bus, &o.path, EDITABLE, "InsertText", &(position, text, length))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the field refused the text".into())
        }
    }

    fn set_walk_timeout(&mut self, timeout: Option<Duration>) {
        if let Some(t) = timeout {
            let needs_rebuild = self.walk_conn.is_none() || self.walk_timeout != Some(t);
            if needs_rebuild {
                self.walk_conn = zbus::blocking::connection::Builder::address(self.address.as_str())
                    .ok()
                    .and_then(|b| b.method_timeout(t).build().ok());
            }
            self.walk_timeout = Some(t);
        } else {
            self.walk_timeout = None;
        }
    }
}

fn extract_accessible_props(mut props: HashMap<String, OwnedValue>) -> (String, String) {
    let take_str = |map: &mut HashMap<String, OwnedValue>, key: &str| -> String {
        map.remove(key)
            .and_then(|v| String::try_from(v).ok())
            .unwrap_or_default()
    };
    let name = take_str(&mut props, "Name");
    let description = take_str(&mut props, "Description");
    (name, description)
}

fn index_cache_v2(bus: &str, items: Vec<CacheItemV2>) -> HashMap<String, CachedNode> {
    let mut map = HashMap::with_capacity(items.len());
    for ((obj_bus, obj_path), _, _, _, _, interfaces, name, role, description, states) in items {
        if obj_bus.is_empty() || obj_bus == bus {
            map.insert(
                obj_path.as_str().to_string(),
                CachedNode {
                    role,
                    name,
                    description,
                    states,
                    interfaces,
                },
            );
        }
    }
    map
}

fn index_cache_v1(bus: &str, items: Vec<CacheItemV1>) -> HashMap<String, CachedNode> {
    let mut map = HashMap::with_capacity(items.len());
    for ((obj_bus, obj_path), _, _, interfaces, name, role, description, states) in items {
        if obj_bus.is_empty() || obj_bus == bus {
            map.insert(
                obj_path.as_str().to_string(),
                CachedNode {
                    role,
                    name,
                    description,
                    states,
                    interfaces,
                },
            );
        }
    }
    map
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::atspi::{ROLE_PUSH_BUTTON, role_from_code};

    #[test]
    fn indexes_both_atspi_cache_signatures_and_extracts_props() {
        let p_btn = OwnedObjectPath::try_from("/org/a11y/atspi/accessible/1").unwrap();
        let p_root = OwnedObjectPath::try_from("/org/a11y/atspi/accessible/root").unwrap();
        let p_other = OwnedObjectPath::try_from("/org/a11y/atspi/accessible/9").unwrap();

        let v2 = vec![
            (
                (":1.5".to_string(), p_btn.clone()),
                (":1.5".to_string(), p_root.clone()),
                (":1.5".to_string(), p_root.clone()),
                0,
                0,
                vec![ACCESSIBLE.into(), COMPONENT.into()],
                "Guardar".into(),
                ROLE_PUSH_BUTTON,
                "Save button".into(),
                vec![1 << state::SHOWING],
            ),
            (
                (":1.9".to_string(), p_other.clone()),
                (":1.9".to_string(), p_root.clone()),
                (":1.9".to_string(), p_root.clone()),
                0,
                0,
                vec![ACCESSIBLE.into()],
                "Foreign".into(),
                ROLE_PUSH_BUTTON,
                String::new(),
                vec![0],
            ),
        ];
        let map2 = index_cache_v2(":1.5", v2);
        assert_eq!(map2.len(), 1);
        let item = map2.get("/org/a11y/atspi/accessible/1").unwrap();
        assert_eq!(item.name, "Guardar");
        assert_eq!(role_from_code(item.role, role_name_hint(item.role)), ("button", false));

        let v1 = vec![(
            (String::new(), p_btn),
            (":1.5".to_string(), p_root),
            vec![],
            vec![ACCESSIBLE.into()],
            "Aceptar".into(),
            ROLE_PUSH_BUTTON,
            String::new(),
            vec![1 << state::SHOWING],
        )];
        let map1 = index_cache_v1(":1.5", v1);
        assert_eq!(map1.get("/org/a11y/atspi/accessible/1").unwrap().name, "Aceptar");

        let props = HashMap::from([
            ("Name".to_string(), OwnedValue::try_from(Value::from("Title")).unwrap()),
            (
                "Description".to_string(),
                OwnedValue::try_from(Value::from("Desc")).unwrap(),
            ),
        ]);
        assert_eq!(extract_accessible_props(props), ("Title".into(), "Desc".into()));
    }

    #[test]
    fn insert_length_uses_bytes_except_for_qt_utf16_units() {
        let length = |name: &str, text| insert_length(text, || Ok(name.to_owned()));
        // GTK and toolkits following the AT-SPI spec count UTF-8 bytes.
        assert_eq!(length("gtk", "Ada"), Ok(3));
        assert_eq!(length("gtk", "café"), Ok(5));
        assert_eq!(length("gtk", " 李明🙂"), Ok(11));
        // Qt's bridge counts UTF-16 code units (QString length).
        assert_eq!(length("Qt", "Ada"), Ok(3));
        assert_eq!(length("Qt", "café"), Ok(4));
        assert_eq!(length("Qt", " 李明🙂"), Ok(5));
        assert_eq!(length(" qt ", "🙂"), Ok(2));
    }

    #[test]
    fn unknown_toolkit_only_allows_unambiguous_lengths() {
        assert_eq!(insert_length("Ada", || panic!("ASCII queried ToolkitName")), Ok(3));
        for text in ["café", " 李明🙂"] {
            let failed = || Err("at-spi: no ToolkitName".to_owned());
            assert_eq!(
                insert_length(text, failed),
                Err("bad_command: unknown toolkit for non-ASCII text (at-spi: no ToolkitName)".into())
            );
            for name in ["", " ", "unknown", "Unknown"] {
                assert!(insert_length(text, || Ok(name.to_owned())).is_err());
            }
        }
    }
}
