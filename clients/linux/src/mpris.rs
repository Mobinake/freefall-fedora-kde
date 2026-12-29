//! Best-effort MPRIS2 media player discovery and idempotent control over D-Bus,
//! plus PipeWire audio output activity inspection via `wpctl status`.
//!
//! Never calls `PlayPause` (toggle) — every playback command maps to its
//! strictly idempotent MPRIS2 method (`Play`, `Pause`, `Next`, `Previous`, `Seek`).

use freefall_client_core::protocol::MediaPlayerState;

/// Bus name prefix shared by all MPRIS2 media players.
pub const MPRIS_BUS_PREFIX: &str = "org.mpris.MediaPlayer2.";
/// Cap on inspected MPRIS2 players so frame capture stays bounded.
pub const MAX_PLAYERS: usize = 8;

/// Strictly idempotent media control actions (no toggle).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MediaAction {
    Play,
    Pause,
    Next,
    Previous,
    Seek,
}

impl MediaAction {
    /// MPRIS2 `org.mpris.MediaPlayer2.Player` D-Bus method name.
    pub fn method_name(self) -> &'static str {
        match self {
            MediaAction::Play => "Play",
            MediaAction::Pause => "Pause",
            MediaAction::Next => "Next",
            MediaAction::Previous => "Previous",
            MediaAction::Seek => "Seek",
        }
    }
}

/// Discovered MPRIS2 player endpoint and its last-read playback state.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlayerEndpoint {
    pub bus_name: String,
    pub player: String,
    pub status: String,
    pub title: Option<String>,
}

impl PlayerEndpoint {
    pub fn to_state(&self) -> MediaPlayerState {
        MediaPlayerState {
            player: self.player.clone(),
            status: self.status.clone(),
            title: self.title.clone(),
        }
    }
}

/// Normalize an MPRIS2 bus name into a short lowercase player name.
///
/// Examples:
/// - `org.mpris.MediaPlayer2.firefox.instance_1_2` -> `firefox`
/// - `org.mpris.MediaPlayer2.chromium.instance1234` -> `chromium`
/// - `org.mpris.MediaPlayer2.spotify` -> `spotify`
pub fn normalize_player_name(bus_name: &str) -> String {
    let trimmed = bus_name.trim();
    let stripped = trimmed.strip_prefix(MPRIS_BUS_PREFIX).unwrap_or(trimmed);
    let without_instance = if let Some((head, tail)) = stripped.split_once(".instance")
        && !head.is_empty()
        && (tail.is_empty()
            || tail.starts_with('_')
            || tail.starts_with('.')
            || tail.starts_with('-')
            || tail.as_bytes()[0].is_ascii_digit())
    {
        head
    } else {
        stripped
    };
    without_instance.to_ascii_lowercase()
}

/// Convert seconds into MPRIS2 `Seek` microseconds (`i64`).
pub fn seconds_to_micros(seconds: f64) -> Result<i64, String> {
    if !seconds.is_finite() {
        return Err("bad_command: media seek seconds must be finite".into());
    }
    let micros = seconds * 1_000_000.0;
    if !micros.is_finite() {
        return Err("bad_command: media seek offset out of range".into());
    }
    Ok(micros.clamp(i64::MIN as f64, i64::MAX as f64) as i64)
}

/// Deterministically select an MPRIS2 player for `action`.
///
/// - When `requested` is `Some(name)`: match exact short name, exact bus name,
///   then substring on short name (all case-insensitive).
/// - When `requested` is `None`:
///   - `Play`: prefer the first `Paused` player, then the first `Stopped` player.
///   - `Pause`/`Next`/`Previous`/`Seek`: pick the first `Playing` player.
pub fn select_player<'a>(
    players: &'a [PlayerEndpoint],
    requested: Option<&str>,
    action: MediaAction,
) -> Option<&'a PlayerEndpoint> {
    if let Some(raw) = requested.map(str::trim).filter(|s| !s.is_empty()) {
        let req = raw.to_ascii_lowercase();
        let req_norm = normalize_player_name(&req);
        if let Some(exact) = players.iter().find(|p| p.player.eq_ignore_ascii_case(&req_norm)) {
            return Some(exact);
        }
        if let Some(by_bus) = players.iter().find(|p| p.bus_name.eq_ignore_ascii_case(&req)) {
            return Some(by_bus);
        }
        return players
            .iter()
            .find(|p| p.player.to_ascii_lowercase().contains(&req_norm));
    }
    match action {
        MediaAction::Play => players
            .iter()
            .find(|p| p.status.eq_ignore_ascii_case("Paused"))
            .or_else(|| players.iter().find(|p| p.status.eq_ignore_ascii_case("Stopped"))),
        MediaAction::Pause | MediaAction::Next | MediaAction::Previous | MediaAction::Seek => {
            players.iter().find(|p| p.status.eq_ignore_ascii_case("Playing"))
        }
    }
}

/// Parse `wpctl status` stdout and return whether any stream under
/// `Audio` -> `Streams:` is currently `[active]`.
pub fn parse_wpctl_audio_active(stdout: &str) -> bool {
    let mut in_audio = false;
    let mut in_streams = false;
    for raw_line in stdout.lines() {
        let line = raw_line.trim_end();
        let trimmed = line.trim();
        if trimmed.is_empty() {
            in_streams = false;
            continue;
        }
        // Top-level section headers in `wpctl status` start at column 0.
        if !line.starts_with(char::is_whitespace) {
            in_audio = trimmed.eq_ignore_ascii_case("Audio");
            in_streams = false;
            continue;
        }
        if !in_audio {
            continue;
        }
        let after_ws = line.trim_start();
        if let Some(header) = after_ws
            .strip_prefix("├─")
            .or_else(|| after_ws.strip_prefix("└─"))
            .or_else(|| after_ws.strip_prefix("+-"))
            .or_else(|| after_ws.strip_prefix("`-"))
        {
            in_streams = header.trim().starts_with("Streams:");
            continue;
        }
        if in_streams && line.to_ascii_lowercase().contains("[active]") {
            return true;
        }
    }
    false
}

#[cfg(target_os = "linux")]
mod linux_mpris {
    use super::*;
    use std::collections::HashMap;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};
    use zbus::blocking::Connection;
    use zbus::zvariant::{OwnedValue, Value};

    const DBUS_DEST: &str = "org.freedesktop.DBus";
    const DBUS_PATH: &str = "/org/freedesktop/DBus";
    const DBUS_IFACE: &str = "org.freedesktop.DBus";
    const PROPS_IFACE: &str = "org.freedesktop.DBus.Properties";
    const MPRIS_PATH: &str = "/org/mpris/MediaPlayer2";
    const MPRIS_PLAYER_IFACE: &str = "org.mpris.MediaPlayer2.Player";
    const DBUS_TIMEOUT: Duration = Duration::from_millis(150);
    const WPCTL_TIMEOUT: Duration = Duration::from_millis(150);

    fn connect_session() -> Result<Connection, String> {
        zbus::blocking::connection::Builder::session()
            .map_err(|e| e.to_string())?
            .method_timeout(DBUS_TIMEOUT)
            .build()
            .map_err(|e| e.to_string())
    }

    fn get_property(conn: &Connection, dest: &str, prop: &str) -> Result<OwnedValue, String> {
        conn.call_method(
            Some(dest),
            MPRIS_PATH,
            Some(PROPS_IFACE),
            "Get",
            &(MPRIS_PLAYER_IFACE, prop),
        )
        .map_err(|e| e.to_string())?
        .body()
        .deserialize()
        .map_err(|e| e.to_string())
    }

    fn extract_title(meta: OwnedValue) -> Option<String> {
        let map: HashMap<String, OwnedValue> = meta.try_into().ok()?;
        let val = map.get("xesam:title")?;
        let s = match &**val {
            Value::Str(s) => s.as_str().trim(),
            _ => return None,
        };
        (!s.is_empty()).then(|| s.to_string())
    }

    fn list_endpoints_on(conn: &Connection) -> Vec<PlayerEndpoint> {
        let Ok(reply) = conn.call_method(Some(DBUS_DEST), DBUS_PATH, Some(DBUS_IFACE), "ListNames", &()) else {
            return Vec::new();
        };
        let Ok(mut names) = reply.body().deserialize::<Vec<String>>() else {
            return Vec::new();
        };
        names.retain(|n| n.starts_with(MPRIS_BUS_PREFIX));
        names.sort();
        names.truncate(MAX_PLAYERS);

        let mut players = Vec::new();
        for bus_name in names {
            let status = match get_property(conn, &bus_name, "PlaybackStatus")
                .ok()
                .and_then(|v| match &*v {
                    Value::Str(s) => Some(s.as_str().to_string()),
                    _ => None,
                }) {
                Some(s) => s,
                None => continue,
            };
            let title = get_property(conn, &bus_name, "Metadata").ok().and_then(extract_title);
            players.push(PlayerEndpoint {
                player: normalize_player_name(&bus_name),
                bus_name,
                status,
                title,
            });
        }
        players
    }

    pub fn list_players() -> Vec<MediaPlayerState> {
        let Ok(conn) = connect_session() else {
            return Vec::new();
        };
        list_endpoints_on(&conn).iter().map(PlayerEndpoint::to_state).collect()
    }

    pub fn execute(action: MediaAction, requested: Option<&str>, seconds: Option<f64>) -> Result<String, String> {
        let conn = connect_session().map_err(|e| format!("mpris_unavailable: {e}"))?;
        let players = list_endpoints_on(&conn);
        let target = select_player(&players, requested, action).ok_or_else(|| match requested {
            Some(name) if !name.trim().is_empty() => format!("mpris_player_not_found: {name}"),
            _ => format!("mpris_no_player: no suitable player for {}", action.method_name()),
        })?;
        match action {
            MediaAction::Seek => {
                let micros = seconds_to_micros(seconds.unwrap_or(0.0))?;
                conn.call_method(
                    Some(target.bus_name.as_str()),
                    MPRIS_PATH,
                    Some(MPRIS_PLAYER_IFACE),
                    action.method_name(),
                    &(micros,),
                )
                .map_err(|e| format!("mpris_failed: {e}"))?;
            }
            MediaAction::Play | MediaAction::Pause | MediaAction::Next | MediaAction::Previous => {
                conn.call_method(
                    Some(target.bus_name.as_str()),
                    MPRIS_PATH,
                    Some(MPRIS_PLAYER_IFACE),
                    action.method_name(),
                    &(),
                )
                .map_err(|e| format!("mpris_failed: {e}"))?;
            }
        }
        Ok(target.player.clone())
    }

    pub fn audio_active() -> Option<bool> {
        let mut child = Command::new("wpctl")
            .arg("status")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let deadline = Instant::now() + WPCTL_TIMEOUT;
        loop {
            match child.try_wait().ok()? {
                Some(status) => {
                    let output = child.wait_with_output().ok()?;
                    if !status.success() {
                        return None;
                    }
                    let stdout = String::from_utf8(output.stdout).ok()?;
                    return Some(parse_wpctl_audio_active(&stdout));
                }
                None if Instant::now() >= deadline => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                None => std::thread::sleep(Duration::from_millis(5)),
            }
        }
    }
}

/// List up to [`MAX_PLAYERS`] MPRIS2 media players (best-effort, never stalls capture).
pub fn list_players() -> Vec<MediaPlayerState> {
    #[cfg(target_os = "linux")]
    {
        linux_mpris::list_players()
    }
    #[cfg(not(target_os = "linux"))]
    {
        Vec::new()
    }
}

/// Best-effort PipeWire audio stream activity via `wpctl status`.
pub fn audio_active() -> Option<bool> {
    #[cfg(target_os = "linux")]
    {
        linux_mpris::audio_active()
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}

/// Execute an idempotent MPRIS2 `Play` call.
pub fn play(player: Option<&str>) -> Result<String, String> {
    dispatch(MediaAction::Play, player, None)
}

/// Execute an idempotent MPRIS2 `Pause` call.
pub fn pause(player: Option<&str>) -> Result<String, String> {
    dispatch(MediaAction::Pause, player, None)
}

/// Execute an MPRIS2 `Next` call.
pub fn next(player: Option<&str>) -> Result<String, String> {
    dispatch(MediaAction::Next, player, None)
}

/// Execute an MPRIS2 `Previous` call.
pub fn previous(player: Option<&str>) -> Result<String, String> {
    dispatch(MediaAction::Previous, player, None)
}

/// Execute an MPRIS2 `Seek` call (offset in seconds, converted to microseconds).
pub fn seek(seconds: f64, player: Option<&str>) -> Result<String, String> {
    // Validate before touching D-Bus so bad offsets fail identically on every OS.
    let _ = seconds_to_micros(seconds)?;
    dispatch(MediaAction::Seek, player, Some(seconds))
}

fn dispatch(action: MediaAction, player: Option<&str>, seconds: Option<f64>) -> Result<String, String> {
    #[cfg(target_os = "linux")]
    {
        linux_mpris::execute(action, player, seconds)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (action, player, seconds);
        Err("mpris_unavailable: supported on Linux only".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ep(bus: &str, status: &str, title: Option<&str>) -> PlayerEndpoint {
        PlayerEndpoint {
            bus_name: bus.into(),
            player: normalize_player_name(bus),
            status: status.into(),
            title: title.map(str::to_string),
        }
    }

    #[test]
    fn normalizes_mpris_bus_names() {
        assert_eq!(
            normalize_player_name("org.mpris.MediaPlayer2.firefox.instance_1_2"),
            "firefox"
        );
        assert_eq!(
            normalize_player_name("org.mpris.MediaPlayer2.chromium.instance9876"),
            "chromium"
        );
        assert_eq!(normalize_player_name("org.mpris.MediaPlayer2.Spotify"), "spotify");
        assert_eq!(normalize_player_name("org.mpris.MediaPlayer2.vlc"), "vlc");
        assert_eq!(
            normalize_player_name("org.mpris.MediaPlayer2.plasma-browser-integration"),
            "plasma-browser-integration"
        );
    }

    #[test]
    fn media_actions_are_strictly_idempotent_and_never_play_pause() {
        for action in [
            MediaAction::Play,
            MediaAction::Pause,
            MediaAction::Next,
            MediaAction::Previous,
            MediaAction::Seek,
        ] {
            assert_ne!(action.method_name(), "PlayPause");
        }
        assert_eq!(MediaAction::Play.method_name(), "Play");
        assert_eq!(MediaAction::Pause.method_name(), "Pause");
        assert_eq!(MediaAction::Next.method_name(), "Next");
        assert_eq!(MediaAction::Previous.method_name(), "Previous");
        assert_eq!(MediaAction::Seek.method_name(), "Seek");
    }

    #[test]
    fn selects_player_deterministically_for_idempotent_actions() {
        let players = vec![
            ep("org.mpris.MediaPlayer2.spotify", "Stopped", Some("Track A")),
            ep("org.mpris.MediaPlayer2.firefox.instance_1_2", "Paused", Some("Video")),
            ep("org.mpris.MediaPlayer2.vlc", "Playing", Some("Movie")),
        ];
        // Play picks Paused before Stopped, never the already-Playing player.
        assert_eq!(
            select_player(&players, None, MediaAction::Play).unwrap().player,
            "firefox"
        );
        // Pause/Next/Previous/Seek pick the Playing player.
        for action in [
            MediaAction::Pause,
            MediaAction::Next,
            MediaAction::Previous,
            MediaAction::Seek,
        ] {
            assert_eq!(select_player(&players, None, action).unwrap().player, "vlc");
        }
        // Explicit player selection matches short name, bus name, or substring.
        assert_eq!(
            select_player(&players, Some("Spotify"), MediaAction::Play)
                .unwrap()
                .player,
            "spotify"
        );
        assert_eq!(
            select_player(
                &players,
                Some("org.mpris.MediaPlayer2.firefox.instance_1_2"),
                MediaAction::Pause
            )
            .unwrap()
            .player,
            "firefox"
        );
        assert_eq!(
            select_player(&players, Some("fire"), MediaAction::Play).unwrap().player,
            "firefox"
        );
        assert!(select_player(&players, Some("mpv"), MediaAction::Play).is_none());

        // Only Stopped available -> Play picks it; Pause returns None.
        let stopped_only = vec![ep("org.mpris.MediaPlayer2.mpv", "Stopped", None)];
        assert_eq!(
            select_player(&stopped_only, None, MediaAction::Play).unwrap().player,
            "mpv"
        );
        assert!(select_player(&stopped_only, None, MediaAction::Pause).is_none());

        // Only Playing available -> Play returns None (idempotent).
        let playing_only = vec![ep("org.mpris.MediaPlayer2.vlc", "Playing", None)];
        assert!(select_player(&playing_only, None, MediaAction::Play).is_none());
    }

    #[test]
    fn converts_seek_seconds_to_microseconds() {
        assert_eq!(seconds_to_micros(1.5), Ok(1_500_000));
        assert_eq!(seconds_to_micros(-10.0), Ok(-10_000_000));
        assert_eq!(seconds_to_micros(0.0), Ok(0));
        assert!(seconds_to_micros(f64::NAN).is_err());
        assert!(seconds_to_micros(f64::INFINITY).is_err());
        assert!(seconds_to_micros(f64::NEG_INFINITY).is_err());
    }

    #[test]
    fn parses_wpctl_audio_streams_active_state() {
        let active = r#"
PipeWire 'pipewire-0' [1.2.0]
Audio
 ├─ Devices:
 │      48. Built-in Audio [alsa]
 ├─ Sinks:
 │  *   52. Analog Stereo [vol: 0.70]
 └─ Streams:
        74. Firefox
             75. output_FL       > Analog:playback_FL	[active]
             76. output_FR       > Analog:playback_FR	[active]

Video
 └─ Streams:
"#;
        assert!(parse_wpctl_audio_active(active));

        let paused_audio_active_video = r#"
Audio
 ├─ Sinks:
 │  *   52. Analog Stereo [active]
 └─ Streams:
        80. Spotify
             81. output_FL       > Analog:playback_FL	[paused]

Video
 └─ Streams:
        90. Camera
             91. output_1        > Screen:input_1	[active]
"#;
        assert!(!parse_wpctl_audio_active(paused_audio_active_video));
        assert!(!parse_wpctl_audio_active(""));
        assert!(!parse_wpctl_audio_active("Audio\n └─ Streams:\n"));
    }
}
