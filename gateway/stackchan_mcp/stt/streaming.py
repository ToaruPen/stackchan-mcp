"""Engine-agnostic streaming recognition.

:func:`open_utterance_stream` gives every registered STT engine the same live
interface (:class:`~stackchan_mcp.stt.base.StreamingSession`):

* engines with native streaming (``supports_streaming = True``, e.g. Soniox)
  are used directly and decide utterance boundaries themselves;
* batch engines (faster-whisper, OpenAI Whisper) are wrapped in
  :class:`SegmentingSession`, which cuts the PCM stream into utterances on
  silence with :class:`EnergySegmenter` and transcribes each one.

Callers (voice mode, future features) therefore never depend on a specific
ASR backend.
"""

from __future__ import annotations

import array
import asyncio
import logging
import math
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from .audio_utils import DEVICE_SAMPLE_RATE
from .base import STTEngine, StreamingSession, Utterance

logger = logging.getLogger(__name__)

BYTES_PER_SAMPLE = 2


def _rms(pcm: bytes) -> float:
    if len(pcm) < BYTES_PER_SAMPLE:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % BYTES_PER_SAMPLE])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class EnergySegmenter:
    """Split a PCM stream into utterances on silence (energy-based VAD).

    Pure and synchronous: feed chunks with :meth:`feed`, which returns the PCM
    of every utterance that just ended. The speech threshold adapts to the
    room: it is ``noise_ratio`` times a slowly tracked noise floor, but never
    below ``min_rms``.
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEVICE_SAMPLE_RATE,
        min_rms: float = 500.0,
        noise_ratio: float = 3.0,
        start_ms: int = 150,
        end_silence_ms: int = 700,
        max_utterance_ms: int = 15000,
        preroll_ms: int = 300,
    ) -> None:
        self.sample_rate = sample_rate
        self.min_rms = min_rms
        self.noise_ratio = noise_ratio
        self.start_ms = start_ms
        self.end_silence_ms = end_silence_ms
        self.max_utterance_ms = max_utterance_ms
        self._noise = min_rms / noise_ratio
        self._preroll: deque[bytes] = deque()
        self._preroll_ms = 0.0
        self._preroll_limit_ms = preroll_ms
        self._speech: list[bytes] = []
        self._speech_ms = 0.0
        self._voiced_run_ms = 0.0
        self._silence_ms = 0.0
        self._in_speech = False

    @property
    def threshold(self) -> float:
        return max(self.min_rms, self._noise * self.noise_ratio)

    def _ms(self, pcm: bytes) -> float:
        return len(pcm) / BYTES_PER_SAMPLE / self.sample_rate * 1000.0

    def feed(self, pcm: bytes) -> list[bytes]:
        finished: list[bytes] = []
        if not pcm:
            return finished
        ms = self._ms(pcm)
        level = _rms(pcm)
        voiced = level >= self.threshold

        if not self._in_speech:
            if not voiced:
                # Track the noise floor only while nobody is talking.
                self._noise = 0.95 * self._noise + 0.05 * level
            self._preroll.append(pcm)
            self._preroll_ms += ms
            while self._preroll and self._preroll_ms - self._ms(self._preroll[0]) >= self._preroll_limit_ms:
                self._preroll_ms -= self._ms(self._preroll.popleft())
            self._voiced_run_ms = self._voiced_run_ms + ms if voiced else 0.0
            if self._voiced_run_ms >= self.start_ms:
                self._in_speech = True
                self._speech = list(self._preroll)
                self._speech_ms = self._preroll_ms
                self._preroll.clear()
                self._preroll_ms = 0.0
                self._silence_ms = 0.0
            return finished

        self._speech.append(pcm)
        self._speech_ms += ms
        self._silence_ms = 0.0 if voiced else self._silence_ms + ms
        if self._silence_ms >= self.end_silence_ms or self._speech_ms >= self.max_utterance_ms:
            finished.append(b"".join(self._speech))
            self._speech = []
            self._speech_ms = 0.0
            self._in_speech = False
            self._voiced_run_ms = 0.0
        return finished


class SegmentingSession(StreamingSession):
    """Streaming session for a batch-only engine: segment on silence, then transcribe."""

    def __init__(self, engine: STTEngine, *, segmenter: EnergySegmenter | None = None, **opts: Any) -> None:
        self._engine = engine
        self._opts = {k: v for k, v in opts.items() if k != "terms"}
        self._segmenter = segmenter or EnergySegmenter()
        self._out: asyncio.Queue[Utterance | None] = asyncio.Queue()
        self._pending: set[asyncio.Task[None]] = set()
        self._order = asyncio.Lock()
        self._closed = False

    async def send_audio(self, pcm: bytes) -> None:
        if self._closed:
            return
        for segment in self._segmenter.feed(pcm):
            task = asyncio.create_task(self._transcribe(segment))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    async def _transcribe(self, segment: bytes) -> None:
        # Serialise so utterances come out in the order they were spoken.
        async with self._order:
            try:
                result = await self._engine.transcribe(segment, **self._opts)
            except Exception as exc:
                logger.warning("%s transcription failed: %s", self._engine.name, exc)
                return
            text = str(result.get("text", "")).strip()
            if text:
                await self._out.put(Utterance(text=text, language=result.get("language"), extra={"engine": self._engine.name}))

    async def utterances(self) -> AsyncIterator[Utterance]:
        while True:
            item = await self._out.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task in list(self._pending):
            task.cancel()
        await self._out.put(None)


async def open_utterance_stream(engine: STTEngine, **opts: Any) -> StreamingSession:
    """Open a live session on ``engine``, natively or by silence segmentation."""
    if engine.supports_streaming:
        return await engine.open_stream(**opts)
    return SegmentingSession(engine, **opts)
