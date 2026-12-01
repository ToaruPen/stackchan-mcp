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
        self._opts = dict(opts)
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


class VoiceGate:
    """Decides, chunk by chunk, whether someone is talking (energy-based).

    Same adaptive threshold as :class:`EnergySegmenter`: ``noise_ratio``
    times a noise floor tracked while it is quiet, never below ``min_rms``.
    ``feed`` returns True once ``start_ms`` of consecutive voiced audio has
    been seen, and keeps returning True until ``hangover_ms`` of quiet audio.
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEVICE_SAMPLE_RATE,
        min_rms: float = 500.0,
        noise_ratio: float = 3.0,
        start_ms: int = 150,
        hangover_ms: int = 2000,
    ) -> None:
        self.sample_rate = sample_rate
        self.min_rms = min_rms
        self.noise_ratio = noise_ratio
        self.start_ms = start_ms
        self.hangover_ms = hangover_ms
        self._noise = min_rms / noise_ratio
        self._voiced_run_ms = 0.0
        self._quiet_ms = 0.0
        self.open = False

    @property
    def threshold(self) -> float:
        return max(self.min_rms, self._noise * self.noise_ratio)

    def feed(self, pcm: bytes) -> bool:
        ms = len(pcm) / BYTES_PER_SAMPLE / self.sample_rate * 1000.0
        level = _rms(pcm)
        voiced = level >= self.threshold
        if not self.open:
            if not voiced:
                self._noise = 0.95 * self._noise + 0.05 * level
            self._voiced_run_ms = self._voiced_run_ms + ms if voiced else 0.0
            if self._voiced_run_ms >= self.start_ms:
                self.open = True
                self._quiet_ms = 0.0
            return self.open
        self._quiet_ms = 0.0 if voiced else self._quiet_ms + ms
        if self._quiet_ms >= self.hangover_ms:
            self.open = False
            self._voiced_run_ms = 0.0
        return self.open

    def force_close(self) -> None:
        self.open = False
        self._voiced_run_ms = 0.0


class GatedSession(StreamingSession):
    """Opens the engine's own stream only while someone is talking.

    For cloud engines that bill for the time a stream is open (Soniox), so an
    always-on microphone costs only the time people actually speak, plus
    ``hangover_ms``. Audio from just before speech started (``preroll_ms``)
    is replayed into the new stream, and audio that arrives while the stream
    is connecting is queued, so the first words are not lost. When the gate
    closes the stream is finished (the engine flushes its last words) and a
    new one is opened for the next speech.
    """

    def __init__(
        self,
        engine: STTEngine,
        *,
        gate: VoiceGate | None = None,
        preroll_ms: int = 500,
        idle_close_s: float = 4.0,
        **opts: Any,
    ) -> None:
        self._engine = engine
        self._opts = opts
        self._gate = gate or VoiceGate()
        self._preroll: deque[bytes] = deque()
        self._preroll_ms = 0.0
        self._preroll_limit_ms = preroll_ms
        self._idle_close_s = idle_close_s
        self._inner: StreamingSession | None = None
        self._readers: set[asyncio.Task[None]] = set()
        self._out: asyncio.Queue[Utterance | BaseException | None] = asyncio.Queue()
        self._last_audio = 0.0
        self._closed = False
        #: Number of engine streams opened; useful for tests and status.
        self.streams_opened = 0

    @property
    def streaming(self) -> bool:
        return self._inner is not None

    def _ms(self, pcm: bytes) -> float:
        return len(pcm) / BYTES_PER_SAMPLE / self._gate.sample_rate * 1000.0

    async def send_audio(self, pcm: bytes) -> None:
        if self._closed or not pcm:
            return
        self._last_audio = asyncio.get_running_loop().time()
        talking = self._gate.feed(pcm)
        if self._inner is None:
            self._preroll.append(pcm)
            self._preroll_ms += self._ms(pcm)
            while self._preroll and self._preroll_ms - self._ms(self._preroll[0]) >= self._preroll_limit_ms:
                self._preroll_ms -= self._ms(self._preroll.popleft())
            if talking:
                await self._open()
            return
        await self._inner.send_audio(pcm)
        if not talking:
            await self._finish()

    async def _open(self) -> None:
        inner = await self._engine.open_stream(**self._opts)
        self.streams_opened += 1
        self._inner = inner
        reader = asyncio.create_task(self._read(inner))
        self._readers.add(reader)
        reader.add_done_callback(self._readers.discard)
        backlog = list(self._preroll)
        self._preroll.clear()
        self._preroll_ms = 0.0
        for chunk in backlog:
            await inner.send_audio(chunk)

    async def _read(self, inner: StreamingSession) -> None:
        try:
            async for utterance in inner.utterances():
                await self._out.put(utterance)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._out.put(exc)
        finally:
            if self._inner is inner:
                self._inner = None
            await inner.close()

    async def _finish(self) -> None:
        """Close the current engine stream after its last words are flushed."""
        inner, self._inner = self._inner, None
        self._gate.force_close()
        if inner is None:
            return
        finish = getattr(inner, "finish", None)
        if callable(finish):
            await finish()  # the reader drains the final words, then closes it
        else:
            await inner.close()

    async def keepalive(self) -> None:
        if self._inner is None:
            return
        # No audio for a while (the robot is talking, or the device dropped):
        # do not keep paying for an idle stream.
        if asyncio.get_running_loop().time() - self._last_audio >= self._idle_close_s:
            await self._finish()
            return
        await self._inner.keepalive()

    async def utterances(self) -> AsyncIterator[Utterance]:
        while True:
            item = await self._out.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        inner, self._inner = self._inner, None
        if inner is not None:
            await inner.close()
        for task in list(self._readers):
            task.cancel()
        await self._out.put(None)


async def open_utterance_stream(engine: STTEngine, *, gated: bool = False, **opts: Any) -> StreamingSession:
    """Open a live session on ``engine``, natively or by silence segmentation.

    ``gated=True`` opens a native stream only while someone is talking (see
    :class:`GatedSession`); batch engines are always cut on silence anyway.
    """
    if engine.supports_streaming:
        if gated:
            return GatedSession(engine, **opts)
        return await engine.open_stream(**opts)
    return SegmentingSession(engine, **opts)
