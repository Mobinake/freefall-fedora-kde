//! EIS (`libei`) backend for Wayland drive-mode input, plus hybrid
//! clipboard-paste helpers for Spanish/Unicode text and XKB keymap parsing.
//!
//! Pure helpers (`should_use_clipboard_paste`, `paste_shortcut`, `XkbKeymap`,
//! and the clipboard-paste state machine) compile and are tested on every OS.
//! The live `reis` socket sender lives behind `#[cfg(all(target_os = "linux", feature = "eis"))]`.

use std::collections::HashMap;
use std::io::Write;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Return `true` when `text` should be injected via Wayland clipboard paste
/// rather than per-character keysyms: multi-character strings or any non-ASCII
/// character (`> 0x7e`, such as `áéíóúüñ¿¡€—`).
pub fn should_use_clipboard_paste(text: &str) -> bool {
    if text.is_empty() {
        return false;
    }
    text.chars().count() >= 2 || text.chars().any(|c| (c as u32) > 0x7e)
}

/// Return the paste shortcut chord for the currently focused surface:
/// `"ctrl+shift+v"` when a terminal is focused, otherwise `"ctrl+v"`.
pub fn paste_shortcut(is_terminal: bool) -> &'static str {
    if is_terminal { "ctrl+shift+v" } else { "ctrl+v" }
}

/// Return the ordered key names for [`paste_shortcut`].
pub fn paste_keys(is_terminal: bool) -> &'static [&'static str] {
    if is_terminal {
        &["ctrl", "shift", "v"]
    } else {
        &["ctrl", "v"]
    }
}

/// Return `true` when an AT-SPI focused element role represents a terminal.
pub fn is_terminal_role(role: Option<&str>) -> bool {
    role == Some("terminal")
}

/// Delay between sending the paste chord and restoring the previous clipboard.
pub const CLIPBOARD_RESTORE_DELAY: Duration = Duration::from_millis(80);
const CLIPBOARD_CMD_TIMEOUT: Duration = Duration::from_millis(500);
const MAX_RESTORE_CLIPBOARD_BYTES: usize = 1024 * 1024;

/// Seam for clipboard operations during hybrid paste (real `wl-copy`/`wl-paste`
/// or a mock in unit tests). Never logs clipboard or typed text.
pub trait ClipboardBackend {
    fn save_plain_text(&mut self) -> Option<String>;
    fn set_plain_text(&mut self, text: &str) -> Result<(), String>;
}

/// Wayland `wl-clipboard` (`wl-paste` / `wl-copy`) implementation.
pub struct WlClipboard;

fn wait_child_with_timeout(mut child: std::process::Child, timeout: Duration) -> Result<std::process::Output, String> {
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return child.wait_with_output().map_err(|e| format!("clipboard wait: {e}")),
            Ok(None) => {
                if start.elapsed() >= timeout {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err("clipboard helper timed out".into());
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => return Err(format!("clipboard poll: {e}")),
        }
    }
}

fn wl_paste_has_plain_text() -> bool {
    let Ok(child) = Command::new("wl-paste")
        .arg("--list-types")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    else {
        return false;
    };
    let Ok(out) = wait_child_with_timeout(child, CLIPBOARD_CMD_TIMEOUT) else {
        return false;
    };
    if !out.status.success() {
        return false;
    }
    let types = String::from_utf8_lossy(&out.stdout);
    types.lines().any(|line| {
        let mime = line.trim();
        mime == "text/plain" || mime.starts_with("text/plain;")
    })
}

impl ClipboardBackend for WlClipboard {
    fn save_plain_text(&mut self) -> Option<String> {
        if !wl_paste_has_plain_text() {
            return None;
        }
        let child = Command::new("wl-paste")
            .arg("--no-newline")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let out = wait_child_with_timeout(child, CLIPBOARD_CMD_TIMEOUT).ok()?;
        if !out.status.success() || out.stdout.len() > MAX_RESTORE_CLIPBOARD_BYTES {
            return None;
        }
        String::from_utf8(out.stdout).ok()
    }

    fn set_plain_text(&mut self, text: &str) -> Result<(), String> {
        // why: pass text over stdin rather than argv so process listings never
        // expose typed text and leading '-' cannot be parsed as a flag.
        let mut child = Command::new("wl-copy")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("wl-copy unavailable: {e}"))?;
        if let Some(mut stdin) = child.stdin.take() {
            stdin
                .write_all(text.as_bytes())
                .map_err(|e| format!("wl-copy stdin write failed: {e}"))?;
        }
        let out = wait_child_with_timeout(child, CLIPBOARD_CMD_TIMEOUT)?;
        if out.status.success() {
            Ok(())
        } else {
            Err(format!("wl-copy exited with status {}", out.status))
        }
    }
}

/// Execute hybrid clipboard paste with save/restore around `send_chord`.
pub fn paste_with_clipboard<C, F>(
    clipboard: &mut C,
    text: &str,
    is_terminal: bool,
    restore_delay: Duration,
    mut send_chord: F,
) -> Result<(), String>
where
    C: ClipboardBackend,
    F: FnMut(&[&str]) -> Result<(), String>,
{
    let previous = clipboard.save_plain_text();
    clipboard.set_plain_text(text)?;
    let chord_res = send_chord(paste_keys(is_terminal));
    if !restore_delay.is_zero() {
        std::thread::sleep(restore_delay);
    }
    if let Some(prev) = previous {
        let _ = clipboard.set_plain_text(&prev);
    }
    chord_res
}

/// Result of resolving an X keysym to an evdev keycode (`linux/input-event-codes.h`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EvdevKey {
    pub code: u32,
    pub shift: bool,
}

/// Parsed XKB keymap (`xkb_keycodes` + `xkb_symbols`) plus static evdev fallback.
#[derive(Debug, Clone, Default)]
pub struct XkbKeymap {
    by_keysym: HashMap<u32, EvdevKey>,
}

impl XkbKeymap {
    /// Parse an XKB text v1 keymap (as delivered by `ei_keyboard.keymap`).
    pub fn parse(text: &str) -> Self {
        let mut keycodes: HashMap<String, u32> = HashMap::new();
        let mut aliases: Vec<(String, String)> = Vec::new();
        let mut by_keysym: HashMap<u32, EvdevKey> = HashMap::new();

        enum Section {
            None,
            Keycodes,
            Symbols,
        }
        let mut section = Section::None;

        for raw_line in text.lines() {
            let line = raw_line.split("//").next().unwrap_or("").trim();
            if line.is_empty() {
                continue;
            }
            if line.starts_with("xkb_keycodes") {
                section = Section::Keycodes;
                continue;
            }
            if line.starts_with("xkb_symbols") {
                section = Section::Symbols;
                continue;
            }
            if line.starts_with("xkb_") {
                section = Section::None;
                continue;
            }
            match section {
                Section::Keycodes => {
                    if let Some(rest) = line.strip_prefix("alias ") {
                        if let Some((a, b)) = rest.trim_end_matches(';').split_once('=') {
                            let a = a.trim().to_string();
                            let b = b.trim().to_string();
                            aliases.push((a, b));
                        }
                    } else if line.starts_with('<')
                        && let Some((name, val)) = line.trim_end_matches(';').split_once('=')
                        && let Ok(x11_code) = val.trim().parse::<u32>()
                        && x11_code >= 8
                    {
                        keycodes.insert(name.trim().to_string(), x11_code - 8);
                    }
                }
                Section::Symbols => {
                    for (a, target) in aliases.drain(..) {
                        if let Some(&code) = keycodes.get(&target) {
                            keycodes.entry(a).or_insert(code);
                        }
                    }
                    if let Some(rest) = line.strip_prefix("key ")
                        && let Some((name_part, body)) = rest.split_once('{')
                    {
                        let key_name = name_part.trim();
                        let Some(&evdev) = keycodes.get(key_name) else {
                            continue;
                        };
                        if let Some(syms) = extract_first_symbol_group(body) {
                            for (level, sym_name) in syms.into_iter().take(2).enumerate() {
                                if let Some(ks) = xkb_symbol_name_to_keysym(sym_name) {
                                    by_keysym.entry(ks).or_insert(EvdevKey {
                                        code: evdev,
                                        shift: level == 1,
                                    });
                                }
                            }
                        }
                    }
                }
                Section::None => {}
            }
        }

        XkbKeymap { by_keysym }
    }

    pub fn lookup(&self, keysym: u32) -> Option<EvdevKey> {
        self.by_keysym
            .get(&keysym)
            .copied()
            .or_else(|| fallback_keysym_to_evdev(keysym))
    }

    pub fn shift_code(&self) -> u32 {
        self.lookup(0xffe1).map_or(42, |k| k.code)
    }
}

fn extract_first_symbol_group(body: &str) -> Option<Vec<&str>> {
    let start = body.find('[')?;
    let rest = &body[start + 1..];
    let end = rest.find(']')?;
    let list = &rest[..end];
    Some(list.split(',').map(str::trim).filter(|s| !s.is_empty()).collect())
}

fn xkb_symbol_name_to_keysym(name: &str) -> Option<u32> {
    if let Some(hex) = name.strip_prefix('U').filter(|h| !h.is_empty())
        && let Ok(cp) = u32::from_str_radix(hex, 16)
    {
        return if (0x20..=0x7e).contains(&cp) || (0xa0..=0xff).contains(&cp) {
            Some(cp)
        } else {
            Some(0x0100_0000 + cp)
        };
    }
    if let Some(hex) = name.strip_prefix("0x")
        && let Ok(ks) = u32::from_str_radix(hex, 16)
    {
        return Some(ks);
    }
    let mut chars = name.chars();
    if let (Some(c), None) = (chars.next(), chars.next()) {
        return crate::keysyms::char_keysym(c);
    }
    match name {
        "BackSpace" => Some(0xff08),
        "Tab" => Some(0xff09),
        "Return" | "KP_Enter" => Some(0xff0d),
        "Escape" => Some(0xff1b),
        "Delete" => Some(0xffff),
        "Home" => Some(0xff50),
        "Left" => Some(0xff51),
        "Up" => Some(0xff52),
        "Right" => Some(0xff53),
        "Down" => Some(0xff54),
        "Prior" | "Page_Up" => Some(0xff55),
        "Next" | "Page_Down" => Some(0xff56),
        "End" => Some(0xff57),
        "Insert" => Some(0xff63),
        "space" => Some(0x0020),
        "Caps_Lock" => Some(0xffe5),
        "Shift_L" => Some(0xffe1),
        "Shift_R" => Some(0xffe2),
        "Control_L" => Some(0xffe3),
        "Control_R" => Some(0xffe4),
        "Alt_L" => Some(0xffe9),
        "Alt_R" | "ISO_Level3_Shift" => Some(0xffea),
        "Super_L" => Some(0xffeb),
        "Super_R" => Some(0xffec),
        "F1" => Some(0xffbe),
        "F2" => Some(0xffbf),
        "F3" => Some(0xffc0),
        "F4" => Some(0xffc1),
        "F5" => Some(0xffc2),
        "F6" => Some(0xffc3),
        "F7" => Some(0xffc4),
        "F8" => Some(0xffc5),
        "F9" => Some(0xffc6),
        "F10" => Some(0xffc7),
        "F11" => Some(0xffc8),
        "F12" => Some(0xffc9),
        "exclam" => Some(b'!' as u32),
        "quotedbl" => Some(b'"' as u32),
        "numbersign" => Some(b'#' as u32),
        "dollar" => Some(b'$' as u32),
        "percent" => Some(b'%' as u32),
        "ampersand" => Some(b'&' as u32),
        "apostrophe" | "quoteright" => Some(b'\'' as u32),
        "parenleft" => Some(b'(' as u32),
        "parenright" => Some(b')' as u32),
        "asterisk" => Some(b'*' as u32),
        "plus" => Some(b'+' as u32),
        "comma" => Some(b',' as u32),
        "minus" => Some(b'-' as u32),
        "period" => Some(b'.' as u32),
        "slash" => Some(b'/' as u32),
        "colon" => Some(b':' as u32),
        "semicolon" => Some(b';' as u32),
        "less" => Some(b'<' as u32),
        "equal" => Some(b'=' as u32),
        "greater" => Some(b'>' as u32),
        "question" => Some(b'?' as u32),
        "at" => Some(b'@' as u32),
        "bracketleft" => Some(b'[' as u32),
        "backslash" => Some(b'\\' as u32),
        "bracketright" => Some(b']' as u32),
        "asciicircum" => Some(b'^' as u32),
        "underscore" => Some(b'_' as u32),
        "grave" | "quoteleft" => Some(b'`' as u32),
        "braceleft" => Some(b'{' as u32),
        "bar" => Some(b'|' as u32),
        "braceright" => Some(b'}' as u32),
        "asciitilde" => Some(b'~' as u32),
        "ntilde" => Some(0x00f1),
        "Ntilde" => Some(0x00d1),
        "exclamdown" => Some(0x00a1),
        "questiondown" => Some(0x00bf),
        "EuroSign" => Some(0x0100_20ac),
        _ => None,
    }
}

/// Static US-QWERTY + named keysym -> evdev keycode fallback.
pub fn fallback_keysym_to_evdev(keysym: u32) -> Option<EvdevKey> {
    let k = |code: u32, shift: bool| Some(EvdevKey { code, shift });
    match keysym {
        0xff08 => k(14, false),      // BackSpace
        0xff09 => k(15, false),      // Tab
        0xff0d => k(28, false),      // Return
        0xff1b => k(1, false),       // Escape
        0xffff => k(111, false),     // Delete
        0xff50 => k(102, false),     // Home
        0xff51 => k(105, false),     // Left
        0xff52 => k(103, false),     // Up
        0xff53 => k(106, false),     // Right
        0xff54 => k(108, false),     // Down
        0xff55 => k(104, false),     // Page_Up
        0xff56 => k(109, false),     // Page_Down
        0xff57 => k(107, false),     // End
        0xff63 => k(110, false),     // Insert
        0x0020 => k(57, false),      // space
        0xffe5 => k(58, false),      // Caps_Lock
        0xffe1 => k(42, false),      // Shift_L
        0xffe2 => k(54, false),      // Shift_R
        0xffe3 => k(29, false),      // Control_L
        0xffe4 => k(97, false),      // Control_R
        0xffe9 => k(56, false),      // Alt_L
        0xffea => k(100, false),     // Alt_R
        0xffeb => k(125, false),     // Super_L
        0xffec => k(126, false),     // Super_R
        0xffbe => k(59, false),      // F1
        0xffbf => k(60, false),      // F2
        0xffc0 => k(61, false),      // F3
        0xffc1 => k(62, false),      // F4
        0xffc2 => k(63, false),      // F5
        0xffc3 => k(64, false),      // F6
        0xffc4 => k(65, false),      // F7
        0xffc5 => k(66, false),      // F8
        0xffc6 => k(67, false),      // F9
        0xffc7 => k(68, false),      // F10
        0xffc8 => k(87, false),      // F11
        0xffc9 => k(88, false),      // F12
        0x1008ff12 => k(113, false), // Mute
        0x1008ff11 => k(114, false), // VolumeDown
        0x1008ff13 => k(115, false), // VolumeUp
        _ => {
            let Ok(b) = u8::try_from(keysym) else {
                return None;
            };
            match b {
                b'a'..=b'z' => letter_evdev(b, false),
                b'A'..=b'Z' => letter_evdev(b.to_ascii_lowercase(), true),
                b'1' => k(2, false),
                b'!' => k(2, true),
                b'2' => k(3, false),
                b'@' => k(3, true),
                b'3' => k(4, false),
                b'#' => k(4, true),
                b'4' => k(5, false),
                b'$' => k(5, true),
                b'5' => k(6, false),
                b'%' => k(6, true),
                b'6' => k(7, false),
                b'^' => k(7, true),
                b'7' => k(8, false),
                b'&' => k(8, true),
                b'8' => k(9, false),
                b'*' => k(9, true),
                b'9' => k(10, false),
                b'(' => k(10, true),
                b'0' => k(11, false),
                b')' => k(11, true),
                b'-' => k(12, false),
                b'_' => k(12, true),
                b'=' => k(13, false),
                b'+' => k(13, true),
                b'[' => k(26, false),
                b'{' => k(26, true),
                b']' => k(27, false),
                b'}' => k(27, true),
                b';' => k(39, false),
                b':' => k(39, true),
                b'\'' => k(40, false),
                b'"' => k(40, true),
                b'`' => k(41, false),
                b'~' => k(41, true),
                b'\\' => k(43, false),
                b'|' => k(43, true),
                b',' => k(51, false),
                b'<' => k(51, true),
                b'.' => k(52, false),
                b'>' => k(52, true),
                b'/' => k(53, false),
                b'?' => k(53, true),
                _ => None,
            }
        }
    }
}

fn letter_evdev(c: u8, shift: bool) -> Option<EvdevKey> {
    let code = match c {
        b'q' => 16,
        b'w' => 17,
        b'e' => 18,
        b'r' => 19,
        b't' => 20,
        b'y' => 21,
        b'u' => 22,
        b'i' => 23,
        b'o' => 24,
        b'p' => 25,
        b'a' => 30,
        b's' => 31,
        b'd' => 32,
        b'f' => 33,
        b'g' => 34,
        b'h' => 35,
        b'j' => 36,
        b'k' => 37,
        b'l' => 38,
        b'z' => 44,
        b'x' => 45,
        b'c' => 46,
        b'v' => 47,
        b'b' => 48,
        b'n' => 49,
        b'm' => 50,
        _ => return None,
    };
    Some(EvdevKey { code, shift })
}

#[cfg(all(target_os = "linux", feature = "eis"))]
pub mod backend {
    use std::collections::{HashMap, HashSet};
    use std::io::{ErrorKind, Read, Seek};
    use std::os::unix::io::OwnedFd;
    use std::os::unix::net::UnixStream;
    use std::sync::OnceLock;
    use std::time::{Duration, Instant};

    use freefall_client_core::lines::Button;
    use reis::ei;
    use reis::event::{Connection, Device, DeviceCapability, EiEvent, EiEventConverter};
    use reis::handshake::EiHandshaker;

    use super::XkbKeymap;
    use crate::keysyms;

    const SETUP_TIMEOUT: Duration = Duration::from_secs(2);

    fn read_keymap_fd(fd: OwnedFd, size: u32) -> Option<XkbKeymap> {
        let mut file = std::fs::File::from(fd);
        let _ = file.seek(std::io::SeekFrom::Start(0));
        let mut buf = Vec::with_capacity(size.min(1024 * 1024) as usize);
        file.take(u64::from(size)).read_to_end(&mut buf).ok()?;
        let text = String::from_utf8_lossy(&buf);
        Some(XkbKeymap::parse(&text))
    }

    fn now_micros() -> u64 {
        static START: OnceLock<Instant> = OnceLock::new();
        let start = START.get_or_init(Instant::now);
        start.elapsed().as_micros() as u64
    }

    pub struct EisSender {
        context: ei::Context,
        converter: EiEventConverter,
        connection: Connection,
        pointer_abs: Option<(Device, ei::PointerAbsolute)>,
        button: Option<(Device, ei::Button)>,
        scroll: Option<(Device, ei::Scroll)>,
        keyboard: Option<(Device, ei::Keyboard)>,
        text_iface: Option<(Device, ei::Text)>,
        keymap: XkbKeymap,
        resumed: HashSet<Device>,
        emulating: HashSet<Device>,
        sequence: u32,
        disconnected: bool,
        held_shift_for_keysym: HashMap<u32, u32>,
    }

    impl EisSender {
        pub fn from_fd(fd: OwnedFd) -> Result<Self, String> {
            let stream = UnixStream::from(fd);
            let context = ei::Context::new(stream).map_err(|e| format!("eis context: {e}"))?;
            let deadline = Instant::now() + SETUP_TIMEOUT;

            let mut handshaker = EiHandshaker::new("freefall-linux", ei::handshake::ContextType::Sender);
            let handshake_resp = loop {
                if let Some(result) = context.pending_event() {
                    let event = match result {
                        reis::PendingRequestResult::Request(req) => req,
                        reis::PendingRequestResult::ParseError(err) => {
                            return Err(format!("eis handshake parse: {err:?}"));
                        }
                        reis::PendingRequestResult::InvalidObject(_) => continue,
                    };
                    if let Some(resp) = handshaker
                        .handle_event(event)
                        .map_err(|e| format!("eis handshake: {e}"))?
                    {
                        break resp;
                    }
                    continue;
                }
                read_until(&context, deadline)?;
            };

            let converter = EiEventConverter::new(&context, handshake_resp);
            let connection = converter.connection().clone();
            let mut sender = Self {
                context,
                converter,
                connection,
                pointer_abs: None,
                button: None,
                scroll: None,
                keyboard: None,
                text_iface: None,
                keymap: XkbKeymap::default(),
                resumed: HashSet::new(),
                emulating: HashSet::new(),
                sequence: 0,
                disconnected: false,
                held_shift_for_keysym: HashMap::new(),
            };

            // Wait for seats, bind capabilities, and collect initial devices + resume.
            let mut bound_seat = false;
            while Instant::now() < deadline {
                sender.pump_pending()?;
                if !bound_seat && sender.has_any_device() && !sender.resumed.is_empty() {
                    break;
                }
                if bound_seat && sender.has_ready_pointer_and_keyboard() {
                    break;
                }
                if sender.disconnected {
                    return Err("eis: server disconnected during setup".into());
                }
                if read_step(&sender.context)? {
                    sender.pump_pending()?;
                    if !sender.resumed.is_empty() {
                        bound_seat = true;
                        if sender.has_ready_pointer_and_keyboard() {
                            break;
                        }
                    }
                } else {
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
            sender.pump_pending()?;
            if sender.disconnected {
                return Err("eis: disconnected during initialization".into());
            }
            if !sender.has_any_device() {
                return Err("eis: no input devices advertised by server".into());
            }
            Ok(sender)
        }

        fn has_any_device(&self) -> bool {
            self.pointer_abs.is_some()
                || self.button.is_some()
                || self.scroll.is_some()
                || self.keyboard.is_some()
                || self.text_iface.is_some()
        }

        fn has_ready_pointer_and_keyboard(&self) -> bool {
            let ptr_ready = self.pointer_abs.as_ref().is_some_and(|(d, _)| self.resumed.contains(d));
            let kbd_ready = self.keyboard.as_ref().is_some_and(|(d, _)| self.resumed.contains(d));
            ptr_ready && kbd_ready
        }

        fn pump_pending(&mut self) -> Result<(), String> {
            while let Some(result) = self.context.pending_event() {
                let req = match result {
                    reis::PendingRequestResult::Request(req) => req,
                    reis::PendingRequestResult::ParseError(err) => {
                        return Err(format!("eis parse error: {err:?}"));
                    }
                    reis::PendingRequestResult::InvalidObject(_) => continue,
                };
                self.converter
                    .handle_event(req)
                    .map_err(|e| format!("eis event error: {e}"))?;
            }
            while let Some(ev) = self.converter.next_event() {
                match ev {
                    EiEvent::Disconnected(_) => self.disconnected = true,
                    EiEvent::SeatAdded(added) => {
                        added.seat.bind_capabilities(
                            DeviceCapability::PointerAbsolute
                                | DeviceCapability::Button
                                | DeviceCapability::Scroll
                                | DeviceCapability::Keyboard
                                | DeviceCapability::Text,
                        );
                        let _ = self.context.flush();
                    }
                    EiEvent::DeviceAdded(added) => {
                        let dev = added.device;
                        if let Some(p) = dev.interface::<ei::PointerAbsolute>() {
                            self.pointer_abs = Some((dev.clone(), p));
                        }
                        if let Some(b) = dev.interface::<ei::Button>() {
                            self.button = Some((dev.clone(), b));
                        }
                        if let Some(s) = dev.interface::<ei::Scroll>() {
                            self.scroll = Some((dev.clone(), s));
                        }
                        if let Some(k) = dev.interface::<ei::Keyboard>() {
                            if let Some(km) = dev.keymap()
                                && km.type_ == ei::keyboard::KeymapType::Xkb
                                && let Ok(dup_fd) = km.fd.try_clone()
                                && let Some(parsed) = read_keymap_fd(dup_fd, km.size)
                            {
                                self.keymap = parsed;
                            }
                            self.keyboard = Some((dev.clone(), k));
                        }
                        if let Some(t) = dev.interface::<ei::Text>() {
                            self.text_iface = Some((dev, t));
                        }
                    }
                    EiEvent::DeviceResumed(res) => {
                        self.resumed.insert(res.device);
                    }
                    EiEvent::DevicePaused(paused) => {
                        self.resumed.remove(&paused.device);
                        self.emulating.remove(&paused.device);
                    }
                    EiEvent::DeviceRemoved(rem) => {
                        self.resumed.remove(&rem.device);
                        self.emulating.remove(&rem.device);
                    }
                    _ => {}
                }
            }
            Ok(())
        }

        fn sync_events(&mut self) -> Result<(), String> {
            // Non-blocking read of any queued server events (Ping, Paused, Resumed, Disconnected).
            let _ = self.context.read();
            self.pump_pending()?;
            if self.disconnected {
                return Err("eis: session disconnected".into());
            }
            Ok(())
        }

        fn ensure_emulating(&mut self, dev: &Device) -> Result<u32, String> {
            let serial = self.connection.serial();
            if !self.resumed.contains(dev) {
                return Err("eis: device is paused or not yet resumed".into());
            }
            if !self.emulating.contains(dev) {
                self.sequence = self.sequence.wrapping_add(1);
                dev.device().start_emulating(self.sequence, serial);
                self.emulating.insert(dev.clone());
            }
            Ok(serial)
        }

        fn commit_frame(&self, dev: &Device, serial: u32) -> Result<(), String> {
            dev.device().frame(serial, now_micros());
            self.context.flush().map_err(|e| format!("eis flush: {e}"))
        }

        /// Resolve absolute coordinates against the pointer device's advertised
        /// regions so both global-coordinate and stream-relative EIS servers work.
        fn map_coords(&self, dev: &Device, global_x: f64, global_y: f64, origin: [f64; 2]) -> (f32, f32) {
            let regions = dev.regions();
            if !regions.is_empty() {
                let in_global = regions.iter().any(|r| {
                    let rx = f64::from(r.x);
                    let ry = f64::from(r.y);
                    let rw = f64::from(r.width);
                    let rh = f64::from(r.height);
                    global_x >= rx && global_x <= rx + rw && global_y >= ry && global_y <= ry + rh
                });
                if in_global {
                    return (global_x as f32, global_y as f32);
                }
            }
            ((global_x - origin[0]) as f32, (global_y - origin[1]) as f32)
        }

        pub fn motion_absolute(&mut self, global_x: f64, global_y: f64, origin: [f64; 2]) -> Result<(), String> {
            self.sync_events()?;
            let (dev, ptr) = self
                .pointer_abs
                .as_ref()
                .ok_or("eis: no PointerAbsolute device")?
                .clone();
            let serial = self.ensure_emulating(&dev)?;
            let (x, y) = self.map_coords(&dev, global_x, global_y, origin);
            ptr.motion_absolute(x, y);
            self.commit_frame(&dev, serial)
        }

        pub fn button(&mut self, button: Button, press: bool) -> Result<(), String> {
            self.sync_events()?;
            let (dev, btn) = self.button.as_ref().ok_or("eis: no Button device")?.clone();
            let serial = self.ensure_emulating(&dev)?;
            let state = if press {
                ei::button::ButtonState::Press
            } else {
                ei::button::ButtonState::Released
            };
            btn.button(keysyms::evdev_button(button) as u32, state);
            self.commit_frame(&dev, serial)
        }

        pub fn scroll_discrete(&mut self, x_button: u8, count: u32) -> Result<(), String> {
            self.sync_events()?;
            let (dev, scr) = self.scroll.as_ref().ok_or("eis: no Scroll device")?.clone();
            let serial = self.ensure_emulating(&dev)?;
            // libei scroll_discrete uses 120 units per wheel detent.
            let units = (count as i32).saturating_mul(120);
            let (dx, dy) = match x_button {
                4 => (0, -units),
                5 => (0, units),
                6 => (-units, 0),
                7 => (units, 0),
                _ => (0, 0),
            };
            scr.scroll_discrete(dx, dy);
            self.commit_frame(&dev, serial)
        }

        pub fn key(&mut self, keysym: u32, press: bool) -> Result<(), String> {
            self.sync_events()?;
            let state = if press {
                ei::keyboard::KeyState::Press
            } else {
                ei::keyboard::KeyState::Released
            };
            if let Some((dev, kbd)) = self.keyboard.clone()
                && let Some(ev) = self.keymap.lookup(keysym)
            {
                let serial = self.ensure_emulating(&dev)?;
                let shift_code = self.keymap.shift_code();
                if press {
                    if ev.shift {
                        kbd.key(shift_code, ei::keyboard::KeyState::Press);
                        self.held_shift_for_keysym.insert(keysym, shift_code);
                    }
                    kbd.key(ev.code, state);
                } else {
                    kbd.key(ev.code, state);
                    if let Some(sc) = self.held_shift_for_keysym.remove(&keysym) {
                        kbd.key(sc, ei::keyboard::KeyState::Released);
                    }
                }
                return self.commit_frame(&dev, serial);
            }
            if let Some((dev, txt)) = self.text_iface.clone() {
                let serial = self.ensure_emulating(&dev)?;
                txt.keysym(keysym, state);
                return self.commit_frame(&dev, serial);
            }
            Err(format!("eis: unmapped keysym 0x{keysym:x}"))
        }
    }

    impl Drop for EisSender {
        fn drop(&mut self) {
            let serial = self.connection.serial();
            for dev in self.emulating.drain() {
                dev.device().stop_emulating(serial);
            }
            let _ = self.context.flush();
        }
    }

    fn read_step(ctx: &ei::Context) -> Result<bool, String> {
        match ctx.read() {
            Ok(n) => Ok(n > 0),
            Err(err) if matches!(err.kind(), ErrorKind::WouldBlock | ErrorKind::Interrupted) => Ok(false),
            Err(err) => Err(format!("eis read: {err}")),
        }
    }

    fn read_until(ctx: &ei::Context, deadline: Instant) -> Result<(), String> {
        loop {
            if read_step(ctx)? {
                return Ok(());
            }
            if Instant::now() >= deadline {
                return Err("eis handshake timed out".into());
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clipboard_paste_heuristic_and_terminal_shortcut() {
        assert!(!should_use_clipboard_paste(""));
        assert!(!should_use_clipboard_paste("a"));
        assert!(!should_use_clipboard_paste("Z"));
        assert!(should_use_clipboard_paste("ab"));
        assert!(should_use_clipboard_paste("é"));
        assert!(should_use_clipboard_paste("ñ"));
        assert!(should_use_clipboard_paste("€"));
        assert!(should_use_clipboard_paste("¡Hola! ¿Cómo estás?"));

        assert_eq!(paste_shortcut(false), "ctrl+v");
        assert_eq!(paste_shortcut(true), "ctrl+shift+v");
        assert_eq!(paste_keys(false), &["ctrl", "v"]);
        assert_eq!(paste_keys(true), &["ctrl", "shift", "v"]);
        assert!(is_terminal_role(Some("terminal")));
        assert!(!is_terminal_role(Some("field")));
        assert!(!is_terminal_role(None));
    }

    struct FakeClipboard {
        saved: Option<String>,
        writes: Vec<String>,
        fail_set: bool,
    }

    impl ClipboardBackend for FakeClipboard {
        fn save_plain_text(&mut self) -> Option<String> {
            self.saved.clone()
        }
        fn set_plain_text(&mut self, text: &str) -> Result<(), String> {
            if self.fail_set {
                return Err("wl-copy missing".into());
            }
            self.writes.push(text.to_string());
            Ok(())
        }
    }

    #[test]
    fn hybrid_paste_saves_pastes_and_restores_without_leaking_on_failure() {
        let mut cb = FakeClipboard {
            saved: Some("previous clip".into()),
            writes: Vec::new(),
            fail_set: false,
        };
        let mut chords = Vec::new();
        paste_with_clipboard(&mut cb, "¡Hola, ñandú!", true, Duration::ZERO, |keys| {
            chords.push(keys.join("+"));
            Ok(())
        })
        .unwrap();
        assert_eq!(cb.writes, vec!["¡Hola, ñandú!", "previous clip"]);
        assert_eq!(chords, vec!["ctrl+shift+v"]);

        // Failure on wl-copy surfaces cleanly for keysym fallback.
        let mut broken = FakeClipboard {
            saved: None,
            writes: Vec::new(),
            fail_set: true,
        };
        let err = paste_with_clipboard(&mut broken, "hola", false, Duration::ZERO, |_| Ok(())).unwrap_err();
        assert!(err.contains("wl-copy"));
    }

    #[test]
    fn xkb_keymap_parses_spanish_and_control_symbols() {
        let sample = r#"
xkb_keymap {
    xkb_keycodes "evdev" {
        <ESC> = 9;
        <RTRN> = 36;
        <LCTL> = 37;
        <LFSH> = 50;
        <AB04> = 55;
        <AC10> = 47;
    };
    xkb_symbols "es" {
        key <ESC>  { [ Escape ] };
        key <RTRN> { [ Return ] };
        key <LCTL> { [ Control_L ] };
        key <LFSH> { [ Shift_L ] };
        key <AB04> { [ v, V ] };
        key <AC10> { [ ntilde, Ntilde ] };
    };
};
"#;
        let km = XkbKeymap::parse(sample);
        assert_eq!(km.lookup(0xff1b), Some(EvdevKey { code: 1, shift: false }));
        assert_eq!(km.lookup(0xff0d), Some(EvdevKey { code: 28, shift: false }));
        assert_eq!(km.lookup(0xffe3), Some(EvdevKey { code: 29, shift: false }));
        assert_eq!(km.lookup(0xffe1), Some(EvdevKey { code: 42, shift: false }));
        assert_eq!(km.lookup(b'v' as u32), Some(EvdevKey { code: 47, shift: false }));
        assert_eq!(km.lookup(b'V' as u32), Some(EvdevKey { code: 47, shift: true }));
        assert_eq!(km.lookup(0x00f1), Some(EvdevKey { code: 39, shift: false }));
        assert_eq!(km.lookup(0x00d1), Some(EvdevKey { code: 39, shift: true }));
    }
}
