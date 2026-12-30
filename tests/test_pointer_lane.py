"""Tests for the stateless local VLM pointer lane (Holo2-4B / OpenAI-compatible HTTP)."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from freefall.brain import zoom_grounding
from freefall.config import _CWD_CONFIG_REFUSED, GROUNDING_MODES, Config, ConfigError, load_config
from freefall.point import (
    LocalVLMGrounder,
    PointerError,
    PointResult,
    apply_monitor_offset,
    check_local_vlm_url,
    get_pointer,
    parse_holo2_coords,
    pointer_url,
    prepare_grounder_jpeg,
)
from freefall.types import Frame


def _make_jpeg(width: int = 800, height: int = 600, color: tuple[int, int, int] = (30, 60, 90)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _FakeRing:
    def __init__(self, frame: Frame | None) -> None:
        self._frame = frame

    def newest(self) -> Frame | None:
        return self._frame

    def set_frame(self, frame: Frame | None) -> None:
        self._frame = frame


def _chat_response(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


# ------------------------------------------------------------------ URL checks
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8089/v1/chat/completions",
        "http://127.0.0.2:8089/v1/chat/completions",
        "http://localhost:8089/v1/chat/completions",
        "http://[::1]:8089/v1/chat/completions",
        "https://gpu.example.com/v1/chat/completions",
    ],
)
def test_check_local_vlm_url_allows_loopback_and_https(url: str) -> None:
    assert check_local_vlm_url(url) == url


def test_check_local_vlm_url_rejects_userinfo_without_echoing_secret() -> None:
    at = chr(64)
    for bad in (
        f"http://alice:hunter2{at}127.0.0.1:8089/v1/chat/completions",
        f"https://alice:hunter2{at}gpu.example.com/v1/chat/completions",
        f"alice:hunter2{at}gpu.example.com/v1/chat/completions",
        "http://[hunter2/v1",
        "ftp://hunter2.example.com/v1",
        "",
    ):
        with pytest.raises(PointerError) as exc:
            check_local_vlm_url(bad)
        assert "hunter2" not in str(exc.value)
        assert "alice" not in str(exc.value)


def test_check_local_vlm_url_refuses_remote_http_unless_opted_in() -> None:
    url = "http://10.0.0.5:8089/v1/chat/completions"
    with pytest.raises(PointerError, match="non-loopback"):
        check_local_vlm_url(url)
    assert check_local_vlm_url(url, allow_remote_http=True) == url


# --------------------------------------------------------- coordinate parsing
@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"x": 500, "y": 250}', (640, 200)),
        ('```json\n{"x": 500, "y": 250}\n```', (640, 200)),
        ('```json\n{"point": [500, 250]}\n```', (640, 200)),
        ('{"point": [500, 250]}', (640, 200)),
        ('{"coordinates": [500, 250]}', (640, 200)),
        ('<point x="500" y="250">', (640, 200)),
        ("<point y='250' x='500' />", (640, 200)),
        ("click(500, 250)", (640, 200)),
        ("[500, 250]", (640, 200)),
        ("(500, 250)", (640, 200)),
        ('Result: {"x": 0, "y": 0}', (0, 0)),
        ('{"x": 1000, "y": 1000}', (1279, 799)),
        ("note [info] (500, 250)", (640, 200)),
    ],
)
def test_parse_holo2_coords_formats_and_clamping(text: str, expected: tuple[int, int]) -> None:
    assert parse_holo2_coords(text, 1280, 800) == expected


@pytest.mark.parametrize(
    "text, width, height",
    [
        ('{"x": true, "y": 250}', 1000, 1000),
        ('{"x": 500, "y": false}', 1000, 1000),
        ('{"x": NaN, "y": 250}', 1000, 1000),
        ('{"x": Infinity, "y": 250}', 1000, 1000),
        ('{"x": -1, "y": 250}', 1000, 1000),
        ('{"x": 1001, "y": 250}', 1000, 1000),
        ("click(NaN, 250)", 1000, 1000),
        ("click(-5, 250)", 1000, 1000),
        ("click(1000.5, 250)", 1000, 1000),
        ("[inf, 250]", 1000, 1000),
        ("(-10, 250)", 1000, 1000),
        ("[100, 200, 300]", 1000, 1000),
        ('<point x="1001" y="250">', 1000, 1000),
        ('<point x="500">', 1000, 1000),
        ("no coords here", 1000, 1000),
        ('```json\n{"x": 1500, "y": 250}\n```', 1000, 1000),
        ('{"x": 500, "y": 250}', 0, 1000),
        ('{"x": 500, "y": 250}', 1000, -1),
        ('{"x": 500, "y": 250}', True, 1000),
    ],
)
def test_parse_holo2_coords_rejects_invalid_values(text: str, width: int, height: int) -> None:
    assert parse_holo2_coords(text, width, height) is None


# --------------------------------------------------------- multi-monitor map
def test_apply_monitor_offset_dual_monitor() -> None:
    # Primary monitor: 2560x1080 at (0, 0), downscaled to 1280x540.
    assert apply_monitor_offset(640, 270, [0, 0, 2560, 1080], (1280, 540)) == (1280, 540)
    # Secondary monitor: 1360x768 at (2560, 0), native frame 1360x768.
    assert apply_monitor_offset(100, 200, [2560, 0, 1360, 768], (1360, 768)) == (2660, 200)
    # Secondary monitor downscaled to 680x384.
    assert apply_monitor_offset(340, 192, [2560, 0, 1360, 768], (680, 384)) == (3240, 384)
    # Invalid / missing monitor rect falls back to active-frame coords.
    assert apply_monitor_offset(100, 200, None, (1360, 768)) == (100, 200)
    assert apply_monitor_offset(100, 200, [2560, 0, 0, 768], (1360, 768)) == (100, 200)
    assert apply_monitor_offset(100, 200, [2560, 0, 1360, 768], (0, 768)) == (100, 200)


def test_dispatched_command_stays_active_frame_while_global_xy_has_offset() -> None:
    frame = Frame(
        _make_jpeg(680, 384),
        680,
        384,
        1.0,
        meta={"monitor_rect": [2560, 0, 1360, 768], "changed_rect": [0, 0, 10, 10]},
    )
    ring = _FakeRing(frame)
    dispatched: list[str] = []

    async def post_fn(url: str, payload: dict, headers: dict) -> dict:
        return _chat_response('{"x": 500, "y": 500}')

    async def dispatch(line: str) -> bool:
        dispatched.append(line)
        return True

    grounder = LocalVLMGrounder(post_fn=post_fn)
    result = asyncio.run(grounder.point("Click Save", frames=ring, dispatch=dispatch))

    assert result.status == "done"
    assert dispatched == ["click 340 192"]
    assert result.lines == ["click 340 192"]
    assert result.resolved_xy == (340, 192)
    assert result.global_xy == (3240, 384)
    assert result.target == "Click Save"
    assert result.grounder_ms is not None and result.grounder_ms >= 0.0
    assert result.zoom_refined is False


# ----------------------------------------------------------- stateless payload
def test_local_vlm_sends_strictly_stateless_payload() -> None:
    seen_payloads: list[dict] = []
    frame = Frame(_make_jpeg(800, 600), 800, 600, 1.0, meta={"changed_rect": [1, 1, 20, 20]})
    ring = _FakeRing(frame)

    async def post_fn(url: str, payload: dict, headers: dict) -> dict:
        seen_payloads.append(payload)
        return _chat_response('{"x": 250, "y": 500}')

    async def dispatch(line: str) -> bool:
        return True

    grounder = LocalVLMGrounder(model="holo2-4b", post_fn=post_fn)
    asyncio.run(grounder.point("Click first", frames=ring, dispatch=dispatch))
    asyncio.run(grounder.point("Click second", frames=ring, dispatch=dispatch))

    assert len(seen_payloads) == 2
    for payload in seen_payloads:
        assert payload["model"] == "holo2-4b"
        assert payload["temperature"] == 0.0
        assert payload["max_tokens"] == 64
        assert payload["stream"] is False
        msgs = payload["messages"]
        assert len(msgs) == 2
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        images = [p for p in msgs[1]["content"] if p.get("type") == "image_url"]
        assert len(images) == 1
        assert images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


# --------------------------------------------------------------- verb mapping
@pytest.mark.parametrize(
    "instruction, expected_line",
    [
        ("Click the Save button", "click 400 300"),
        ("Double click the folder icon", "double 400 300"),
        ("double-click project.txt", "double 400 300"),
        ("Hacer doble clic en el archivo", "double 400 300"),
        ("Right click the desktop", "click 400 300 right"),
        ("right-click tab", "click 400 300 right"),
        ("Hacer clic derecho en la fila", "click 400 300 right"),
    ],
)
def test_verb_detection(instruction: str, expected_line: str) -> None:
    ring = _FakeRing(Frame(_make_jpeg(800, 600), 800, 600, 1.0))
    dispatched: list[str] = []

    async def post_fn(url: str, payload: dict, headers: dict) -> dict:
        return _chat_response('{"x": 500, "y": 500}')

    async def dispatch(line: str) -> bool:
        dispatched.append(line)
        return True

    grounder = LocalVLMGrounder(post_fn=post_fn)
    result = asyncio.run(grounder.point(instruction, frames=ring, dispatch=dispatch))
    assert result.status == "done"
    assert dispatched == [expected_line]


# ---------------------------------------------------------- 2x zoom-in logic
def test_zoom_refine_triggers_only_on_explicit_empty_changed_rect() -> None:
    initial_jpeg = _make_jpeg(1000, 800)
    calls: list[dict] = []
    dispatched: list[str] = []

    async def post_fn(url: str, payload: dict, headers: dict) -> dict:
        calls.append(payload)
        if len(calls) == 1:
            return _chat_response('{"x": 500, "y": 500}')  # (500, 400)
        return _chat_response('{"x": 250, "y": 750}')  # inside 2x crop

    async def dispatch(line: str) -> bool:
        dispatched.append(line)
        return True

    # Case 1: explicit changed_rect == [] -> triggers 2x zoom-in ONCE.
    ring = _FakeRing(
        Frame(initial_jpeg, 1000, 800, 1.0, meta={"changed_rect": [], "monitor_rect": [100, 50, 1000, 800]})
    )
    grounder = LocalVLMGrounder(post_fn=post_fn, zoom_refine=True)
    result = asyncio.run(grounder.point("Click tiny icon", frames=ring, dispatch=dispatch))

    expected_crop = zoom_grounding.make_zoom_crop(initial_jpeg, (500, 400), (1000, 800))
    assert expected_crop is not None
    zx, zy = parse_holo2_coords('{"x": 250, "y": 750}', expected_crop.zoom_size[0], expected_crop.zoom_size[1])
    rx, ry = zoom_grounding.remap_zoom_point(zx, zy, expected_crop, (1000, 800))

    assert len(calls) == 2
    assert result.zoom_refined is True
    assert result.steps == 2
    assert dispatched == ["click 500 400", f"click {rx} {ry}"]
    assert result.resolved_xy == (rx, ry)
    assert result.global_xy == (100 + rx, 50 + ry)

    # Case 2: non-empty changed_rect -> NO zoom.
    calls.clear()
    dispatched.clear()
    ring_changed = _FakeRing(Frame(initial_jpeg, 1000, 800, 1.0, meta={"changed_rect": [10, 10, 50, 50]}))
    res_changed = asyncio.run(grounder.point("Click tiny icon", frames=ring_changed, dispatch=dispatch))
    assert len(calls) == 1
    assert res_changed.zoom_refined is False
    assert dispatched == ["click 500 400"]

    # Case 3: missing changed_rect (None) -> NO zoom.
    calls.clear()
    dispatched.clear()
    ring_none = _FakeRing(Frame(initial_jpeg, 1000, 800, 1.0, meta={}))
    res_none = asyncio.run(grounder.point("Click tiny icon", frames=ring_none, dispatch=dispatch))
    assert len(calls) == 1
    assert res_none.zoom_refined is False
    assert dispatched == ["click 500 400"]


def test_zoom_refine_respects_stop_after_press() -> None:
    calls = 0
    ring = _FakeRing(Frame(_make_jpeg(800, 600), 800, 600, 1.0, meta={"changed_rect": []}))

    async def post_fn(url: str, payload: dict, headers: dict) -> dict:
        nonlocal calls
        calls += 1
        return _chat_response('{"x": 500, "y": 500}')

    async def dispatch(line: str) -> bool:
        return True

    grounder = LocalVLMGrounder(post_fn=post_fn, zoom_refine=True)
    result = asyncio.run(grounder.point("Click OK", frames=ring, dispatch=dispatch, stop_after_press=True))
    assert calls == 1
    assert result.status == "pressed"
    assert result.zoom_refined is False


# ----------------------------------------------------------- resilient fallback
def test_timeout_fallback() -> None:
    ring = _FakeRing(Frame(_make_jpeg(800, 600), 800, 600, 1.0))

    async def slow_post(url: str, payload: dict, headers: dict) -> dict:
        await asyncio.sleep(0.5)
        return _chat_response('{"x": 500, "y": 500}')

    async def dispatch(line: str) -> bool:
        raise AssertionError("dispatch must not be called on timeout")

    grounder = LocalVLMGrounder(timeout_s=0.02, post_fn=slow_post)
    result = asyncio.run(grounder.point("Click OK", frames=ring, dispatch=dispatch))
    assert result.status == "timeout"
    assert result.fallback_reason == "timeout"
    assert result.target == "Click OK"
    assert result.grounder_ms is not None


def test_transport_http_and_parse_fallbacks() -> None:
    ring = _FakeRing(Frame(_make_jpeg(800, 600), 800, 600, 1.0))

    async def noop_dispatch(line: str) -> bool:
        raise AssertionError("dispatch must not be called on failure")

    # Connection refused via MockTransport.
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    res_conn = asyncio.run(
        LocalVLMGrounder(transport=httpx.MockTransport(refuse)).point("Click OK", frames=ring, dispatch=noop_dispatch)
    )
    assert res_conn.status == "error"
    assert res_conn.fallback_reason == "connection_error"

    # HTTP 500 via MockTransport.
    def http_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    res_500 = asyncio.run(
        LocalVLMGrounder(transport=httpx.MockTransport(http_500)).point("Click OK", frames=ring, dispatch=noop_dispatch)
    )
    assert res_500.status == "error"
    assert res_500.fallback_reason == "server_error"

    # Malformed JSON via MockTransport.
    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json")

    res_json = asyncio.run(
        LocalVLMGrounder(transport=httpx.MockTransport(bad_json)).point("Click OK", frames=ring, dispatch=noop_dispatch)
    )
    assert res_json.status == "error"
    assert res_json.fallback_reason == "invalid_response"

    # Missing choices / content.
    def missing_choices(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"choices": []}).encode())

    res_missing = asyncio.run(
        LocalVLMGrounder(transport=httpx.MockTransport(missing_choices)).point(
            "Click OK", frames=ring, dispatch=noop_dispatch
        )
    )
    assert res_missing.status == "error"
    assert res_missing.fallback_reason == "invalid_response"

    # Unparseable coordinates.
    def bad_coords(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_response("sorry I cannot find it"))

    res_parse = asyncio.run(
        LocalVLMGrounder(transport=httpx.MockTransport(bad_coords)).point(
            "Click OK", frames=ring, dispatch=noop_dispatch
        )
    )
    assert res_parse.status == "impossible"
    assert res_parse.fallback_reason == "parse_error"


def test_no_frame_and_guard_blocked_fallbacks() -> None:
    async def noop_dispatch(line: str) -> bool:
        return True

    grounder = LocalVLMGrounder()
    res_none = asyncio.run(grounder.point("Click OK", frames=_FakeRing(None), dispatch=noop_dispatch))
    assert res_none.status == "error" and res_none.fallback_reason == "no_frame"

    def block(jpeg: bytes) -> None:
        raise ValueError("outside guard box")

    guarded = LocalVLMGrounder(guard=block)
    res_guard = asyncio.run(
        guarded.point("Click OK", frames=_FakeRing(Frame(_make_jpeg(), 800, 600, 1.0)), dispatch=noop_dispatch)
    )
    assert res_guard.status == "error" and res_guard.fallback_reason == "guard_blocked"


# ------------------------------------------------------ factory and config tests
def test_factory_and_point_result_compat() -> None:
    cfg = Config()
    assert pointer_url("local_vlm", cfg) == "http://127.0.0.1:8089/v1/chat/completions"
    assert pointer_url("holo2", cfg) == "http://127.0.0.1:8089/v1/chat/completions"
    assert pointer_url("holo2:http://localhost:9000/v1/chat/completions", cfg) == (
        "http://localhost:9000/v1/chat/completions"
    )
    assert isinstance(get_pointer("local_vlm", cfg), LocalVLMGrounder)
    assert isinstance(get_pointer("holo2", cfg), LocalVLMGrounder)
    with pytest.raises(PointerError):
        pointer_url("other", cfg)

    pr = PointResult("done", steps=1, step_ms=[10.0], setup_ms=5.0)
    assert pr.grounder_ms is None
    assert pr.resolved_xy is None
    assert pr.global_xy is None
    assert pr.target == ""
    assert pr.fallback_reason is None
    assert pr.zoom_refined is False
    assert "pointer done" in pr.summary()


def test_config_env_validation_and_cwd_refusal(monkeypatch, tmp_path) -> None:
    cfg_file = tmp_path / "empty.toml"
    cfg_file.touch()

    assert GROUNDING_MODES == ("planner_direct", "local_pointer")
    for field_name in (
        "grounding_mode",
        "local_grounder_url",
        "local_grounder_model",
        "local_grounder_timeout_s",
        "local_grounder_max_width",
        "planner_light_max_width",
        "planner_light_jpeg_quality",
    ):
        assert field_name in _CWD_CONFIG_REFUSED

    monkeypatch.setenv("FREEFALL_GROUNDING_MODE", "LOCAL_POINTER")
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_URL", "http://127.0.0.1:8090/v1/chat/completions")
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_MODEL", "holo2-4b-q4")
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_TIMEOUT_S", "2.5")
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_MAX_WIDTH", "1280")
    monkeypatch.setenv("FREEFALL_PLANNER_LIGHT_MAX_WIDTH", "800")
    monkeypatch.setenv("FREEFALL_PLANNER_LIGHT_JPEG_QUALITY", "65")

    cfg = load_config(cfg_file)
    assert cfg.grounding_mode == "local_pointer"
    assert cfg.local_grounder_url == "http://127.0.0.1:8090/v1/chat/completions"
    assert cfg.local_grounder_model == "holo2-4b-q4"
    assert cfg.local_grounder_timeout_s == 2.5
    assert cfg.local_grounder_max_width == 1280
    assert cfg.planner_light_max_width == 800
    assert cfg.planner_light_jpeg_quality == 65

    monkeypatch.setenv("FREEFALL_GROUNDING_MODE", "invalid_mode")
    with pytest.raises(ConfigError, match="grounding_mode"):
        load_config(cfg_file)
    monkeypatch.setenv("FREEFALL_GROUNDING_MODE", "local_pointer")

    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_TIMEOUT_S", "0")
    with pytest.raises(ConfigError, match="local_grounder_timeout_s"):
        load_config(cfg_file)
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_TIMEOUT_S", "2.5")

    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_MAX_WIDTH", "0")
    with pytest.raises(ConfigError, match="local_grounder_max_width"):
        load_config(cfg_file)
    monkeypatch.setenv("FREEFALL_LOCAL_GROUNDER_MAX_WIDTH", "1280")

    monkeypatch.setenv("FREEFALL_PLANNER_LIGHT_MAX_WIDTH", "0")
    with pytest.raises(ConfigError, match="planner_light_max_width"):
        load_config(cfg_file)
    monkeypatch.setenv("FREEFALL_PLANNER_LIGHT_MAX_WIDTH", "800")

    monkeypatch.setenv("FREEFALL_PLANNER_LIGHT_JPEG_QUALITY", "101")
    with pytest.raises(ConfigError, match="planner_light_jpeg_quality"):
        load_config(cfg_file)


def test_prepare_grounder_jpeg_downscales_and_preserves_full_frame_coords() -> None:
    import base64

    src_1080 = _make_jpeg(1920, 1080)
    downscaled = prepare_grounder_jpeg(src_1080, max_width=1280)
    with Image.open(BytesIO(downscaled)) as img:
        assert img.size == (1280, 720)

    small = _make_jpeg(800, 600)
    assert prepare_grounder_jpeg(small, max_width=1280) == small
    assert prepare_grounder_jpeg(b"not-a-jpeg", max_width=1280) == b"not-a-jpeg"

    sent_sizes: list[tuple[int, int]] = []
    dispatched: list[str] = []

    async def fake_post(url: str, payload: dict, headers: dict) -> dict:
        data_url = payload["messages"][1]["content"][1]["image_url"]["url"]
        raw = base64.b64decode(data_url.split(",", 1)[1])
        with Image.open(BytesIO(raw)) as img:
            sent_sizes.append(img.size)
        return _chat_response('{"x": 500, "y": 500}')

    async def dispatch(line: str) -> bool:
        dispatched.append(line)
        return True

    ring = _FakeRing(Frame(src_1080, 1920, 1080, 1.0, meta={"changed_rect": []}))
    grounder = LocalVLMGrounder(post_fn=fake_post)
    result = asyncio.run(grounder.point("Click center", frames=ring, dispatch=dispatch))
    assert result.status == "done"
    assert sent_sizes == [(1280, 720), (1280, 720)]  # initial 720p + 2x zoom crop (640x360 * 2)
    assert dispatched[0] == "click 960 540"
    assert result.zoom_refined is True
