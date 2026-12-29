"""Offline unit tests for local ONNX PII image redaction."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from freefall.capture import pii_redactor

np = pytest.importorskip("numpy")


@dataclass
class _FakeInput:
    name: str
    shape: tuple[Any, ...]
    type: str = "tensor(float)"


class _FakeSession:
    def __init__(
        self,
        boxes: np.ndarray,
        logits: np.ndarray,
        *,
        input_name: str = "input",
        input_shape: tuple[Any, ...] = (1, 3, 512, 512),
        input_type: str = "tensor(float)",
        error: Exception | None = None,
    ) -> None:
        self._boxes = boxes
        self._logits = logits
        self._input = _FakeInput(name=input_name, shape=input_shape, type=input_type)
        self._error = error
        self.last_feeds: dict[str, np.ndarray] | None = None

    def get_inputs(self) -> list[_FakeInput]:
        return [self._input]

    def run(self, output_names: Any, input_feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.last_feeds = input_feed
        if self._error is not None:
            raise self._error
        return [self._boxes, self._logits]


def _make_jpeg(img: Image.Image, *, quality: int = 90) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def test_catalog_constants_and_provider_selection() -> None:
    assert len(pii_redactor.CLASSES) == 12
    assert pii_redactor.DEFAULT_MODEL == "rfdetr:v11"
    assert pii_redactor.DEFAULT_MODEL in pii_redactor.MODELS
    assert "rfdetr:v38" in pii_redactor.MODELS

    for spec, meta in pii_redactor.MODELS.items():
        assert pii_redactor.is_catalog_spec(spec)
        assert len(meta.revision) == 40
        assert len(meta.sha256) == 64
        assert meta.size > 0
        assert meta.filename.endswith(".onnx")

    assert not pii_redactor.is_catalog_spec("/some/custom/model.onnx")

    assert pii_redactor.select_providers(["CPUExecutionProvider"]) == ["CPUExecutionProvider"]
    assert pii_redactor.select_providers(["CPUExecutionProvider", "DmlExecutionProvider", "CUDAExecutionProvider"]) == [
        "CUDAExecutionProvider",
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert pii_redactor.select_providers(["CoreMLExecutionProvider", "ROCMExecutionProvider"]) == [
        "ROCMExecutionProvider",
        "CoreMLExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert pii_redactor.select_providers([]) == ["CPUExecutionProvider"]


def test_resolve_model_path_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(models_dir))

    assert pii_redactor.models_root() == models_dir
    default_path = pii_redactor.resolve_model_path(pii_redactor.DEFAULT_MODEL)
    assert default_path == models_dir / "pii-image-redactor" / "rfdetr_v11.onnx"

    custom = tmp_path / "custom.onnx"
    assert pii_redactor.resolve_model_path(str(custom)) == custom
    assert not pii_redactor.installed(str(custom))

    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)
    assert "missing" in (pii_redactor.problem(str(custom)) or "").lower()

    sub_dir = tmp_path / "dir_not_file"
    sub_dir.mkdir()
    assert not pii_redactor.installed(str(sub_dir))
    assert pii_redactor.problem(str(sub_dir)) is not None

    empty_file = tmp_path / "empty.onnx"
    empty_file.write_bytes(b"")
    assert not pii_redactor.installed(str(empty_file))
    assert pii_redactor.problem(str(empty_file)) is not None

    custom.write_bytes(b"fake-onnx")
    assert pii_redactor.installed(str(custom))
    assert pii_redactor.problem(str(custom)) is None

    assert not pii_redactor.installed("   ")
    assert pii_redactor.problem("   ") is not None
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.resolve_model_path("   ")

    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: False)
    assert pii_redactor.problem(str(custom)) is not None


@pytest.fixture
def fake_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[str, bytes]:
    spec = "rfdetr:test"
    payload = b"onnx-test-weights-" * 200
    sha = hashlib.sha256(payload).hexdigest()
    monkeypatch.setitem(
        pii_redactor.MODELS,
        spec,
        pii_redactor.PiiModelSpec(
            folder="pii-image-redactor",
            repo="org/pii-test",
            revision="a" * 40,
            filename="test_model.onnx",
            size=len(payload),
            sha256=sha,
            description="Test model",
        ),
    )
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    return spec, payload


def _mock_http(
    payload_by_path: dict[str, bytes],
    *,
    seen_urls: list[str] | None = None,
    status: int = 200,
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_urls is not None:
            seen_urls.append(str(request.url))
        if status != 200:
            return httpx.Response(status)
        name = request.url.path.rsplit("/", 1)[-1]
        if name in payload_by_path:
            return httpx.Response(200, content=payload_by_path[name])
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_install_downloads_verifies_sha256_skips_when_valid_and_removes(
    fake_catalog: tuple[str, bytes],
) -> None:
    spec, payload = fake_catalog
    seen: list[str] = []
    progress: list[float] = []

    assert not pii_redactor.installed(spec)
    with _mock_http({"test_model.onnx": payload}, seen_urls=seen) as client:
        path = pii_redactor.install(spec, progress.append, http=client)

    assert path == pii_redactor.resolve_model_path(spec)
    assert path.read_bytes() == payload
    assert pii_redactor.installed(spec)
    assert len(seen) == 1
    assert seen[0] == f"https://huggingface.co/org/pii-test/resolve/{'a' * 40}/test_model.onnx"
    assert progress and progress == sorted(progress) and progress[-1] == 1.0
    assert not list(path.parent.glob("*.part"))
    assert (path.stat().st_mode & 0o777) == 0o600

    # Calling install again when target already matches size and sha256 skips network.
    seen_again: list[str] = []
    progress_again: list[float] = []
    with _mock_http({"test_model.onnx": payload}, seen_urls=seen_again) as client:
        again = pii_redactor.install(spec, progress_again.append, http=client)
    assert again == path
    assert seen_again == []
    assert progress_again == [1.0]

    pii_redactor.remove(spec)
    assert not path.exists()
    assert not path.parent.exists()
    # Removing an already absent model is a safe no-op.
    pii_redactor.remove(spec)


def test_install_rejects_bad_sha256_oversized_stream_and_non_catalog(
    fake_catalog: tuple[str, bytes],
) -> None:
    spec, payload = fake_catalog
    target = pii_redactor.resolve_model_path(spec)

    # Wrong content of identical length -> SHA-256 mismatch.
    with _mock_http({"test_model.onnx": b"x" * len(payload)}) as client:
        with pytest.raises(pii_redactor.PiiRedactionError, match="expected"):
            pii_redactor.install(spec, http=client)
    assert not target.exists()
    assert not list(target.parent.glob("*.part"))

    # Oversized stream -> aborted before completing.
    with _mock_http({"test_model.onnx": payload + b"extra"}) as client:
        with pytest.raises(pii_redactor.PiiRedactionError):
            pii_redactor.install(spec, http=client)
    assert not target.exists()
    assert not list(target.parent.glob("*.part"))

    # Missing upstream -> 404 message.
    with _mock_http({}) as client:
        with pytest.raises(pii_redactor.PiiRedactionError, match="no longer"):
            pii_redactor.install(spec, http=client)

    # HTTP error -> download failed message.
    with _mock_http({}, status=503) as client:
        with pytest.raises(pii_redactor.PiiRedactionError, match="Download failed"):
            pii_redactor.install(spec, http=client)

    # Non-catalog spec rejected.
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.install("/tmp/not-a-catalog-spec.onnx")


def test_install_redownloads_if_existing_file_has_matching_size_but_bad_sha256(
    fake_catalog: tuple[str, bytes],
) -> None:
    spec, payload = fake_catalog
    target = pii_redactor.resolve_model_path(spec)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"z" * len(payload))

    seen: list[str] = []
    with _mock_http({"test_model.onnx": payload}, seen_urls=seen) as client:
        pii_redactor.install(spec, http=client)

    assert len(seen) == 1
    assert target.read_bytes() == payload


def test_preprocess_converts_rgb_normalizes_imagenet_and_respects_dtype() -> None:
    boxes = np.zeros((1, 1, 4), dtype=np.float32)
    logits = np.full((1, 1, 13), -20.0, dtype=np.float32)

    img = Image.new("RGBA", (80, 40), (255, 128, 0, 200))

    sess_f32 = _FakeSession(
        boxes, logits, input_name="pixel_values", input_shape=(1, 3, 512, 512), input_type="tensor(float)"
    )
    model_f32 = pii_redactor.OnnxPiiModel(session=sess_f32)
    assert model_f32.detect(img) == []
    assert sess_f32.last_feeds is not None
    tensor32 = sess_f32.last_feeds["pixel_values"]
    assert tensor32.shape == (1, 3, 512, 512)
    assert tensor32.dtype == np.float32

    expected_r = (1.0 - 0.485) / 0.229
    expected_g = (128.0 / 255.0 - 0.456) / 0.224
    expected_b = (0.0 - 0.406) / 0.225
    np.testing.assert_allclose(tensor32[0, 0], expected_r, atol=1e-4)
    np.testing.assert_allclose(tensor32[0, 1], expected_g, atol=1e-4)
    np.testing.assert_allclose(tensor32[0, 2], expected_b, atol=1e-4)

    # Dynamic spatial dims fall back to 512x512 and float16 input type casts cleanly.
    sess_f16 = _FakeSession(
        boxes,
        logits,
        input_name="img",
        input_shape=("batch", 3, "h", "w"),
        input_type="tensor(float16)",
    )
    model_f16 = pii_redactor.OnnxPiiModel(session=sess_f16)
    assert model_f16.detect(img) == []
    assert sess_f16.last_feeds is not None
    tensor16 = sess_f16.last_feeds["img"]
    assert tensor16.shape == (1, 3, 512, 512)
    assert tensor16.dtype == np.float16


def test_postprocess_uses_sigmoid_ignores_background_and_draws_solid_black() -> None:
    # Query 0: high private_email logit (class 1) AND high background logit (class 12) -> must still redact.
    # Query 1: high background logit ONLY (class 12) -> must be ignored.
    # Query 2: multiple classes moderately high so softmax would fail threshold (0.30) while sigmoid passes!
    # Query 3: near top-left corner extending outside border -> must clamp cleanly with padding.
    # Query 4: degenerate zero-width box -> must be skipped.
    boxes = np.array(
        [
            [
                [0.25, 0.50, 0.20, 0.40],  # on 200x100 -> x:[30, 70], y:[30, 70]
                [0.75, 0.50, 0.20, 0.40],  # background only
                [0.80, 0.25, 0.10, 0.20],  # on 200x100 -> x:[150, 170], y:[15, 35]
                [0.02, 0.02, 0.10, 0.10],  # border clamp -> x:[0, 14+pad], y:[0, 7+pad]
                [0.50, 0.50, 0.00, 0.20],  # degenerate width
            ]
        ],
        dtype=np.float32,
    )
    logits = np.full((1, 5, 13), -10.0, dtype=np.float32)
    logits[0, 0, 1] = 2.0  # sigmoid ~0.881 (private_email)
    logits[0, 0, 12] = 9.0  # background channel must be ignored
    logits[0, 1, 12] = 10.0  # background only -> ignored
    # All 12 classes equal logit -0.5 -> sigmoid ~0.378 (>= 0.30), softmax would be 1/12 ~0.083 (< 0.30)
    logits[0, 2, :12] = -0.5
    logits[0, 3, 11] = 1.5  # secret
    logits[0, 4, 0] = 5.0  # degenerate box

    sess = _FakeSession(boxes, logits)
    model = pii_redactor.OnnxPiiModel(session=sess, model_name="rfdetr:v11")

    original = Image.new("RGB", (200, 100), (20, 180, 90))
    redacted, result = model.redact_image(original, threshold=0.30, padding=2)

    # Original image must not be mutated.
    assert original.getpixel((50, 50)) == (20, 180, 90)
    assert result.model == "rfdetr:v11"
    assert result.elapsed_ms >= 0.0
    assert len(result.boxes) == 3

    by_label = {b.label: b for b in result.boxes}
    assert set(by_label) == {"private_email", "secret", "private_person"}

    email_box = by_label["private_email"]
    # float32 conservative floor/ceil expands [30, 70] by at most 1px before padding=2 -> [27, 73]
    assert (email_box.x1, email_box.y1, email_box.x2, email_box.y2) == (27, 27, 73, 73)

    secret_box = by_label["secret"]
    assert secret_box.x1 == 0 and secret_box.y1 == 0
    # float32 ceil rounds 14.00000006 -> 15 and 7.00000003 -> 8 before padding=2 -> (17, 10)
    assert secret_box.x2 == 17 and secret_box.y2 == 10

    # Pixels strictly inside redacted boxes must be exact solid black (0, 0, 0).
    for box in result.boxes:
        assert redacted.getpixel((box.x1, box.y1)) == (0, 0, 0)
        assert redacted.getpixel((box.x2 - 1, box.y2 - 1)) == (0, 0, 0)

    # Pixels immediately outside redacted box and inside background-only query stay untouched.
    assert redacted.getpixel((email_box.x1 - 1, 50)) == (20, 180, 90)
    assert redacted.getpixel((email_box.x2, 50)) == (20, 180, 90)
    assert redacted.getpixel((150, 50)) == (20, 180, 90)


def test_redact_jpeg_clean_frame_returns_original_bytes_and_redacts_when_detected() -> None:
    img = Image.new("RGB", (100, 100), (40, 120, 220))
    raw_jpeg = _make_jpeg(img)

    clean_sess = _FakeSession(
        np.array([[[0.5, 0.5, 0.4, 0.4]]], dtype=np.float32),
        np.full((1, 1, 13), -8.0, dtype=np.float32),
    )
    clean_model = pii_redactor.OnnxPiiModel(session=clean_sess)
    out_bytes, clean_res = clean_model.redact_jpeg(raw_jpeg)
    assert out_bytes is raw_jpeg
    assert clean_res.boxes == ()

    hit_logits = np.full((1, 1, 13), -8.0, dtype=np.float32)
    hit_logits[0, 0, 0] = 4.0
    hit_sess = _FakeSession(
        np.array([[[0.5, 0.5, 0.4, 0.4]]], dtype=np.float32),
        hit_logits,
    )
    hit_model = pii_redactor.OnnxPiiModel(session=hit_sess)
    redacted_bytes, hit_res = hit_model.redact_jpeg(raw_jpeg, quality=95)
    assert redacted_bytes != raw_jpeg
    assert len(hit_res.boxes) == 1
    decoded = Image.open(io.BytesIO(redacted_bytes)).convert("RGB")
    r, g, b = decoded.getpixel((50, 50))
    assert max(r, g, b) < 10
    ro, go, bo = decoded.getpixel((5, 5))
    assert bo > 180 and ro < 80


def test_fail_closed_errors_on_runtime_missing_model_and_corrupt_jpeg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    pii_redactor.clear_cache()

    # Missing model raises PiiRedactionError.
    redactor = pii_redactor.LocalPiiRedactor(pii_redactor.DEFAULT_MODEL)
    with pytest.raises(pii_redactor.PiiRedactionError):
        redactor.redact_image(Image.new("RGB", (10, 10)))

    # Missing runtime raises PiiRedactionError even for an existing file.
    custom = tmp_path / "model.onnx"
    custom.write_bytes(b"placeholder")
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: False)
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.LocalPiiRedactor(str(custom)).redact_image(Image.new("RGB", (10, 10)))

    # Invalid custom path (directory) raises PiiRedactionError.
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.LocalPiiRedactor(str(tmp_path)).redact_image(Image.new("RGB", (10, 10)))

    # Runtime exception during session.run raises PiiRedactionError.
    bad_sess = _FakeSession(
        np.zeros((1, 1, 4), dtype=np.float32),
        np.zeros((1, 1, 12), dtype=np.float32),
        error=RuntimeError("onnx boom"),
    )
    bad_model = pii_redactor.OnnxPiiModel(session=bad_sess)
    with pytest.raises(pii_redactor.PiiRedactionError, match="onnx boom"):
        pii_redactor.LocalPiiRedactor(model=bad_model).redact_image(Image.new("RGB", (10, 10)))

    # Invalid JPEG bytes raise PiiRedactionError.
    good_sess = _FakeSession(
        np.zeros((1, 1, 4), dtype=np.float32),
        np.full((1, 1, 12), -10.0, dtype=np.float32),
    )
    good_model = pii_redactor.OnnxPiiModel(session=good_sess)
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.LocalPiiRedactor(model=good_model).redact_jpeg(b"not-a-jpeg")

    # Malformed output shape (fewer than 12 classes) raises PiiRedactionError.
    short_sess = _FakeSession(
        np.zeros((1, 1, 4), dtype=np.float32),
        np.zeros((1, 1, 5), dtype=np.float32),
    )
    with pytest.raises(pii_redactor.PiiRedactionError):
        pii_redactor.OnnxPiiModel(session=short_sess).detect(Image.new("RGB", (10, 10)))


def test_local_pii_redactor_caches_model_and_preload_never_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pii_redactor.clear_cache()
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)

    custom = tmp_path / "cached.onnx"
    custom.write_bytes(b"fake-weights")

    real_model_cls = pii_redactor.OnnxPiiModel
    calls = 0

    def _fake_loader(path: Path, *, model_name: str) -> pii_redactor.OnnxPiiModel:
        nonlocal calls
        calls += 1
        return real_model_cls(
            session=_FakeSession(
                np.zeros((1, 1, 4), dtype=np.float32),
                np.full((1, 1, 12), -10.0, dtype=np.float32),
            ),
            model_name=model_name,
        )

    monkeypatch.setattr(pii_redactor, "OnnxPiiModel", _fake_loader)

    r1 = pii_redactor.LocalPiiRedactor(str(custom))
    r2 = pii_redactor.LocalPiiRedactor(str(custom))
    r1.redact_image(Image.new("RGB", (10, 10)))
    r2.redact_image(Image.new("RGB", (10, 10)))
    assert calls == 1

    pii_redactor.clear_cache()
    r1.redact_image(Image.new("RGB", (10, 10)))
    assert calls == 2

    # Preload on a missing model must swallow errors and finish cleanly.
    thread = pii_redactor.LocalPiiRedactor(str(tmp_path / "absent.onnx")).preload()
    thread.join(timeout=2.0)
    assert not thread.is_alive()


def test_symlinks_rejected_by_installed_problem_and_install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)

    real_file = tmp_path / "real.onnx"
    real_file.write_bytes(b"weights")
    link_file = tmp_path / "link.onnx"
    link_file.symlink_to(real_file)

    assert not pii_redactor.installed(str(link_file))
    err = pii_redactor.problem(str(link_file))
    assert err is not None and "symlink" in err.lower()

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    models_root = tmp_path / "models"
    models_root.mkdir(parents=True, exist_ok=True)
    (models_root / "pii-image-redactor").symlink_to(real_dir)
    with pytest.raises(pii_redactor.PiiRedactionError, match="symlink"):
        pii_redactor.install("rfdetr:v11")


def test_detect_rejects_invalid_threshold_and_malformed_outputs() -> None:
    sess = _FakeSession(
        np.zeros((1, 1, 4), dtype=np.float32),
        np.full((1, 1, 12), -10.0, dtype=np.float32),
    )
    model = pii_redactor.OnnxPiiModel(session=sess)
    img = Image.new("RGB", (10, 10))
    for bad in (float("nan"), float("inf"), 0.0, -0.1, 1.5, True):
        with pytest.raises(pii_redactor.PiiRedactionError, match="threshold"):
            model.detect(img, threshold=bad)

    class _BadOutputSession:
        def get_inputs(self):
            return [_FakeInput("input", [1, 3, 512, 512], "tensor(float)")]

        def run(self, _outputs, _feed):
            return [[], []]

    bad_model = pii_redactor.OnnxPiiModel(session=_BadOutputSession())
    with pytest.raises(pii_redactor.PiiRedactionError, match="Malformed"):
        bad_model.detect(img)
