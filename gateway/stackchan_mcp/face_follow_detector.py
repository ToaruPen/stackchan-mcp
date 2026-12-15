"""PINTO head/face detection used by the gateway-owned follow runtime.

Two PINTO model families are understood, chosen from the model file name:

* 441 YOLOX-Body-Head-Hand-Face (the original): fixed 320x256 input, head is
  class 1 and face class 3, boxes in input pixels.
* YOLOv9 / YOLO Wholebody (25, 28, 34 classes; file names contain
  ``wholebody``): head is class 7 and face class 16. The ``*_post_*`` exports
  take any input size, resize to the size in their file name (for example
  ``1x3x640x640``) internally and return boxes in that size, so camera frames
  are fed as they are.

Both take raw 0..255 BGR NCHW float input and return ``[N, 7]`` rows of
``[batchno, classid, score, x1, y1, x2, y2]``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Literal, Protocol

from .camera_metrics import BoundedLatencyHistogram


PINTO_INPUT_WIDTH = 320
PINTO_INPUT_HEIGHT = 256
PINTO_HEAD_CLASS_ID = 1
PINTO_FACE_CLASS_ID = 3
PINTO_HEAD_CONFIDENCE = 0.35
PINTO_FACE_CONFIDENCE = 0.40
PINTO_OUTPUT_ROW_LENGTH = 7
WHOLEBODY_HEAD_CLASS_ID = 7
WHOLEBODY_FACE_CLASS_ID = 16
WHOLEBODY_CONFIDENCE = 0.35
WHOLEBODY_DEFAULT_SIZE = 640

AttentionLabel = Literal["head", "face"]

logger = logging.getLogger(__name__)

CUDA_PROVIDER = "CUDAExecutionProvider"
CPU_PROVIDER = "CPUExecutionProvider"


@dataclass(frozen=True, slots=True)
class BoundingBox:
    x_min: float
    y_min: float
    x_max: float
    y_max: float


@dataclass(frozen=True, slots=True)
class AttentionDetection:
    label: AttentionLabel
    confidence: float
    bounding_box: BoundingBox


@dataclass(frozen=True, slots=True)
class PintoModelProfile:
    """Class IDs, box coordinate frame and preprocessing of one model family."""

    name: str
    #: Box coordinates are in pixels of this size.
    input_width: int
    input_height: int
    head_class_id: int
    face_class_id: int
    head_confidence: float
    face_confidence: float
    #: Resize frames to ``input_width`` x ``input_height`` before inference.
    #: False for models that resize internally (dynamic input).
    resize_input: bool = True


PINTO_441_PROFILE = PintoModelProfile(
    name="pinto-441-yolox",
    input_width=PINTO_INPUT_WIDTH,
    input_height=PINTO_INPUT_HEIGHT,
    head_class_id=PINTO_HEAD_CLASS_ID,
    face_class_id=PINTO_FACE_CLASS_ID,
    head_confidence=PINTO_HEAD_CONFIDENCE,
    face_confidence=PINTO_FACE_CONFIDENCE,
)


def profile_for_model(
    model_path: str,
    input_shape: Sequence[object] | None = None,
) -> PintoModelProfile:
    """Pick the model family from its file name (and declared input shape)."""
    name = Path(model_path).name.lower()
    if "wholebody" not in name:
        return PINTO_441_PROFILE
    match = re.search(r"(\d+)x(\d+)(?:\.onnx)?$", name)
    height, width = (
        (int(match.group(1)), int(match.group(2)))
        if match
        else (WHOLEBODY_DEFAULT_SIZE, WHOLEBODY_DEFAULT_SIZE)
    )
    spatial = list(input_shape)[2:4] if input_shape is not None else []
    fixed = len(spatial) == 2 and all(
        isinstance(item, int) and not isinstance(item, bool) and item > 0
        for item in spatial
    )
    if fixed:
        height, width = int(spatial[0]), int(spatial[1])  # type: ignore[call-overload]
    return PintoModelProfile(
        name="pinto-yolo-wholebody",
        input_width=width,
        input_height=height,
        head_class_id=WHOLEBODY_HEAD_CLASS_ID,
        face_class_id=WHOLEBODY_FACE_CLASS_ID,
        head_confidence=WHOLEBODY_CONFIDENCE,
        face_confidence=WHOLEBODY_CONFIDENCE,
        resize_input=fixed,
    )


class AttentionDetector(Protocol):
    async def detect(self, jpeg: bytes) -> list[AttentionDetection]: ...


class OnnxSession(Protocol):
    def run(
        self,
        output_names: list[str],
        feeds: dict[str, object],
    ) -> Sequence[Any]: ...


def parse_pinto_detections(
    values: Sequence[float],
    dimensions: Sequence[int],
    *,
    input_width: int = PINTO_INPUT_WIDTH,
    input_height: int = PINTO_INPUT_HEIGHT,
    head_confidence: float = PINTO_HEAD_CONFIDENCE,
    face_confidence: float = PINTO_FACE_CONFIDENCE,
    head_class_id: int = PINTO_HEAD_CLASS_ID,
    face_class_id: int = PINTO_FACE_CLASS_ID,
) -> list[AttentionDetection]:
    """Validate and parse PINTO's ``[..., 7]`` head/face output."""
    _validate_parser_config(
        input_width=input_width,
        input_height=input_height,
        head_confidence=head_confidence,
        face_confidence=face_confidence,
    )
    if len(dimensions) < 2 or dimensions[-1] != PINTO_OUTPUT_ROW_LENGTH:
        raise ValueError("PINTO output must end in rows of seven values")
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in dimensions):
        raise ValueError("PINTO output dimensions are invalid")
    element_count = math.prod(dimensions)
    if element_count != len(values):
        raise ValueError("PINTO output dimensions do not match its data")

    detections: list[AttentionDetection] = []
    for offset in range(0, len(values), PINTO_OUTPUT_ROW_LENGTH):
        detection = _parse_row(
            values[offset : offset + PINTO_OUTPUT_ROW_LENGTH],
            input_width=input_width,
            input_height=input_height,
            head_confidence=head_confidence,
            face_confidence=face_confidence,
            head_class_id=head_class_id,
            face_class_id=face_class_id,
        )
        if detection is not None:
            detections.append(detection)
    return detections


def select_attention_target(
    detections: Sequence[AttentionDetection],
) -> AttentionDetection | None:
    """Select face before head, then rank by confidence and box area."""
    for label in ("face", "head"):
        candidates = [item for item in detections if item.label == label]
        if candidates:
            return max(candidates, key=_target_rank)
    return None


class PintoFaceDetector:
    """Small async wrapper around a loaded ONNX Runtime session."""

    def __init__(
        self,
        *,
        session: OnnxSession,
        input_name: str,
        output_name: str,
        preprocess: Callable[[bytes], object],
        profile: PintoModelProfile = PINTO_441_PROFILE,
        provider: str = CPU_PROVIDER,
    ) -> None:
        if not input_name or not output_name:
            raise ValueError("PINTO ONNX input and output names are required")
        self._session = session
        self._input_name = input_name
        self._output_name = output_name
        self._preprocess = preprocess
        self._profile = profile
        self._provider = provider
        # Time inside the worker thread, to tell inference cost from the
        # wait for the thread and event loop around it.
        self._preprocess_ms = BoundedLatencyHistogram(maximum_bucket=30_000)
        self._run_ms = BoundedLatencyHistogram(maximum_bucket=30_000)
        self._frames = 0
        self._candidate_frames = 0
        self._no_candidate_frames = 0
        self._no_candidate_raw_class_frames = {"head": 0, "face": 0}
        self._no_candidate_confidence_frames = {
            "head_below_threshold": 0,
            "face_below_threshold": 0,
            "head_at_or_above_threshold": 0,
            "face_at_or_above_threshold": 0,
        }
        self._last_no_candidate_max_confidence_pct: dict[
            str, int | None
        ] = {"head": None, "face": None}

    async def detect(self, jpeg: bytes) -> list[AttentionDetection]:
        """Decode, infer, and parse one JPEG without blocking the event loop."""
        return await asyncio.to_thread(self._detect_sync, jpeg)

    def _detect_sync(self, jpeg: bytes) -> list[AttentionDetection]:
        started = time.perf_counter()
        tensor = self._preprocess(jpeg)
        preprocessed = time.perf_counter()
        outputs = self._session.run(
            [self._output_name],
            {self._input_name: tensor},
        )
        self._preprocess_ms.add((preprocessed - started) * 1_000)
        self._run_ms.add((time.perf_counter() - preprocessed) * 1_000)
        if len(outputs) != 1:
            raise RuntimeError("PINTO attention ONNX output is missing")
        output = outputs[0]
        shape = getattr(output, "shape", None)
        if not isinstance(shape, Sequence):
            raise RuntimeError("PINTO attention ONNX output shape is missing")
        flat = output.reshape(-1).tolist()
        if not isinstance(flat, list):
            raise RuntimeError("PINTO attention ONNX output data is invalid")
        profile = self._profile
        detections = parse_pinto_detections(
            flat,
            tuple(int(item) for item in shape),
            input_width=profile.input_width,
            input_height=profile.input_height,
            head_confidence=profile.head_confidence,
            face_confidence=profile.face_confidence,
            head_class_id=profile.head_class_id,
            face_class_id=profile.face_class_id,
        )
        self._record_diagnostics(flat, detections)
        return detections

    def status(self) -> dict[str, Any]:
        """Return image-free counters for detector threshold ownership."""
        return {
            "model": self._profile.name,
            "provider": self._provider,
            "preprocess_ms": self._preprocess_ms.status(),
            "run_ms": self._run_ms.status(),
            "frames": self._frames,
            "candidate_frames": self._candidate_frames,
            "no_candidate_frames": self._no_candidate_frames,
            "no_candidate_raw_class_frames": dict(
                self._no_candidate_raw_class_frames
            ),
            "no_candidate_confidence_frames": dict(
                self._no_candidate_confidence_frames
            ),
            "last_no_candidate_max_confidence_pct": dict(
                self._last_no_candidate_max_confidence_pct
            ),
        }

    def _record_diagnostics(
        self,
        values: Sequence[float],
        detections: Sequence[AttentionDetection],
    ) -> None:
        self._frames += 1
        if detections:
            self._candidate_frames += 1
            return
        self._no_candidate_frames += 1
        maxima = _maximum_attention_confidences(values, self._profile)
        thresholds = {
            "head": self._profile.head_confidence,
            "face": self._profile.face_confidence,
        }
        for label in ("head", "face"):
            confidence = maxima[label]
            self._last_no_candidate_max_confidence_pct[label] = (
                None
                if confidence is None
                else _confidence_percent(confidence)
            )
            if confidence is None:
                continue
            self._no_candidate_raw_class_frames[label] += 1
            suffix = (
                "below_threshold"
                if confidence < thresholds[label]
                else "at_or_above_threshold"
            )
            self._no_candidate_confidence_frames[f"{label}_{suffix}"] += 1


def load_pinto_face_detector(model_path: str) -> PintoFaceDetector:
    """Load the configured model and optional face-follow dependencies."""
    path = Path(model_path).expanduser()
    if not path.is_file():
        raise RuntimeError("STACKCHAN_FACE_FOLLOW_MODEL must name an ONNX file")
    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise RuntimeError(
            "face follow dependencies are missing; install stackchan-mcp[face-follow]"
        ) from exc

    options = ort.SessionOptions()
    # Inference runs a few times per second at most. Spinning worker threads
    # would keep every core busy between frames for no gain.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    providers = select_providers(
        ort,
        os.getenv("STACKCHAN_FACE_FOLLOW_DEVICE", ""),
    )
    session = ort.InferenceSession(
        str(path),
        sess_options=options,
        providers=providers,
    )
    inputs = session.get_inputs()
    outputs = session.get_outputs()
    if not inputs or not outputs:
        raise RuntimeError("PINTO attention ONNX model has no input or output")
    profile = profile_for_model(str(path), getattr(inputs[0], "shape", None))
    if CUDA_PROVIDER in providers:
        # The first run initialises cuDNN; when that fails ONNX Runtime
        # rebuilds the session on the CPU, so read the provider afterwards.
        _warm_up(session, inputs[0], outputs[0].name)
    active = list(session.get_providers())
    provider = active[0] if active else CPU_PROVIDER
    if CUDA_PROVIDER in providers and provider != CUDA_PROVIDER:
        logger.warning("face follow: CUDA was requested but is unavailable; using the CPU")
    logger.info("face follow: %s on %s", profile.name, provider)

    return PintoFaceDetector(
        session=session,
        input_name=inputs[0].name,
        output_name=outputs[0].name,
        preprocess=create_pinto_preprocessor(
            (profile.input_width, profile.input_height)
            if profile.resize_input
            else None
        ),
        profile=profile,
        provider=provider,
    )


def select_providers(ort: Any, requested: str) -> list[str]:
    """ONNX Runtime providers for ``STACKCHAN_FACE_FOLLOW_DEVICE``.

    ``auto`` (default) uses CUDA when onnxruntime-gpu is installed
    (``[face-follow-cuda]``), ``cpu`` forces the CPU, ``cuda`` requires a GPU.
    NVIDIA's pip wheels are loaded with ``onnxruntime.preload_dlls()`` so no
    system CUDA install is needed.
    """
    device = (requested or "auto").strip().lower()
    if device not in ("auto", "cpu", "cuda"):
        raise RuntimeError("STACKCHAN_FACE_FOLLOW_DEVICE must be auto, cpu or cuda")
    if device == "cpu":
        return [CPU_PROVIDER]
    available = list(ort.get_available_providers())
    if CUDA_PROVIDER not in available:
        if device == "cuda":
            raise RuntimeError(
                "STACKCHAN_FACE_FOLLOW_DEVICE=cuda needs stackchan-mcp[face-follow-cuda]"
            )
        return [CPU_PROVIDER]
    from .cuda_dlls import add_nvidia_dll_dirs

    add_nvidia_dll_dirs()
    preload = getattr(ort, "preload_dlls", None)
    if callable(preload):
        try:
            preload()
        except Exception as exc:  # the session falls back to the CPU itself
            logger.warning("face follow: loading CUDA libraries failed: %s", exc)
    return [CUDA_PROVIDER, CPU_PROVIDER]


def _warm_up(session: Any, model_input: Any, output_name: str) -> None:
    """Run one inference so the first camera frame does not pay GPU setup."""
    try:
        import numpy as np

        shape = list(getattr(model_input, "shape", []) or [])
        dims = [
            item if isinstance(item, int) and item > 0 else default
            for item, default in zip(shape, (1, 3, 240, 320))
        ]
        if len(dims) != 4:
            return
        session.run([output_name], {model_input.name: np.zeros(dims, dtype=np.float32)})
    except Exception as exc:
        logger.debug("face follow warm-up failed: %s", exc)


def create_pinto_preprocessor(
    size: tuple[int, int] | None = (PINTO_INPUT_WIDTH, PINTO_INPUT_HEIGHT),
) -> Callable[[bytes], object]:
    """Create the approved PINTO raw 0..255 BGR NCHW preprocessor."""
    try:
        import numpy as np
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError(
            "face follow dependencies are missing; install stackchan-mcp[face-follow]"
        ) from exc

    def preprocess(jpeg: bytes) -> object:
        with Image.open(BytesIO(jpeg)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            if size is not None:
                image = image.resize(
                    size,
                    resample=Image.Resampling.LANCZOS,
                )
            rgb = np.asarray(image, dtype=np.float32)
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        return np.transpose(bgr, (2, 0, 1))[None, ...]

    return preprocess


def _parse_row(
    row: Sequence[float],
    *,
    input_width: int,
    input_height: int,
    head_confidence: float,
    face_confidence: float,
    head_class_id: int,
    face_class_id: int,
) -> AttentionDetection | None:
    class_id = row[1]
    confidence = row[2]
    label: AttentionLabel | None
    if class_id == head_class_id:
        label = "head"
        threshold = head_confidence
    elif class_id == face_class_id:
        label = "face"
        threshold = face_confidence
    else:
        return None
    if not math.isfinite(confidence) or confidence < threshold:
        return None

    coordinates = (
        _normalized_coordinate(row[3], input_width),
        _normalized_coordinate(row[4], input_height),
        _normalized_coordinate(row[5], input_width),
        _normalized_coordinate(row[6], input_height),
    )
    if any(item is None for item in coordinates):
        return None
    x_min, y_min, x_max, y_max = coordinates
    assert x_min is not None and y_min is not None
    assert x_max is not None and y_max is not None
    if x_max <= x_min or y_max <= y_min:
        return None
    return AttentionDetection(
        label=label,
        confidence=float(confidence),
        bounding_box=BoundingBox(x_min, y_min, x_max, y_max),
    )


def _normalized_coordinate(value: float, dimension: int) -> float | None:
    if not math.isfinite(value):
        return None
    return min(1.0, max(0.0, float(value) / dimension))


def _target_rank(detection: AttentionDetection) -> float:
    box = detection.bounding_box
    area = (box.x_max - box.x_min) * (box.y_max - box.y_min)
    return detection.confidence * math.sqrt(area)


def _maximum_attention_confidences(
    values: Sequence[float],
    profile: PintoModelProfile = PINTO_441_PROFILE,
) -> dict[str, float | None]:
    maxima: dict[str, float | None] = {"head": None, "face": None}
    for offset in range(0, len(values), PINTO_OUTPUT_ROW_LENGTH):
        row = values[offset : offset + PINTO_OUTPUT_ROW_LENGTH]
        class_id = row[1]
        confidence = row[2]
        if not math.isfinite(confidence):
            continue
        label: str | None = None
        if class_id == profile.head_class_id:
            label = "head"
        elif class_id == profile.face_class_id:
            label = "face"
        if label is None:
            continue
        current = maxima[label]
        maxima[label] = confidence if current is None else max(current, confidence)
    return maxima


def _confidence_percent(confidence: float) -> int:
    return round(min(1.0, max(0.0, confidence)) * 100)


def _validate_parser_config(
    *,
    input_width: int,
    input_height: int,
    head_confidence: float,
    face_confidence: float,
) -> None:
    if input_width < 1 or input_height < 1:
        raise ValueError("PINTO input dimensions must be positive")
    if not 0 <= head_confidence <= 1 or not 0 <= face_confidence <= 1:
        raise ValueError("PINTO confidence thresholds must be from zero through one")
