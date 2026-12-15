"""Bounded in-memory camera stream primitives.

StackChan camera frames use authenticated latest-only datagrams, isolated from
MCP control and raw Opus audio. Camera payloads retain the binary ``SCL1``
envelope for bounded validation and device identity checks at the gateway.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import logging
import time
from typing import Any, Protocol

from .camera_metrics import BoundedLatencyHistogram
from .wifi_power_save import (
    WIFI_PS_SCAN_MODE,
    WIFI_PS_STREAM_MODE,
    acquire_wifi_power_save,
    reapply_wifi_power_save,
    release_wifi_power_save,
)


_SCL1_MAGIC = b"SCL1"
_CAMERA_FRAME_KIND = 1
_HEADER_OFFSET = 8
CAMERA_STREAM_IDLE_TIMEOUT_S = 30.0
#: How often :meth:`CameraStreamService.heal_power_save` compares delivered
#: and broken frames, and the least time between two re-applies.
POWER_SAVE_HEAL_WINDOW_S = 2.0
POWER_SAVE_HEAL_COOLDOWN_S = 5.0
#: When a re-apply finds the mode already set, the loss had another cause
#: (for example the device CPU or radio busy with voice audio); back off so the
#: extra tool calls, which also keep the device screen awake, stay rare.
POWER_SAVE_HEAL_MAX_COOLDOWN_S = 300.0
#: Broken frames in one window needed before the lease is re-sent.
POWER_SAVE_HEAL_MIN_BROKEN = 3
logger = logging.getLogger(__name__)


class CameraFrameProtocolError(ValueError):
    """Raised when a payload claims to be SCL1 but violates its contract."""


@dataclass(frozen=True, slots=True)
class CameraFrame:
    """One validated JPEG frame and its device/gateway timing metadata."""

    sequence: int
    device_id: str
    captured_at_ms: int
    encoded_at_ms: int
    received_at_ms: int
    width: int
    height: int
    quality: int
    jpeg: bytes
    capture_wait_us: int | None = None
    encode_us: int | None = None
    received_monotonic_ms: int | None = None
    gateway_sequence: int = 0


def parse_camera_frame(
    payload: bytes,
    *,
    max_frame_bytes: int,
    received_at_ms: int | None = None,
    received_monotonic_ms: int | None = None,
) -> CameraFrame | None:
    """Parse one SCL1 camera frame, returning ``None`` for non-camera binary."""
    if not payload.startswith(_SCL1_MAGIC):
        return None
    if len(payload) < _HEADER_OFFSET:
        raise CameraFrameProtocolError("SCL1 envelope is truncated")

    kind = payload[4]
    if kind != _CAMERA_FRAME_KIND:
        raise CameraFrameProtocolError("SCL1 kind is unsupported")
    if payload[5] != 0:
        raise CameraFrameProtocolError("SCL1 reserved byte must be zero")

    header_length = int.from_bytes(payload[6:8], "big")
    if header_length == 0:
        raise CameraFrameProtocolError("SCL1 header is empty")
    header_end = _HEADER_OFFSET + header_length
    if header_end > len(payload):
        raise CameraFrameProtocolError("SCL1 header exceeds payload size")

    try:
        header_value = json.loads(payload[_HEADER_OFFSET:header_end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CameraFrameProtocolError("SCL1 header is not valid JSON") from exc
    if not isinstance(header_value, dict):
        raise CameraFrameProtocolError("SCL1 header must be an object")

    jpeg = payload[header_end:]
    if len(jpeg) > max_frame_bytes:
        raise CameraFrameProtocolError(
            "SCL1 JPEG exceeds the configured byte limit"
        )
    if len(jpeg) < 4 or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(
        b"\xff\xd9"
    ):
        raise CameraFrameProtocolError("SCL1 payload is not a JPEG")

    sequence = _required_integer(header_value, "seq", minimum=0)
    device_id = header_value.get("deviceId")
    if not isinstance(device_id, str) or not device_id:
        raise CameraFrameProtocolError("SCL1 deviceId is invalid")
    captured_at_ms = _required_integer(
        header_value,
        "captureTimestampMs",
        minimum=0,
    )
    encoded_at_ms = _required_integer(
        header_value,
        "deviceEncodedAtMs",
        minimum=captured_at_ms,
    )
    capture_wait_us = _optional_integer(
        header_value,
        "deviceCaptureWaitUs",
        minimum=0,
    )
    encode_us = _optional_integer(
        header_value,
        "deviceEncodeUs",
        minimum=0,
    )
    width = _required_integer(header_value, "width", minimum=1)
    height = _required_integer(header_value, "height", minimum=1)
    quality = _required_integer(header_value, "quality", minimum=1, maximum=100)
    byte_length = _required_integer(header_value, "byteLength", minimum=1)
    if byte_length != len(jpeg):
        raise CameraFrameProtocolError("SCL1 JPEG byteLength does not match payload")
    if header_value.get("mimeType") != "image/jpeg":
        raise CameraFrameProtocolError("SCL1 mimeType is unsupported")
    if header_value.get("transport") != "binary":
        raise CameraFrameProtocolError("SCL1 transport is unsupported")

    return CameraFrame(
        sequence=sequence,
        device_id=device_id,
        captured_at_ms=captured_at_ms,
        encoded_at_ms=encoded_at_ms,
        received_at_ms=(
            received_at_ms
            if received_at_ms is not None
            else time.time_ns() // 1_000_000
        ),
        width=width,
        height=height,
        quality=quality,
        jpeg=jpeg,
        capture_wait_us=capture_wait_us,
        encode_us=encode_us,
        received_monotonic_ms=(
            received_monotonic_ms
            if received_monotonic_ms is not None
            else time.monotonic_ns() // 1_000_000
        ),
    )


def _required_integer(
    values: dict[str, Any],
    name: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    value = values.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise CameraFrameProtocolError(f"SCL1 {name} is invalid")
    if maximum is not None and value > maximum:
        raise CameraFrameProtocolError(f"SCL1 {name} is invalid")
    return value


def _optional_integer(
    values: dict[str, Any],
    name: str,
    *,
    minimum: int,
) -> int | None:
    if name not in values:
        return None
    return _required_integer(values, name, minimum=minimum)


class LatestCameraFrameStore:
    """Keep only the newest camera frame and bounded aggregate counters."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._latest: CameraFrame | None = None
        self._latest_device_sequence: int | None = None
        self._last_gateway_sequence = -1
        self._received_frames = 0
        self._replaced_frames = 0
        self._stale_frames = 0
        self._max_jpeg_bytes = 0
        self._previous_captured_at_ms: int | None = None
        self._previous_received_monotonic_ms: int | None = None
        self._device_capture_interval_ms = BoundedLatencyHistogram(
            maximum_bucket=30_000
        )
        self._device_capture_wait_us = BoundedLatencyHistogram(
            maximum_bucket=10_000_000
        )
        self._device_encode_us = BoundedLatencyHistogram(
            maximum_bucket=10_000_000
        )
        self._gateway_receive_interval_ms = BoundedLatencyHistogram(
            maximum_bucket=30_000
        )
        self._latest_wait_ms = BoundedLatencyHistogram(maximum_bucket=30_000)
        self._wait_calls = 0
        self._immediate_deliveries = 0
        self._waited_deliveries = 0
        self._wait_timeouts = 0

    async def publish(self, frame: CameraFrame) -> bool:
        """Adopt ``frame`` when it is newer than the current generation."""
        async with self._condition:
            if (
                self._latest_device_sequence is not None
                and frame.sequence <= self._latest_device_sequence
            ):
                self._stale_frames += 1
                return False
            if self._latest is not None:
                self._replaced_frames += 1
            self._last_gateway_sequence = max(
                self._last_gateway_sequence + 1,
                frame.sequence,
            )
            self._latest = replace(
                frame,
                gateway_sequence=self._last_gateway_sequence,
            )
            self._latest_device_sequence = frame.sequence
            self._received_frames += 1
            self._max_jpeg_bytes = max(self._max_jpeg_bytes, len(frame.jpeg))
            if (
                self._previous_captured_at_ms is not None
                and frame.captured_at_ms >= self._previous_captured_at_ms
            ):
                self._device_capture_interval_ms.add(
                    frame.captured_at_ms - self._previous_captured_at_ms
                )
            if (
                self._previous_received_monotonic_ms is not None
                and frame.received_monotonic_ms is not None
                and frame.received_monotonic_ms
                >= self._previous_received_monotonic_ms
            ):
                self._gateway_receive_interval_ms.add(
                    frame.received_monotonic_ms
                    - self._previous_received_monotonic_ms
                )
            self._previous_captured_at_ms = frame.captured_at_ms
            self._previous_received_monotonic_ms = frame.received_monotonic_ms
            if frame.capture_wait_us is not None:
                self._device_capture_wait_us.add(frame.capture_wait_us)
            if frame.encode_us is not None:
                self._device_encode_us.add(frame.encode_us)
            self._condition.notify_all()
            return True

    async def wait_for_frame(
        self,
        *,
        after_sequence: int | None,
        timeout_s: float,
    ) -> CameraFrame | None:
        """Return a newer frame immediately or after a bounded wait."""
        started_at = time.monotonic()
        async with self._condition:
            self._wait_calls += 1
            frame = self._matching_frame(after_sequence)
            if frame is not None:
                self._immediate_deliveries += 1
                self._latest_wait_ms.add((time.monotonic() - started_at) * 1_000)
                return frame
            if timeout_s <= 0:
                self._wait_timeouts += 1
                self._latest_wait_ms.add((time.monotonic() - started_at) * 1_000)
                return None
            try:
                await asyncio.wait_for(
                    self._condition.wait_for(
                        lambda: self._matching_frame(after_sequence) is not None
                    ),
                    timeout=timeout_s,
                )
            except asyncio.TimeoutError:
                self._wait_timeouts += 1
                self._latest_wait_ms.add((time.monotonic() - started_at) * 1_000)
                return None
            frame = self._matching_frame(after_sequence)
            if frame is not None:
                self._waited_deliveries += 1
            else:
                self._wait_timeouts += 1
            self._latest_wait_ms.add((time.monotonic() - started_at) * 1_000)
            return frame

    async def clear(self) -> None:
        """Discard the retained JPEG while preserving aggregate counters."""
        async with self._condition:
            self._latest = None
            self._latest_device_sequence = None
            self._previous_captured_at_ms = None
            self._previous_received_monotonic_ms = None
            self._condition.notify_all()

    def status(self) -> dict[str, Any]:
        """Return image-free status suitable for diagnostics."""
        latest = self._latest
        return {
            "available": latest is not None,
            "sequence": None if latest is None else latest.gateway_sequence,
            "received_frames": self._received_frames,
            "replaced_frames": self._replaced_frames,
            "stale_frames": self._stale_frames,
            "max_jpeg_bytes": self._max_jpeg_bytes,
            "timing": {
                "device_capture_interval_ms": (
                    self._device_capture_interval_ms.status()
                ),
                "device_capture_wait_us": self._device_capture_wait_us.status(),
                "device_encode_us": self._device_encode_us.status(),
                "gateway_receive_interval_ms": (
                    self._gateway_receive_interval_ms.status()
                ),
                "latest_wait_ms": self._latest_wait_ms.status(),
            },
            "wait": {
                "calls": self._wait_calls,
                "immediate_deliveries": self._immediate_deliveries,
                "waited_deliveries": self._waited_deliveries,
                "timeouts": self._wait_timeouts,
            },
        }

    def _matching_frame(self, after_sequence: int | None) -> CameraFrame | None:
        latest = self._latest
        if latest is None:
            return None
        if (
            after_sequence is not None
            and latest.gateway_sequence <= after_sequence
        ):
            return None
        return latest


class CameraStreamDevice(Protocol):
    """Minimal device boundary required by the stream lifecycle."""

    supports_camera_stream: bool

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
    ) -> tuple[Any, dict[str, Any] | None]: ...

    async def begin_camera_datagram_stream(self) -> None: ...

    async def end_camera_datagram_stream(self) -> None: ...

    def camera_datagram_status(self) -> dict[str, Any]: ...


class CameraStreamService:
    """Reference-count one physical stream across concurrent local consumers."""

    def __init__(
        self,
        device: CameraStreamDevice,
        frames: LatestCameraFrameStore,
        *,
        idle_timeout_s: float = CAMERA_STREAM_IDLE_TIMEOUT_S,
    ) -> None:
        if idle_timeout_s <= 0:
            raise ValueError("camera stream idle timeout must be positive")
        self._device = device
        self._frames = frames
        self._idle_timeout_s = idle_timeout_s
        self._lock = asyncio.Lock()
        self._subscribers = 0
        self._fps: int | None = None
        self._quality: int | None = None
        self._low_latency = True
        self._physical_running = False
        self._stop_pending = False
        self._wifi_lease_active = False
        self._wifi_lease_mode = WIFI_PS_STREAM_MODE
        self._heal_window: tuple[float, int, int] | None = None
        self._heal_last_at: float | None = None
        self._heals = 0
        self._heal_cooldown_s = POWER_SAVE_HEAL_COOLDOWN_S
        self._idle_generation = 0
        self._idle_expiry_handle: asyncio.TimerHandle | None = None
        self._datagram_lease_active = False

    async def acquire(
        self,
        *,
        fps: int,
        quality: int,
        low_latency: bool = True,
    ) -> dict[str, Any]:
        """Start or share the stream.

        ``low_latency`` keeps the device Wi-Fi out of power save for the life
        of the stream. Pass False for slow background scans: the radio then
        dozes between DTIM beacons (``min_modem``), which costs the battery
        far less. (The firmware's deeper idle mode, ``max_modem``, loses most
        camera datagrams, so scans still hold a lease.)
        """
        _require_stream_integer(fps, "fps", 1, 20)
        _require_stream_integer(quality, "quality", 1, 100)

        async with self._lock:
            if self._subscribers > 0:
                if (
                    fps != self._fps
                    or quality != self._quality
                    or low_latency != self._low_latency
                ):
                    raise RuntimeError(
                        "camera stream is already running with a different configuration"
                    )
                self._subscribers += 1
                self.touch()
                return self.status()

            if self._stop_pending:
                try:
                    await self._stop_physical_stream()
                except BaseException as exc:
                    raise RuntimeError(
                        "previous camera stream stop is still pending"
                    ) from exc

            if not self._device.supports_camera_stream:
                raise RuntimeError("device does not advertise camera streaming")

            await self._start_physical_stream(
                fps=fps,
                quality=quality,
                low_latency=low_latency,
            )
            self._subscribers = 1
            self._fps = fps
            self._quality = quality
            self._low_latency = low_latency
            self.touch()
            return self.status()

    async def release(self) -> dict[str, Any]:
        async with self._lock:
            if self._subscribers == 0:
                if self._stop_pending:
                    await self._stop_physical_stream()
                return self.status()
            self._subscribers -= 1
            if self._subscribers > 0:
                self.touch()
                return self.status()

            self._fps = None
            self._quality = None
            self._cancel_idle_expiry()
            await self._stop_physical_stream()
            return self.status()

    async def stop_all(self) -> None:
        """Stop the producer and discard retained image bytes."""
        async with self._lock:
            was_running = self._subscribers > 0
            self._subscribers = 0
            self._fps = None
            self._quality = None
            self._cancel_idle_expiry()
            if was_running or self._stop_pending:
                await self._stop_physical_stream()
            else:
                await self._frames.clear()

    async def on_device_disconnected(self) -> None:
        """Discard the old session's frame while preserving logical leases."""
        async with self._lock:
            self._physical_running = False
            if self._datagram_lease_active:
                try:
                    await self._device.end_camera_datagram_stream()
                finally:
                    self._datagram_lease_active = False
            await self._frames.clear()
            if self._wifi_lease_active:
                await release_wifi_power_save(self._device, self._wifi_lease_mode)
                self._wifi_lease_active = False

    async def on_device_ready(self) -> None:
        """Re-establish a subscribed physical stream after device reconnect."""
        async with self._lock:
            if self._stop_pending:
                await self._stop_physical_stream()
            if self._subscribers == 0:
                return
            if self._fps is None or self._quality is None:
                raise RuntimeError("camera stream subscription configuration is missing")
            await self._start_physical_stream(
                fps=self._fps,
                quality=self._quality,
                low_latency=self._low_latency,
            )
            self.touch()

    async def heal_power_save(self, *, now: float | None = None) -> bool:
        """Re-send the leased Wi-Fi mode when frames start arriving broken.

        The firmware puts Wi-Fi back into its deep power save (``max_modem``)
        whenever an audio session ends -- after every ``say`` or listen. A
        running stream then loses most datagrams. When broken frames outnumber
        complete ones over a short window, re-apply the lease. Cheap to call
        on every observation; returns True when it re-applied.
        """
        if not (self._physical_running and self._wifi_lease_active):
            self._heal_window = None
            return False
        now = time.monotonic() if now is None else now
        status = self._device.camera_datagram_status()
        broken = status.get("replaced_incomplete_frames")
        complete = status.get("completed_frames")
        if not isinstance(broken, int) or not isinstance(complete, int):
            return False
        window = self._heal_window
        if window is None or broken < window[1] or complete < window[2]:
            self._heal_window = (now, broken, complete)
            return False
        if now - window[0] < POWER_SAVE_HEAL_WINDOW_S:
            return False
        self._heal_window = (now, broken, complete)
        new_broken = broken - window[1]
        new_complete = complete - window[2]
        if new_broken < POWER_SAVE_HEAL_MIN_BROKEN or new_broken <= new_complete:
            return False
        if self._wifi_lease_mode == WIFI_PS_SCAN_MODE:
            # The light power save loses most frames on this network: keep
            # the radio awake for the rest of this stream. The slow frame rate
            # still saves the encoding and radio time per frame.
            await acquire_wifi_power_save(self._device, WIFI_PS_STREAM_MODE)
            await release_wifi_power_save(self._device, WIFI_PS_SCAN_MODE)
            self._wifi_lease_mode = WIFI_PS_STREAM_MODE
            self._heal_last_at = now
            self._heals += 1
            logger.info(
                "camera stream: %d of %d frames broke under Wi-Fi power save; keeping the radio awake",
                new_broken,
                new_broken + new_complete,
            )
            return True
        if (
            self._heal_last_at is not None
            and now - self._heal_last_at < self._heal_cooldown_s
        ):
            return False
        self._heal_last_at = now
        self._heals += 1
        logger.info(
            "camera stream: %d of %d frames broke; re-applying Wi-Fi power save",
            new_broken,
            new_broken + new_complete,
        )
        result = await reapply_wifi_power_save(self._device)
        previous = result.get("previous") if isinstance(result, dict) else None
        if previous is not None and previous == result.get("current"):
            self._heal_cooldown_s = min(
                self._heal_cooldown_s * 2,
                POWER_SAVE_HEAL_MAX_COOLDOWN_S,
            )
        else:
            self._heal_cooldown_s = POWER_SAVE_HEAL_COOLDOWN_S
        return True

    def can_accept_frames(self) -> bool:
        """Return whether the active device may publish completed frames."""
        return self._physical_running and self._subscribers > 0

    def touch(self) -> None:
        """Renew the bounded logical lease after authenticated client activity."""
        if self._subscribers == 0:
            return
        self._idle_generation += 1
        generation = self._idle_generation
        if self._idle_expiry_handle is not None:
            self._idle_expiry_handle.cancel()
        loop = asyncio.get_running_loop()
        self._idle_expiry_handle = loop.call_later(
            self._idle_timeout_s,
            lambda: self._schedule_idle_expiry(generation),
        )

    def _cancel_idle_expiry(self) -> None:
        self._idle_generation += 1
        if self._idle_expiry_handle is not None:
            self._idle_expiry_handle.cancel()
            self._idle_expiry_handle = None

    def _schedule_idle_expiry(self, generation: int) -> None:
        if generation != self._idle_generation:
            return
        self._idle_expiry_handle = None
        asyncio.create_task(self._expire_idle_lease(generation))

    async def _expire_idle_lease(self, generation: int) -> None:
        async with self._lock:
            if generation != self._idle_generation or self._subscribers == 0:
                return
            self._subscribers = 0
            self._fps = None
            self._quality = None
            self._cancel_idle_expiry()
            try:
                await self._stop_physical_stream()
            except BaseException as exc:
                logger.warning("camera stream idle lease cleanup failed: %s", exc)

    async def _start_physical_stream(
        self,
        *,
        fps: int,
        quality: int,
        low_latency: bool = True,
    ) -> None:
        lease_mode = WIFI_PS_STREAM_MODE if low_latency else WIFI_PS_SCAN_MODE
        await acquire_wifi_power_save(self._device, lease_mode)
        self._wifi_lease_mode = lease_mode
        self._wifi_lease_active = True
        self._stop_pending = True
        try:
            _result, error = await self._device.call_tool(
                "self.camera.start_stream",
                {"fps": fps, "quality": quality},
            )
            if error:
                raise RuntimeError(
                    str(error.get("message", "camera stream start failed"))
                )
            self._datagram_lease_active = True
            await self._device.begin_camera_datagram_stream()
            self._physical_running = True
        except BaseException:
            self._physical_running = False
            try:
                await self._stop_physical_stream()
            except BaseException as cleanup_error:
                logger.warning(
                    "camera stream cleanup after failed start failed: %s",
                    cleanup_error,
                )
            raise

    async def _stop_physical_stream(self) -> None:
        """Attempt every cleanup action and report the first failure."""
        self._physical_running = False
        failures: list[BaseException] = []
        if self._datagram_lease_active:
            try:
                await self._device.end_camera_datagram_stream()
            except BaseException as exc:
                failures.append(exc)
            finally:
                self._datagram_lease_active = False
        if self._stop_pending:
            try:
                _result, error = await self._device.call_tool(
                    "self.camera.stop_stream",
                    {},
                )
                if error:
                    failures.append(
                        RuntimeError(
                            str(error.get("message", "camera stream stop failed"))
                        )
                    )
                else:
                    self._stop_pending = False
            except BaseException as exc:
                failures.append(exc)

        try:
            await self._frames.clear()
        except BaseException as exc:
            failures.append(exc)

        if self._wifi_lease_active:
            try:
                await release_wifi_power_save(self._device, self._wifi_lease_mode)
            except BaseException as exc:
                failures.append(exc)
            finally:
                self._wifi_lease_active = False

        if failures:
            for secondary in failures[1:]:
                logger.warning(
                    "secondary camera stream cleanup failure: %s",
                    secondary,
                )
            raise failures[0]

    def status(self) -> dict[str, Any]:
        return {
            "running": self._subscribers > 0,
            "subscribers": self._subscribers,
            "fps": self._fps,
            "quality": self._quality,
            "low_latency": self._low_latency if self._subscribers > 0 else None,
            "power_save_heals": self._heals,
            "wifi_lease_mode": self._wifi_lease_mode if self._wifi_lease_active else None,
            "power_save_heal_cooldown_s": self._heal_cooldown_s,
            "physical_running": self._physical_running,
            "cleanup_pending": self._stop_pending,
            "idle_timeout_s": self._idle_timeout_s,
            "datagram_lease_active": self._datagram_lease_active,
            "datagram": self._device.camera_datagram_status(),
            "frame": self._frames.status(),
        }


def _require_stream_integer(
    value: int,
    name: str,
    minimum: int,
    maximum: int,
) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise ValueError(
            f"{name} must be an integer in {minimum}..{maximum}"
        )
