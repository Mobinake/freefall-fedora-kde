//! Shell-free Linux launcher for desktop applications (`.desktop`) and HTTP(S) URLs.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};

use freefall_client_core::backend::Launcher;

const MAX_DESKTOP_BYTES: u64 = 256 * 1024;
const FREEFALL_ID: &str = "ai.freefall.app";
const MAX_CLOSEST_SUGGESTIONS: usize = 3;

/// Metadata parsed from the `[Desktop Entry]` group of a `.desktop` file.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct DesktopEntry {
    pub desktop_id: String,
    pub name: String,
    pub localized_name: String,
    pub generic_name: String,
    pub exec: String,
    pub startup_wm_class: String,
    pub keywords: String,
    pub categories: String,
    pub all_names: Vec<String>,
    pub all_generic_names: Vec<String>,
    pub all_keywords: Vec<String>,
    pub dbus_activatable: bool,
}

impl DesktopEntry {
    pub fn display_name(&self) -> &str {
        if self.localized_name.is_empty() {
            &self.name
        } else {
            &self.localized_name
        }
    }
}

/// Resolved, shell-free execution plan for an `open` target.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LaunchPlan {
    Url(String),
    App {
        display_name: String,
        program: String,
        args: Vec<String>,
    },
}

fn has_control_or_whitespace(s: &str) -> bool {
    s.chars().any(|c| c.is_control() || c.is_whitespace())
}

fn valid_host(host_port: &str, require_dot: bool) -> bool {
    if host_port.is_empty() || host_port.contains('@') {
        return false;
    }
    let host = if let Some((h, port)) = host_port.rsplit_once(':') {
        if port.is_empty() || !port.chars().all(|c| c.is_ascii_digit()) {
            return false;
        }
        h
    } else {
        host_port
    };
    if host.is_empty() || host.starts_with('.') || host.ends_with('.') || host.contains("..") {
        return false;
    }
    if host.eq_ignore_ascii_case("localhost") {
        return !require_dot;
    }
    let labels: Vec<&str> = host.split('.').collect();
    if require_dot && labels.len() < 2 {
        return false;
    }
    for label in &labels {
        if label.is_empty()
            || label.starts_with('-')
            || label.ends_with('-')
            || !label.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
        {
            return false;
        }
    }
    if require_dot {
        let tld = labels[labels.len() - 1];
        if tld.len() < 2 || !tld.chars().all(|c| c.is_ascii_alphabetic()) {
            return false;
        }
    }
    true
}

fn has_explicit_scheme(s: &str) -> Option<(&str, &str)> {
    let colon = s.find(':')?;
    if colon == 0 {
        return None;
    }
    if let Some(slash) = s.find('/')
        && slash < colon
    {
        return None;
    }
    let scheme = &s[..colon];
    let mut chars = scheme.chars();
    let first = chars.next()?;
    if !first.is_ascii_alphabetic() {
        return None;
    }
    if !chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.')) {
        return None;
    }
    Some((scheme, &s[colon + 1..]))
}

/// Validate an HTTP(S) URL or bare domain (normalized to `https://...`).
/// Rejects control chars, whitespace, and non-http(s) schemes.
pub fn validate_url(target: &str) -> Result<String, String> {
    let trimmed = target.trim();
    if trimmed.is_empty() {
        return Err("bad_command: empty URL".into());
    }
    if has_control_or_whitespace(trimmed) {
        return Err("bad_command: URL must not contain whitespace or control characters".into());
    }
    if let Some((scheme, rest)) = has_explicit_scheme(trimmed) {
        let lower = scheme.to_ascii_lowercase();
        if lower != "http" && lower != "https" {
            return Err(format!("bad_command: refused URL scheme {lower}:"));
        }
        let after_slashes = rest
            .strip_prefix("//")
            .ok_or_else(|| "bad_command: URL must use http:// or https://".to_string())?;
        let authority_end = after_slashes.find(['/', '?', '#']).unwrap_or(after_slashes.len());
        let authority = &after_slashes[..authority_end];
        if !valid_host(authority, false) {
            return Err("bad_command: invalid URL host".into());
        }
        return Ok(format!("{lower}://{after_slashes}"));
    }
    let authority_end = trimmed.find(['/', '?', '#']).unwrap_or(trimmed.len());
    let authority = &trimmed[..authority_end];
    if !valid_host(authority, true) {
        return Err("bad_command: not a valid HTTP(S) URL or domain".into());
    }
    Ok(format!("https://{trimmed}"))
}

fn locale_candidates() -> Vec<String> {
    let raw = std::env::var("LC_ALL")
        .or_else(|_| std::env::var("LC_MESSAGES"))
        .or_else(|_| std::env::var("LANG"))
        .unwrap_or_default();
    let base = raw
        .split('.')
        .next()
        .unwrap_or("")
        .split('@')
        .next()
        .unwrap_or("")
        .trim();
    if base.is_empty() || base == "C" || base == "POSIX" {
        return Vec::new();
    }
    let mut out = vec![base.to_string()];
    if let Some((lang, _)) = base.split_once('_')
        && !lang.is_empty()
    {
        out.push(lang.to_string());
    }
    out
}

fn default_app_dirs() -> Vec<PathBuf> {
    let mut raw = Vec::new();
    if let Some(home) = std::env::var_os("HOME").map(PathBuf::from) {
        raw.push(home.join(".local/share/applications"));
        raw.push(home.join(".local/share/flatpak/exports/share/applications"));
    }
    raw.push(PathBuf::from("/var/lib/flatpak/exports/share/applications"));
    raw.push(PathBuf::from("/usr/local/share/applications"));
    raw.push(PathBuf::from("/usr/share/applications"));
    if let Ok(xdg) = std::env::var("XDG_DATA_DIRS") {
        for part in xdg.split(':') {
            let trimmed = part.trim();
            if !trimmed.is_empty() {
                raw.push(Path::new(trimmed).join("applications"));
            }
        }
    }
    let mut seen = HashSet::new();
    let mut deduped = Vec::new();
    for dir in raw {
        let key: PathBuf = dir.components().filter(|c| !matches!(c, Component::CurDir)).collect();
        if seen.insert(key) {
            deduped.push(dir);
        }
    }
    deduped
}

fn parse_desktop_entry(path: &Path) -> BTreeMap<String, String> {
    let mut values = BTreeMap::new();
    let Ok(meta) = fs::metadata(path) else {
        return values;
    };
    if !meta.is_file() || meta.len() > MAX_DESKTOP_BYTES {
        return values;
    }
    let Ok(raw) = fs::read_to_string(path) else {
        return values;
    };
    let mut in_entry = false;
    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if trimmed.starts_with('[') && trimmed.ends_with(']') {
            if in_entry {
                break;
            }
            in_entry = trimmed == "[Desktop Entry]";
            continue;
        }
        if !in_entry {
            continue;
        }
        let Some((key, val)) = line.split_once('=') else {
            continue;
        };
        let k = key.trim();
        if !k.is_empty() && !values.contains_key(k) {
            values.insert(k.to_string(), val.trim().to_string());
        }
    }
    values
}

fn localized_value(entry: &BTreeMap<String, String>, key: &str, locales: &[String]) -> String {
    for loc in locales {
        let full = format!("{key}[{loc}]");
        if let Some(val) = entry.get(&full) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return trimmed.to_string();
            }
        }
    }
    String::new()
}

fn collect_all_localized(entry: &BTreeMap<String, String>, base_key: &str, replace_semi: bool) -> Vec<String> {
    let prefix = format!("{base_key}[");
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for (k, v) in entry {
        if k == base_key || (k.starts_with(&prefix) && k.ends_with(']')) {
            let val = if replace_semi { v.replace(';', " ") } else { v.clone() };
            let trimmed = val.trim();
            if !trimmed.is_empty() && seen.insert(trimmed.to_ascii_lowercase()) {
                out.push(trimmed.to_string());
            }
        }
    }
    out
}

fn desktop_id_stem(desktop_id: &str) -> &str {
    let stem = desktop_id.rsplit_once('.').map(|(_, tail)| tail).unwrap_or(desktop_id);
    if stem.eq_ignore_ascii_case("desktop") {
        desktop_id
    } else {
        stem
    }
}

fn collect_desktop_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(read_dir) = fs::read_dir(dir) else {
        return;
    };
    let mut entries: Vec<PathBuf> = read_dir.filter_map(|e| e.ok().map(|x| x.path())).collect();
    entries.sort();
    for path in entries {
        if path.is_dir() {
            collect_desktop_files(&path, out);
        } else if path.extension().and_then(|e| e.to_str()) == Some("desktop") {
            out.push(path);
        }
    }
}

/// Scan `.desktop` files across `app_dirs` mirroring `gui/apps_catalog.py`.
pub fn discover_apps(app_dirs: &[PathBuf], locales: &[String]) -> Vec<DesktopEntry> {
    let mut seen_ids = HashSet::new();
    let mut results = Vec::new();
    for app_dir in app_dirs {
        if !app_dir.is_dir() {
            continue;
        }
        let mut files = Vec::new();
        collect_desktop_files(app_dir, &mut files);
        for file in files {
            let Ok(rel) = file.strip_prefix(app_dir) else {
                continue;
            };
            let rel_str = rel
                .components()
                .filter_map(|c| c.as_os_str().to_str())
                .collect::<Vec<_>>()
                .join("-");
            let Some(desktop_id) = rel_str.strip_suffix(".desktop") else {
                continue;
            };
            if desktop_id.is_empty() || !seen_ids.insert(desktop_id.to_string()) {
                continue;
            }
            if desktop_id.eq_ignore_ascii_case(FREEFALL_ID) {
                continue;
            }
            let data = parse_desktop_entry(&file);
            if data.is_empty() {
                continue;
            }
            if data.get("Type").map(String::as_str) != Some("Application") {
                continue;
            }
            if data.get("NoDisplay").is_some_and(|v| v.eq_ignore_ascii_case("true")) {
                continue;
            }
            if data.get("Hidden").is_some_and(|v| v.eq_ignore_ascii_case("true")) {
                continue;
            }
            let name = data.get("Name").map(|s| s.trim()).unwrap_or("");
            let exec = data.get("Exec").map(|s| s.trim()).unwrap_or("");
            if name.is_empty() || exec.is_empty() {
                continue;
            }
            let localized_name = localized_value(&data, "Name", locales);
            let generic_name = {
                let loc = localized_value(&data, "GenericName", locales);
                if loc.is_empty() {
                    data.get("GenericName").cloned().unwrap_or_default()
                } else {
                    loc
                }
            };
            let startup_wm_class = data.get("StartupWMClass").cloned().unwrap_or_default();
            let keywords = {
                let loc = localized_value(&data, "Keywords", locales);
                if loc.is_empty() {
                    data.get("Keywords").cloned().unwrap_or_default()
                } else {
                    loc
                }
            }
            .replace(';', " ");
            let categories = data
                .get("Categories")
                .map(|s| s.replace(';', " ").trim().to_string())
                .unwrap_or_default();
            let all_names = collect_all_localized(&data, "Name", false);
            let all_generic_names = collect_all_localized(&data, "GenericName", false);
            let all_keywords = collect_all_localized(&data, "Keywords", true);
            let dbus_activatable = data
                .get("DBusActivatable")
                .is_some_and(|v| v.eq_ignore_ascii_case("true"));
            results.push(DesktopEntry {
                desktop_id: desktop_id.to_string(),
                name: name.to_string(),
                localized_name,
                generic_name,
                exec: exec.to_string(),
                startup_wm_class,
                keywords,
                categories,
                all_names,
                all_generic_names,
                all_keywords,
                dbus_activatable,
            });
        }
    }
    results.sort_by(|a, b| {
        a.display_name()
            .to_lowercase()
            .cmp(&b.display_name().to_lowercase())
            .then_with(|| a.desktop_id.cmp(&b.desktop_id))
    });
    results
}

fn fold_char(c: char) -> char {
    match c {
        'á' | 'à' | 'â' | 'ä' | 'ã' | 'å' | 'Á' | 'À' | 'Â' | 'Ä' | 'Ã' | 'Å' => 'a',
        'é' | 'è' | 'ê' | 'ë' | 'É' | 'È' | 'Ê' | 'Ë' => 'e',
        'í' | 'ì' | 'î' | 'ï' | 'Í' | 'Ì' | 'Î' | 'Ï' => 'i',
        'ó' | 'ò' | 'ô' | 'ö' | 'õ' | 'Ó' | 'Ò' | 'Ô' | 'Ö' | 'Õ' => 'o',
        'ú' | 'ù' | 'û' | 'ü' | 'Ú' | 'Ù' | 'Û' | 'Ü' => 'u',
        'ñ' | 'Ñ' => 'n',
        'ç' | 'Ç' => 'c',
        other => other.to_ascii_lowercase(),
    }
}

fn normalize(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut last_space = true;
    for c in s.chars() {
        let f = fold_char(c);
        if f.is_alphanumeric() {
            out.push(f);
            last_space = false;
        } else if !last_space {
            out.push(' ');
            last_space = true;
        }
    }
    out.trim().to_string()
}

fn exec_basename(exec_line: &str) -> String {
    let tokens = tokenize_exec(exec_line);
    let mut it = tokens.iter();
    while let Some(tok) = it.next() {
        if tok.contains('=')
            && tok
                .split_once('=')
                .is_some_and(|(k, _)| !k.is_empty() && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'))
        {
            continue;
        }
        let base = Path::new(tok).file_name().and_then(|n| n.to_str()).unwrap_or(tok);
        if base == "env" {
            continue;
        }
        if base == "flatpak" && it.next().is_some_and(|sub| sub == "run") {
            for arg in it.by_ref() {
                if arg.starts_with('-') {
                    continue;
                }
                return arg.rsplit('.').next().unwrap_or(arg).to_string();
            }
            return String::new();
        }
        return base.to_string();
    }
    String::new()
}

fn score_entry(query_norm: &str, entry: &DesktopEntry) -> i32 {
    let name = normalize(&entry.name);
    let loc_name = normalize(&entry.localized_name);
    let generic = normalize(&entry.generic_name);
    let id = normalize(&entry.desktop_id);
    let raw_id = entry.desktop_id.to_ascii_lowercase();
    let id_stem = normalize(desktop_id_stem(&entry.desktop_id));
    let wm = normalize(&entry.startup_wm_class);
    let exe = normalize(&exec_basename(&entry.exec));
    let kw = normalize(&entry.keywords);
    let cats = normalize(&entry.categories);

    let all_names_n: Vec<String> = entry.all_names.iter().map(|s| normalize(s)).collect();
    let all_generic_n: Vec<String> = entry.all_generic_names.iter().map(|s| normalize(s)).collect();
    let all_kw_n: Vec<String> = entry.all_keywords.iter().map(|s| normalize(s)).collect();

    if name == query_norm
        || (!loc_name.is_empty() && loc_name == query_norm)
        || all_names_n.iter().any(|n| n == query_norm)
    {
        return 100;
    }
    if raw_id == query_norm
        || id == query_norm
        || (!id_stem.is_empty() && id_stem == query_norm)
        || exe == query_norm
        || (!wm.is_empty() && wm == query_norm)
    {
        return 95;
    }
    if generic == query_norm || all_generic_n.iter().any(|g| g == query_norm) {
        return 85;
    }
    if name.split_whitespace().any(|w| w == query_norm)
        || loc_name.split_whitespace().any(|w| w == query_norm)
        || all_names_n
            .iter()
            .any(|n| n.split_whitespace().any(|w| w == query_norm))
        || id.split_whitespace().any(|w| w == query_norm)
        || kw.split_whitespace().any(|w| w == query_norm)
        || all_kw_n.iter().any(|k| k.split_whitespace().any(|w| w == query_norm))
        || cats.split_whitespace().any(|w| w == query_norm)
    {
        return 75;
    }
    if name.starts_with(query_norm)
        || loc_name.starts_with(query_norm)
        || all_names_n.iter().any(|n| n.starts_with(query_norm))
        || exe.starts_with(query_norm)
        || (!id_stem.is_empty() && id_stem.starts_with(query_norm))
        || (!wm.is_empty() && wm.starts_with(query_norm))
    {
        return 62;
    }
    if name.contains(query_norm)
        || loc_name.contains(query_norm)
        || all_names_n.iter().any(|n| n.contains(query_norm))
        || generic.contains(query_norm)
        || all_generic_n.iter().any(|g| g.contains(query_norm))
        || kw.contains(query_norm)
        || all_kw_n.iter().any(|k| k.contains(query_norm))
        || cats.contains(query_norm)
        || id.contains(query_norm)
    {
        return 45;
    }
    0
}

/// Map generic role queries (no hardcoded app brands) to standard XDG MIME types.
pub fn role_mime_type(query: &str) -> Option<&'static str> {
    match normalize(query).as_str() {
        "browser" | "web browser" | "navegador" | "navegador web" => Some("x-scheme-handler/https"),
        "file manager" | "files" | "archivos" | "gestor de archivos" => Some("inode/directory"),
        "text editor" | "editor" | "editor de texto" => Some("text/plain"),
        "email" | "mail" | "correo" | "email client" => Some("x-scheme-handler/mailto"),
        "pdf" | "pdf viewer" | "lector pdf" => Some("application/pdf"),
        _ => None,
    }
}

/// Resolve an `xdg-mime query default <mime>` output line against discovered entries.
pub fn resolve_xdg_mime_entry<'a>(desktop_file_id: &str, apps: &'a [DesktopEntry]) -> Option<&'a DesktopEntry> {
    let trimmed = desktop_file_id.trim();
    if trimmed.is_empty() {
        return None;
    }
    let id = trimmed.strip_suffix(".desktop").unwrap_or(trimmed);
    apps.iter().find(|entry| entry.desktop_id.eq_ignore_ascii_case(id))
}

fn lookup_xdg_mime_default(mime: &str) -> Option<String> {
    let mut child = Command::new("xdg-mime")
        .args(["query", "default", mime])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(300);
    loop {
        match child.try_wait().ok()? {
            Some(status) => {
                let output = child.wait_with_output().ok()?;
                if !status.success() {
                    return None;
                }
                let text = String::from_utf8(output.stdout).ok()?;
                let first = text.lines().next()?.trim();
                return (!first.is_empty()).then(|| first.to_string());
            }
            None if std::time::Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
            None => std::thread::sleep(std::time::Duration::from_millis(5)),
        }
    }
}

fn levenshtein(a: &str, b: &str) -> usize {
    let b_chars: Vec<char> = b.chars().collect();
    let mut prev: Vec<usize> = (0..=b_chars.len()).collect();
    let mut curr = vec![0; b_chars.len() + 1];
    for (i, ca) in a.chars().enumerate() {
        curr[0] = i + 1;
        for (j, cb) in b_chars.iter().enumerate() {
            let cost = usize::from(ca != *cb);
            curr[j + 1] = (prev[j + 1] + 1).min(curr[j] + 1).min(prev[j] + cost);
        }
        std::mem::swap(&mut prev, &mut curr);
    }
    prev[b_chars.len()]
}

fn fuzzy_similarity(query_norm: &str, candidate: &str) -> f64 {
    if query_norm.is_empty() || candidate.is_empty() {
        return 0.0;
    }
    if candidate == query_norm {
        return 1.0;
    }
    if candidate.contains(query_norm) || query_norm.contains(candidate) {
        let ratio = query_norm.len().min(candidate.len()) as f64 / query_norm.len().max(candidate.len()) as f64;
        return 0.55 + 0.4 * ratio;
    }
    let dist = levenshtein(query_norm, candidate);
    let max_len = query_norm.chars().count().max(candidate.chars().count());
    if max_len == 0 {
        return 0.0;
    }
    let whole_sim = 1.0 - (dist as f64 / max_len as f64);
    let token_sim = candidate
        .split_whitespace()
        .map(|tok| {
            let d = levenshtein(query_norm, tok);
            let m = query_norm.chars().count().max(tok.chars().count());
            if m == 0 { 0.0 } else { 1.0 - (d as f64 / m as f64) }
        })
        .fold(0.0_f64, f64::max);
    whole_sim.max(token_sim)
}

/// Return up to `limit` closest installed app display names for `app_not_found` hints.
pub fn closest_apps(query: &str, apps: &[DesktopEntry], limit: usize) -> Vec<String> {
    let query_norm = normalize(query);
    if query_norm.is_empty() || limit == 0 {
        return Vec::new();
    }
    let mut scored: Vec<(f64, String)> = Vec::new();
    for entry in apps {
        let mut best = 0.0_f64;
        let fields = [
            normalize(entry.display_name()),
            normalize(&entry.name),
            normalize(desktop_id_stem(&entry.desktop_id)),
            normalize(&exec_basename(&entry.exec)),
            normalize(&entry.generic_name),
        ];
        for f in fields {
            best = best.max(fuzzy_similarity(&query_norm, &f));
        }
        for n in &entry.all_names {
            best = best.max(fuzzy_similarity(&query_norm, &normalize(n)));
        }
        if best >= 0.35 {
            scored.push((best, entry.display_name().to_string()));
        }
    }
    scored.sort_by(|(sa, na), (sb, nb)| sb.total_cmp(sa).then_with(|| na.to_lowercase().cmp(&nb.to_lowercase())));
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for (_, name) in scored {
        if seen.insert(name.to_lowercase()) {
            out.push(name);
            if out.len() >= limit {
                break;
            }
        }
    }
    out
}

/// Find the highest-scoring installed app matching `query`.
pub fn find_best_app<'a>(query: &str, apps: &'a [DesktopEntry]) -> Option<&'a DesktopEntry> {
    let query_norm = normalize(query);
    if query_norm.is_empty() {
        return None;
    }
    apps.iter()
        .filter_map(|entry| {
            let s = score_entry(&query_norm, entry);
            (s > 0).then_some((s, entry))
        })
        .max_by(|(sa, a), (sb, b)| sa.cmp(sb).then_with(|| b.name.len().cmp(&a.name.len())))
        .map(|(_, entry)| entry)
}

fn strip_field_codes(token: &str) -> Option<String> {
    if token.len() == 2 && token.starts_with('%') {
        let code = token.as_bytes()[1];
        if matches!(
            code,
            b'u' | b'U' | b'f' | b'F' | b'i' | b'c' | b'k' | b'd' | b'D' | b'n' | b'N' | b'v' | b'm'
        ) {
            return None;
        }
    }
    let mut out = String::with_capacity(token.len());
    let mut chars = token.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '%' {
            match chars.peek().copied() {
                Some('%') => {
                    chars.next();
                    out.push('%');
                }
                Some('u' | 'U' | 'f' | 'F' | 'i' | 'c' | 'k' | 'd' | 'D' | 'n' | 'N' | 'v' | 'm') => {
                    chars.next();
                }
                _ => out.push('%'),
            }
        } else {
            out.push(c);
        }
    }
    (!out.is_empty()).then_some(out)
}

/// Tokenize a `.desktop` `Exec=` line without invoking a shell, stripping
/// desktop entry field codes (`%u`, `%U`, `%f`, `%F`, `%i`, `%c`, `%k`, etc.).
pub fn tokenize_exec(exec_line: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    let mut current = String::new();
    let mut in_token = false;
    let mut quote: Option<char> = None;
    let mut chars = exec_line.chars().peekable();

    while let Some(c) = chars.next() {
        match quote {
            Some('"') => match c {
                '"' => quote = None,
                '\\' => {
                    if let Some(next) = chars.next() {
                        current.push(next);
                    }
                }
                other => current.push(other),
            },
            Some('\'') => match c {
                '\'' => quote = None,
                other => current.push(other),
            },
            None => match c {
                '"' | '\'' => {
                    quote = Some(c);
                    in_token = true;
                }
                '\\' => {
                    if let Some(next) = chars.next() {
                        current.push(next);
                        in_token = true;
                    }
                }
                c if c.is_whitespace() => {
                    if in_token {
                        if let Some(cleaned) = strip_field_codes(&current) {
                            tokens.push(cleaned);
                        }
                        current.clear();
                        in_token = false;
                    }
                }
                other => {
                    current.push(other);
                    in_token = true;
                }
            },
            Some(_) => unreachable!(),
        }
    }
    if in_token && let Some(cleaned) = strip_field_codes(&current) {
        tokens.push(cleaned);
    }
    tokens
}

const APPIMAGE_ENV_VARS: &[&str] = &[
    "APPIMAGE",
    "APPDIR",
    "ARGV0",
    "OWD",
    "PYTHONNOUSERSITE",
    "FREEFALL_APPIMAGE",
    "FREEFALL_OWNER_TOKEN",
    "FREEFALL_OWNER_BRAIN",
];

fn gtk_launch_id(desktop_id: &str) -> String {
    // why: discover_apps strips exactly one `.desktop` suffix, and reverse-DNS IDs
    // that already end in `.desktop` (like `org.telegram.desktop`) cause gtk-launch
    // to fail with exit 2 unless `.desktop` is re-appended unconditionally.
    format!("{desktop_id}.desktop")
}

fn app_exec_fallback(entry: &DesktopEntry) -> Result<LaunchPlan, String> {
    let mut argv = tokenize_exec(&entry.exec);
    if argv.is_empty() {
        return Err(format!(
            "bad_command: desktop entry {} has no executable",
            entry.desktop_id
        ));
    }
    let program = argv.remove(0);
    Ok(LaunchPlan::App {
        display_name: entry.display_name().to_string(),
        program,
        args: argv,
    })
}

fn entry_to_plan(entry: &DesktopEntry, has_gtk_launch: bool) -> Result<LaunchPlan, String> {
    let display_name = entry.display_name().to_string();
    if has_gtk_launch {
        return Ok(LaunchPlan::App {
            display_name,
            program: "gtk-launch".into(),
            args: vec![gtk_launch_id(&entry.desktop_id)],
        });
    }
    app_exec_fallback(entry)
}

fn find_target_entry<'a>(
    trimmed: &str,
    apps: &'a [DesktopEntry],
    mime_resolver: impl Fn(&str) -> Option<String>,
) -> Option<&'a DesktopEntry> {
    if let Some(mime) = role_mime_type(trimmed)
        && let Some(desktop_id) = mime_resolver(mime)
        && let Some(entry) = resolve_xdg_mime_entry(&desktop_id, apps)
    {
        return Some(entry);
    }
    find_best_app(trimmed, apps)
}

/// Build a shell-free launch plan for a URL or desktop application query using
/// `mime_resolver` for generic XDG role queries (e.g. `browser`, `files`).
pub fn launch_plan_with_mime(
    target: &str,
    apps: &[DesktopEntry],
    has_gtk_launch: bool,
    mime_resolver: impl Fn(&str) -> Option<String>,
) -> Result<LaunchPlan, String> {
    let trimmed = target.trim();
    if trimmed.is_empty() {
        return Err("bad_command: open requires a target app or URL".into());
    }
    if trimmed.chars().any(char::is_control) {
        return Err("bad_command: open target contains control characters".into());
    }
    if has_explicit_scheme(trimmed).is_some() {
        return Ok(LaunchPlan::Url(validate_url(trimmed)?));
    }
    if let Some(entry) = find_target_entry(trimmed, apps, mime_resolver) {
        return entry_to_plan(entry, has_gtk_launch);
    }
    if let Ok(url) = validate_url(trimmed) {
        return Ok(LaunchPlan::Url(url));
    }
    let closest = closest_apps(trimmed, apps, MAX_CLOSEST_SUGGESTIONS);
    if closest.is_empty() {
        Err(format!(
            "app_not_found: no installed app or valid URL matches {trimmed:?}"
        ))
    } else {
        Err(format!(
            "app_not_found: no installed app or valid URL matches {trimmed:?}; closest installed: [{}]",
            closest.join(", ")
        ))
    }
}

/// Build a shell-free launch plan for a URL or desktop application query.
pub fn launch_plan(target: &str, apps: &[DesktopEntry], has_gtk_launch: bool) -> Result<LaunchPlan, String> {
    launch_plan_with_mime(target, apps, has_gtk_launch, |_| None)
}

fn command_in_path(name: &str) -> bool {
    let Some(path_var) = std::env::var_os("PATH") else {
        return false;
    };
    std::env::split_paths(&path_var).any(|dir| {
        let candidate = dir.join(name);
        candidate.is_file()
    })
}

fn configure_detached_command(program: &str, args: &[String]) -> Command {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    for var in APPIMAGE_ENV_VARS {
        cmd.env_remove(var);
    }
    cmd
}

fn spawn_detached(program: &str, args: &[String]) -> Result<(), String> {
    configure_detached_command(program, args)
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("open_failed: could not launch {program}: {e}"))
}

fn spawn_checked(program: &str, args: &[String], wait_ms: u64) -> Result<(), String> {
    let mut child = configure_detached_command(program, args)
        .spawn()
        .map_err(|e| format!("open_failed: could not launch {program}: {e}"))?;
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(wait_ms);
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => {
                return Err(format!(
                    "open_failed: {program} exited with status {}",
                    status.code().map(|c| c.to_string()).unwrap_or_else(|| "signal".into())
                ));
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    return Ok(());
                }
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
            Err(e) => return Err(format!("open_failed: failed waiting for {program}: {e}")),
        }
    }
}

/// Window entry reported by KWin's `/WindowsRunner` (`org.kde.krunner1.Match`).
#[derive(Debug, Clone, PartialEq)]
pub struct KWinWindowMatch {
    pub id: String,
    pub title: String,
    pub icon: String,
    pub relevance: f64,
}

fn is_excluded_window(m: &KWinWindowMatch) -> bool {
    let icon_l = m.icon.to_ascii_lowercase();
    let title_l = m.title.to_ascii_lowercase();
    icon_l.contains("freefall") || icon_l == FREEFALL_ID || title_l == "freefall" || title_l.starts_with("freefall ")
}

fn app_match_tokens(entry: &DesktopEntry, query: &str) -> (Vec<String>, Vec<String>) {
    let mut id_tokens = Vec::new();
    let mut name_tokens = Vec::new();
    let push_uniq = |vec: &mut Vec<String>, s: String| {
        if !s.is_empty() && !vec.contains(&s) {
            vec.push(s);
        }
    };

    push_uniq(&mut id_tokens, entry.desktop_id.to_ascii_lowercase());
    push_uniq(&mut id_tokens, normalize(&entry.desktop_id));
    let stem = desktop_id_stem(&entry.desktop_id);
    push_uniq(&mut id_tokens, stem.to_ascii_lowercase());
    push_uniq(&mut id_tokens, normalize(stem));
    if !entry.startup_wm_class.is_empty() {
        push_uniq(&mut id_tokens, entry.startup_wm_class.to_ascii_lowercase());
        push_uniq(&mut id_tokens, normalize(&entry.startup_wm_class));
    }
    let exe = exec_basename(&entry.exec);
    if !exe.is_empty() {
        push_uniq(&mut id_tokens, exe.to_ascii_lowercase());
        push_uniq(&mut id_tokens, normalize(&exe));
    }

    push_uniq(&mut name_tokens, normalize(&entry.name));
    push_uniq(&mut name_tokens, normalize(&entry.localized_name));
    for n in &entry.all_names {
        push_uniq(&mut name_tokens, normalize(n));
    }
    push_uniq(&mut name_tokens, normalize(query));
    for n in name_tokens.clone() {
        push_uniq(&mut id_tokens, n);
    }
    (id_tokens, name_tokens)
}

fn title_ends_with_app(title: &str, app_norm: &str) -> bool {
    if app_norm.is_empty() {
        return false;
    }
    let t_norm = normalize(title);
    if t_norm == app_norm {
        return true;
    }
    for sep in [" — ", " - ", " – "] {
        if let Some((_, suffix)) = title.rsplit_once(sep)
            && normalize(suffix) == app_norm
        {
            return true;
        }
    }
    false
}

/// Select the best KWin `/WindowsRunner` match for `entry`, rejecting unrelated
/// apps (such as an IDE/chat window whose title merely mentions the app name)
/// and always excluding Freefall itself.
pub fn select_kwin_window_match<'a>(
    matches: &'a [KWinWindowMatch],
    entry: &DesktopEntry,
    query: &str,
) -> Option<&'a KWinWindowMatch> {
    let (id_tokens, name_tokens) = app_match_tokens(entry, query);
    let mut best: Option<(i32, f64, &'a KWinWindowMatch)> = None;

    for m in matches {
        if m.id.is_empty() || is_excluded_window(m) {
            continue;
        }
        let icon_raw = m.icon.trim().to_ascii_lowercase();
        let icon_norm = normalize(&m.icon);
        let icon_matched = !icon_raw.is_empty() && id_tokens.iter().any(|tok| icon_raw == *tok || icon_norm == *tok);
        let title_exact = name_tokens.iter().any(|tok| title_ends_with_app(&m.title, tok));

        // why: WindowsRunner searches window titles too, so an IDE/editor window
        // titled "freefall / Análisis Telegram" must never be selected unless its
        // own icon matches the target app or its icon is empty with an exact suffix.
        let tier = if icon_matched && title_exact {
            300
        } else if icon_matched {
            200
        } else if icon_raw.is_empty() && title_exact {
            100
        } else {
            continue;
        };

        let replace = match best {
            None => true,
            Some((bt, br, _)) => tier > bt || (tier == bt && m.relevance > br),
        };
        if replace {
            best = Some((tier, m.relevance, m));
        }
    }
    best.map(|(_, _, m)| m)
}

#[cfg(target_os = "linux")]
mod kwin {
    use super::*;
    use zbus::blocking::Connection;
    use zbus::zvariant::{OwnedValue, Value};

    const KWIN_DEST: &str = "org.kde.KWin";
    const RUNNER_PATH: &str = "/WindowsRunner";
    const RUNNER_IFACE: &str = "org.kde.krunner1";

    fn value_to_f64(v: &Value<'_>) -> Option<f64> {
        match v {
            Value::F64(f) => Some(*f),
            Value::I32(i) => Some(*i as f64),
            Value::U32(u) => Some(*u as f64),
            _ => None,
        }
    }

    fn decode_krunner_matches(val: &OwnedValue) -> Vec<KWinWindowMatch> {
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
            out.push(KWinWindowMatch {
                id,
                title,
                icon,
                relevance,
            });
        }
        out
    }

    fn query_runner(conn: &Connection, query: &str) -> Vec<KWinWindowMatch> {
        let Ok(reply) = conn.call_method(Some(KWIN_DEST), RUNNER_PATH, Some(RUNNER_IFACE), "Match", &(query,)) else {
            return Vec::new();
        };
        let Ok(body) = reply.body().deserialize::<OwnedValue>() else {
            return Vec::new();
        };
        decode_krunner_matches(&body)
    }

    fn run_match(conn: &Connection, match_id: &str) -> bool {
        conn.call_method(Some(KWIN_DEST), RUNNER_PATH, Some(RUNNER_IFACE), "Run", &(match_id, ""))
            .is_ok()
    }

    pub fn activate_window(entry: &DesktopEntry, query: &str) -> bool {
        let Ok(conn) = Connection::session() else {
            return false;
        };
        let mut queries = Vec::new();
        for cand in [entry.display_name(), entry.name.as_str(), query] {
            let trimmed = cand.trim();
            if !trimmed.is_empty() && !queries.contains(&trimmed) {
                queries.push(trimmed);
            }
        }
        let exe = exec_basename(&entry.exec);
        if !exe.is_empty() && !queries.contains(&exe.as_str()) {
            queries.push(exe.as_str());
        }
        for q in queries {
            let matches = query_runner(&conn, q);
            if let Some(best) = select_kwin_window_match(&matches, entry, query) {
                return run_match(&conn, &best.id);
            }
        }
        false
    }

    pub fn wait_and_activate(entry: &DesktopEntry, query: &str, timeout_ms: u64) -> bool {
        let deadline = std::time::Instant::now() + std::time::Duration::from_millis(timeout_ms);
        loop {
            if activate_window(entry, query) {
                return true;
            }
            if std::time::Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(std::time::Duration::from_millis(150));
        }
    }

    pub fn raise_browser_after_url(apps: &[DesktopEntry], timeout_ms: u64) -> bool {
        let mut candidates: Vec<&DesktopEntry> = Vec::new();
        if let Some(default_id) = lookup_xdg_mime_default("x-scheme-handler/https")
            && let Some(entry) = resolve_xdg_mime_entry(&default_id, apps)
        {
            candidates.push(entry);
        }
        for entry in apps {
            if entry
                .categories
                .split_whitespace()
                .any(|c| c.eq_ignore_ascii_case("WebBrowser"))
                && !candidates.iter().any(|c| c.desktop_id == entry.desktop_id)
            {
                candidates.push(entry);
            }
        }
        if candidates.is_empty() {
            return false;
        }
        let deadline = std::time::Instant::now() + std::time::Duration::from_millis(timeout_ms);
        loop {
            for entry in &candidates {
                if activate_window(entry, entry.display_name()) {
                    return true;
                }
            }
            if std::time::Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(std::time::Duration::from_millis(150));
        }
    }
}

/// Real Linux launcher using `xdg-open` for URLs and `gtk-launch` (with
/// shell-free `Exec=` fallback) for desktop applications.
pub struct LinuxLauncher;

impl Launcher for LinuxLauncher {
    fn open(&self, target: &str) -> Result<String, String> {
        let apps = discover_apps(&default_app_dirs(), &locale_candidates());
        let has_gtk_launch = command_in_path("gtk-launch");
        let trimmed = target.trim();
        let plan = launch_plan_with_mime(target, &apps, has_gtk_launch, lookup_xdg_mime_default)?;
        match plan {
            LaunchPlan::Url(url) => {
                spawn_detached("xdg-open", std::slice::from_ref(&url))?;
                #[cfg(target_os = "linux")]
                {
                    let _ = kwin::raise_browser_after_url(&apps, 1500);
                }
                Ok(url)
            }
            LaunchPlan::App {
                display_name,
                program,
                args,
            } => {
                let matched_entry = find_target_entry(trimmed, &apps, lookup_xdg_mime_default);
                #[cfg(target_os = "linux")]
                if let Some(entry) = matched_entry
                    && kwin::activate_window(entry, trimmed)
                {
                    return Ok(display_name);
                }
                if program == "gtk-launch" {
                    if let Err(_err) = spawn_checked(&program, &args, 350)
                        && let Some(entry) = matched_entry
                        && let Ok(LaunchPlan::App {
                            display_name: fb_name,
                            program: fb_prog,
                            args: fb_args,
                        }) = app_exec_fallback(entry)
                    {
                        spawn_detached(&fb_prog, &fb_args)?;
                        #[cfg(target_os = "linux")]
                        let _ = kwin::wait_and_activate(entry, trimmed, 2500);
                        return Ok(fb_name);
                    }
                    #[cfg(target_os = "linux")]
                    if let Some(entry) = matched_entry {
                        let _ = kwin::wait_and_activate(entry, trimmed, 2500);
                    }
                    return Ok(display_name);
                }
                spawn_detached(&program, &args)?;
                #[cfg(target_os = "linux")]
                if let Some(entry) = matched_entry {
                    let _ = kwin::wait_and_activate(entry, trimmed, 2500);
                }
                Ok(display_name)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("freefall-launcher-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write_desktop(root: &Path, rel: &str, body: &str) {
        let path = root.join(rel);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(path, body).unwrap();
    }

    #[test]
    fn url_validation_accepts_http_https_and_bare_domains_and_rejects_unsafe_schemes() {
        assert_eq!(validate_url("https://renfe.es"), Ok("https://renfe.es".into()));
        assert_eq!(
            validate_url("HTTPS://mercadona.es/buscar?q=leche"),
            Ok("https://mercadona.es/buscar?q=leche".into())
        );
        assert_eq!(
            validate_url("http://localhost:8080/health"),
            Ok("http://localhost:8080/health".into())
        );
        assert_eq!(validate_url("renfe.es"), Ok("https://renfe.es".into()));
        assert_eq!(
            validate_url("figma.com/files/recent"),
            Ok("https://figma.com/files/recent".into())
        );

        for bad in [
            "",
            "   ",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ssh://root@example.com",
            "ftp://example.com/file",
            "https://example.com\n--evil",
            "https://example.com\r\nfoo",
            "https://example.com/with space",
            "https://",
            "not a url",
            "justoneword",
        ] {
            assert!(validate_url(bad).is_err(), "should reject {bad:?}");
        }
    }

    #[test]
    fn discover_apps_filters_hidden_nodisplay_non_app_and_freefall() {
        let dir = temp_dir("discover");
        write_desktop(
            &dir,
            "org.telegram.desktop.desktop",
            "[Desktop Entry]\nType=Application\nName=Telegram\nName[es]=Telegram\nGenericName=Messaging\nExec=telegram-desktop -- %u\nStartupWMClass=TelegramDesktop\nKeywords=chat;messenger;\n\n[Desktop Action Quit]\nName=Quit\nExec=telegram-desktop -quit\n",
        );
        write_desktop(
            &dir,
            "hidden.desktop",
            "[Desktop Entry]\nType=Application\nName=Hidden App\nExec=hidden\nHidden=true\n",
        );
        write_desktop(
            &dir,
            "nodisplay.desktop",
            "[Desktop Entry]\nType=Application\nName=Internal\nExec=internal\nNoDisplay=true\n",
        );
        write_desktop(
            &dir,
            "ai.freefall.app.desktop",
            "[Desktop Entry]\nType=Application\nName=Freefall\nExec=freefall-linux\n",
        );
        write_desktop(
            &dir,
            "link.desktop",
            "[Desktop Entry]\nType=Link\nName=Docs\nURL=https://example.com\n",
        );
        write_desktop(
            &dir,
            "kde/org.kde.dolphin.desktop",
            "[Desktop Entry]\nType=Application\nName=Dolphin\nName[es]=Dolphin\nGenericName=File Manager\nGenericName[es]=Gestor de archivos\nExec=dolphin %u\n",
        );

        let apps = discover_apps(std::slice::from_ref(&dir), &["es_ES".into(), "es".into()]);
        let ids: Vec<&str> = apps.iter().map(|a| a.desktop_id.as_str()).collect();
        assert_eq!(ids, vec!["kde-org.kde.dolphin", "org.telegram.desktop"]);
        let tg = apps.iter().find(|a| a.desktop_id == "org.telegram.desktop").unwrap();
        assert_eq!(tg.exec, "telegram-desktop -- %u");
        assert_eq!(tg.startup_wm_class, "TelegramDesktop");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn find_best_app_uses_xdg_metadata_without_hardcoded_aliases() {
        let dir = temp_dir("metadata");
        write_desktop(
            &dir,
            "org.kde.plasma-systemmonitor.desktop",
            "[Desktop Entry]\nType=Application\nName=System Monitor\nName[es]=Monitor del sistema\nGenericName=System Monitor\nGenericName[fr]=Moniteur système\nKeywords=tasks;processes;\nKeywords[es]=procesos;cpu;\nCategories=System;Monitor;\nExec=plasma-systemmonitor\nStartupWMClass=plasma-systemmonitor\n",
        );
        write_desktop(
            &dir,
            "org.example.custombrowser.desktop",
            "[Desktop Entry]\nType=Application\nName=Zenith Browser\nGenericName=Web Browser\nGenericName[es]=Navegador web\nKeywords=internet;web;\nCategories=Network;WebBrowser;\nExec=/usr/bin/zenith-bin %U\nStartupWMClass=ZenithClass\n",
        );
        write_desktop(
            &dir,
            "org.kde.dolphin.desktop",
            "[Desktop Entry]\nType=Application\nName=Dolphin\nGenericName=File Manager\nGenericName[es]=Gestor de archivos\nCategories=System;FileManager;\nExec=dolphin %u\n",
        );
        write_desktop(
            &dir,
            "org.kde.konsole.desktop",
            "[Desktop Entry]\nType=Application\nName=Konsole\nGenericName=Terminal\nKeywords=shell;terminal;\nCategories=System;TerminalEmulator;\nExec=konsole %f\n",
        );

        let apps = discover_apps(std::slice::from_ref(&dir), &[]);
        // Name[*] across locales even when active locale list is empty.
        assert_eq!(
            find_best_app("Monitor del sistema", &apps).unwrap().desktop_id,
            "org.kde.plasma-systemmonitor"
        );
        // GenericName[*] across locales.
        assert_eq!(
            find_best_app("Moniteur système", &apps).unwrap().desktop_id,
            "org.kde.plasma-systemmonitor"
        );
        assert_eq!(
            find_best_app("Gestor de archivos", &apps).unwrap().desktop_id,
            "org.kde.dolphin"
        );
        // Keywords[*].
        assert_eq!(
            find_best_app("procesos", &apps).unwrap().desktop_id,
            "org.kde.plasma-systemmonitor"
        );
        // Categories.
        assert_eq!(
            find_best_app("WebBrowser", &apps).unwrap().desktop_id,
            "org.example.custombrowser"
        );
        // StartupWMClass.
        assert_eq!(
            find_best_app("ZenithClass", &apps).unwrap().desktop_id,
            "org.example.custombrowser"
        );
        // Desktop id stem.
        assert_eq!(find_best_app("dolphin", &apps).unwrap().desktop_id, "org.kde.dolphin");
        // Exec binary basename.
        assert_eq!(
            find_best_app("zenith-bin", &apps).unwrap().desktop_id,
            "org.example.custombrowser"
        );
        assert!(find_best_app("", &apps).is_none());
        assert!(find_best_app("zzzz-nonexistent", &apps).is_none());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn xdg_mime_role_lookup_selects_user_default_without_brand_hardcoding() {
        let apps = vec![
            DesktopEntry {
                desktop_id: "org.alpha.browser".into(),
                name: "Alpha".into(),
                generic_name: "Web Browser".into(),
                exec: "alpha %U".into(),
                categories: "Network WebBrowser".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.beta.browser".into(),
                name: "Beta".into(),
                generic_name: "Web Browser".into(),
                exec: "beta %U".into(),
                categories: "Network WebBrowser".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.kde.dolphin".into(),
                name: "Dolphin".into(),
                generic_name: "File Manager".into(),
                exec: "dolphin %u".into(),
                ..Default::default()
            },
        ];

        assert_eq!(role_mime_type("browser"), Some("x-scheme-handler/https"));
        assert_eq!(role_mime_type("navegador"), Some("x-scheme-handler/https"));
        assert_eq!(role_mime_type("archivos"), Some("inode/directory"));
        assert_eq!(role_mime_type("text editor"), Some("text/plain"));
        assert_eq!(role_mime_type("unknown"), None);

        assert_eq!(
            resolve_xdg_mime_entry("org.beta.browser.desktop\n", &apps)
                .unwrap()
                .desktop_id,
            "org.beta.browser"
        );
        assert!(resolve_xdg_mime_entry("missing.desktop", &apps).is_none());

        let plan = launch_plan_with_mime("navegador", &apps, true, |mime| {
            (mime == "x-scheme-handler/https").then(|| "org.beta.browser.desktop".into())
        });
        assert_eq!(
            plan,
            Ok(LaunchPlan::App {
                display_name: "Beta".into(),
                program: "gtk-launch".into(),
                args: vec!["org.beta.browser.desktop".into()],
            })
        );
    }

    #[test]
    fn app_not_found_includes_top_three_closest_installed_entries() {
        let apps = vec![
            DesktopEntry {
                desktop_id: "org.kde.konsole".into(),
                name: "Konsole".into(),
                exec: "konsole".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.kde.kate".into(),
                name: "Kate".into(),
                exec: "kate".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.kde.kwrite".into(),
                name: "KWrite".into(),
                exec: "kwrite".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.kde.kalk".into(),
                name: "Kalk".into(),
                exec: "kalk".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.example.konsol".into(),
                name: "Konsoler".into(),
                exec: "konsoler".into(),
                ..Default::default()
            },
            DesktopEntry {
                desktop_id: "org.example.console".into(),
                name: "ConsoleX".into(),
                exec: "consolex".into(),
                ..Default::default()
            },
        ];

        let err = launch_plan("konzolex", &apps, true).unwrap_err();
        assert!(err.starts_with("app_not_found:"), "{err}");
        assert!(err.contains("closest installed: ["), "{err}");
        let start = err.find('[').unwrap() + 1;
        let end = err.rfind(']').unwrap();
        let suggestions: Vec<&str> = err[start..end].split(", ").collect();
        assert_eq!(suggestions.len(), 3, "{err}");
        assert!(suggestions.contains(&"Konsole"), "{err}");
    }

    #[test]
    fn tokenize_exec_unquotes_and_strips_desktop_field_codes() {
        assert_eq!(
            tokenize_exec(r#""/opt/My App/bin" --flag=%U %u %f %F %i %c %k "arg with space" %%100"#),
            vec!["/opt/My App/bin", "--flag=", "arg with space", "%100"]
        );
        assert_eq!(tokenize_exec("telegram-desktop -- %U"), vec!["telegram-desktop", "--"]);
        assert_eq!(
            tokenize_exec(r#"env FOO=bar /usr/bin/app --mode='fast run' %f"#),
            vec!["env", "FOO=bar", "/usr/bin/app", "--mode=fast run"]
        );
    }

    #[test]
    fn launch_plan_prefers_gtk_launch_then_exec_fallback_and_handles_urls() {
        let apps = vec![DesktopEntry {
            desktop_id: "org.telegram.desktop".into(),
            name: "Telegram".into(),
            generic_name: "Messaging".into(),
            exec: "/usr/bin/telegram-desktop %U".into(),
            startup_wm_class: "TelegramDesktop".into(),
            dbus_activatable: true,
            ..Default::default()
        }];

        assert_eq!(
            launch_plan("Telegram", &apps, true),
            Ok(LaunchPlan::App {
                display_name: "Telegram".into(),
                program: "gtk-launch".into(),
                args: vec!["org.telegram.desktop.desktop".into()],
            })
        );
        assert_eq!(
            launch_plan("Telegram", &apps, false),
            Ok(LaunchPlan::App {
                display_name: "Telegram".into(),
                program: "/usr/bin/telegram-desktop".into(),
                args: vec![],
            })
        );
        assert_eq!(
            launch_plan("https://renfe.es", &apps, true),
            Ok(LaunchPlan::Url("https://renfe.es".into()))
        );
        assert_eq!(
            launch_plan("renfe.es", &apps, true),
            Ok(LaunchPlan::Url("https://renfe.es".into()))
        );
        assert!(launch_plan("file:///etc/passwd", &apps, true).is_err());
        assert!(launch_plan("javascript:alert(1)", &apps, true).is_err());
        assert!(launch_plan("unknown app name", &apps, true).is_err());
    }

    #[test]
    fn gtk_launch_id_appends_desktop_suffix() {
        assert_eq!(gtk_launch_id("org.telegram.desktop"), "org.telegram.desktop.desktop");
        assert_eq!(gtk_launch_id("org.kde.dolphin"), "org.kde.dolphin.desktop");
    }

    #[test]
    fn spawn_checked_reports_nonzero_exit_and_scrubs_appimage_env() {
        let args = vec!["-c".to_string(), "exit 2".to_string()];
        assert!(spawn_checked("/bin/sh", &args, 300).is_err());
        let ok_args = vec![
            "-c".to_string(),
            "test -z \"${APPIMAGE:-}\" && test -z \"${APPDIR:-}\"".to_string(),
        ];
        assert!(spawn_checked("/bin/sh", &ok_args, 300).is_ok());
    }

    #[test]
    fn select_kwin_window_match_prefers_target_and_rejects_unrelated_windows() {
        let tg = DesktopEntry {
            desktop_id: "org.telegram.desktop".into(),
            name: "Telegram".into(),
            generic_name: "Messaging".into(),
            exec: "Telegram -- %U".into(),
            startup_wm_class: "TelegramDesktop".into(),
            keywords: "chat".into(),
            dbus_activatable: true,
            ..Default::default()
        };
        let matches = vec![
            KWinWindowMatch {
                id: "ide".into(),
                title: "freefall / Análisis Telegram — Antigravity".into(),
                icon: "antigravity".into(),
                relevance: 0.9,
            },
            KWinWindowMatch {
                id: "ff".into(),
                title: "Freefall".into(),
                icon: "ai.freefall.app".into(),
                relevance: 1.0,
            },
            KWinWindowMatch {
                id: "tg".into(),
                title: "Telegram".into(),
                icon: "org.telegram.desktop".into(),
                relevance: 0.8,
            },
        ];
        assert_eq!(select_kwin_window_match(&matches, &tg, "Telegram").unwrap().id, "tg");

        let only_ide = vec![KWinWindowMatch {
            id: "ide".into(),
            title: "Análisis de Telegram".into(),
            icon: String::new(),
            relevance: 0.8,
        }];
        assert!(select_kwin_window_match(&only_ide, &tg, "Telegram").is_none());

        let suffix_only = vec![KWinWindowMatch {
            id: "tg-chat".into(),
            title: "Saved Messages — Telegram".into(),
            icon: String::new(),
            relevance: 0.6,
        }];
        assert_eq!(
            select_kwin_window_match(&suffix_only, &tg, "telegram").unwrap().id,
            "tg-chat"
        );
    }

    #[test]
    fn select_kwin_window_match_handles_kde_and_brave_apps() {
        let dolphin = DesktopEntry {
            desktop_id: "org.kde.dolphin".into(),
            name: "Dolphin".into(),
            localized_name: "Dolphin".into(),
            generic_name: "File Manager".into(),
            exec: "dolphin %u".into(),
            startup_wm_class: "dolphin".into(),
            dbus_activatable: true,
            ..Default::default()
        };
        let brave = DesktopEntry {
            desktop_id: "brave-origin".into(),
            name: "Brave Origin".into(),
            generic_name: "Web Browser".into(),
            exec: "/usr/bin/brave-origin-stable %U".into(),
            startup_wm_class: "brave-origin".into(),
            ..Default::default()
        };
        let d_matches = vec![KWinWindowMatch {
            id: "d1".into(),
            title: "Documentos — Dolphin".into(),
            icon: "org.kde.dolphin".into(),
            relevance: 0.8,
        }];
        assert_eq!(
            select_kwin_window_match(&d_matches, &dolphin, "dolphin").unwrap().id,
            "d1"
        );

        let b_matches = vec![KWinWindowMatch {
            id: "b1".into(),
            title: "Wikipedia - Brave Origin".into(),
            icon: "brave-origin".into(),
            relevance: 0.8,
        }];
        assert_eq!(select_kwin_window_match(&b_matches, &brave, "brave").unwrap().id, "b1");
    }
}
