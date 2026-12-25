"""Local on-device PII screenshot redaction using ONNX Runtime.

Model catalog: `screenpipe/pii-image-redactor`
(https://huggingface.co/screenpipe/pii-image-redactor).
License notice: upstream weights are distributed under CC BY-NC 4.0
(non-commercial use only). Weights are never bundled in this repository and
are downloaded on demand with SHA-256 verification.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import math
import os
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

import httpx

if TYPE_CHECKING:
    from PIL import Image

CLASSES: tuple[str, ...] = (
    "private_person",
    "private_email",
    "private_phone",
    "private_address",
    "private_url",
    "private_company",
    "private_repo",
    "private_handle",
    "private_channel",
    "private_id",
    "private_date",
    "secret",
)

DEFAULT_MODEL = "rfdetr:v11"
DEFAULT_THRESHOLD = 0.30
DEFAULT_PADDING = 0
DEFAULT_THREADS = 4
CHUNK = 1 << 20

HF_REPO = "screenpipe/pii-image-redactor"
HF_REVISION = "fa63646b0e67b216a59fe1cd22c8d9b6447af905"

HARDWARE_PROVIDERS: tuple[str, ...] = (
    "CUDAExecutionProvider",
    "ROCMExecutionProvider",
    "CoreMLExecutionProvider",
    "DmlExecutionProvider",
)
CPU_PROVIDER = "CPUExecutionProvider"


class PiiRedactionError(RuntimeError):
    """Raised when local PII redaction cannot run (fail-closed)."""

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


@dataclass(frozen=True)
class PiiModelSpec:
    folder: str
    repo: str
    revision: str
    filename: str
    size: int
    sha256: str
    description: str
    older: tuple[str, ...] = ()


MODELS: dict[str, PiiModelSpec] = {
    "rfdetr:v11": PiiModelSpec(
        folder="pii-image-redactor",
        repo=HF_REPO,
        revision=HF_REVISION,
        filename="rfdetr_v11.onnx",
        size=113985527,
        sha256="13912b66f17f74839e6d07c2399f5b11fd98523f26e78ac7bdaa676472129cb3",
        description="RF-DETR v11 (fp32, 512x512, ~109 MB, canonical default)",
    ),
    "rfdetr:v38": PiiModelSpec(
        folder="pii-image-redactor",
        repo=HF_REPO,
        revision=HF_REVISION,
        filename="rfdetr_v38.onnx",
        size=59870201,
        sha256="0e968657aafcfb2c5d61ece264d5959ddeeec53091171fae226b45ecd3a8a880",
        description="RF-DETR v38 (compact fp16 weights, 512x512 fp32 input, ~57 MB)",
    ),
}


def models_root() -> Path:
    root = os.environ.get("FREEFALL_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Freefall/models"
    return Path.home() / ".freefall/models"


def is_catalog_spec(spec: str) -> bool:
    return spec in MODELS


def resolve_model_path(spec: str) -> Path:
    if not spec or not spec.strip():
        raise PiiRedactionError("PII model spec or path cannot be empty.")
    if spec in MODELS:
        model = MODELS[spec]
        return models_root() / model.folder / model.filename
    return Path(spec).expanduser()


def runtime_available() -> bool:
    for mod in ("onnxruntime", "numpy", "PIL"):
        try:
            if importlib.util.find_spec(mod) is None:
                return False
        except (ImportError, ValueError):
            return False
    return True


def python_supported() -> bool:
    return ((3, 12) <= sys.version_info[:2] < (3, 14)) or runtime_available()


def _regular_file_size(path: Path) -> int | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_size


def installed(spec: str = DEFAULT_MODEL) -> bool:
    if not spec or not spec.strip():
        return False
    path = resolve_model_path(spec)
    size = _regular_file_size(path)
    if size is None:
        return False
    if spec in MODELS:
        return size == MODELS[spec].size
    return size > 0


def problem(spec: str = DEFAULT_MODEL) -> str | None:
    if not spec or not spec.strip():
        return f"PII model spec is empty. Install the default model with: freefall pii-model install {DEFAULT_MODEL}"
    if not runtime_available():
        if not python_supported():
            return (
                f"Local PII redaction needs Python 3.12 or 3.13 (running {sys.version_info[0]}.{sys.version_info[1]}) "
                "or the pii-redact runtime installed (onnxruntime, numpy, Pillow)."
            )
        return (
            "Local PII redaction runtime is missing (requires onnxruntime, numpy, and Pillow; "
            "install the pii-redact extra)."
        )
    if spec in MODELS:
        if not installed(spec):
            return f"The PII redaction model {spec} is not installed. Run: freefall pii-model install {spec}"
        return None
    path = resolve_model_path(spec)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return f"The PII redaction model file is missing: {path}"
    except OSError as exc:
        return f"Cannot inspect the PII redaction model path {path}: {exc.strerror or exc}"
    if stat.S_ISLNK(st.st_mode):
        return f"The PII redaction model path must be a regular file (symlinks are not allowed): {path}"
    if stat.S_ISDIR(st.st_mode):
        return f"The PII redaction model path is a directory, not a file: {path}"
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return f"The PII redaction model path is not a non-empty regular file: {path}"
    return None


def select_providers(available: Iterable[str]) -> list[str]:
    avail = set(available)
    chosen = [provider for provider in HARDWARE_PROVIDERS if provider in avail]
    chosen.append(CPU_PROVIDER)
    return chosen


def _file_matches(path: Path, expected_size: int, expected_sha256: str) -> bool:
    if _regular_file_size(path) != expected_size:
        return False
    digest = hashlib.sha256()
    try:
        with path.open("rb") as f:
            while chunk := f.read(CHUNK):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == expected_sha256


def install(
    spec: str = DEFAULT_MODEL,
    progress: Callable[[float], None] = lambda _: None,
    *,
    http: httpx.Client | None = None,
) -> Path:
    if spec not in MODELS:
        choices = ", ".join(sorted(MODELS))
        raise PiiRedactionError(f"Only catalog PII models can be downloaded ({choices}); got {spec!r}.")
    model = MODELS[spec]
    target = resolve_model_path(spec)
    folder = target.parent
    if folder.is_symlink():
        raise PiiRedactionError(f"Refusing to install PII model into symlinked folder: {folder}")
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PiiRedactionError(f"Cannot create the PII model folder: {exc.strerror or exc}") from exc
    if folder.is_symlink():
        raise PiiRedactionError(f"Refusing to install PII model into symlinked folder: {folder}")
    if target.is_symlink():
        raise PiiRedactionError(f"Refusing to overwrite symlinked PII model path: {target}")

    if _file_matches(target, model.size, model.sha256):
        progress(1.0)
        return target

    client = http or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0))
    try:
        revisions = (model.revision, *model.older)
        gone = 0
        ok = False
        try:
            for revision in revisions:
                url = f"https://huggingface.co/{model.repo}/resolve/{revision}/{model.filename}"
                with client.stream("GET", url) as resp:
                    if resp.status_code == 404:
                        gone += 1
                        continue
                    resp.raise_for_status()
                    digest, got = hashlib.sha256(), 0
                    fd, temp_path = tempfile.mkstemp(prefix=f"{target.name}.", suffix=".part", dir=folder)
                    part = Path(temp_path)
                    try:
                        with os.fdopen(fd, "wb") as f:
                            for chunk in resp.iter_bytes(CHUNK):
                                got += len(chunk)
                                if got > model.size:
                                    break
                                f.write(chunk)
                                digest.update(chunk)
                                progress(min(1.0, got / model.size))
                        if got == model.size and digest.hexdigest() == model.sha256:
                            os.chmod(part, 0o600)
                            part.replace(target)
                            ok = True
                            break
                    finally:
                        part.unlink(missing_ok=True)
        except httpx.HTTPError as exc:
            raise PiiRedactionError(
                f"Download failed ({type(exc).__name__}). Check your connection and try again."
            ) from exc

        if not ok and gone == len(revisions):
            raise PiiRedactionError(
                f"The file {model.filename} of {spec} is no longer where this version of Freefall downloads it from "
                "(the model's publisher moved it). Update Freefall, or pick another PII model."
            )
        if not ok:
            raise PiiRedactionError(f"The downloaded file {model.filename} is not the expected one. Try again.")
    except OSError as exc:
        raise PiiRedactionError(f"Cannot save the PII model: {exc.strerror or exc}") from exc
    finally:
        if http is None:
            client.close()
    return target


def remove(spec: str = DEFAULT_MODEL) -> None:
    if spec not in MODELS:
        raise PiiRedactionError(f"Only catalog PII models can be removed; got {spec!r}.")
    target = resolve_model_path(spec)
    try:
        if target.exists() or target.is_symlink():
            os.unlink(target)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            raise PiiRedactionError(f"Cannot remove the PII model: {exc.strerror or exc}") from exc
    folder = target.parent
    try:
        if folder.is_dir():
            folder.rmdir()
    except OSError:
        # why: keep the folder if another model or file still resides inside it
        pass


@dataclass(frozen=True)
class Detection:
    x1: int
    y1: int
    x2: int
    y2: int
    score: float
    label: str


@dataclass(frozen=True)
class RedactionResult:
    boxes: tuple[Detection, ...]
    elapsed_ms: float
    model: str


_IMAGENET_MEAN = (0.485, 0.456, 0.406)
_IMAGENET_STD = (0.229, 0.224, 0.225)


class OnnxPiiModel:
    """Runs local RF-DETR ONNX PII detection and draws solid opaque black boxes."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        session: Any | None = None,
        model_name: str = DEFAULT_MODEL,
        threads: int = DEFAULT_THREADS,
    ) -> None:
        self.model_name = model_name
        if session is None:
            if model_path is None:
                raise PiiRedactionError("PII model path is required when no ONNX session is provided.")
            path = Path(model_path).expanduser()
            size = _regular_file_size(path)
            if size is None or size <= 0:
                raise PiiRedactionError(f"PII model path is not a readable non-empty file: {path}")
            try:
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.log_severity_level = 3
                opts.intra_op_num_threads = max(1, min(int(threads), os.cpu_count() or 1))
                providers = select_providers(ort.get_available_providers())
                session = ort.InferenceSession(str(path), sess_options=opts, providers=providers)
            except PiiRedactionError:
                raise
            except Exception as exc:
                raise PiiRedactionError(f"Failed to load PII ONNX model ({type(exc).__name__}): {exc}") from exc

        self._session = session
        try:
            inp = self._session.get_inputs()[0]
        except Exception as exc:
            raise PiiRedactionError(f"Invalid PII ONNX model inputs ({type(exc).__name__}): {exc}") from exc

        self.input_name = str(inp.name)
        shape = tuple(getattr(inp, "shape", ()) or ())
        self.input_height = shape[2] if len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0 else 512
        self.input_width = shape[3] if len(shape) >= 4 and isinstance(shape[3], int) and shape[3] > 0 else 512
        self.input_type = str(getattr(inp, "type", "tensor(float)"))
        self.is_fp16 = "float16" in self.input_type

    def detect(
        self,
        img: Image.Image,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        padding: int = DEFAULT_PADDING,
    ) -> list[Detection]:
        import numpy as np
        from PIL import Image as PILImage

        rgb = img if img.mode == "RGB" else img.convert("RGB")
        width, height = rgb.size
        if width <= 0 or height <= 0:
            return []

        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(threshold)
            or not (0.0 < float(threshold) <= 1.0)
        ):
            raise PiiRedactionError(f"Invalid PII threshold: {threshold!r} (expected a finite number in (0.0, 1.0]).")
        thr = float(threshold)

        pad = max(0, int(padding))
        resized = rgb.resize((self.input_width, self.input_height), PILImage.Resampling.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32)
        mean = np.asarray(_IMAGENET_MEAN, dtype=np.float32)
        std = np.asarray(_IMAGENET_STD, dtype=np.float32)
        norm = (arr / 255.0 - mean) / std
        tensor = np.transpose(norm, (2, 0, 1))[None, ...]
        tensor = tensor.astype(np.float16 if self.is_fp16 else np.float32, copy=False)

        try:
            outputs = self._session.run(None, {self.input_name: tensor})
        except Exception as exc:
            raise PiiRedactionError(f"PII ONNX inference failed ({type(exc).__name__}): {exc}") from exc

        if not outputs or len(outputs) < 2:
            raise PiiRedactionError(f"PII ONNX model returned {len(outputs) if outputs else 0} outputs; expected 2.")

        try:
            raw_boxes = outputs[0][0]
            raw_logits = outputs[1][0]
            boxes = np.asarray(raw_boxes, dtype=np.float32)
            logits = np.asarray(raw_logits, dtype=np.float32)
        except (IndexError, TypeError, ValueError) as exc:
            raise PiiRedactionError(f"Malformed PII ONNX output structure: {exc}") from exc
        if boxes.ndim != 2 or boxes.shape[1] != 4 or logits.ndim != 2 or logits.shape[0] != boxes.shape[0]:
            raise PiiRedactionError(f"Unexpected PII model output shapes: boxes={boxes.shape}, logits={logits.shape}")
        num_classes = len(CLASSES)
        if logits.shape[1] < num_classes:
            raise PiiRedactionError(
                f"PII model output has {logits.shape[1]} class channels; expected at least {num_classes}."
            )

        # why: model card requires per-class sigmoid over the 12 PII channels in localizer mode,
        # ignoring the trailing background channel (index 12) so any query with PII >= threshold is redacted.
        class_logits = np.clip(logits[:, :num_classes], -80.0, 80.0)
        probs = 1.0 / (1.0 + np.exp(-class_logits))
        best_class = probs.argmax(axis=1)
        best_score = probs.max(axis=1)

        detections: list[Detection] = []
        for idx in np.flatnonzero(best_score >= thr):
            cx, cy, bw, bh = float(boxes[idx, 0]), float(boxes[idx, 1]), float(boxes[idx, 2]), float(boxes[idx, 3])
            if not all(math.isfinite(v) for v in (cx, cy, bw, bh)) or bw <= 0.0 or bh <= 0.0:
                continue
            raw_x1 = math.floor((cx - bw / 2.0) * width)
            raw_y1 = math.floor((cy - bh / 2.0) * height)
            raw_x2 = math.ceil((cx + bw / 2.0) * width)
            raw_y2 = math.ceil((cy + bh / 2.0) * height)
            if raw_x2 <= raw_x1 or raw_y2 <= raw_y1:
                continue
            x1 = max(0, min(width, raw_x1 - pad))
            y1 = max(0, min(height, raw_y1 - pad))
            x2 = max(0, min(width, raw_x2 + pad))
            y2 = max(0, min(height, raw_y2 + pad))
            if x2 <= x1 or y2 <= y1:
                continue
            detections.append(
                Detection(
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    score=float(best_score[idx]),
                    label=CLASSES[int(best_class[idx])],
                )
            )
        detections.sort(key=lambda det: det.score, reverse=True)
        return detections

    def redact_image(
        self,
        img: Image.Image,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        padding: int = DEFAULT_PADDING,
    ) -> tuple[Image.Image, RedactionResult]:
        from PIL import ImageDraw

        t0 = time.perf_counter()
        detections = self.detect(img, threshold=threshold, padding=padding)
        out = img.copy() if img.mode == "RGB" else img.convert("RGB")
        if detections:
            draw = ImageDraw.Draw(out)
            for det in detections:
                # why: Pillow rectangle end coordinates are inclusive, subtract 1 to match [x1, x2) x [y1, y2).
                draw.rectangle([det.x1, det.y1, max(det.x1, det.x2 - 1), max(det.y1, det.y2 - 1)], fill=(0, 0, 0))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return out, RedactionResult(boxes=tuple(detections), elapsed_ms=elapsed_ms, model=self.model_name)

    def redact_jpeg(
        self,
        jpeg_bytes: bytes,
        *,
        quality: int = 70,
        threshold: float = DEFAULT_THRESHOLD,
        padding: int = DEFAULT_PADDING,
    ) -> tuple[bytes, RedactionResult]:
        from PIL import Image as PILImage

        t0 = time.perf_counter()
        try:
            with PILImage.open(io.BytesIO(jpeg_bytes)) as opened:
                opened.load()
                img = opened.copy()
        except Exception as exc:
            raise PiiRedactionError(f"Failed to decode JPEG for PII redaction ({type(exc).__name__}): {exc}") from exc

        redacted_img, result = self.redact_image(img, threshold=threshold, padding=padding)
        if not result.boxes:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return jpeg_bytes, RedactionResult(boxes=(), elapsed_ms=elapsed_ms, model=result.model)

        buf = io.BytesIO()
        redacted_img.save(buf, format="JPEG", quality=quality)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return buf.getvalue(), RedactionResult(boxes=result.boxes, elapsed_ms=elapsed_ms, model=result.model)


_CACHE: dict[Path, OnnxPiiModel] = {}
_CACHE_LOCK = threading.Lock()


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


class LocalPiiRedactor:
    """Thread-safe cached fail-closed facade for local ONNX PII redaction."""

    def __init__(
        self,
        model_spec: str = DEFAULT_MODEL,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        padding: int = DEFAULT_PADDING,
        model: OnnxPiiModel | None = None,
    ) -> None:
        self.model_spec = model_spec
        self.threshold = threshold
        self.padding = padding
        self._injected_model = model

    def _get_model(self) -> OnnxPiiModel:
        if self._injected_model is not None:
            return self._injected_model
        if why := problem(self.model_spec):
            raise PiiRedactionError(why)
        resolved = resolve_model_path(self.model_spec).resolve()
        with _CACHE_LOCK:
            cached = _CACHE.get(resolved)
            if cached is None:
                cached = OnnxPiiModel(resolved, model_name=self.model_spec)
                _CACHE[resolved] = cached
            return cached

    def preload(self) -> threading.Thread:
        def _warm() -> None:
            try:
                self._get_model()
            except Exception:
                # why: preload is best-effort warmup; actual redaction calls remain strictly fail-closed.
                pass

        thread = threading.Thread(target=_warm, name="pii-redactor-preload", daemon=True)
        thread.start()
        return thread

    def redact_image(self, img: Image.Image) -> tuple[Image.Image, RedactionResult]:
        try:
            return self._get_model().redact_image(img, threshold=self.threshold, padding=self.padding)
        except PiiRedactionError:
            raise
        except Exception as exc:
            raise PiiRedactionError(f"PII image redaction failed ({type(exc).__name__}): {exc}") from exc

    def redact_jpeg(self, jpeg_bytes: bytes, *, quality: int = 70) -> tuple[bytes, RedactionResult]:
        try:
            return self._get_model().redact_jpeg(
                jpeg_bytes,
                quality=quality,
                threshold=self.threshold,
                padding=self.padding,
            )
        except PiiRedactionError:
            raise
        except Exception as exc:
            raise PiiRedactionError(f"PII JPEG redaction failed ({type(exc).__name__}): {exc}") from exc
