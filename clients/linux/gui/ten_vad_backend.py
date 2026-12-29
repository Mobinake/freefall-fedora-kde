"""Optional TEN-VAD ONNX voice activity detector with clean energy-VAD fallback.

Loads `onnxruntime` from the active Python interpreter (`sys.executable`) and a
local `ten-vad.onnx` model when both are present. If either is unavailable
(such as host Python GUI launches without `python3-onnxruntime` or before a
model is downloaded), callers fall back seamlessly to the built-in energy VAD.
"""

from __future__ import annotations

import array
import math
import os
import stat
import sys
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

DEFAULT_VAD_BACKEND = "auto"
VAD_BACKEND_CHOICES: tuple[str, ...] = ("auto", "ten-vad", "energy")

TEN_VAD_SAMPLE_RATE = 16000
TEN_VAD_HOP_SAMPLES = 256
TEN_VAD_SAMPLE_WIDTH = 2
TEN_VAD_HOP_BYTES = TEN_VAD_HOP_SAMPLES * TEN_VAD_SAMPLE_WIDTH


class TenVadUnavailable(RuntimeError):
    """Raised when `onnxruntime`, `numpy`, or `ten-vad.onnx` cannot be loaded."""


@runtime_checkable
class VadBackend(Protocol):
    """Interface implemented by pluggable per-frame voice activity detectors."""

    def feed_frame(self, pcm_16k: bytes) -> float:
        """Return speech probability in [0.0, 1.0] for little-endian 16 kHz PCM16."""
        pass

    def reset(self) -> None:
        """Reset any buffered samples and recurrent model state."""
        pass


def normalize_vad_backend(value: Any) -> str:
    """Normalize a configured VAD backend setting into a valid choice."""
    if not isinstance(value, str):
        return DEFAULT_VAD_BACKEND
    cleaned = value.strip().lower()
    if cleaned in VAD_BACKEND_CHOICES:
        return cleaned
    return DEFAULT_VAD_BACKEND


def find_ten_vad_model(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a regular, non-empty `ten-vad.onnx` model file if installed."""
    candidates: list[Path] = []
    if explicit_path is not None and str(explicit_path).strip():
        candidates.append(Path(explicit_path).expanduser())
    env_model = os.environ.get("FREEFALL_TEN_VAD_MODEL", "").strip()
    if env_model:
        candidates.append(Path(env_model).expanduser())
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    local_share = Path(data_home).expanduser() if data_home else (Path.home() / ".local" / "share")
    candidates.append(local_share / "freefall" / "models" / "ten-vad.onnx")
    candidates.append(Path("/usr/share/freefall/models/ten-vad.onnx"))

    for path in candidates:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > 0:
            return path
    return None


def _import_onnxruntime() -> tuple[Any, Any]:
    try:
        import onnxruntime as ort  # noqa: PLC0415
    except Exception as exc:
        raise TenVadUnavailable(f"onnxruntime is unavailable in {sys.executable}: {exc}") from exc
    try:
        import numpy as np  # noqa: PLC0415
    except Exception as exc:
        raise TenVadUnavailable(f"numpy is unavailable in {sys.executable}: {exc}") from exc
    return ort, np


def _pcm16_to_float_samples(pcm: bytes) -> list[float]:
    usable = len(pcm) - (len(pcm) % TEN_VAD_SAMPLE_WIDTH)
    if usable <= 0:
        return []
    samples = array.array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    return [float(s) for s in samples]


class TenVadBackend:
    """ONNX Runtime TEN-VAD detector operating on 16 kHz PCM16 in 256-sample hops."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        hop_samples: int = TEN_VAD_HOP_SAMPLES,
        sample_rate: int = TEN_VAD_SAMPLE_RATE,
        session: Any | None = None,
    ) -> None:
        self.hop_samples = max(1, int(hop_samples))
        self.sample_rate = int(sample_rate)
        self._buf: list[float] = []
        self._last_prob = 0.0
        self._np: Any = None
        self._state_values: dict[str, Any] = {}
        self._audio_input_name = "input"
        self._audio_is_int16 = False
        self._sr_input_name: str | None = None
        self._state_input_names: list[str] = []
        self._prob_output_idx = 0
        self._state_output_start = 1

        if session is not None:
            try:
                import numpy as np  # noqa: PLC0415

                self._np = np
            except Exception:
                self._np = None
            self.model_path = Path(model_path) if model_path is not None else Path("ten-vad.onnx")
            self._session = session
        else:
            resolved = find_ten_vad_model(model_path)
            if resolved is None:
                raise TenVadUnavailable("ten-vad.onnx model file not found")
            ort, np = _import_onnxruntime()
            self._np = np
            self.model_path = resolved
            try:
                sess_opts = ort.SessionOptions()
                sess_opts.intra_op_num_threads = 1
                sess_opts.inter_op_num_threads = 1
                self._session = ort.InferenceSession(
                    str(resolved),
                    sess_options=sess_opts,
                    providers=["CPUExecutionProvider"],
                )
            except Exception as exc:
                raise TenVadUnavailable(f"Failed to load TEN-VAD ONNX session: {exc}") from exc

        self._inspect_io()
        self.reset()

    def _inspect_io(self) -> None:
        inputs = list(self._session.get_inputs())
        if not inputs:
            raise TenVadUnavailable("TEN-VAD ONNX model has no inputs")
        self._audio_input_name = str(getattr(inputs[0], "name", "input"))
        audio_type = str(getattr(inputs[0], "type", "")).lower()
        self._audio_is_int16 = "int16" in audio_type
        self._sr_input_name = None
        self._state_input_names = []
        self._state_shapes: dict[str, tuple[int, ...]] = {}
        self._state_dtypes: dict[str, str] = {}

        for node in inputs[1:]:
            name = str(getattr(node, "name", ""))
            low = name.lower()
            shape_raw = getattr(node, "shape", ()) or ()
            node_type = str(getattr(node, "type", "")).lower()
            if low in ("sr", "sample_rate") or (not shape_raw and "int" in node_type):
                self._sr_input_name = name
            else:
                shape = tuple(int(dim) if isinstance(dim, int) and dim > 0 else 1 for dim in shape_raw)
                self._state_input_names.append(name)
                self._state_shapes[name] = shape or (1,)
                self._state_dtypes[name] = node_type

        outputs = list(self._session.get_outputs())
        self._prob_output_idx = 0
        self._state_output_start = 1 if len(outputs) > 1 else 0

    def _make_zero_state(self, shape: tuple[int, ...], node_type: str) -> Any:
        if self._np is not None:
            dtype = self._np.int64 if "int64" in node_type else self._np.float32
            return self._np.zeros(shape, dtype=dtype)
        # Pure-Python nested zero list fallback when testing with a mocked session without numpy.
        val: Any = 0 if "int" in node_type else 0.0
        for dim in reversed(shape):
            val = [val for _ in range(dim)]
        return val

    def reset(self) -> None:
        self._buf.clear()
        self._last_prob = 0.0
        self._state_values = {
            name: self._make_zero_state(self._state_shapes[name], self._state_dtypes[name])
            for name in self._state_input_names
        }

    def _format_audio_hop(self, hop: list[float]) -> Any:
        if self._np is not None:
            if self._audio_is_int16:
                arr = self._np.asarray(hop, dtype=self._np.int16)
            else:
                arr = self._np.asarray(hop, dtype=self._np.float32) / 32768.0
            return arr.reshape(1, self.hop_samples)
        if self._audio_is_int16:
            return [[int(v) for v in hop]]
        return [[v / 32768.0 for v in hop]]

    def _run_hop(self, hop: list[float]) -> float:
        feed: dict[str, Any] = {self._audio_input_name: self._format_audio_hop(hop)}
        if self._sr_input_name is not None:
            if self._np is not None:
                feed[self._sr_input_name] = self._np.asarray(self.sample_rate, dtype=self._np.int64)
            else:
                feed[self._sr_input_name] = self.sample_rate
        for name in self._state_input_names:
            feed[name] = self._state_values[name]

        outputs = list(self._session.run(None, feed))
        if not outputs:
            return 0.0

        prob_raw = outputs[self._prob_output_idx]
        if self._np is not None:
            prob_val = float(self._np.asarray(prob_raw).reshape(-1)[0])
        else:
            val = prob_raw
            while isinstance(val, (list, tuple)) and val:
                val = val[0]
            prob_val = float(val)

        if self._state_input_names and len(outputs) > self._state_output_start:
            next_states = outputs[self._state_output_start :]
            for name, next_val in zip(self._state_input_names, next_states):
                self._state_values[name] = next_val

        if math.isnan(prob_val):
            return 0.0
        return max(0.0, min(1.0, prob_val))

    def feed_frame(self, pcm_16k: bytes) -> float:
        """Feed little-endian 16 kHz PCM16 bytes and return peak speech probability."""
        samples = _pcm16_to_float_samples(pcm_16k)
        if not samples:
            return 0.0
        self._buf.extend(samples)
        if len(self._buf) < self.hop_samples:
            return self._last_prob
        peak_prob = 0.0
        while len(self._buf) >= self.hop_samples:
            hop = self._buf[: self.hop_samples]
            del self._buf[: self.hop_samples]
            prob = self._run_hop(hop)
            if prob > peak_prob:
                peak_prob = prob
        self._last_prob = peak_prob
        return peak_prob


def select_vad_backend(
    mode: str = DEFAULT_VAD_BACKEND,
    *,
    model_path: str | Path | None = None,
) -> tuple[str, TenVadBackend | None]:
    """Select active VAD backend (`'ten-vad'` or `'energy'`), falling back cleanly."""
    normalized = normalize_vad_backend(mode)
    if normalized == "energy":
        return "energy", None
    try:
        backend = TenVadBackend(model_path=model_path)
    except TenVadUnavailable:
        return "energy", None
    return "ten-vad", backend
