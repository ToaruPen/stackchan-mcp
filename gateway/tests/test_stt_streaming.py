"""Engine-agnostic streaming recognition (stt.streaming, stt.soniox)."""

from __future__ import annotations

import array
import asyncio
import json
import math
from typing import Any

import pytest

from stackchan_mcp.stt.base import STTEngine, StreamingSession, Utterance
from stackchan_mcp.stt.soniox import SonioxSession, start_message
from stackchan_mcp.stt.streaming import EnergySegmenter, SegmentingSession, open_utterance_stream

RATE = 16000


def tone(ms: int, amplitude: int) -> bytes:
    n = RATE * ms // 1000
    return array.array("h", (int(amplitude * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(n))).tobytes()


def silence(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def feed_in_chunks(seg: EnergySegmenter, pcm: bytes, chunk_ms: int = 60) -> list[bytes]:
    step = RATE * chunk_ms // 1000 * 2
    out: list[bytes] = []
    for i in range(0, len(pcm), step):
        out.extend(seg.feed(pcm[i : i + step]))
    return out


def test_segmenter_emits_one_utterance_per_spoken_stretch() -> None:
    seg = EnergySegmenter()
    stream = silence(600) + tone(900, 8000) + silence(900) + tone(600, 8000) + silence(900)
    segments = feed_in_chunks(seg, stream)
    assert len(segments) == 2
    # First segment: speech plus pre-roll and the closing silence.
    first_ms = len(segments[0]) / 2 / RATE * 1000
    assert 900 <= first_ms <= 900 + 300 + 800


def test_segmenter_ignores_quiet_noise_and_short_clicks() -> None:
    seg = EnergySegmenter()
    stream = tone(2000, 100) + tone(60, 8000) + silence(1000)
    assert feed_in_chunks(seg, stream) == []


def test_segmenter_caps_long_speech() -> None:
    seg = EnergySegmenter(max_utterance_ms=2000)
    segments = feed_in_chunks(seg, tone(5000, 8000))
    assert len(segments) >= 2


class FakeBatchEngine(STTEngine):
    name = "fake-batch"

    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, Any]]] = []

    async def transcribe(self, pcm: bytes, **opts: Any) -> dict[str, Any]:
        self.calls.append((len(pcm), opts))
        return {"text": f"utterance {len(self.calls)}", "language": opts.get("language")}


@pytest.mark.asyncio
async def test_batch_engine_is_wrapped_in_segmenting_session() -> None:
    engine = FakeBatchEngine()
    session = await open_utterance_stream(engine, language="ja", terms=["スタックチャン"])
    assert isinstance(session, SegmentingSession)
    for pcm in (silence(600), tone(900, 8000), silence(900)):
        step = RATE * 60 // 1000 * 2
        for i in range(0, len(pcm), step):
            await session.send_audio(pcm[i : i + step])
    got: list[Utterance] = []

    async def read_one() -> None:
        async for u in session.utterances():
            got.append(u)
            return

    await asyncio.wait_for(read_one(), timeout=2)
    await session.close()
    assert [u.text for u in got] == ["utterance 1"]
    # Uniform options reach the engine unchanged (engines ignore what they don't use).
    assert engine.calls[0][1] == {"language": "ja", "terms": ["スタックチャン"]}


class FakeStreamingEngine(STTEngine):
    name = "fake-stream"
    supports_streaming = True

    def __init__(self) -> None:
        self.opened_with: dict[str, Any] | None = None

    async def transcribe(self, pcm: bytes, **opts: Any) -> dict[str, Any]:  # pragma: no cover
        return {"text": "", "language": None}

    async def open_stream(self, **opts: Any) -> StreamingSession:
        self.opened_with = opts
        return SegmentingSession(FakeBatchEngine())  # any session object works here


@pytest.mark.asyncio
async def test_streaming_engine_is_used_natively() -> None:
    engine = FakeStreamingEngine()
    await open_utterance_stream(engine, language="ja", terms=["x"])
    assert engine.opened_with == {"language": "ja", "terms": ["x"]}


def test_soniox_start_message_maps_uniform_options() -> None:
    msg = start_message(language="ja", terms=["スタックチャン", "Stack Chan", "スタックチャン", ""])
    assert msg["audio_format"] == "pcm_s16le"
    assert msg["sample_rate"] == RATE and msg["num_channels"] == 1
    assert msg["language_hints"] == ["ja"]
    assert msg["enable_endpoint_detection"] is True
    assert msg["context"] == {"terms": ["スタックチャン", "Stack Chan"]}


class FakeWs:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = [json.dumps(m) for m in messages]
        self.sent: list[Any] = []

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def send(self, data: Any) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_soniox_session_splits_on_end_tokens() -> None:
    ws = FakeWs(
        [
            {"tokens": [{"text": "スタック", "is_final": False}]},
            {"tokens": [{"text": "スタック", "is_final": True}, {"text": "チャン、", "is_final": True}]},
            {"tokens": [{"text": "踊って", "is_final": True}, {"text": "<end>", "is_final": True}]},
            {"tokens": [{"text": "残り", "is_final": True}], "finished": True},
        ]
    )
    session = SonioxSession(ws, language="ja")
    got = [u.text async for u in session.utterances()]
    assert got == ["スタックチャン、踊って", "残り"]


@pytest.mark.asyncio
async def test_soniox_session_raises_on_error_message() -> None:
    session = SonioxSession(FakeWs([{"error_code": 401, "error_message": "bad key"}]), language="ja")
    with pytest.raises(RuntimeError, match="401"):
        async for _ in session.utterances():
            pass


def test_soniox_engine_is_registered() -> None:
    from stackchan_mcp.stt import get_registry

    engine = get_registry().get("soniox")
    assert engine is not None and engine.supports_streaming


# --- gated streaming (open the engine stream only while someone talks) ------

from stackchan_mcp.stt.streaming import GatedSession, VoiceGate  # noqa: E402


def test_voice_gate_opens_on_speech_and_closes_after_hangover() -> None:
    gate = VoiceGate(hangover_ms=600)
    step = RATE * 60 // 1000 * 2

    def run(pcm: bytes) -> list[bool]:
        return [gate.feed(pcm[i : i + step]) for i in range(0, len(pcm), step)]

    assert not any(run(silence(1000)))
    assert run(tone(300, 8000))[-1] is True
    states = run(silence(900))
    assert states[0] is True and states[-1] is False


class RecordingSession(StreamingSession):
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.finished = False
        self.closed = False
        self._done = asyncio.Event()

    async def send_audio(self, pcm: bytes) -> None:
        self.sent.append(pcm)

    async def finish(self) -> None:
        self.finished = True
        self._done.set()

    async def utterances(self):
        await self._done.wait()
        yield Utterance(text=f"heard {sum(len(p) for p in self.sent)} bytes")

    async def close(self) -> None:
        self.closed = True
        self._done.set()


class GateEngine(STTEngine):
    name = "gate-engine"
    supports_streaming = True

    def __init__(self) -> None:
        self.sessions: list[RecordingSession] = []

    async def transcribe(self, pcm: bytes, **opts: Any) -> dict[str, Any]:  # pragma: no cover
        return {"text": "", "language": None}

    async def open_stream(self, **opts: Any) -> StreamingSession:
        session = RecordingSession()
        self.sessions.append(session)
        return session


async def feed(session: StreamingSession, pcm: bytes) -> None:
    step = RATE * 60 // 1000 * 2
    for i in range(0, len(pcm), step):
        await session.send_audio(pcm[i : i + step])


@pytest.mark.asyncio
async def test_gated_session_streams_only_while_talking() -> None:
    engine = GateEngine()
    session = await open_utterance_stream(engine, gated=True, language="ja")
    assert isinstance(session, GatedSession)

    await feed(session, silence(3000))
    assert engine.sessions == []  # nothing is paid for while it is quiet

    await feed(session, tone(600, 8000))
    assert len(engine.sessions) == 1 and session.streaming
    first = engine.sessions[0]
    # The pre-roll before the gate opened was replayed into the new stream.
    assert sum(len(p) for p in first.sent) >= len(tone(600, 8000))

    await feed(session, silence(2500))  # past the 2 s hangover
    assert first.finished and not session.streaming

    got = []

    async def read_one() -> None:
        async for u in session.utterances():
            got.append(u.text)
            return

    await asyncio.wait_for(read_one(), timeout=2)
    assert got and got[0].startswith("heard ")

    await feed(session, tone(400, 8000))
    assert len(engine.sessions) == 2  # next speech opens a fresh stream
    await session.close()


@pytest.mark.asyncio
async def test_gated_session_closes_idle_stream_on_keepalive() -> None:
    engine = GateEngine()
    session = GatedSession(engine, idle_close_s=0.0)
    await feed(session, tone(600, 8000))
    assert session.streaming
    await session.keepalive()  # no audio since (robot speaking / device gone)
    assert not session.streaming and engine.sessions[0].finished
    await session.close()


@pytest.mark.asyncio
async def test_soniox_finish_sends_empty_text_frame() -> None:
    ws = FakeWs([])
    session = SonioxSession(ws, language="ja")
    await session.finish()
    # An empty *text* frame ends a Soniox stream; b"" would be empty audio.
    assert ws.sent == [""]
