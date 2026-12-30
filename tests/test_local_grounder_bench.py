"""Offline tests for Holo2 local grounder launcher, benchmark, VRAM parsers, and systemd unit."""

from __future__ import annotations

import importlib.util
import json
import shlex
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
START_SCRIPT = REPO_ROOT / "scripts" / "local_grounder" / "start_holo2.sh"
BENCH_SCRIPT = REPO_ROOT / "scripts" / "local_grounder" / "bench_holo2.py"
SERVICE_FILE = REPO_ROOT / "systemd" / "freefall-holo2-grounder.service"


def _load_bench_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_holo2", BENCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bench_synthetic_json_cli() -> None:
    proc = subprocess.run(
        [sys.executable, str(BENCH_SCRIPT), "--mode", "synthetic", "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["mode"] == "synthetic"
    assert data["grounder_max_width"] == 1280
    assert data["sample_count"] == 10
    assert data["parsed_count"] == 10
    assert len(data["samples"]) == 10
    assert data["p50_ms"] >= 0.0
    assert data["p95_ms"] >= data["p50_ms"]
    assert data["mean_px_error"] >= 0.0
    assert data["max_px_error"] >= data["mean_px_error"]
    assert 0.8 <= data["hit_rate"] <= 1.0
    assert all(data["vram_parser_check"].values())


def test_bench_synthetic_markdown_cli() -> None:
    proc = subprocess.run(
        [sys.executable, str(BENCH_SCRIPT), "--mode", "synthetic"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "| Latency p50 |" in proc.stdout
    assert "| Latency p95 |" in proc.stdout
    assert "| Hit rate |" in proc.stdout
    assert "| GPU VRAM |" in proc.stdout


def test_bench_live_unreachable_exits_nonzero() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    proc = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--mode",
            "live",
            "--url",
            f"http://127.0.0.1:{unused_port}/v1/chat/completions",
            "--timeout",
            "1.0",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode != 0
    assert "failed to reach local grounder" in proc.stderr


def test_parse_amd_sysfs_vram() -> None:
    bench = _load_bench_module()
    full = bench.parse_amd_sysfs_vram("1856700416\n", "8573157376\n")
    assert full == {"used_mb": 1770.7, "total_mb": 8176.0}
    used_only = bench.parse_amd_sysfs_vram("104857600")
    assert used_only == {"used_mb": 100.0, "total_mb": None}
    assert bench.parse_amd_sysfs_vram("") is None
    assert bench.parse_amd_sysfs_vram("-5") is None
    assert bench.parse_amd_sysfs_vram("not-a-number") is None
    assert bench.parse_amd_sysfs_vram("1024", "bad") is None


def test_parse_rocm_smi_vram() -> None:
    bench = _load_bench_module()
    text = (
        "============================ ROCm System Management Interface ============================\n"
        "GPU[0]\t\t: VRAM Total Memory (B): 8573157376\n"
        "GPU[0]\t\t: VRAM Total Used Memory (B): 4718592000\n"
    )
    assert bench.parse_rocm_smi_vram(text) == {"used_mb": 4500.0, "total_mb": 8176.0}

    csv_text = (
        "device,VRAM Total Memory (B),VRAM Total Used Memory (B)\n"
        "card0,536870912,104857600\n"
        "card1,8573157376,2097152000\n"
    )
    assert bench.parse_rocm_smi_vram(csv_text) == {"used_mb": 2000.0, "total_mb": 8176.0}
    assert bench.parse_rocm_smi_vram("") is None
    assert bench.parse_rocm_smi_vram("no memory data here") is None


def test_parse_nvidia_smi_vram() -> None:
    bench = _load_bench_module()
    assert bench.parse_nvidia_smi_vram("4620, 8192\n") == {"used_mb": 4620.0, "total_mb": 8192.0}
    assert bench.parse_nvidia_smi_vram("200, 1024\n4500, 12288\n") == {"used_mb": 4500.0, "total_mb": 12288.0}
    assert bench.parse_nvidia_smi_vram("") is None
    assert bench.parse_nvidia_smi_vram("bad, line\n") is None
    assert bench.parse_nvidia_smi_vram("-1, 8192\n") is None


def test_read_gpu_vram_mb_prefers_largest_amd_card_and_falls_back(tmp_path: Path) -> None:
    bench = _load_bench_module()

    # Fake AMD sysfs with a 512 MiB iGPU (card0) and 8 GiB dGPU (card1).
    igpu = tmp_path / "card0" / "device"
    dgpu = tmp_path / "card1" / "device"
    igpu.mkdir(parents=True)
    dgpu.mkdir(parents=True)
    (igpu / "mem_info_vram_used").write_text("104857600\n", encoding="utf-8")
    (igpu / "mem_info_vram_total").write_text("536870912\n", encoding="utf-8")
    (dgpu / "mem_info_vram_used").write_text("2097152000\n", encoding="utf-8")
    (dgpu / "mem_info_vram_total").write_text("8573157376\n", encoding="utf-8")

    reading = bench.read_gpu_vram_mb(sysfs_root=tmp_path)
    assert reading == {
        "backend": "amd_sysfs",
        "device": "card1",
        "used_mb": 2000.0,
        "total_mb": 8176.0,
    }

    empty_root = tmp_path / "empty"
    empty_root.mkdir()

    def fake_rocm(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "rocm-smi":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="GPU[0] : VRAM Total Memory (B): 8573157376\nGPU[0] : VRAM Total Used Memory (B): 1048576000\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")

    assert bench.read_gpu_vram_mb(sysfs_root=empty_root, runner=fake_rocm) == {
        "backend": "rocm_smi",
        "device": "rocm_smi",
        "used_mb": 1000.0,
        "total_mb": 8176.0,
    }

    def fake_nvidia(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(cmd, 0, stdout="3000, 8192\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")

    assert bench.read_gpu_vram_mb(sysfs_root=empty_root, runner=fake_nvidia) == {
        "backend": "nvidia_smi",
        "device": "nvidia_smi",
        "used_mb": 3000.0,
        "total_mb": 8192.0,
    }

    def fake_none(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")

    assert bench.read_gpu_vram_mb(sysfs_root=empty_root, runner=fake_none) == {
        "backend": "unavailable",
        "device": None,
        "used_mb": None,
        "total_mb": None,
    }


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"x": 500, "y": 250}', (960, 270)),
        ('```json\n{"point": [0, 1000]}\n```', (0, 1079)),
        ('{"coordinates": [1000, 0]}', (1919, 0)),
        ('<point x="250" y="500">', (480, 540)),
        ("click(500, 500)", (960, 540)),
        ("[100, 200]", (192, 216)),
        ("(100, 200)", (192, 216)),
        ('{"x": true, "y": 100}', None),
        ('{"x": -1, "y": 100}', None),
        ('{"x": 1001, "y": 100}', None),
        ("no coords", None),
    ],
)
def test_parse_holo2_point(reply: str, expected: tuple[int, int] | None) -> None:
    bench = _load_bench_module()
    assert bench.parse_holo2_point(reply, 1920, 1080) == expected


def test_start_holo2_dry_run_flags() -> None:
    proc = subprocess.run(
        ["bash", str(START_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    tokens = shlex.split(proc.stdout.strip())
    assert tokens[0] == "llama-server"
    assert "--ctx-size" in tokens and tokens[tokens.index("--ctx-size") + 1] == "3072"
    assert "--n-gpu-layers" in tokens and tokens[tokens.index("--n-gpu-layers") + 1] == "99"
    assert "--parallel" in tokens and tokens[tokens.index("--parallel") + 1] == "1"
    assert "--host" in tokens and tokens[tokens.index("--host") + 1] == "127.0.0.1"
    assert "--port" in tokens and tokens[tokens.index("--port") + 1] == "8089"
    assert "--alias" in tokens and tokens[tokens.index("--alias") + 1] == "holo2-4b"


def test_start_holo2_check_missing_and_present(tmp_path: Path) -> None:
    missing = subprocess.run(
        ["bash", str(START_SCRIPT), "--check"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "HOLO2_MODEL_DIR": str(tmp_path / "missing"),
            "LLAMA_SERVER_BIN": str(tmp_path / "no-llama-server"),
        },
    )
    assert missing.returncode != 0
    assert "llama-server binary not found" in missing.stderr
    assert "model file not found" in missing.stderr
    assert "mmproj file not found" in missing.stderr

    fake_bin = tmp_path / "llama-server"
    fake_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "Holo2-4B-Q6_K.gguf").write_bytes(b"stub")
    (tmp_path / "mmproj-Holo2-4B-f16.gguf").write_bytes(b"stub")

    present = subprocess.run(
        ["bash", str(START_SCRIPT), "--check"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "HOLO2_MODEL_DIR": str(tmp_path),
            "LLAMA_SERVER_BIN": str(fake_bin),
        },
    )
    assert present.returncode == 0, present.stderr
    assert "ok:" in present.stdout
    assert "http://127.0.0.1:8089/v1/chat/completions" in present.stdout


def test_systemd_unit_is_portable_and_loopback_bound() -> None:
    content = SERVICE_FILE.read_text(encoding="utf-8")
    assert "%h/.local/share/freefall/models/holo2" in content
    assert "%h/.local/bin/freefall-start-holo2" in content
    assert "HOLO2_HOST=127.0.0.1" in content
    assert "HOLO2_PORT=8089" in content
    assert "HOLO2_CTX_SIZE=3072" in content
    assert "/home/" not in content
