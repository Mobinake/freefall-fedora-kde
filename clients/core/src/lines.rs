//! The command lines the brain sends in `computer.commands`, the same grammar
//! as the Python and Swift parsers:
//!
//! ```text
//! move X Y            click X Y [left|right|middle] [xN]    double X Y
//! drag X1 Y1 X2 Y2    scroll X Y DX DY                       type "text"
//! press KEY[+KEY]     hold KEY | release KEY                 wait MS
//! press #N            type #N "text"                         focus #N
//! open "App or folder"
//! inspect/say/done/note/task/point ...   (no input: acknowledged as noop)
//! ```
//!
//! The brain strips bullets, backticks and `click(...)` brackets, then sends
//! most lines as the model wrote them: `hotkey ctrl+t`, `click 10, 20` and
//! `type hello` arrive like that and must mean here what the brain checked.
//! That holds for key names too: `press pgdn` is `press pagedown`
//! (`KEY_ALIASES`). Element lines always arrive in the form above.
//!
//! TODO(draw): drawing on screen (box, circle, arrow, step, label, card, pen,
//! marker, erase, clear, answer; `x-draw` in protocol/freefall-protocol.v1.json
//! and docs/draw.md) is not implemented on Windows and Linux yet. These clients
//! do not send the `draw` capability, so the brain sends them only `point` and
//! Draw lines (`box`, `circle`, `ellipse`, `line`, `arrow`, `stroke`, `step`,
//! `label`, `card`, `text`, `pen`, `marker`, `erase`, `clear`, `answer`) are
//! parsed here as `Line::Draw` so the session can route them to the overlay.

use crate::backend::OsPrimitive;
use serde_json::{Map, Value, json};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Button {
    Left,
    Right,
    Middle,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Line {
    Move {
        x: i64,
        y: i64,
    },
    Click {
        x: i64,
        y: i64,
        button: Button,
        count: u32,
    },
    Double {
        x: i64,
        y: i64,
    },
    Drag {
        x1: i64,
        y1: i64,
        x2: i64,
        y2: i64,
    },
    Scroll {
        x: i64,
        y: i64,
        dx: i64,
        dy: i64,
    },
    Type {
        text: String,
    },
    Press {
        keys: Vec<String>,
    },
    Hold {
        key: String,
    },
    Release {
        key: String,
    },
    Wait {
        ms: u64,
    },
    PressElement {
        n: u32,
    },
    TypeElement {
        n: u32,
        text: String,
    },
    FocusElement {
        n: u32,
    },
    /// Open or bring forward an app, or open a folder, by name. Posts no input
    /// events, but it acts.
    Open {
        target: String,
    },
    /// Native OS primitives (`media.*`, `window.*`, `clipboard.*`).
    MediaPlay {
        player: Option<String>,
    },
    MediaPause {
        player: Option<String>,
    },
    MediaNext {
        player: Option<String>,
    },
    MediaPrevious {
        player: Option<String>,
    },
    MediaSeek {
        seconds: f64,
        player: Option<String>,
    },
    WindowList,
    WindowFocus {
        query: String,
    },
    ClipboardRead,
    ClipboardWrite {
        text: String,
    },
    /// Draw shapes, ink, labels, cards, or answers onto the client overlay.
    Draw {
        verb: String,
        raw: String,
        element_n: Option<u32>,
        args: Value,
    },
    /// say, done, note, task, inspect, point: nothing is posted.
    NoInput {
        verb: String,
    },
}

pub const MAX_TYPE_CHARS: usize = 2_000;
pub const MAX_WAIT_MS: u64 = 10_000;
pub const MAX_OPEN_CHARS: usize = 200;

impl Line {
    pub fn is_element(&self) -> bool {
        matches!(
            self,
            Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. }
        )
    }
    pub fn is_draw(&self) -> bool {
        matches!(self, Line::Draw { .. })
    }
    /// The frame-pixel point a pointer line acts on (first point for drag).
    pub fn point(&self) -> Option<(i64, i64)> {
        match *self {
            Line::Move { x, y } | Line::Click { x, y, .. } | Line::Double { x, y } | Line::Scroll { x, y, .. } => {
                Some((x, y))
            }
            Line::Drag { x1, y1, .. } => Some((x1, y1)),
            _ => None,
        }
    }
    pub fn posts_input(&self) -> bool {
        !matches!(self, Line::NoInput { .. } | Line::Wait { .. } | Line::Draw { .. })
    }
    /// Convert a native OS primitive command line to its backend enum variant.
    pub fn to_os_primitive(&self) -> Option<OsPrimitive> {
        Some(match self {
            Line::MediaPlay { player } => OsPrimitive::MediaPlay { player: player.clone() },
            Line::MediaPause { player } => OsPrimitive::MediaPause { player: player.clone() },
            Line::MediaNext { player } => OsPrimitive::MediaNext { player: player.clone() },
            Line::MediaPrevious { player } => OsPrimitive::MediaPrevious { player: player.clone() },
            Line::MediaSeek { seconds, player } => OsPrimitive::MediaSeek {
                seconds: *seconds,
                player: player.clone(),
            },
            Line::WindowList => OsPrimitive::WindowList,
            Line::WindowFocus { query } => OsPrimitive::WindowFocus { query: query.clone() },
            Line::ClipboardRead => OsPrimitive::ClipboardRead,
            Line::ClipboardWrite { text } => OsPrimitive::ClipboardWrite { text: text.clone() },
            _ => return None,
        })
    }
}

/// Arguments, separated by spaces or commas.
fn tokens(rest: &str) -> impl Iterator<Item = &str> {
    rest.split(|c: char| c.is_whitespace() || c == ',')
        .filter(|t| !t.is_empty())
}

/// A whole or decimal number in the i32 range, rounded half to even like the
/// Python and Swift parsers. No exponents.
fn int(tok: Option<&str>) -> Result<i64, String> {
    let t = tok.ok_or("missing number")?;
    let unsigned = t.strip_prefix('-').unwrap_or(t);
    let (whole, part) = unsigned.split_once('.').unwrap_or((unsigned, "0"));
    if [whole, part]
        .iter()
        .any(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()))
    {
        return Err("not a number".into());
    }
    let v = t.parse::<f64>().map_err(|_| "not a number")?;
    if !(i32::MIN as f64..=i32::MAX as f64).contains(&v) {
        return Err("number out of range".into());
    }
    Ok(v.round_ties_even() as i64)
}

/// `#N` and what follows it.
fn element_id(rest: &str) -> Result<(u32, &str), String> {
    let digits = rest.strip_prefix('#').ok_or("missing #N")?;
    let end = digits.find(|c: char| !c.is_ascii_digit()).unwrap_or(digits.len());
    let (n, tail) = digits.split_at(end);
    match n.parse::<u32>() {
        Ok(n) if (1..=100_000).contains(&n) && !tail.starts_with(is_word) => Ok((n, tail.trim())),
        _ => Err("bad element id".into()),
    }
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn is_quoted(s: &str) -> bool {
    s.len() >= 2 && s.starts_with(['"', '\'']) && s.chars().next() == s.chars().last()
}

/// The text of a line: quoted (`"` or `'`, with `\\ \" \' \n \t` escapes) or as
/// written. An unknown escape stays as it is, so the client types exactly the
/// text the brain checked.
fn unquote(s: &str) -> Result<String, String> {
    let s = s.trim();
    let Some(quote) = s.chars().next().filter(|c| matches!(c, '"' | '\'')) else {
        return Ok(s.into());
    };
    let mut escaped = false;
    let closed = s[1..].chars().any(|c| {
        let end = !escaped && c == quote;
        escaped = !escaped && c == '\\';
        end
    });
    if !closed {
        return Err("unterminated string".into());
    }
    if !is_quoted(s) {
        return Ok(s.into());
    }
    let mut out = String::new();
    let mut chars = s[1..s.len() - 1].chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next() {
            Some('n') => out.push('\n'),
            Some('t') => out.push('\t'),
            Some(c @ ('"' | '\'' | '\\')) => out.push(c),
            Some(c) => out.extend(['\\', c]),
            None => out.push('\\'),
        }
    }
    Ok(out)
}

fn typed(text: String) -> Result<String, String> {
    match text.chars().count() {
        0 => Err("type needs text".into()),
        n if n > MAX_TYPE_CHARS => Err("text too long".into()),
        _ => Ok(text),
    }
}

/// Other names the brain accepts for a key and sends on unchanged, each with
/// the name the input backends know it by (`ALIASES` in
/// src/freefall/act/keys.py and in the Rust brain's
/// clients/brain/lines/src/keys.rs; tests/test_rust_key_aliases.py and the
/// `key_aliases_match_the_brain` test below fail when the tables differ). One
/// name per key from here on: the backends resolve it, and `client.state`
/// reports a held key under the name the brain's gate reads. A name not
/// listed here is passed on as written, and a backend that does not know it
/// refuses it. `backspace` stays a key of its own (the brain's name for it is
/// "delete", the macOS one). On Windows the word `delete` is the forward
/// Delete key, as in the brain (public issue #63); aligning the clients' key
/// maps with that is left to public PR #280. So no name here maps to
/// `delete`: `bksp` stays Backspace when `delete` changes.
const KEY_ALIASES: &[(&str, &str)] = &[
    ("command", "cmd"),
    ("meta", "cmd"),
    ("super", "cmd"),
    ("win", "cmd"),
    ("⌘", "cmd"),
    ("rightwin", "rightcmd"),
    ("rightalt", "rightoption"),
    ("rightctrl", "rightcontrol"),
    ("alt", "option"),
    ("opt", "option"),
    ("⌥", "option"),
    ("ctrl", "control"),
    ("ctl", "control"),
    ("⌃", "control"),
    ("⇧", "shift"),
    ("enter", "return"),
    ("ret", "return"),
    ("↩", "return"),
    ("esc", "escape"),
    ("bksp", "backspace"),
    ("del", "forwarddelete"),
    ("pgup", "pageup"),
    ("pgdn", "pagedown"),
    ("page_up", "pageup"),
    ("page_down", "pagedown"),
    ("arrowleft", "left"),
    ("arrowright", "right"),
    ("arrowup", "up"),
    ("arrowdown", "down"),
    ("spacebar", "space"),
    ("minus", "-"),
    ("equal", "="),
    ("equals", "="),
    ("comma", ","),
    ("period", "."),
    ("slash", "/"),
    ("backslash", "\\"),
    ("semicolon", ";"),
    ("quote", "'"),
    ("backtick", "`"),
    ("grave", "`"),
    ("plus", "+"),
];

/// A key as the model wrote it, by the name the input backends know.
/// Lowercased the way the brain's `str.lower()` does it, so the Kelvin sign
/// (U+212A) is the key `k` here too and never a character typed as text.
fn key_name(key: &str) -> String {
    let key = key.to_lowercase();
    match KEY_ALIASES.iter().find(|(alias, _)| *alias == key) {
        Some((_, name)) => (*name).into(),
        None => key,
    }
}

/// `cmd+shift+t`, `ctrl + t`, `cmd++` (cmd and "+").
fn combo(rest: &str) -> Result<Vec<String>, String> {
    if !rest.contains('+') {
        return Ok(vec![key_name(tokens(rest).next().ok_or("missing key")?)]);
    }
    let text = rest.split_whitespace().collect::<String>();
    let mut keys: Vec<String> = text.split('+').map(key_name).collect();
    if text.ends_with("++") {
        keys.truncate(keys.len() - 2);
        keys.push("+".into());
    }
    if keys.iter().any(String::is_empty) {
        return Err("empty key in combo".into());
    }
    Ok(keys)
}

/// Other names the brain accepts for a verb and sends on unchanged.
fn canonical(verb: &str) -> &str {
    match verb {
        "doubleclick" | "double_click" | "dblclick" => "double",
        "rightclick" | "right_click" => "click",
        "mouse_move" | "hover" => "move",
        "key" | "hotkey" | "keypress" => "press",
        "sleep" => "wait",
        "finish" => "done",
        "write" => "type",
        v => v,
    }
}

fn draw_canonical(verb: &str) -> Option<&'static str> {
    Some(match verb {
        "box" | "rect" | "rectangle" => "box",
        "highlight" => "highlight",
        "circle" => "circle",
        "ellipse" | "oval" => "ellipse",
        "line" => "line",
        "arrow" => "arrow",
        "stroke" | "polyline" => "stroke",
        "step" | "badge" => "step",
        "label" => "label",
        "card" | "callout" => "card",
        "text" => "text",
        "pen" => "pen",
        "marker" | "highlighter" => "marker",
        "erase" | "eraser" => "erase",
        "clear" => "clear",
        "answer" => "answer",
        _ => return None,
    })
}

const DRAW_COLORS: &[&str] = &[
    "red", "orange", "yellow", "green", "mint", "teal", "cyan", "blue", "indigo", "purple", "pink", "brown", "gray",
    "white", "black",
];

fn draw_tokens(rest: &str) -> Result<Vec<String>, String> {
    let chars: Vec<char> = rest.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        while i < chars.len() && (chars[i].is_whitespace() || chars[i] == ',') {
            i += 1;
        }
        if i >= chars.len() {
            break;
        }
        let start = i;
        let q = chars[i];
        if q == '"' || q == '\'' {
            i += 1;
            let mut closed = false;
            while i < chars.len() {
                if chars[i] == q {
                    i += 1;
                    closed = true;
                    break;
                }
                if chars[i] == '\\' {
                    if i + 1 >= chars.len() {
                        return Err("unterminated quoted string".into());
                    }
                    i += 2;
                } else {
                    i += 1;
                }
            }
            if !closed {
                return Err("unterminated quoted string".into());
            }
        } else {
            while i < chars.len() && !(chars[i].is_whitespace() || matches!(chars[i], ',' | '"' | '\'')) {
                i += 1;
            }
        }
        out.push(chars[start..i].iter().collect());
    }
    Ok(out)
}

fn valid_draw_id(name: &str) -> bool {
    (1..=24).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn valid_hex_color(c: &str) -> Result<bool, String> {
    let Some(hex) = c.strip_prefix('#') else {
        return Ok(false);
    };
    if !matches!(hex.len(), 6 | 8) || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Ok(false);
    }
    if hex.len() == 8 && u8::from_str_radix(&hex[6..8], 16).unwrap_or(0) < 0x40 {
        return Err(format!("color {c:?} is nearly invisible"));
    }
    Ok(true)
}

fn parse_draw_options(verb: &str, opts: &[String], args: &mut Map<String, Value>) -> Result<usize, String> {
    let mut count = 0usize;
    let labeled_icons = matches!(verb, "label" | "card" | "step" | "answer");
    let has_width = matches!(
        verb,
        "line" | "arrow" | "stroke" | "pen" | "marker" | "box" | "highlight" | "circle" | "ellipse"
    );
    let paced = matches!(verb, "stroke" | "pen" | "marker");
    for o in opts {
        let (key, eq, value) = match o.split_once('=') {
            Some((k, v)) => (k.to_ascii_lowercase(), true, v),
            None => (o.to_ascii_lowercase(), false, ""),
        };
        if o.starts_with('@') || (key == "id" && eq) {
            let name = o.strip_prefix('@').unwrap_or(value);
            if !valid_draw_id(name) {
                return Err(format!("bad draw id {o:?}"));
            }
            args.insert("id".into(), json!(name));
        } else if key == "keep" && !eq {
            args.insert("keep".into(), json!(true));
        } else if key == "straight" && !eq && verb == "arrow" {
            args.insert("straight".into(), json!(true));
        } else if ((key == "color" || key == "colour") && eq) || (!eq && DRAW_COLORS.contains(&key.as_str())) {
            let c = if eq { value } else { key.as_str() };
            let lower = c.to_ascii_lowercase();
            if DRAW_COLORS.contains(&lower.as_str()) || valid_hex_color(&lower)? {
                args.insert("color".into(), json!(lower));
            } else {
                return Err(format!("unknown draw color {c:?}"));
            }
        } else if key == "icon" && eq && labeled_icons {
            if !(1..=48).contains(&value.len())
                || !value
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'.')
                || matches!(value, "apple.logo" | "applelogo")
            {
                return Err(format!("bad draw icon {value:?}"));
            }
            args.insert("icon".into(), json!(value));
        } else if key == "width" && eq && has_width {
            let w = int(Some(value))?;
            if !(1..=24).contains(&w) {
                return Err("draw width must be 1-24".into());
            }
            args.insert("width".into(), json!(w));
        } else if key == "speed" && eq && paced {
            let s = match value.to_ascii_lowercase().as_str() {
                "slow" => 300,
                "normal" => 700,
                "fast" => 1600,
                _ => {
                    let n = int(Some(value))?;
                    if !(50..=4000).contains(&n) {
                        return Err("draw speed must be 50-4000".into());
                    }
                    n
                }
            };
            args.insert("speed".into(), json!(s));
        } else {
            return Err(format!("unknown {verb} option {o:?}"));
        }
        count += 1;
    }
    Ok(count)
}

fn parse_draw(verb: &str, rest: &str, raw: &str) -> Result<Line, String> {
    if verb == "clear" {
        if !rest.is_empty() {
            return Err("clear takes no arguments".into());
        }
        return Ok(Line::Draw {
            verb: "clear".into(),
            raw: raw.into(),
            element_n: None,
            args: json!({}),
        });
    }

    let mut toks = draw_tokens(rest)?;
    if verb == "answer" && !toks.is_empty() && toks[0].starts_with(':') {
        let stripped = toks[0].trim_start_matches(':').to_string();
        if stripped.is_empty() {
            toks.remove(0);
        } else {
            toks[0] = stripped;
        }
    }
    if toks.is_empty() {
        return Err(format!("{verb} missing arguments"));
    }
    if verb == "answer" {
        let first = toks[0].as_str();
        let starts = int(Some(first)).is_ok() || element_id(first).is_ok() || is_quoted(first);
        if !starts {
            let body = rest.trim_start_matches(':').trim();
            if body.is_empty() {
                return Err("answer needs text".into());
            }
            return Ok(Line::Draw {
                verb: "answer".into(),
                raw: raw.into(),
                element_n: None,
                args: json!({ "text": body }),
            });
        }
    }

    let mut args = Map::new();
    let mut i = 0usize;
    if verb == "step" {
        let k = int(toks.get(i).map(String::as_str))?;
        if !(1..=99).contains(&k) {
            return Err("step number must be 1-99".into());
        }
        args.insert("n".into(), json!(k));
        i += 1;
    }

    let mut element_n = None;
    let mut nums = Vec::new();
    if let Some(tok) = toks.get(i)
        && tok.starts_with('#')
    {
        let allows_el = matches!(
            verb,
            "box" | "highlight" | "circle" | "ellipse" | "arrow" | "step" | "label" | "card" | "answer"
        );
        if !allows_el {
            return Err(format!("{verb} takes coordinates, not #N"));
        }
        let (n, tail) = element_id(tok)?;
        if !tail.is_empty() {
            return Err("bad element id".into());
        }
        element_n = Some(n);
        args.insert("el".into(), json!(n));
        i += 1;
    } else {
        while let Some(tok) = toks.get(i) {
            let Ok(v) = int(Some(tok.as_str())) else {
                break;
            };
            nums.push(v);
            i += 1;
        }
    }

    let needs_text = matches!(verb, "label" | "card" | "text" | "answer");
    let allows_label = matches!(verb, "box" | "highlight" | "circle" | "ellipse" | "arrow" | "step");
    let mut has_text = false;
    if let Some(tok) = toks.get(i)
        && is_quoted(tok)
    {
        if !needs_text && !allows_label {
            return Err(format!("{verb} takes no text"));
        }
        let text = unquote(tok)?;
        if needs_text && text.trim().is_empty() {
            return Err(format!("{verb} needs text"));
        }
        args.insert(if needs_text { "text" } else { "label" }.into(), json!(text));
        has_text = true;
        i += 1;
    }
    if needs_text && !has_text {
        return Err(format!("{verb} needs text"));
    }

    let opts_count = parse_draw_options(verb, &toks[i..], &mut args)?;

    if element_n.is_none() {
        let n = nums.len();
        match verb {
            "box" | "highlight" | "ellipse" => {
                if n != 4 || nums[2] <= 0 || nums[3] <= 0 {
                    return Err(format!("{verb} needs X Y W H"));
                }
                args.insert("x".into(), json!(nums[0]));
                args.insert("y".into(), json!(nums[1]));
                args.insert("w".into(), json!(nums[2]));
                args.insert("h".into(), json!(nums[3]));
            }
            "circle" => {
                if n != 3 || nums[2] <= 0 {
                    return Err("circle needs X Y R".into());
                }
                args.insert("x".into(), json!(nums[0]));
                args.insert("y".into(), json!(nums[1]));
                args.insert("r".into(), json!(nums[2]));
            }
            "line" | "arrow" => {
                if n != 4 || (nums[0], nums[1]) == (nums[2], nums[3]) {
                    return Err(format!("{verb} needs two distinct points"));
                }
                args.insert("x1".into(), json!(nums[0]));
                args.insert("y1".into(), json!(nums[1]));
                args.insert("x2".into(), json!(nums[2]));
                args.insert("y2".into(), json!(nums[3]));
            }
            "stroke" => {
                if n < 4 || n % 2 != 0 || n > 96 {
                    return Err("stroke needs 2-48 points".into());
                }
                let pts: Vec<Value> = nums.chunks_exact(2).map(|c| json!([c[0], c[1]])).collect();
                args.insert("pts".into(), Value::Array(pts));
            }
            "pen" | "marker" => {
                if n < 4 || n % 2 != 0 || n > 130 {
                    return Err(format!("{verb} needs X Y then 1-64 DX DY moves"));
                }
                args.insert("x".into(), json!(nums[0]));
                args.insert("y".into(), json!(nums[1]));
                let moves: Vec<Value> = nums[2..].chunks_exact(2).map(|c| json!([c[0], c[1]])).collect();
                args.insert("moves".into(), Value::Array(moves));
            }
            "step" | "label" | "card" | "text" => {
                if n != 2 {
                    return Err(format!("{verb} needs X Y"));
                }
                args.insert("x".into(), json!(nums[0]));
                args.insert("y".into(), json!(nums[1]));
            }
            "erase" => {
                if n == 0 && args.contains_key("id") && opts_count == 1 {
                    // erase @id
                } else if n == 4 && opts_count == 0 && nums[2] > 0 && nums[3] > 0 {
                    args.insert("x".into(), json!(nums[0]));
                    args.insert("y".into(), json!(nums[1]));
                    args.insert("w".into(), json!(nums[2]));
                    args.insert("h".into(), json!(nums[3]));
                } else {
                    return Err("erase needs @id or X Y W H".into());
                }
            }
            "answer" => {
                if n == 2 {
                    args.insert("x".into(), json!(nums[0]));
                    args.insert("y".into(), json!(nums[1]));
                } else if n != 0 {
                    return Err("answer needs text or X Y text".into());
                }
            }
            _ => unreachable!(),
        }
    }

    Ok(Line::Draw {
        verb: verb.into(),
        raw: raw.into(),
        element_n,
        args: Value::Object(args),
    })
}

pub fn parse(line: &str) -> Result<Line, String> {
    let line = line.trim();
    let end = line
        .find(|c: char| !(c.is_ascii_alphabetic() || c == '_' || c == '.'))
        .unwrap_or(line.len());
    let (word, rest) = line.split_at(end);
    if rest.starts_with(is_word) {
        return Err(format!(
            "unknown verb {}",
            line.split_whitespace().next().unwrap_or_default()
        ));
    }
    let word = word.to_ascii_lowercase();
    let right = matches!(word.as_str(), "rightclick" | "right_click");
    let verb = canonical(&word);
    let rest = rest.trim();
    if let Some(draw_verb) = draw_canonical(verb) {
        return parse_draw(draw_verb, rest, line);
    }
    if verb == "focus" || (matches!(verb, "press" | "click" | "type") && rest.starts_with('#')) {
        return element(verb, right, rest);
    }
    let quoted = rest.strip_prefix(':').unwrap_or(rest); // `type: "text"` is accepted too
    let mut toks = tokens(rest);
    Ok(match verb {
        "move" => Line::Move {
            x: int(toks.next())?,
            y: int(toks.next())?,
        },
        "click" => {
            let (x, y) = (int(toks.next())?, int(toks.next())?);
            let mut button = if right { Button::Right } else { Button::Left };
            let mut count = 1;
            for t in toks {
                match t.to_ascii_lowercase().as_str() {
                    "left" => button = Button::Left,
                    "right" => button = Button::Right,
                    "middle" => button = Button::Middle,
                    "x1" => count = 1,
                    "x2" => count = 2,
                    "x3" => count = 3,
                    _ => return Err(format!("unknown click option {t}")),
                }
            }
            Line::Click { x, y, button, count }
        }
        "double" => Line::Double {
            x: int(toks.next())?,
            y: int(toks.next())?,
        },
        "drag" => Line::Drag {
            x1: int(toks.next())?,
            y1: int(toks.next())?,
            x2: int(toks.next())?,
            y2: int(toks.next())?,
        },
        "scroll" => Line::Scroll {
            x: int(toks.next())?,
            y: int(toks.next())?,
            dx: int(toks.next())?,
            dy: int(toks.next())?,
        },
        "type" => Line::Type {
            text: typed(unquote(quoted)?)?,
        },
        "press" => Line::Press { keys: combo(rest)? },
        "hold" | "release" => {
            let mut key = toks.next().ok_or("missing key")?.to_ascii_lowercase();
            if key == "mouse" {
                // hold mouse [left|right|middle] / release mouse [...]: a button, left by default.
                let button = toks
                    .next()
                    .map(str::to_ascii_lowercase)
                    .unwrap_or_else(|| "left".into());
                if !matches!(button.as_str(), "left" | "right" | "middle") {
                    return Err(format!("unknown mouse button {button:?}"));
                }
                key = format!("mouse_{button}");
            } else {
                key = key_name(&key);
            }
            if verb == "hold" {
                Line::Hold { key }
            } else {
                Line::Release { key }
            }
        }
        "wait" => match int(toks.next())? {
            ms if (0..=MAX_WAIT_MS as i64).contains(&ms) => Line::Wait { ms: ms as u64 },
            _ => return Err("wait out of range".into()),
        },
        "open" => {
            let target = unquote(quoted)?;
            if target.trim().is_empty()
                || target.chars().count() > MAX_OPEN_CHARS
                || target.chars().any(char::is_control)
            {
                return Err("open needs an app or folder name".into());
            }
            Line::Open { target }
        }
        "media.play" | "media.pause" | "media.next" | "media.previous" => {
            let player = parse_optional_player(verb, rest)?;
            match verb {
                "media.play" => Line::MediaPlay { player },
                "media.pause" => Line::MediaPause { player },
                "media.next" => Line::MediaNext { player },
                "media.previous" => Line::MediaPrevious { player },
                _ => unreachable!(),
            }
        }
        "media.seek" => {
            let parts = draw_tokens(rest)?;
            if parts.is_empty() || parts.len() > 2 {
                return Err("media.seek needs <seconds> [\"player\"]".into());
            }
            let seconds: f64 = parts[0]
                .parse()
                .ok()
                .filter(|v: &f64| v.is_finite())
                .ok_or_else(|| "media.seek needs finite seconds".to_string())?;
            let player = match parts.get(1) {
                Some(raw) => Some(validate_short_arg(unquote(raw)?, "media.seek player")?),
                None => None,
            };
            Line::MediaSeek { seconds, player }
        }
        "window.list" => {
            if !rest.is_empty() {
                return Err("window.list takes no arguments".into());
            }
            Line::WindowList
        }
        "window.focus" => {
            let query = validate_short_arg(unquote(quoted)?, "window.focus")?;
            Line::WindowFocus { query }
        }
        "clipboard.read" => {
            if !rest.is_empty() {
                return Err("clipboard.read takes no arguments".into());
            }
            Line::ClipboardRead
        }
        "clipboard.write" => Line::ClipboardWrite {
            text: typed(unquote(quoted)?)?,
        },
        "inspect" | "say" | "done" | "note" | "task" | "point" => Line::NoInput { verb: verb.into() },
        "" => return Err("empty line".into()),
        other => return Err(format!("unknown verb {other}")),
    })
}

/// `press #N`, `click #N`, `type #N "text"`, `focus #N`.
fn validate_short_arg(value: String, label: &str) -> Result<String, String> {
    if value.trim().is_empty() || value.chars().count() > MAX_OPEN_CHARS || value.chars().any(char::is_control) {
        return Err(format!("{label} needs a non-empty name"));
    }
    Ok(value)
}

fn parse_optional_player(verb: &str, rest: &str) -> Result<Option<String>, String> {
    if rest.is_empty() {
        return Ok(None);
    }
    let parts = draw_tokens(rest)?;
    if parts.len() != 1 {
        return Err(format!("{verb} accepts at most one player name"));
    }
    Ok(Some(validate_short_arg(unquote(&parts[0])?, verb)?))
}

fn element(verb: &str, right: bool, rest: &str) -> Result<Line, String> {
    let (n, tail) = element_id(rest)?;
    if verb == "type" {
        if !is_quoted(tail) {
            return Err("type #N needs quoted text".into());
        }
        return Ok(Line::TypeElement {
            n,
            text: typed(unquote(tail)?)?,
        });
    }
    if right || !tail.is_empty() {
        return Err(format!("{verb} #N takes no options"));
    }
    Ok(if verb == "focus" {
        Line::FocusElement { n }
    } else {
        Line::PressElement { n }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_demo_script_and_elements() {
        assert_eq!(parse("move 640 360").unwrap(), Line::Move { x: 640, y: 360 });
        assert_eq!(
            parse("click 640 360 right x2").unwrap(),
            Line::Click {
                x: 640,
                y: 360,
                button: Button::Right,
                count: 2
            }
        );
        assert_eq!(
            parse(r#"type "hello \"you\"\n""#).unwrap(),
            Line::Type {
                text: "hello \"you\"\n".into()
            }
        );
        assert_eq!(
            parse("press cmd+Space").unwrap(),
            Line::Press {
                keys: vec!["cmd".into(), "space".into()]
            }
        );
        assert_eq!(parse("press #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(parse("click #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(
            parse(r#"type #2 "Jev""#).unwrap(),
            Line::TypeElement {
                n: 2,
                text: "Jev".into()
            }
        );
        assert_eq!(parse("focus #9").unwrap(), Line::FocusElement { n: 9 });
        assert_eq!(
            parse(r#"say "This is a dry run.""#).unwrap(),
            Line::NoInput { verb: "say".into() }
        );
        assert_eq!(parse("drag 1 2 3 4").unwrap().point(), Some((1, 2)));
        assert_eq!(parse("hold Control").unwrap(), Line::Hold { key: "control".into() });
        assert_eq!(
            parse("hold mouse").unwrap(),
            Line::Hold {
                key: "mouse_left".into()
            }
        );
        assert_eq!(
            parse("hold mouse right").unwrap(),
            Line::Hold {
                key: "mouse_right".into()
            }
        );
        assert_eq!(
            parse("release mouse").unwrap(),
            Line::Release {
                key: "mouse_left".into()
            }
        );
        assert_eq!(parse("release all").unwrap(), Line::Release { key: "all".into() });
        assert!(parse("hold mouse sideways").is_err());
    }

    /// Lines the Python parser accepts and sends on unchanged.
    #[test]
    fn reads_lines_as_models_write_them() {
        let click = |x, y, button| Line::Click { x, y, button, count: 1 };
        assert_eq!(parse("CLICK 10, 20").unwrap(), click(10, 20, Button::Left));
        assert_eq!(parse("click 10.6 20.5").unwrap(), click(11, 20, Button::Left)); // half to even
        assert_eq!(parse("right_click 3 4").unwrap(), click(3, 4, Button::Right));
        assert_eq!(parse("double_click 3 4").unwrap(), Line::Double { x: 3, y: 4 });
        assert_eq!(parse("hover 3 4").unwrap(), Line::Move { x: 3, y: 4 });
        assert_eq!(parse("sleep 250 ms").unwrap(), Line::Wait { ms: 250 });
        for (line, keys) in [
            ("hotkey ctrl + t", ["control", "t"]),
            ("press cmd++", ["cmd", "+"]),
            ("press cmd+,", ["cmd", ","]),
        ] {
            assert_eq!(
                parse(line).unwrap(),
                Line::Press {
                    keys: keys.map(String::from).into()
                },
                "{line}"
            );
        }
        for (line, text) in [
            ("type hello", "hello"),
            ("write 'hi'", "hi"),
            (r#"type: "a""#, "a"),
            (r#"type "it\'s""#, "it's"),
            (r#"type "C:\dir""#, r"C:\dir"),
            (r#"type "a" b"#, r#""a" b"#),
        ] {
            assert_eq!(parse(line).unwrap(), Line::Type { text: text.into() }, "{line}");
        }
    }

    #[test]
    fn parses_open() {
        let open = parse(r#"open "Notepad""#).unwrap();
        assert_eq!(
            open,
            Line::Open {
                target: "Notepad".into()
            }
        );
        assert!(open.posts_input(), "open acts, so the mode gate applies");
    }

    #[test]
    fn rejects_malformed_lines() {
        for bad in [
            "",
            "click",
            "click 1",
            "click 1 2 sideways",
            "click 1 2 x9",
            "click 1e3 2",
            "click1 2",
            r#"type "cut off"#,
            r#"type """#,
            "press",
            "press a++b",
            "press +",
            "focus 3",
            "press #0",
            "press #3 x2",
            "right_click #3",
            "type #2 hello",
            "hold mouse sideways",
            "wait 99999",
            "scroll 0 0 0 2147483648",
            r#"open """#,
            "open \"a\nb\"",
            "rm -rf /",
        ] {
            assert!(parse(bad).is_err(), "{bad}");
        }
        let long = format!("type \"{}\"", "a".repeat(MAX_TYPE_CHARS + 1));
        assert!(parse(&long).is_err());
    }

    /// The brain accepts these names for a key (`ALIASES` in
    /// src/freefall/act/keys.py), checks the line and sends it on as the model
    /// wrote it: each must be the key the brain read.
    #[test]
    fn reads_key_names_as_the_brain_does() {
        for (line, keys) in [
            ("press pgdn", vec!["pagedown"]),
            ("press PgUp", vec!["pageup"]),
            ("press page_down", vec!["pagedown"]),
            ("press page_up", vec!["pageup"]),
            ("press del", vec!["forwarddelete"]),
            ("press bksp", vec!["backspace"]),
            ("press ret", vec!["return"]),
            ("press Enter", vec!["return"]),
            ("press esc", vec!["escape"]),
            ("press spacebar", vec!["space"]),
            ("press arrowleft", vec!["left"]),
            ("press arrowright", vec!["right"]),
            ("press arrowup", vec!["up"]),
            ("press arrowdown", vec!["down"]),
            ("press command+c", vec!["cmd", "c"]),
            ("press meta+l", vec!["cmd", "l"]),
            ("press super+r", vec!["cmd", "r"]),
            ("press win+r", vec!["cmd", "r"]),
            ("hotkey ctl + opt + del", vec!["control", "option", "forwarddelete"]),
            ("press ctrl+alt+t", vec!["control", "option", "t"]),
            (
                "press rightctrl+rightalt+rightwin",
                vec!["rightcontrol", "rightoption", "rightcmd"],
            ),
            ("press ctrl+plus", vec!["control", "+"]),
            ("press ctrl+minus", vec!["control", "-"]),
            ("press ctrl+equal", vec!["control", "="]),
            ("press ctrl+equals", vec!["control", "="]),
            ("press ctrl+comma", vec!["control", ","]),
            ("press ctrl+period", vec!["control", "."]),
            ("press ctrl+slash", vec!["control", "/"]),
            ("press ctrl+backslash", vec!["control", "\\"]),
            ("press ctrl+semicolon", vec!["control", ";"]),
            ("press ctrl+quote", vec!["control", "'"]),
            ("press ctrl+backtick", vec!["control", "`"]),
            ("press ctrl+grave", vec!["control", "`"]),
            ("press plus", vec!["+"]),
            // The symbols on a Mac keyboard: the key, never the character typed.
            ("press ⌘+⇧+↩", vec!["cmd", "shift", "return"]),
            ("press ⌃+⌥+a", vec!["control", "option", "a"]),
            // Names that are a key already stay as they are.
            ("press backspace", vec!["backspace"]),
            ("press delete", vec!["delete"]),
            ("press shift+f5", vec!["shift", "f5"]),
        ] {
            let keys: Vec<String> = keys.into_iter().map(String::from).collect();
            assert_eq!(parse(line).unwrap(), Line::Press { keys }, "{line}");
        }
        for (line, key) in [("hold ctl", "control"), ("hold opt", "option"), ("hold command", "cmd")] {
            assert_eq!(parse(line).unwrap(), Line::Hold { key: key.into() }, "{line}");
        }
        for (line, key) in [
            ("release ctrl", "control"),
            ("release alt", "option"),
            ("release win", "cmd"),
        ] {
            assert_eq!(parse(line).unwrap(), Line::Release { key: key.into() }, "{line}");
        }
    }

    /// One key table in the brain, Python and Rust alike: every alias the
    /// Rust brain reads (`freefall_lines::keys::ALIASES`, itself checked
    /// against keys.py by the lines parity fixture) is read here as the same
    /// key, except that the clients keep Backspace under its own name.
    #[test]
    fn key_aliases_match_the_brain() {
        use freefall_lines::keys::{ALIASES, normalize_key};
        let want: Vec<(&str, &str)> = ALIASES
            .iter()
            .filter(|(alias, _)| *alias != "backspace")
            .map(|&(alias, key)| (alias, if key == "delete" { "backspace" } else { key }))
            .collect();
        assert_eq!(KEY_ALIASES, want.as_slice());
        for (alias, key) in KEY_ALIASES {
            // Each name maps to a key the brain knows by that name (or to
            // Backspace, which the brain calls delete).
            let brain = normalize_key(key, false).unwrap_or_else(|| panic!("{alias} -> {key}"));
            assert_eq!(brain, if *key == "backspace" { "delete" } else { key }, "{alias}");
        }
    }

    /// A name the brain does not accept is passed on as written for the
    /// backend to refuse: no name becomes another key, or text.
    #[test]
    fn unknown_key_names_are_not_mapped() {
        for name in ["nope", "fn", "pgdown", "ctrl-c", "commandx", "hyper", "✓"] {
            assert_eq!(key_name(name), name.to_lowercase(), "{name}");
        }
        assert_eq!(
            parse("press ctrl+nope").unwrap(),
            Line::Press {
                keys: vec!["control".into(), "nope".into()]
            }
        );
        // The brain lowercases with str.lower(): the Kelvin sign is `k`.
        assert_eq!(
            parse("press cmd+\u{212a}").unwrap(),
            Line::Press {
                keys: vec!["cmd".into(), "k".into()]
            }
        );
        assert_eq!(parse("press \u{212a}").unwrap(), Line::Press { keys: vec!["k".into()] });
    }

    #[test]
    fn parses_draw_commands_options_and_elements() {
        let b = parse(r#"box 10 20 100 40 "Save" @b1 color=blue keep"#).unwrap();
        assert!(b.is_draw());
        assert!(!b.posts_input());
        assert_eq!(
            b,
            Line::Draw {
                verb: "box".into(),
                raw: r#"box 10 20 100 40 "Save" @b1 color=blue keep"#.into(),
                element_n: None,
                args: json!({
                    "x": 10,
                    "y": 20,
                    "w": 100,
                    "h": 40,
                    "label": "Save",
                    "id": "b1",
                    "color": "blue",
                    "keep": true,
                }),
            }
        );

        assert_eq!(
            parse(r#"rect #4 "Target" color=#4285ff"#).unwrap(),
            Line::Draw {
                verb: "box".into(),
                raw: r#"rect #4 "Target" color=#4285ff"#.into(),
                element_n: Some(4),
                args: json!({"el": 4, "label": "Target", "color": "#4285ff"}),
            }
        );
        assert!(matches!(
            parse(r#"arrow 10 20 100 200 "Next" straight width=3"#).unwrap(),
            Line::Draw { verb, .. } if verb == "arrow"
        ));
        assert!(matches!(
            parse("stroke 10 10 20 30 40 20 speed=fast").unwrap(),
            Line::Draw { verb, .. } if verb == "stroke"
        ));
        assert!(matches!(
            parse("marker 10 20 30 0 10 5 speed=slow width=12").unwrap(),
            Line::Draw { verb, .. } if verb == "marker"
        ));
        assert!(matches!(
            parse(r#"step 3 #7 "Click here""#).unwrap(),
            Line::Draw { verb, element_n: Some(7), .. } if verb == "step"
        ));
        assert!(matches!(
            parse("erase @b1").unwrap(),
            Line::Draw { verb, .. } if verb == "erase"
        ));
        assert!(matches!(
            parse("clear").unwrap(),
            Line::Draw { verb, .. } if verb == "clear"
        ));
        assert!(matches!(
            parse(r#"answer "Line 1\nLine 2""#).unwrap(),
            Line::Draw { verb, .. } if verb == "answer"
        ));

        for bad in [
            "clear extra",
            "box 10 20 0 10",
            "circle 10 20 0",
            "arrow 10 20 10 20",
            "stroke 10 20",
            "stroke #1",
            "step 0 10 20",
            r#"label 10 20 """#,
            "erase",
            "box 10 20 30 40 color=#11223310",
        ] {
            assert!(parse(bad).is_err(), "should reject {bad}");
        }
    }

    #[test]
    fn parses_os_primitives_and_rejects_malformed() {
        assert_eq!(parse("media.play").unwrap(), Line::MediaPlay { player: None });
        assert_eq!(
            parse(r#"media.pause "firefox""#).unwrap(),
            Line::MediaPause {
                player: Some("firefox".into())
            }
        );
        assert_eq!(parse("media.next").unwrap(), Line::MediaNext { player: None });
        assert_eq!(parse("media.previous").unwrap(), Line::MediaPrevious { player: None });
        assert_eq!(
            parse(r#"media.seek -10.5 "vlc""#).unwrap(),
            Line::MediaSeek {
                seconds: -10.5,
                player: Some("vlc".into())
            }
        );
        assert_eq!(
            parse("media.seek 30").unwrap(),
            Line::MediaSeek {
                seconds: 30.0,
                player: None
            }
        );
        assert_eq!(parse("window.list").unwrap(), Line::WindowList);
        assert_eq!(
            parse(r#"window.focus "Dolphin""#).unwrap(),
            Line::WindowFocus {
                query: "Dolphin".into()
            }
        );
        assert_eq!(parse("clipboard.read").unwrap(), Line::ClipboardRead);
        assert_eq!(
            parse(r#"clipboard.write "hello world""#).unwrap(),
            Line::ClipboardWrite {
                text: "hello world".into()
            }
        );

        assert!(parse("media.play").unwrap().posts_input());
        assert!(parse("window.list").unwrap().to_os_primitive().is_some());
        assert!(parse("clipboard.read").unwrap().to_os_primitive().is_some());

        for bad in [
            "media.play a b",
            "media.seek",
            "media.seek NaN",
            "media.seek inf",
            "media.seek 1 2 3",
            "window.list extra",
            r#"window.focus """#,
            "clipboard.read extra",
            r#"clipboard.write """#,
            "media.unknown",
        ] {
            assert!(parse(bad).is_err(), "should reject {bad}");
        }
    }
}
