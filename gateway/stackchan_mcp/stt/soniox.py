"""Soniox real-time speech-to-text engine.

Cloud ASR over WebSocket (``wss://stt-rt.soniox.com/transcribe-websocket``)
with server-side endpoint detection, so it streams natively: each ``<end>``
token closes an utterance. The same session type also serves the batch
:meth:`SonioxEngine.transcribe` used by the ``listen`` tool.

Configuration (environment):

``SONIOX_API_KEY`` (or ``STACKCHAN_SONIOX_API_KEY``)
    API key, sent in the Authorization header of the WebSocket upgrade.
``STACKCHAN_SONIOX_MODEL``
    Real-time model, default ``stt-rt-v6``.

Soniox bills for the whole time a stream is open, including pauses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Any

from .audio_utils import DEVICE_SAMPLE_RATE
from .base import STTEngine, StreamingSession, Utterance

logger = logging.getLogger(__name__)

SONIOX_URL = "wss://stt-rt.soniox.com/transcribe-websocket"
DEFAULT_SONIOX_MODEL = "stt-rt-v6"
#: Bytes per WebSocket message when replaying a buffer (100 ms of 16 kHz PCM).
BATCH_CHUNK_BYTES = 3200


def soniox_api_key() -> str:
    return (os.getenv("SONIOX_API_KEY") or os.getenv("STACKCHAN_SONIOX_API_KEY") or "").strip()


def start_message(**opts: Any) -> dict[str, Any]:
    """Build the Soniox start request from the uniform STT options."""
    language = opts.get("language")
    terms = [t for t in (opts.get("terms") or []) if isinstance(t, str) and t.strip()]
    message: dict[str, Any] = {
        "model": opts.get("model") or os.getenv("STACKCHAN_SONIOX_MODEL") or DEFAULT_SONIOX_MODEL,
        "audio_format": "pcm_s16le",
        "sample_rate": DEVICE_SAMPLE_RATE,
        "num_channels": 1,
        "enable_endpoint_detection": True,
        "max_endpoint_delay_ms": int(opts.get("max_endpoint_delay_ms") or 1000),
    }
    if language:
        message["language_hints"] = [language]
    if terms:
        message["context"] = {"terms": list(dict.fromkeys(terms))}
    return message


class SonioxSession(StreamingSession):
    """One Soniox real-time stream."""

    def __init__(self, ws: Any, *, language: str | None) -> None:
        self._ws = ws
        self._language = language
        self._parts: list[str] = []
        self._closed = False
        self._ping_id = 0

    @classmethod
    async def open(cls, api_key: str, **opts: Any) -> "SonioxSession":
        from websockets.asyncio.client import connect

        if not api_key:
            raise RuntimeError("Soniox needs SONIOX_API_KEY")
        ws = await connect(
            SONIOX_URL,
            additional_headers={"Authorization": f"Bearer {api_key}"},
            open_timeout=15,
            max_size=None,
        )
        await ws.send(json.dumps(start_message(**opts)))
        return cls(ws, language=opts.get("language"))

    async def send_audio(self, pcm: bytes) -> None:
        if pcm and not self._closed:
            await self._ws.send(pcm)

    async def keepalive(self) -> None:
        if not self._closed:
            self._ping_id += 1
            await self._ws.send(json.dumps({"type": "ping", "id": self._ping_id}))

    async def finish(self) -> None:
        """Signal end of audio; the server flushes, sends ``finished`` and closes.

        Soniox ends a stream on an empty *text* frame. An empty binary frame
        is just an empty audio chunk and leaves the stream open (it then
        idles out with a 408 and keeps billing until it does).
        """
        if not self._closed:
            await self._ws.send("")

    def _on_message(self, message: dict[str, Any]) -> list[Utterance]:
        if message.get("error_code"):
            raise RuntimeError(f"Soniox {message.get('error_code')}: {message.get('error_message')}")
        done: list[Utterance] = []
        for token in message.get("tokens") or []:
            if not token.get("is_final"):
                continue
            text = token.get("text", "")
            if text == "<end>":
                utterance = "".join(self._parts).strip()
                self._parts = []
                if utterance:
                    done.append(Utterance(text=utterance, language=self._language, extra={"engine": "soniox"}))
            elif not (text.startswith("<") and text.endswith(">")):
                self._parts.append(text)
        if message.get("finished"):
            rest = "".join(self._parts).strip()
            self._parts = []
            if rest:
                done.append(Utterance(text=rest, language=self._language, extra={"engine": "soniox"}))
        return done

    async def utterances(self) -> AsyncIterator[Utterance]:
        async for raw in self._ws:
            if isinstance(raw, (bytes, bytearray)):
                continue
            message = json.loads(raw)
            for utterance in self._on_message(message):
                yield utterance
            if message.get("finished"):
                return

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._ws.close()
        except Exception:  # pragma: no cover - best effort
            pass


class SonioxEngine(STTEngine):
    name = "soniox"
    supports_streaming = True

    async def open_stream(self, **opts: Any) -> StreamingSession:
        return await SonioxSession.open(soniox_api_key(), **opts)

    async def transcribe(self, pcm: bytes, **opts: Any) -> dict[str, Any]:
        session = await SonioxSession.open(soniox_api_key(), **opts)
        texts: list[str] = []

        async def feed() -> None:
            for i in range(0, len(pcm), BATCH_CHUNK_BYTES):
                await session.send_audio(pcm[i : i + BATCH_CHUNK_BYTES])
            await session.finish()

        feeder = asyncio.create_task(feed())
        try:
            async for utterance in session.utterances():
                texts.append(utterance.text)
            await feeder
        finally:
            feeder.cancel()
            await session.close()
        return {"text": "".join(texts).strip(), "language": opts.get("language"), "engine": self.name}
