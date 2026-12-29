"""Spanish instant commands: a deterministic grammar matched before any model call.

Supports tuteo, voseo (e.g. "bajá", "subí", "abrí", "cerrá", "volvé", "copiá",
"pegá", "cortá", "deshacé", "entrá"), and infinitives, with accent-insensitive
NFC matching. Every returned Intent produces ordinary command lines via
`instant.plan()` and runs through `SafetyGate` unchanged.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from .commands import MAX_TYPE_CHARS
from .instant import (
    DEFAULT_NOTCHES,
    MAX_NOTCHES,
    MAX_OPEN_CHARS,
    MAX_PAGES,
    NOTCH_PX,
    REPEAT_WINDOW_S,
    Intent,
    _home_folder,
    _quoted,
    is_browser,
)
from .open_links import instant_link
from .platforms import resolve_platform

_POLITE_PREFIX_ES = re.compile(
    r"^(?:(?:por\s+favor|hey\s+freefall|oye\s+freefall|che\s+freefall|freefall)[,\s]+)+",
    re.I,
)
_POLITE_SUFFIX_ES = re.compile(r"(?:[,\s]+por\s+favor)[.!?]*$", re.I)

_QUOTES = "\"'“”‘«»"
_OPEN_NAME_ES = re.compile(r"^[\w .'&+~/-]+$")

# Compound / task words that indicate a multi-step request for the planner.
_COMPOUND_ES = re.compile(
    r"\b(?:y|e|o|luego|despues|entonces|para|busca|buscar|escribe|escribir|"
    r"pon|pone|poner|click|clic|haz|hace|hacer|mira|mirar|con|en|de|del|al|"
    r"donde|cuando|que|como|si|pero|porque|sin|antes|hasta|mientras|ni|no)\b|[,;?!]"
)
_NOT_AN_OPEN_ES = frozenset(
    {
        "pestana",
        "una pestana",
        "nueva pestana",
        "ventana",
        "barra de busqueda",
        "esto",
        "eso",
        "todo",
        "aqui",
        "aca",
    }
)

_OPEN_CMD_ES = re.compile(
    r"^(?:abre|abr[ií]|abrir|entr[aá]\s+a|and[aá]\s+a)\s+(.+)$",
    re.I,
)

_NUM_ES = {"una": 1, "un": 1, "1": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5}

_TAB_NEXT_ES = re.compile(
    r"^(?:(?:ir|pasa(?:r)?|cambi[ae](?:r)?)\s+a\s+(?:la\s+)?)?"
    r"(?:siguiente\s+pestana|pestana\s+siguiente|proxima\s+pestana)$"
    r"|^cambi[ae](?:r)?\s+de\s+pestana$"
)
_TAB_PREV_ES = re.compile(
    r"^(?:(?:ir|vuelv[ae]|volv[ei](?:r)?|pasa(?:r)?)\s+a\s+(?:la\s+)?)?"
    r"(?:pestana\s+anterior|anterior\s+pestana)$"
)
_CLOSE_TAB_ES = re.compile(r"^(?:cierr[ae]|cerr[ae]|cerrar)\s+(?:(?:la|esta)\s+)?pestana$")
_NEW_TAB_ES = re.compile(
    r"^(?:(?:abr[ei]|abrir)\s+(?:una\s+)?)?(?:nueva\s+pestana|pestana\s+nueva)$"
    r"|^(?:abr[ei]|abrir)\s+una\s+pestana$"
)
_BACK_ES = re.compile(
    r"^(?:(?:ir\s+)?atras|vuelv[ae](?:\s+atras)?|volv[ei](?:r)?(?:\s+atras)?|regres[ae](?:r)?|pagina\s+anterior)$"
)
_FORWARD_ES = re.compile(r"^(?:(?:ir\s+)?adelante|avanz[ae](?:r)?|pagina\s+siguiente)$")
_RELOAD_ES = re.compile(r"^(?:recarg[ae]|recargar|actualiz[ae]|actualizar)(?:\s+(?:la|esta)\s+pagina)?$")
_FIND_ES = re.compile(
    r"^(?:(?:abr[ei]|abrir)\s+(?:la\s+)?barra\s+de\s+busqueda|busc[ae](?:r)?\s+en\s+(?:la|esta)\s+pagina)$"
)
_ZOOM_IN_ES = re.compile(
    r"^(?:acerc[ae](?:r)?|(?:aument[ae]|aumentar|sub[ei]|subir)\s+(?:el\s+)?zoom|mas\s+zoom|agrand[ae](?:r)?)$"
)
_ZOOM_OUT_ES = re.compile(
    r"^(?:alej[ae](?:r)?|(?:reduc[ei]|reducir|baj[ae]|bajar)\s+(?:el\s+)?zoom|menos\s+zoom|achic[ae](?:r)?)$"
)

_EDIT_ES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^copi[ae](?:r)?(?:\s+(?:eso|esto))?$"), "c"),
    (re.compile(r"^peg[ae](?:r)?(?:\s+(?:eso|esto|aqui|aca))?$"), "v"),
    (re.compile(r"^cort[ae](?:r)?(?:\s+(?:eso|esto))?$"), "x"),
    # why: keep "deshaz" excluded to match existing instant shortcut contract.
    (re.compile(r"^deshac(?:e|er)(?:\s+(?:eso|esto))?$"), "z"),
    (re.compile(r"^rehac(?:e|er)(?:\s+(?:eso|esto))?$"), "redo"),
    (re.compile(r"^(?:seleccion[ae]|seleccionar|elig[ei]|elegir)\s+todo$"), "a"),
)

_PAGE_SCROLL_ES = re.compile(
    r"^(baj[ae]|bajar|sub[ei]|subir)\s+"
    r"(?:(media)\s+|(?:(una|dos|tres|cuatro|cinco|\d{1,2})\s+)?)?"
    r"pagina(?:s)?(?:\s+completa(?:s)?)?$"
)
_PAGE_DIR_ES = re.compile(r"^(?:una\s+)?pagina\s+(abajo|arriba)$")
_ANOTHER_PAGE_ES = re.compile(r"^(?:otra\s+pagina|una\s+pagina\s+mas)$")
_EXTREME_DOWN_ES = re.compile(r"^(?:hasta\s+abajo|al\s+final|abajo\s+de\s+todo|ir\s+al\s+final)$")
_EXTREME_UP_ES = re.compile(r"^(?:hasta\s+arriba|al\s+principio|arriba\s+de\s+todo|ir\s+al\s+principio)$")
_SCROLL_DOWN_ES = re.compile(
    r"^(?:baj[ae]|bajar|desliz[ae](?:r)?(?:\s+hacia)?\s+abajo|scroll\s+(?:hacia\s+)?abajo)"
    r"(?:\s+(?:(\d{1,3})(?:\s+(?:veces|lineas|pasos))?|(un\s+poco|un\s+poquito|mucho|bastante)))?$"
)
_SCROLL_UP_ES = re.compile(
    r"^(?:sub[ei]|subir|arriba|desliz[ae](?:r)?(?:\s+hacia)?\s+arriba|scroll\s+(?:hacia\s+)?arriba)"
    r"(?:\s+(?:(\d{1,3})(?:\s+(?:veces|lineas|pasos))?|(un\s+poco|un\s+poquito|mucho|bastante)))?$"
)

_REPEAT_FULL_ES = re.compile(r"^(?:otra\s+vez|de\s+nuevo|una\s+vez\s+mas|segu[ií]|sigue|repet[ií]|repite)$")
_REPEAT_HALF_ES = re.compile(r"^(?:un\s+)?(?:poco|poquito)\s+mas$")
_REPEAT_DIR_ES = re.compile(r"^(un\s+poco\s+|un\s+poquito\s+)?mas\s+(abajo|arriba)$")


def _strip_accents(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn"))


def _clean_es(text: str) -> str:
    s = unicodedata.normalize("NFC", text).strip()
    s = s.lstrip("¡¿").rstrip(".!?").strip()
    return " ".join(s.split())


def _mod(platform: str | None) -> str:
    return "cmd" if resolve_platform(platform) == "macos" else "control"


def _open_name_es(rest: str) -> tuple[str, bool] | None:
    """Extract (target_name, asked_for_folder) for Spanish `open` phrases."""
    raw = _clean_es(rest)
    if not raw or any(q in raw for q in _QUOTES):
        return None
    folder = False
    name = raw
    name = re.sub(r"^(?:el|la|los|las|un|una|mi|mis)\s+", "", name, flags=re.I).strip()
    if re.match(r"^(?:la\s+)?carpeta(?:\s+de)?\s+", name, flags=re.I):
        folder = True
        name = re.sub(r"^(?:la\s+)?carpeta(?:\s+de)?\s+", "", name, flags=re.I).strip()
    elif re.match(r"^(?:la\s+)?(?:aplicaci[oó]n|app)(?:\s+de)?\s+", name, flags=re.I):
        name = re.sub(r"^(?:la\s+)?(?:aplicaci[oó]n|app)(?:\s+de)?\s+", "", name, flags=re.I).strip()
    if re.search(r"\s+carpeta$", name, flags=re.I):
        folder = True
        name = re.sub(r"\s+carpeta$", "", name, flags=re.I).strip()
    else:
        name = re.sub(r"\s+(?:app|aplicaci[oó]n)$", "", name, flags=re.I).strip()
    name_folded = _strip_accents(name).lower()
    if (
        not name
        or len(name) > MAX_OPEN_CHARS
        or len(name.split()) > 4
        or not _OPEN_NAME_ES.match(name)
        or _COMPOUND_ES.search(name_folded)
        or name_folded in _NOT_AN_OPEN_ES
    ):
        return None
    return name, folder


def match_es(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
    home: Path | None = None,
) -> Intent | None:
    """Match a Spanish instant command, or return None for the planner."""
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None

    request = _POLITE_PREFIX_ES.sub("", unicodedata.normalize("NFC", text.strip())).strip()
    if please := _POLITE_SUFFIX_ES.search(request):
        request = request[: please.start()].rstrip().removesuffix(",").strip()
    if not request:
        return None

    mac = resolve_platform(platform) == "macos"
    mod = _mod(platform)

    # Check non-quoted browser/tab shortcuts before `open` so phrases like
    # "abrí una pestaña" or "abrí la barra de búsqueda" keep their shortcut
    # semantics (and BROWSER_ONLY gating) instead of falling into `open`.
    if not any(q in request for q in _QUOTES):
        cleaned_pre = _clean_es(request)
        norm_pre = _strip_accents(cleaned_pre).lower() if cleaned_pre else ""
        if _FIND_ES.match(norm_pre):
            return Intent("press", keys=(mod, "f")) if is_browser(app) else None
        if _NEW_TAB_ES.match(norm_pre):
            return Intent("press", keys=(mod, "t")) if is_browser(app) else None

    # Quick open links/apps/folders (checked before stripping trailing dots).
    if open_m := _OPEN_CMD_ES.match(_strip_accents(request.lstrip("¡¿"))):
        # Slice original `request` at the same verb span so accents in target stay intact.
        verb_m = _OPEN_CMD_ES.match(request.lstrip("¡¿"))
        rest_raw = (verb_m.group(1) if verb_m else open_m.group(1)).strip()
        rest_folded = _strip_accents(rest_raw).lower()
        if not _COMPOUND_ES.search(rest_folded.rstrip(".!?")):
            quoted = _quoted(rest_raw)
            if quoted is not None or not any(c.isspace() for c in rest_raw.rstrip(".!?")):
                candidate = quoted or rest_raw
                link = instant_link(candidate)
                if (
                    quoted is None
                    and candidate.endswith(".")
                    and not any(c in candidate for c in "/#?")
                    and (link is None or not link.startswith("https://"))
                ):
                    retry = instant_link(candidate[:-1])
                    if retry is not None and retry.startswith("https://"):
                        link = retry
                if link:
                    return Intent("open", text=link)
        if parsed := _open_name_es(rest_raw):
            name, is_folder = parsed
            if is_folder and home is not None and (found := _home_folder(home, name)):
                return Intent("open", text="~/" + found)
            return Intent("open", text=name)
        return None

    # Quoted strings are text to act on, never shortcuts.
    if any(q in request for q in _QUOTES):
        return None

    cleaned = _clean_es(request)
    if not cleaned:
        return None
    norm = _strip_accents(cleaned).lower()

    # Browser-only shortcuts (respecting is_browser(app)).
    if _BACK_ES.match(norm):
        return Intent("press", keys=("cmd", "[") if mac else ("alt", "left")) if is_browser(app) else None
    if _FORWARD_ES.match(norm):
        return Intent("press", keys=("cmd", "]") if mac else ("alt", "right")) if is_browser(app) else None
    if _RELOAD_ES.match(norm):
        return Intent("press", keys=(mod, "r")) if is_browser(app) else None

    # General tab & zoom shortcuts.
    if _TAB_NEXT_ES.match(norm):
        return Intent("press", keys=("control", "tab"))
    if _TAB_PREV_ES.match(norm):
        return Intent("press", keys=("control", "shift", "tab"))
    if _CLOSE_TAB_ES.match(norm):
        return Intent("press", keys=(mod, "w"))
    if _ZOOM_IN_ES.match(norm):
        return Intent("press", keys=(mod, "="))
    if _ZOOM_OUT_ES.match(norm):
        return Intent("press", keys=(mod, "-"))

    # Editing shortcuts (global).
    for pattern, key in _EDIT_ES:
        if pattern.match(norm):
            if key == "redo":
                return Intent("press", keys=(mod, "shift", "z"))
            return Intent("press", keys=(mod, key))

    # Page and extreme scrolls.
    if m := _PAGE_SCROLL_ES.match(norm):
        sign = 1 if m.group(1).startswith("baj") else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        if m.group(3):
            n = _NUM_ES.get(m.group(3)) or int(m.group(3))
            if not 1 <= n <= MAX_PAGES:
                return None
            return Intent("scroll", pages=float(sign * n))
        return Intent("scroll", pages=float(sign))

    if m := _PAGE_DIR_ES.match(norm):
        return Intent("scroll", pages=1.0 if m.group(1) == "abajo" else -1.0)

    if _ANOTHER_PAGE_ES.match(norm):
        if last_scroll is not None and now is not None:
            t, dx, dy = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
                return Intent("repeat", dx=dx, dy=dy)
        return Intent("scroll", pages=1.0)

    if _EXTREME_DOWN_ES.match(norm):
        return Intent("scroll", pages=5.0)
    if _EXTREME_UP_ES.match(norm):
        return Intent("scroll", pages=-5.0)

    # Notch-based directional scrolls.
    for rx, sign in ((_SCROLL_DOWN_ES, 1), (_SCROLL_UP_ES, -1)):
        if m := rx.match(norm):
            notches = DEFAULT_NOTCHES
            if m.group(1):
                notches = int(m.group(1))
                if not 1 <= notches <= MAX_NOTCHES:
                    return None
            elif m.group(2):
                mod_word = m.group(2)
                notches = 8 if mod_word in {"mucho", "bastante"} else 1
            return Intent("scroll", dy=sign * notches * NOTCH_PX)

    # Repeat scroll within window.
    if last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            if _REPEAT_FULL_ES.match(norm):
                return Intent("repeat", dx=dx, dy=dy, scale=1.0)
            if _REPEAT_HALF_ES.match(norm):
                return Intent("repeat", dx=dx, dy=dy, scale=0.5)
            if m := _REPEAT_DIR_ES.match(norm):
                scale = 0.5 if m.group(1) else 1.0
                base_dy = abs(dy) if m.group(2) == "abajo" else -abs(dy)
                return Intent("repeat", dx=dx, dy=base_dy, scale=scale)

    return None
