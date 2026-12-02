"""STT engine abstraction.

Each concrete engine takes 16 kHz mono PCM (signed 16-bit LE) and
returns a transcription. Opus decoding from the device wire format and
PCM buffering are handled by :mod:`stackchan_mcp.stt.orchestrator` so
engines stay focused on recognition.

This module is intentionally dependency-free: it must import cleanly
without ``faster-whisper`` / ``openai`` / ``opuslib`` so that callers
can introspect the registered engines even when the optional ``[stt]``
extras are not installed. Mirrors :mod:`stackchan_mcp.tts.base`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Utterance:
    """One finished stretch of speech produced by a streaming session."""

    text: str
    language: str | None = None
    #: Engine-specific diagnostics (timings, confidence, ...).
    extra: dict[str, Any] = field(default_factory=dict)


class StreamingSession(ABC):
    """A live recognition session fed with PCM as it arrives.

    The caller pushes 16 kHz mono PCM (signed 16-bit LE) with
    :meth:`send_audio` and reads finished utterances from :meth:`utterances`.
    Where an utterance ends is the session's decision: engines with server-side
    endpoint detection report it directly, batch engines are wrapped in
    :class:`stackchan_mcp.stt.streaming.SegmentingSession`, which splits on
    silence. Sessions are single-use; :meth:`close` ends them.
    """

    @abstractmethod
    async def send_audio(self, pcm: bytes) -> None:
        """Feed the next chunk of PCM."""

    async def keepalive(self) -> None:
        """Called periodically while no audio is flowing. Default: no-op."""

    @abstractmethod
    def utterances(self) -> AsyncIterator[Utterance]:
        """Yield finished utterances until the session ends or fails."""

    @abstractmethod
    async def close(self) -> None:
        """End the session and release its resources."""


class STTEngine(ABC):
    """Abstract base for STT engines.

    Subclasses must set :attr:`name` to a stable identifier (matched
    against the ``engine`` argument of the ``listen`` MCP tool) and
    implement :meth:`transcribe`.
    """

    #: Stable identifier used to look this engine up in the registry.
    #: Concrete subclasses must override with a non-empty string.
    name: str = ""

    #: True when :meth:`open_stream` is implemented natively (the engine
    #: decides utterance boundaries itself). Batch-only engines leave this
    #: False and are segmented on silence by the generic streaming layer.
    supports_streaming: bool = False

    async def open_stream(self, **opts: Any) -> StreamingSession:
        """Open a native streaming session (see :attr:`supports_streaming`).

        Recognised ``opts`` mirror :meth:`transcribe` (``language``,
        ``model``) plus ``terms``: words to bias recognition towards, such as
        the robot's name. Engines ignore options they do not understand.
        """
        raise NotImplementedError(f"STT engine {self.name!r} has no native streaming mode")

    @abstractmethod
    async def transcribe(self, pcm: bytes, **opts: Any) -> dict[str, Any]:
        """Transcribe 16 kHz mono PCM (signed 16-bit LE) into text.

        Args:
            pcm: Raw PCM bytes at 16 kHz, mono, signed 16-bit
                little-endian. The orchestrator handles Opus decoding
                and frame concatenation before calling this method.
            **opts: Engine-specific options. Recognised keys include
                ``language`` (ISO 639-1 code, e.g. ``"ja"``, or
                ``None`` for autodetect) and ``model`` (engine-specific
                model name, e.g. ``"base"`` / ``"small"`` for
                faster-whisper). Engines should ignore unknown options
                rather than raise, so the ``listen`` tool can pass a
                uniform argument set.

        Returns:
            Dict with at least ``text`` (transcribed string) and
            ``language`` (ISO 639-1 code that the engine used or
            detected). Engines may add extra keys (e.g. ``segments``,
            ``confidence``) for diagnostics — the orchestrator surfaces
            ``text`` and ``language`` to the caller and leaves the rest
            available for future extensions.
        """


class EngineRegistry:
    """Tracks available STT engines by name.

    Concrete engines register themselves at import time when their
    optional dependencies are satisfied (see
    :mod:`stackchan_mcp.stt.faster_whisper` and
    :mod:`stackchan_mcp.stt.openai_whisper`).
    """

    def __init__(self) -> None:
        self._engines: dict[str, STTEngine] = {}

    def register(self, engine: STTEngine) -> None:
        """Register ``engine`` under ``engine.name``.

        Replaces any previously registered engine with the same name —
        this is intentional so tests can inject fakes.
        """
        if not engine.name:
            raise ValueError("STTEngine.name must be a non-empty string")
        self._engines[engine.name] = engine

    def get(self, name: str) -> STTEngine | None:
        """Return the engine registered under ``name``, or ``None``."""
        return self._engines.get(name)

    def names(self) -> list[str]:
        """Return all registered engine names, sorted alphabetically."""
        return sorted(self._engines.keys())


_default_registry = EngineRegistry()


def get_registry() -> EngineRegistry:
    """Return the process-wide default :class:`EngineRegistry`."""
    return _default_registry
