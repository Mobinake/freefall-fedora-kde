//! Opt-in physical input monitor on Wayland via `/dev/input/event*` (`evdev`).
//!
//! Why: On Wayland, events injected by `RemoteDesktop` / EIS do not flow back
//! through physical `/dev/input/event*` nodes, so watching physical evdev
//! devices lets Freefall detect human pointer/keyboard takeover and double-`Esc`
//! without false self-interrupts.
//!
//! Security / zero-keylogging contract:
//! - Virtual input devices (`BUS_VIRTUAL`, `uinput`, `ydotool`, `virtual`,
//!   `xtest`, `eis`) are filtered out.
//! - For keyboard events, ONLY `code == KEY_ESC` (`1`) is inspected to set
//!   `escape: true`. Non-Escape keycodes are NEVER read, stored, mapped, or
//!   logged anywhere.

use std::collections::BTreeSet;
use std::path::PathBuf;
use std::sync::mpsc::Sender;

use freefall_client_core::safety::{UserEvent, UserEventKind};

use crate::monitor::Signal;

/// Linux `input_event` types (`<linux/input-event-codes.h>`).
pub const EV_KEY: u16 = 0x01;
pub const EV_REL: u16 = 0x02;
pub const EV_ABS: u16 = 0x03;

/// Linux `KEY_ESC` code (`<linux/input-event-codes.h>`).
pub const KEY_ESC: u16 = 1;

/// Linux mouse button range (`BTN_LEFT = 0x110` ..= `BTN_TASK = 0x117`).
pub const BTN_MOUSE_START: u16 = 0x110;
pub const BTN_MOUSE_END: u16 = 0x117;

/// Linux `BUS_VIRTUAL` (`<linux/input.h>`).
pub const BUS_VIRTUAL: u16 = 0x06;

/// Default sensor noise deadzone for `EV_REL` / `EV_ABS` motion.
pub const DEFAULT_MOTION_DEADZONE: i32 = 2;

/// Parsed physical input device from `/proc/bus/input/devices`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EvdevDevice {
    pub bus: u16,
    pub name: String,
    pub event_nodes: Vec<PathBuf>,
}

/// Return `true` when an input device is virtual (injected/emulated input)
/// rather than physical human hardware.
pub fn is_virtual_device(bus: u16, name: &str) -> bool {
    if bus == BUS_VIRTUAL {
        return true;
    }
    let low = name.to_ascii_lowercase();
    ["uinput", "ydotool", "virtual", "xtest", "eis"]
        .iter()
        .any(|needle| low.contains(needle))
}

fn parse_bus_hex(line: &str) -> Option<u16> {
    let rest = line.strip_prefix("I:")?.trim();
    for part in rest.split_whitespace() {
        if let Some(hex) = part.strip_prefix("Bus=") {
            return u16::from_str_radix(hex, 16).ok();
        }
    }
    None
}

fn parse_quoted_name(line: &str) -> Option<String> {
    let rest = line.strip_prefix("N:")?.trim();
    let quoted = rest.strip_prefix("Name=")?;
    let inner = quoted.strip_prefix('"')?.strip_suffix('"')?;
    Some(inner.to_string())
}

fn parse_event_nodes(line: &str) -> Vec<PathBuf> {
    let Some(rest) = line.strip_prefix("H:") else {
        return Vec::new();
    };
    let Some(handlers) = rest.trim().strip_prefix("Handlers=") else {
        return Vec::new();
    };
    handlers
        .split_whitespace()
        .filter_map(|tok| {
            let suffix = tok.strip_prefix("event")?;
            if !suffix.is_empty() && suffix.chars().all(|c| c.is_ascii_digit()) {
                Some(PathBuf::from(format!("/dev/input/{tok}")))
            } else {
                None
            }
        })
        .collect()
}

/// Parse `/proc/bus/input/devices` text and return physical devices that expose
/// at least one `/dev/input/eventN` node.
pub fn parse_proc_input_devices(contents: &str) -> Vec<EvdevDevice> {
    let mut devices = Vec::new();
    let mut bus: Option<u16> = None;
    let mut name: Option<String> = None;
    let mut event_nodes: Vec<PathBuf> = Vec::new();

    let flush =
        |bus: &mut Option<u16>, name: &mut Option<String>, nodes: &mut Vec<PathBuf>, out: &mut Vec<EvdevDevice>| {
            let b = bus.take().unwrap_or(0);
            let n = name.take().unwrap_or_default();
            let ev_nodes = std::mem::take(nodes);
            if !ev_nodes.is_empty() && !is_virtual_device(b, &n) {
                out.push(EvdevDevice {
                    bus: b,
                    name: n,
                    event_nodes: ev_nodes,
                });
            }
        };

    for raw_line in contents.lines() {
        let line = raw_line.trim();
        if line.is_empty() {
            flush(&mut bus, &mut name, &mut event_nodes, &mut devices);
            continue;
        }
        if let Some(parsed_bus) = parse_bus_hex(line) {
            bus = Some(parsed_bus);
        } else if let Some(parsed_name) = parse_quoted_name(line) {
            name = Some(parsed_name);
        } else if line.starts_with("H:") {
            event_nodes.extend(parse_event_nodes(line));
        }
    }
    flush(&mut bus, &mut name, &mut event_nodes, &mut devices);
    devices
}

/// Return deduplicated physical `/dev/input/event*` paths from
/// `/proc/bus/input/devices`.
pub fn physical_event_paths(contents: &str) -> Vec<PathBuf> {
    let mut seen = BTreeSet::new();
    let mut paths = Vec::new();
    for dev in parse_proc_input_devices(contents) {
        for path in dev.event_nodes {
            if seen.insert(path.clone()) {
                paths.push(path);
            }
        }
    }
    paths
}

/// Translate one raw Linux `input_event` tuple into a core `UserEvent`.
///
/// Strict zero-keylogging rule: for non-mouse `EV_KEY` presses (`value == 1`),
/// only `code == KEY_ESC` (`1`) is tested to set `escape`; all other keycodes
/// yield `KeyDown { escape: false }` without inspecting, storing, or logging
/// the keycode.
pub fn translate_input_event(ev_type: u16, code: u16, value: i32, t: f64, motion_deadzone: i32) -> Option<UserEvent> {
    let deadzone = motion_deadzone.max(0);
    match ev_type {
        EV_REL | EV_ABS => {
            if value.unsigned_abs() > deadzone as u32 {
                Some(UserEvent {
                    kind: UserEventKind::MouseMove,
                    tag: 0,
                    t,
                })
            } else {
                None
            }
        }
        EV_KEY => {
            if (BTN_MOUSE_START..=BTN_MOUSE_END).contains(&code) {
                match value {
                    1 => Some(UserEvent {
                        kind: UserEventKind::MouseDown,
                        tag: 0,
                        t,
                    }),
                    0 => Some(UserEvent {
                        kind: UserEventKind::MouseUp,
                        tag: 0,
                        t,
                    }),
                    _ => None,
                }
            } else {
                match value {
                    1 => Some(UserEvent {
                        kind: UserEventKind::KeyDown {
                            escape: code == KEY_ESC,
                        },
                        tag: 0,
                        t,
                    }),
                    0 => Some(UserEvent {
                        kind: UserEventKind::KeyUp,
                        tag: 0,
                        t,
                    }),
                    _ => None,
                }
            }
        }
        _ => None,
    }
}

/// Size of `struct input_event` on Linux (`struct timeval` + `u16 type` + `u16 code` + `i32 value`).
pub const RAW_EVENT_SIZE: usize = std::mem::size_of::<usize>() * 2 + 8;

/// Parse one native-endian Linux `struct input_event` frame into
/// `(ev_type, code, value)`.
pub fn parse_raw_input_event(bytes: &[u8]) -> Option<(u16, u16, i32)> {
    if bytes.len() < RAW_EVENT_SIZE {
        return None;
    }
    let tv_len = std::mem::size_of::<usize>() * 2;
    let ev_type = u16::from_ne_bytes([bytes[tv_len], bytes[tv_len + 1]]);
    let code = u16::from_ne_bytes([bytes[tv_len + 2], bytes[tv_len + 3]]);
    let value = i32::from_ne_bytes([
        bytes[tv_len + 4],
        bytes[tv_len + 5],
        bytes[tv_len + 6],
        bytes[tv_len + 7],
    ]);
    Some((ev_type, code, value))
}

/// Start watching readable physical `/dev/input/event*` devices in a background
/// thread, sending [`Signal::User`] events to `tx`.
#[cfg(target_os = "linux")]
pub fn start_monitor(tx: Sender<Signal>) -> Result<(), String> {
    use std::fs::OpenOptions;
    use std::io::{ErrorKind, Read};
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::OpenOptionsExt;
    use std::time::{Duration, Instant};

    const O_NONBLOCK: i32 = 0o4000;
    const POLLIN: i16 = 0x0001;
    const POLLERR: i16 = 0x0008;
    const POLLHUP: i16 = 0x0010;
    const POLLNVAL: i16 = 0x0020;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct PollFd {
        fd: i32,
        events: i16,
        revents: i16,
    }

    unsafe extern "C" {
        fn poll(fds: *mut PollFd, nfds: usize, timeout: i32) -> i32;
    }

    let proc_devices = std::fs::read_to_string("/proc/bus/input/devices")
        .map_err(|err| format!("read /proc/bus/input/devices: {err}"))?;
    let paths = physical_event_paths(&proc_devices);
    if paths.is_empty() {
        return Err("no physical /dev/input/event* devices found".into());
    }

    let mut files = Vec::new();
    for path in paths {
        if let Ok(file) = OpenOptions::new().read(true).custom_flags(O_NONBLOCK).open(&path) {
            files.push(file);
        }
    }
    if files.is_empty() {
        return Err(
            "no readable /dev/input/event* devices (add your user to the `input` group to enable Wayland physical takeover)"
                .into(),
        );
    }

    std::thread::Builder::new()
        .name("freefall-evdev-monitor".into())
        .spawn(move || {
            let start = Instant::now();
            let mut buf = [0u8; RAW_EVENT_SIZE * 32];
            loop {
                if files.is_empty() {
                    // why: keep tx alive rather than emitting a spurious disconnect stop if hardware detaches
                    std::thread::sleep(Duration::from_millis(500));
                    continue;
                }
                let mut pollfds: Vec<PollFd> = files
                    .iter()
                    .map(|f| PollFd {
                        fd: f.as_raw_fd(),
                        events: POLLIN,
                        revents: 0,
                    })
                    .collect();
                // SAFETY: `pollfds` points to `pollfds.len()` valid `PollFd` structs for the duration of the call.
                let ready = unsafe { poll(pollfds.as_mut_ptr(), pollfds.len(), 250) };
                if ready < 0 {
                    let err = std::io::Error::last_os_error();
                    if err.kind() == ErrorKind::Interrupted {
                        continue;
                    }
                    std::thread::sleep(Duration::from_millis(50));
                    continue;
                }
                if ready == 0 {
                    continue;
                }

                let mut dead_indices = Vec::new();
                for (idx, pfd) in pollfds.iter().enumerate() {
                    if pfd.revents & (POLLERR | POLLHUP | POLLNVAL) != 0 {
                        dead_indices.push(idx);
                        continue;
                    }
                    if pfd.revents & POLLIN == 0 {
                        continue;
                    }
                    loop {
                        match files[idx].read(&mut buf) {
                            Ok(0) => {
                                dead_indices.push(idx);
                                break;
                            }
                            Ok(n) => {
                                let t = start.elapsed().as_secs_f64();
                                for chunk in buf[..n].chunks_exact(RAW_EVENT_SIZE) {
                                    if let Some((ev_type, code, value)) = parse_raw_input_event(chunk)
                                        && let Some(ev) =
                                            translate_input_event(ev_type, code, value, t, DEFAULT_MOTION_DEADZONE)
                                        && tx.send(Signal::User(ev)).is_err()
                                    {
                                        return;
                                    }
                                }
                            }
                            Err(err) if err.kind() == ErrorKind::WouldBlock => break,
                            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
                            Err(_) => {
                                dead_indices.push(idx);
                                break;
                            }
                        }
                    }
                }
                for idx in dead_indices.into_iter().rev() {
                    files.swap_remove(idx);
                }
            }
        })
        .map_err(|err| format!("evdev monitor thread: {err}"))?;

    Ok(())
}

#[cfg(not(target_os = "linux"))]
pub fn start_monitor(_tx: Sender<Signal>) -> Result<(), String> {
    Err("evdev physical takeover monitor is only supported on Linux".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::safety::{Decision, InputArbiter};

    const SAMPLE_PROC_DEVICES: &str = "\
I: Bus=0003 Vendor=046d Product=c52b Version=0111
N: Name=\"Logitech USB Receiver Mouse\"
P: Phys=usb-0000:00:14.0-1/input1
S: Sysfs=/devices/pci0000:00/0000:00:14.0/usb1/1-1/input/input5
H: Handlers=mouse0 event3

I: Bus=0011 Vendor=0001 Product=0001 Version=ab41
N: Name=\"AT Translated Set 2 keyboard\"
P: Phys=isa0060/serio0/input0
H: Handlers=sysrq kbd event0

I: Bus=0006 Vendor=0000 Product=0000 Version=0000
N: Name=\"ydotool virtual device\"
H: Handlers=event9 mouse2

I: Bus=0003 Vendor=0000 Product=0000 Version=0001
N: Name=\"uinput-test-pointer\"
H: Handlers=event10

I: Bus=0003 Vendor=0000 Product=0000 Version=0001
N: Name=\"libei Virtual Keyboard (EIS)\"
H: Handlers=kbd event11

I: Bus=0003 Vendor=0000 Product=0000 Version=0001
N: Name=\"Virtual core XTEST pointer\"
H: Handlers=mouse3 event12
";

    #[test]
    fn filters_virtual_devices_and_extracts_physical_event_paths() {
        let paths = physical_event_paths(SAMPLE_PROC_DEVICES);
        assert_eq!(
            paths,
            vec![PathBuf::from("/dev/input/event3"), PathBuf::from("/dev/input/event0")]
        );
        assert!(is_virtual_device(BUS_VIRTUAL, "Any Name"));
        assert!(is_virtual_device(0x03, "ydotool"));
        assert!(is_virtual_device(0x03, "uinput-keyboard"));
        assert!(is_virtual_device(0x03, "EIS virtual pointer"));
        assert!(is_virtual_device(0x03, "Virtual core XTEST"));
        assert!(!is_virtual_device(0x03, "Logitech G Pro"));
        assert!(!is_virtual_device(0x11, "AT Translated Set 2 keyboard"));
    }

    #[test]
    fn motion_respects_deadzone_and_mouse_buttons_map_cleanly() {
        // Sensor noise within deadzone is ignored.
        assert_eq!(translate_input_event(EV_REL, 0, 0, 1.0, 2), None);
        assert_eq!(translate_input_event(EV_REL, 0, 2, 1.0, 2), None);
        assert_eq!(translate_input_event(EV_REL, 0, -2, 1.0, 2), None);
        // Above deadzone emits MouseMove with tag 0.
        assert_eq!(
            translate_input_event(EV_REL, 0, 3, 1.5, 2),
            Some(UserEvent {
                kind: UserEventKind::MouseMove,
                tag: 0,
                t: 1.5,
            })
        );
        assert_eq!(
            translate_input_event(EV_ABS, 1, -5, 2.0, 2),
            Some(UserEvent {
                kind: UserEventKind::MouseMove,
                tag: 0,
                t: 2.0,
            })
        );
        // Mouse buttons map to MouseDown / MouseUp; repeat (value=2) is ignored.
        assert_eq!(
            translate_input_event(EV_KEY, BTN_MOUSE_START, 1, 2.1, 2),
            Some(UserEvent {
                kind: UserEventKind::MouseDown,
                tag: 0,
                t: 2.1,
            })
        );
        assert_eq!(
            translate_input_event(EV_KEY, BTN_MOUSE_END, 0, 2.2, 2),
            Some(UserEvent {
                kind: UserEventKind::MouseUp,
                tag: 0,
                t: 2.2,
            })
        );
        assert_eq!(translate_input_event(EV_KEY, BTN_MOUSE_START, 2, 2.3, 2), None);
    }

    #[test]
    fn key_privacy_only_distinguishes_escape_and_double_esc_kills() {
        // Non-Escape keys emit KeyDown { escape: false } identically regardless of keycode.
        for non_esc in [2u16, 16, 30, 57, 100, 240] {
            assert_eq!(
                translate_input_event(EV_KEY, non_esc, 1, 0.5, 2),
                Some(UserEvent {
                    kind: UserEventKind::KeyDown { escape: false },
                    tag: 0,
                    t: 0.5,
                })
            );
            assert_eq!(
                translate_input_event(EV_KEY, non_esc, 0, 0.6, 2),
                Some(UserEvent {
                    kind: UserEventKind::KeyUp,
                    tag: 0,
                    t: 0.6,
                })
            );
            // Auto-repeat does not re-trigger KeyDown.
            assert_eq!(translate_input_event(EV_KEY, non_esc, 2, 0.7, 2), None);
        }

        // Escape triggers Interrupt on first press and KillAll on second within 1s.
        let esc1 = translate_input_event(EV_KEY, KEY_ESC, 1, 1.0, 2).unwrap();
        let esc2 = translate_input_event(EV_KEY, KEY_ESC, 1, 1.4, 2).unwrap();
        assert_eq!(esc1.kind, UserEventKind::KeyDown { escape: true });
        assert_eq!(translate_input_event(EV_KEY, KEY_ESC, 2, 1.2, 2), None);

        let mut arbiter = InputArbiter::new();
        assert_eq!(arbiter.observe(esc1, true), Decision::Interrupt);
        assert_eq!(arbiter.observe(esc2, true), Decision::KillAll);
        assert!(arbiter.kill.stopped());
    }

    #[test]
    fn raw_input_event_bytes_decode_accurately() {
        let mut raw = vec![0u8; RAW_EVENT_SIZE];
        let tv_len = std::mem::size_of::<usize>() * 2;
        raw[tv_len..tv_len + 2].copy_from_slice(&EV_KEY.to_ne_bytes());
        raw[tv_len + 2..tv_len + 4].copy_from_slice(&KEY_ESC.to_ne_bytes());
        raw[tv_len + 4..tv_len + 8].copy_from_slice(&1i32.to_ne_bytes());
        assert_eq!(parse_raw_input_event(&raw), Some((EV_KEY, KEY_ESC, 1)));
        assert_eq!(parse_raw_input_event(&raw[..RAW_EVENT_SIZE - 1]), None);
    }
}
