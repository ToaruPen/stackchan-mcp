"""Play speech on a speaker attached to the gateway PC.

The robot's ESP32-S3 has Bluetooth LE only, so it cannot stream to a
Bluetooth speaker itself. The gateway already synthesises every utterance
on the PC, so it can play the same audio on any output the PC has (a
Bluetooth speaker paired with the PC, USB speakers, ...). The robot then
gets the speech "muted": it decodes it only to move its mouth.

Settings (environment):

* ``STACKCHAN_TTS_OUTPUT``: ``device`` (default, the robot's speaker),
  ``speaker`` (the PC speaker; the robot only lip-syncs) or ``both``.
* ``STACKCHAN_TTS_SPEAKER``: part of the output device name, matched
  case-insensitively (for example ``PartyBox``). Empty: the system default
  output.
* ``STACKCHAN_TTS_SPEAKER_DELAY_MS``: how long the robot's mouth waits
  after PC playback starts, to make up for the speaker's own latency
  (Bluetooth adds roughly 100-300 ms). Default 200.

Playback uses miniaudio, which the ``tts-irodori`` / ``tts-elevenlabs``
extras already install (or ``tts-speaker`` on its own).
"""

from __future__ import annotations

import array
import asyncio
import logging
import os
import sys
import time
from collections.abc import Generator
from typing import Any, Literal

logger = logging.getLogger(__name__)

OUTPUT_ENV = "STACKCHAN_TTS_OUTPUT"
SPEAKER_ENV = "STACKCHAN_TTS_SPEAKER"
DELAY_ENV = "STACKCHAN_TTS_SPEAKER_DELAY_MS"
DEFAULT_DELAY_MS = 200

TtsOutput = Literal["device", "speaker", "both"]
_OUTPUTS: tuple[TtsOutput, ...] = ("device", "speaker", "both")

#: Played before the speech: Bluetooth speakers often drop the first
#: moments of audio while their link wakes up.
_LEAD_IN_SILENCE_MS = 120
#: Extra time kept open after the speech so the device buffer drains.
_TAIL_MS = 300


def tts_output() -> TtsOutput:
    raw = (os.getenv(OUTPUT_ENV) or "").strip().lower()
    if raw in _OUTPUTS:
        return raw  # type: ignore[return-value]
    if raw:
        logger.warning("%s=%r is not one of %s; using device", OUTPUT_ENV, raw, "/".join(_OUTPUTS))
    return "device"


def speaker_name() -> str | None:
    return (os.getenv(SPEAKER_ENV) or "").strip() or None


def speaker_delay_s() -> float:
    raw = (os.getenv(DELAY_ENV) or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_DELAY_MS
    except ValueError:
        logger.warning("%s=%r is not an integer; using %d", DELAY_ENV, raw, DEFAULT_DELAY_MS)
        value = DEFAULT_DELAY_MS
    return max(0, min(value, 2000)) / 1000.0


def list_output_devices() -> list[str]:
    """Names of the PC's audio outputs (for settings UIs and error messages)."""
    import miniaudio

    return [_device_name(info) for info in miniaudio.Devices().get_playbacks()]


def _device_name(info: dict[str, Any]) -> str:
    name = info.get("name", "")
    if isinstance(name, bytes):
        encoding = "mbcs" if sys.platform == "win32" else "utf-8"
        name = name.decode(encoding, errors="replace")
    return str(name)


def _find_device(name: str) -> tuple[Any, Any]:
    """Return ``(devices, device_id)`` for the first output whose name contains ``name``."""
    import miniaudio

    devices = miniaudio.Devices()
    wanted = name.casefold()
    playbacks = devices.get_playbacks()
    for info in playbacks:
        if wanted in _device_name(info).casefold():
            return devices, info["id"]
    names = ", ".join(_device_name(info) for info in playbacks) or "none"
    raise RuntimeError(f"no PC audio output matches {name!r} (outputs: {names})")


def _feed(samples: array.array) -> Generator[array.array, int, None]:
    """miniaudio callback generator: the speech, then silence until closed."""
    position = 0
    required = yield array.array("h")
    while True:
        chunk = samples[position:position + required]
        position += len(chunk)
        if len(chunk) < required:
            chunk.extend([0] * (required - len(chunk)))
        required = yield chunk


class SpeakerPlayback:
    """One utterance playing on a PC speaker."""

    def __init__(self, pcm: bytes, sample_rate: int, device: str | None) -> None:
        if len(pcm) % 2:
            pcm = pcm[:-1]
        silence = b"\x00\x00" * (sample_rate * _LEAD_IN_SILENCE_MS // 1000)
        self._samples = array.array("h")
        self._samples.frombytes(silence + pcm)
        if sys.byteorder != "little":
            self._samples.byteswap()
        self._sample_rate = sample_rate
        self._device_name = device
        self._device: Any = None
        self._devices: Any = None  # keeps the device id's owner alive
        self._started_at: float | None = None

    @property
    def lead_in_s(self) -> float:
        return _LEAD_IN_SILENCE_MS / 1000.0

    @property
    def duration_s(self) -> float:
        return len(self._samples) / self._sample_rate

    def start(self) -> None:
        """Open the output and start playing. Raises when it cannot."""
        import miniaudio

        device_id = None
        if self._device_name:
            self._devices, device_id = _find_device(self._device_name)
        self._device = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=self._sample_rate,
            device_id=device_id,
            app_name="stackchan-mcp",
        )
        feed = _feed(self._samples)
        next(feed)
        self._device.start(feed)
        # Monotonic clock, not the event loop's: start() may run in a thread.
        self._started_at = time.monotonic()

    async def wait(self) -> None:
        """Return once the speech has played out (plus a short tail)."""
        if self._started_at is None:
            return
        end = self._started_at + self.duration_s + _TAIL_MS / 1000.0
        remaining = end - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def close(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            try:
                device.close()
            except Exception as exc:  # pragma: no cover - best effort
                logger.debug("speaker close failed: %s", exc)
        self._devices = None
