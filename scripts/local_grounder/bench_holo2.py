#!/usr/bin/env python3
"""Benchmark client and offline self-test for a local Holo2-4B grounding server.

Modes:
  synthetic (default)  Starts an in-process loopback OpenAI-compatible mock server
                       and runs 10 deterministic 1920x1080 JPEG probes offline.
  live                 Sends the 10 probes to --url (default 127.0.0.1:8089) and
                       reports latency, pixel error, hit rate, and GPU VRAM usage.

Uses stdlib, Pillow, and httpx only.
"""

from __future__ import annotations

import argparse
import base64
import csv
import http.server
import io
import json
import math
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image, ImageDraw

DEFAULT_URL = "http://127.0.0.1:8089/v1/chat/completions"
DEFAULT_MODEL = "holo2-4b"
DEFAULT_TIMEOUT_S = 4.0
DEFAULT_COUNT = 10
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
DEFAULT_GROUNDER_MAX_WIDTH = 1280
DEFAULT_GROUNDER_JPEG_QUALITY = 85

_SYSTEM_PROMPT = (
    "You are a precise GUI grounding model. Given a screenshot and a target description, "
    'respond only with JSON {"x": <0..1000>, "y": <0..1000>} for the target center.'
)

_TARGET_INDEX_RE = re.compile(r"\[target_id=(\d+)\]")
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_XML_POINT_RE = re.compile(
    r"<point\b[^>]*\bx=[\"']?([+-]?\d+(?:\.\d+)?)[\"']?[^>]*\by=[\"']?([+-]?\d+(?:\.\d+)?)[\"']?",
    re.IGNORECASE,
)
_CLICK_CALL_RE = re.compile(
    r"\bclick\s*\(\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*\)",
    re.IGNORECASE,
)
_PAIR_RE = re.compile(r"[\[(]\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*[\])]")
_ROCM_TOTAL_RE = re.compile(r"VRAM\s+Total\s+Memory\s*\(B\)\s*:\s*(\d+)", re.IGNORECASE)
_ROCM_USED_RE = re.compile(r"VRAM\s+Total\s+Used\s+Memory\s*\(B\)\s*:\s*(\d+)", re.IGNORECASE)

_BYTES_PER_MIB = 1024.0 * 1024.0


@dataclass(frozen=True)
class SyntheticSample:
    """One synthetic 1920x1080 screenshot and its ground-truth target box."""

    index: int
    path: Path
    width: int
    height: int
    box: tuple[int, int, int, int]  # (x1, y1, x2, y2) inclusive-exclusive
    center: tuple[int, int]
    description: str


def _valid_coord(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1000.0:
        return None
    return fval


def _norm_to_pixel(nx: float, ny: float, width: int, height: int) -> tuple[int, int]:
    px = max(0, min(width - 1, int(round(nx * width / 1000.0))))
    py = max(0, min(height - 1, int(round(ny * height / 1000.0))))
    return px, py


def parse_holo2_point(text: str, width: int, height: int) -> tuple[int, int] | None:
    """Parse Holo2/Qwen-VL 0..1000 coordinates into clamped pixel coordinates."""
    if not isinstance(text, str) or width <= 0 or height <= 0:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None

    fence = _CODE_FENCE_RE.search(cleaned)
    candidates = [fence.group(1).strip(), cleaned] if fence else [cleaned]

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            if "x" in payload and "y" in payload:
                nx = _valid_coord(payload["x"])
                ny = _valid_coord(payload["y"])
                if nx is not None and ny is not None:
                    return _norm_to_pixel(nx, ny, width, height)
            for key in ("point", "coordinates"):
                seq = payload.get(key)
                if isinstance(seq, list) and len(seq) == 2:
                    nx = _valid_coord(seq[0])
                    ny = _valid_coord(seq[1])
                    if nx is not None and ny is not None:
                        return _norm_to_pixel(nx, ny, width, height)
        elif isinstance(payload, list) and len(payload) == 2:
            nx = _valid_coord(payload[0])
            ny = _valid_coord(payload[1])
            if nx is not None and ny is not None:
                return _norm_to_pixel(nx, ny, width, height)

        for pattern in (_XML_POINT_RE, _CLICK_CALL_RE, _PAIR_RE):
            match = pattern.search(candidate)
            if match:
                nx = _valid_coord(float(match.group(1)))
                ny = _valid_coord(float(match.group(2)))
                if nx is not None and ny is not None:
                    return _norm_to_pixel(nx, ny, width, height)

    return None


def parse_amd_sysfs_vram(raw_used: str, raw_total: str | None = None) -> dict[str, float | None] | None:
    """Parse AMD DRM sysfs mem_info_vram_used/total byte counters into MiB."""
    if not isinstance(raw_used, str):
        return None
    used_text = raw_used.strip()
    if not used_text or not used_text.isdigit():
        return None
    used_bytes = int(used_text)

    total_mb: float | None = None
    if raw_total is not None:
        if not isinstance(raw_total, str):
            return None
        total_text = raw_total.strip()
        if total_text:
            if not total_text.isdigit():
                return None
            total_bytes = int(total_text)
            total_mb = round(total_bytes / _BYTES_PER_MIB, 1)

    return {
        "used_mb": round(used_bytes / _BYTES_PER_MIB, 1),
        "total_mb": total_mb,
    }


def parse_rocm_smi_vram(output: str) -> dict[str, float | None] | None:
    """Parse `rocm-smi --showmeminfo vram` text or CSV output into MiB."""
    if not isinstance(output, str) or not output.strip():
        return None

    used_match = _ROCM_USED_RE.search(output)
    total_match = _ROCM_TOTAL_RE.search(output)
    if used_match:
        total_raw = total_match.group(1) if total_match else None
        return parse_amd_sysfs_vram(used_match.group(1), total_raw)

    # why: handle `rocm-smi --showmeminfo vram --csv` output format as a fallback.
    lines = [line.strip() for line in output.splitlines() if line.strip() and "," in line]
    if len(lines) < 2:
        return None
    reader = csv.DictReader(lines)
    best: dict[str, float | None] | None = None
    best_total = -1.0
    for row in reader:
        norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        used_raw = norm.get("vram total used memory (b)")
        total_raw = norm.get("vram total memory (b)")
        if not used_raw:
            continue
        parsed = parse_amd_sysfs_vram(used_raw, total_raw or None)
        if parsed is None:
            continue
        rank = parsed["total_mb"] if parsed["total_mb"] is not None else -1.0
        if best is None or rank > best_total:
            best = parsed
            best_total = rank
    return best


def parse_nvidia_smi_vram(output: str) -> dict[str, float | None] | None:
    """Parse `nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader,nounits`."""
    if not isinstance(output, str) or not output.strip():
        return None

    best: dict[str, float | None] | None = None
    best_total = -1.0
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            used_mb = float(parts[0])
            total_mb = float(parts[1])
        except ValueError:
            continue
        if not (math.isfinite(used_mb) and math.isfinite(total_mb)):
            continue
        if used_mb < 0.0 or total_mb < 0.0:
            continue
        if best is None or total_mb > best_total:
            best = {"used_mb": round(used_mb, 1), "total_mb": round(total_mb, 1)}
            best_total = total_mb
    return best


def _read_amd_sysfs_cards(sysfs_root: Path) -> dict[str, Any] | None:
    if not sysfs_root.is_dir():
        return None

    best: dict[str, Any] | None = None
    best_total = -1.0
    for card_dir in sorted(sysfs_root.glob("card*")):
        if not re.fullmatch(r"card\d+", card_dir.name):
            continue
        used_path = card_dir / "device" / "mem_info_vram_used"
        if not used_path.is_file():
            continue
        total_path = card_dir / "device" / "mem_info_vram_total"
        try:
            raw_used = used_path.read_text(encoding="utf-8")
            raw_total = total_path.read_text(encoding="utf-8") if total_path.is_file() else None
        except OSError:
            continue
        parsed = parse_amd_sysfs_vram(raw_used, raw_total)
        if parsed is None:
            continue
        # why: systems with both an AMD iGPU (e.g., 512 MB) and RX 6600 dGPU (8 GB) expose two DRM cards.
        rank = parsed["total_mb"] if parsed["total_mb"] is not None else -1.0
        if best is None or rank > best_total:
            best = {
                "backend": "amd_sysfs",
                "device": card_dir.name,
                "used_mb": parsed["used_mb"],
                "total_mb": parsed["total_mb"],
            }
            best_total = rank
    return best


def read_gpu_vram_mb(
    sysfs_root: Path | str = "/sys/class/drm",
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Read GPU VRAM usage via AMD sysfs, falling back to rocm-smi then nvidia-smi."""
    sysfs_reading = _read_amd_sysfs_cards(Path(sysfs_root))
    if sysfs_reading is not None:
        return sysfs_reading

    run = runner or subprocess.run
    probes: list[tuple[str, list[str], Callable[[str], dict[str, float | None] | None]]] = [
        ("rocm_smi", ["rocm-smi", "--showmeminfo", "vram"], parse_rocm_smi_vram),
        (
            "nvidia_smi",
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            parse_nvidia_smi_vram,
        ),
    ]
    for backend, cmd, parser in probes:
        try:
            proc = run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0:
            continue
        parsed = parser(proc.stdout)
        if parsed is not None:
            return {
                "backend": backend,
                "device": backend,
                "used_mb": parsed["used_mb"],
                "total_mb": parsed["total_mb"],
            }

    return {"backend": "unavailable", "device": None, "used_mb": None, "total_mb": None}


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) for a list of floats."""
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    ordered = sorted(float(v) for v in values)
    clamped = max(0.0, min(100.0, float(pct)))
    pos = (clamped / 100.0) * (len(ordered) - 1)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return ordered[low]
    weight = pos - low
    return ordered[low] + (ordered[high] - ordered[low]) * weight


def summarize_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-sample latency, pixel error, parse rate, and hit rate."""
    count = len(samples)
    latencies = [float(s["latency_ms"]) for s in samples if s.get("latency_ms") is not None]
    errors = [float(s["px_error"]) for s in samples if s.get("px_error") is not None]
    parsed_count = sum(1 for s in samples if s.get("predicted_xy") is not None)
    hit_count = sum(1 for s in samples if s.get("hit"))

    return {
        "sample_count": count,
        "parsed_count": parsed_count,
        "parse_rate": round(parsed_count / count, 4) if count else 0.0,
        "hit_count": hit_count,
        "hit_rate": round(hit_count / count, 4) if count else 0.0,
        "p50_ms": round(percentile(latencies, 50.0), 2),
        "p95_ms": round(percentile(latencies, 95.0), 2),
        "mean_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "mean_px_error": round(sum(errors) / len(errors), 2) if errors else 0.0,
        "max_px_error": round(max(errors), 2) if errors else 0.0,
    }


def generate_synthetic_samples(
    out_dir: Path,
    count: int = DEFAULT_COUNT,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> list[SyntheticSample]:
    """Generate deterministic 1920x1080 JPEG captures with small (<20 px) target boxes."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(42)
    palette = [
        ("crimson", (220, 48, 56)),
        ("emerald", (36, 178, 96)),
        ("amber", (236, 162, 24)),
        ("cobalt", (42, 118, 232)),
        ("magenta", (204, 62, 184)),
    ]

    samples: list[SyntheticSample] = []
    for idx in range(count):
        img = Image.new("RGB", (width, height), (28, 32, 40))
        draw = ImageDraw.Draw(img)

        # Draw subtle desktop chrome bars and distractor panels for realistic JPEG entropy.
        draw.rectangle([0, 0, width, 40], fill=(42, 48, 60))
        draw.rectangle([0, height - 48, width, height], fill=(38, 42, 54))
        for panel in range(6):
            px1 = 80 + panel * 290
            draw.rectangle([px1, 90, px1 + 230, height - 110], fill=(48, 54, 66), outline=(72, 80, 96))

        size = 16 if idx % 3 == 0 else (18 if idx % 3 == 1 else 17)
        margin_x = 120
        margin_y = 110
        x1 = rng.randint(margin_x, width - margin_x - size)
        y1 = rng.randint(margin_y, height - margin_y - size)
        x2 = x1 + size
        y2 = y1 + size
        cx = x1 + size // 2
        cy = y1 + size // 2

        color_name, color_rgb = palette[idx % len(palette)]
        draw.rectangle([x1, y1, x2, y2], fill=color_rgb, outline=(245, 245, 245), width=1)
        draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=(255, 255, 255))

        path = out_dir / f"probe_{idx:02d}.jpg"
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        path.write_bytes(buf.getvalue())

        description = f"[target_id={idx}] small {color_name} square icon ({size}x{size} px)"
        samples.append(
            SyntheticSample(
                index=idx,
                path=path,
                width=width,
                height=height,
                box=(x1, y1, x2, y2),
                center=(cx, cy),
                description=description,
            )
        )
    return samples


def _prepare_jpeg(raw_jpeg: bytes, max_width: int, quality: int = DEFAULT_GROUNDER_JPEG_QUALITY) -> bytes:
    """Downscale probe JPEG proportionally via Pillow LANCZOS when wider than max_width."""
    if max_width <= 0:
        return raw_jpeg
    with Image.open(io.BytesIO(raw_jpeg)) as img:
        w, h = img.size
        if w <= max_width or w <= 0 or h <= 0:
            return raw_jpeg
        new_h = max(1, int(round(h * max_width / w)))
        resized = img.convert("RGB").resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def build_payload(
    sample: SyntheticSample,
    model: str,
    *,
    grounder_max_width: int = DEFAULT_GROUNDER_MAX_WIDTH,
) -> dict[str, Any]:
    """Build a strictly stateless OpenAI-compatible 2-message grounding payload."""
    raw_jpeg = _prepare_jpeg(sample.path.read_bytes(), grounder_max_width)
    b64 = base64.b64encode(raw_jpeg).decode("ascii")
    return {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 64,
        "stream": False,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Locate: {sample.description}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }


def _make_mock_handler(samples_by_id: dict[int, SyntheticSample]) -> type[http.server.BaseHTTPRequestHandler]:
    rng = random.Random(1337)
    lock = threading.Lock()

    class MockGrounderHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/chat/completions":
                self.send_response(404)
                self.end_headers()
                return

            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return

            prompt_text = ""
            for msg in body.get("messages", []):
                content = msg.get("content")
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text":
                            prompt_text += " " + str(part.get("text", ""))
                elif isinstance(content, str):
                    prompt_text += " " + content

            match = _TARGET_INDEX_RE.search(prompt_text)
            if not match:
                self.send_response(400)
                self.end_headers()
                return
            sample = samples_by_id.get(int(match.group(1)))
            if sample is None:
                self.send_response(404)
                self.end_headers()
                return

            # Simulate small Holo2 quantization jitter (±1..±3 px) within the target box.
            with lock:
                jx = rng.uniform(-2.5, 2.5)
                jy = rng.uniform(-2.5, 2.5)
            nx = max(0.0, min(1000.0, (sample.center[0] + jx) * 1000.0 / sample.width))
            ny = max(0.0, min(1000.0, (sample.center[1] + jy) * 1000.0 / sample.height))

            response = {
                "id": f"chatcmpl-mock-{sample.index}",
                "object": "chat.completion",
                "model": body.get("model", DEFAULT_MODEL),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"x": round(nx, 2), "y": round(ny, 2)}),
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
            payload = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return MockGrounderHandler


def _extract_reply_text(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    return content if isinstance(content, str) else ""


def _self_check_vram_parsers() -> dict[str, bool]:
    amd = parse_amd_sysfs_vram("1856700416\n", "8573157376\n")
    rocm = parse_rocm_smi_vram(
        "GPU[0] : VRAM Total Memory (B): 8573157376\nGPU[0] : VRAM Total Used Memory (B): 4718592000\n"
    )
    nvidia = parse_nvidia_smi_vram("4620, 8192\n")
    return {
        "amd_sysfs": bool(amd and amd["used_mb"] == 1770.7 and amd["total_mb"] == 8176.0),
        "rocm_smi": bool(rocm and rocm["used_mb"] == 4500.0 and rocm["total_mb"] == 8176.0),
        "nvidia_smi": bool(nvidia and nvidia["used_mb"] == 4620.0 and nvidia["total_mb"] == 8192.0),
    }


def _run_probes(
    samples: list[SyntheticSample],
    url: str,
    model: str,
    timeout_s: float,
    grounder_max_width: int = DEFAULT_GROUNDER_MAX_WIDTH,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout_s) as client:
        for sample in samples:
            payload = build_payload(sample, model, grounder_max_width=grounder_max_width)
            t0 = time.perf_counter()
            resp = client.post(url, json=payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            resp.raise_for_status()
            reply_text = _extract_reply_text(resp.json())
            pred = parse_holo2_point(reply_text, sample.width, sample.height)

            px_error: float | None = None
            hit = False
            if pred is not None:
                px, py = pred
                cx, cy = sample.center
                px_error = round(math.hypot(px - cx, py - cy), 2)
                x1, y1, x2, y2 = sample.box
                hit = x1 <= px < x2 and y1 <= py < y2

            results.append(
                {
                    "index": sample.index,
                    "box": list(sample.box),
                    "center": list(sample.center),
                    "predicted_xy": list(pred) if pred is not None else None,
                    "latency_ms": round(elapsed_ms, 2),
                    "px_error": px_error,
                    "hit": hit,
                }
            )
    return results


def render_markdown(report: dict[str, Any]) -> str:
    """Format a benchmark report as Markdown tables."""
    vram = report.get("vram", {})
    if vram.get("used_mb") is not None:
        if vram.get("total_mb") is not None:
            vram_text = f"{vram['used_mb']:.1f} / {vram['total_mb']:.1f} MiB ({vram.get('backend')})"
        else:
            vram_text = f"{vram['used_mb']:.1f} MiB ({vram.get('backend')})"
    else:
        vram_text = "unavailable"

    lines = [
        f"# Holo2-4B Local Grounder Benchmark (`{report['mode']}`)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Endpoint | `{report['url']}` |",
        f"| Model | `{report['model']}` |",
        f"| Grounder max width | {report.get('grounder_max_width', DEFAULT_GROUNDER_MAX_WIDTH)} px |",
        f"| Samples | {report['sample_count']} |",
        f"| Parse rate | {report['parse_rate'] * 100:.1f}% ({report['parsed_count']}/{report['sample_count']}) |",
        f"| Hit rate | {report['hit_rate'] * 100:.1f}% ({report['hit_count']}/{report['sample_count']}) |",
        f"| Latency p50 | {report['p50_ms']:.2f} ms |",
        f"| Latency p95 | {report['p95_ms']:.2f} ms |",
        f"| Mean pixel error | {report['mean_px_error']:.2f} px |",
        f"| Max pixel error | {report['max_px_error']:.2f} px |",
        f"| GPU VRAM | {vram_text} |",
        "",
        "| # | Target Center | Predicted | Error (px) | Hit | Latency (ms) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for s in report.get("samples", []):
        cx, cy = s["center"]
        pred = f"({s['predicted_xy'][0]}, {s['predicted_xy'][1]})" if s["predicted_xy"] else "none"
        err = f"{s['px_error']:.2f}" if s["px_error"] is not None else "n/a"
        hit = "yes" if s["hit"] else "no"
        lines.append(f"| {s['index']} | ({cx}, {cy}) | {pred} | {err} | {hit} | {s['latency_ms']:.2f} |")
    return "\n".join(lines)


def run_benchmark(
    *,
    mode: str = "synthetic",
    url: str = DEFAULT_URL,
    model: str = DEFAULT_MODEL,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    count: int = DEFAULT_COUNT,
    grounder_max_width: int = DEFAULT_GROUNDER_MAX_WIDTH,
) -> dict[str, Any]:
    """Execute synthetic offline or live benchmark and return structured results."""
    with tempfile.TemporaryDirectory(prefix="freefall-holo2-bench-") as tmp:
        samples = generate_synthetic_samples(Path(tmp), count=count)
        if mode == "synthetic":
            samples_by_id = {s.index: s for s in samples}
            handler = _make_mock_handler(samples_by_id)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            target_url = f"http://127.0.0.1:{port}/v1/chat/completions"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                results = _run_probes(
                    samples,
                    target_url,
                    model,
                    timeout_s,
                    grounder_max_width=grounder_max_width,
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)
            parser_check = _self_check_vram_parsers()
            vram = read_gpu_vram_mb()
        else:
            target_url = url
            results = _run_probes(
                samples,
                target_url,
                model,
                timeout_s,
                grounder_max_width=grounder_max_width,
            )
            parser_check = None
            vram = read_gpu_vram_mb()

    summary = summarize_samples(results)
    report: dict[str, Any] = {
        "mode": mode,
        "url": target_url,
        "model": model,
        "grounder_max_width": grounder_max_width,
        "vram": vram,
        **summary,
        "samples": results,
    }
    if parser_check is not None:
        report["vram_parser_check"] = parser_check
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark a local Holo2-4B OpenAI-compatible grounding server.")
    parser.add_argument(
        "--mode",
        choices=("synthetic", "live"),
        default="synthetic",
        help="Run against an embedded mock server (synthetic) or a live llama-server (live).",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Chat completions URL (default: {DEFAULT_URL}).")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Model alias (default: {DEFAULT_MODEL}).")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--count", type=int, default=DEFAULT_COUNT, help=f"Number of probes (default: {DEFAULT_COUNT})."
    )
    parser.add_argument(
        "--grounder-max-width",
        type=int,
        default=DEFAULT_GROUNDER_MAX_WIDTH,
        help=(
            "Downscale probe JPEGs proportionally to this width before sending "
            f"(default: {DEFAULT_GROUNDER_MAX_WIDTH}; 0 disables downscaling)."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown.")
    args = parser.parse_args(argv)

    if args.timeout <= 0 or not math.isfinite(args.timeout):
        print("error: --timeout must be a positive finite number", file=sys.stderr)
        return 2
    if args.count <= 0:
        print("error: --count must be a positive integer", file=sys.stderr)
        return 2
    if args.grounder_max_width < 0:
        print("error: --grounder-max-width must be >= 0", file=sys.stderr)
        return 2

    try:
        report = run_benchmark(
            mode=args.mode,
            url=args.url,
            model=args.model,
            timeout_s=args.timeout,
            count=args.count,
            grounder_max_width=args.grounder_max_width,
        )
    except (httpx.HTTPError, OSError) as exc:
        print(
            f"error: failed to reach local grounder at {args.url}: {exc}\n"
            "hint: run `bash scripts/local_grounder/start_holo2.sh --check` or use `--mode synthetic`.",
            file=sys.stderr,
        )
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
