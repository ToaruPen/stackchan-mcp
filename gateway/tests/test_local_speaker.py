"""Speech on a PC speaker (STACKCHAN_TTS_OUTPUT) with lip sync on the device."""

from __future__ import annotations

import array
import asyncio
from typing import Any

import pytest

from stackchan_mcp.tts import local_speaker
from stackchan_mcp.tts.audio_utils import DEVICE_FRAME_DURATION_MS, DEVICE_SAMPLE_RATE
from stackchan_mcp.tts.orchestrator import send_pcm_audio


class _FakeESP32:
    def __init__(self) -> None:
        self.device_connected = True
        self.tts_lock = asyncio.Lock()
        self.events: list[tuple[str, Any]] = []

    async def send_audio_frame(self, frame: bytes) -> None:
        self.events.append(("frame", None))

    async def send_tts_state(self, state: str, *, muted: bool = False) -> None:
        self.events.append(("tts_state", (state, muted)))


class _FakeGateway:
    def __init__(self, esp32: _FakeESP32) -> None:
        self.esp32 = esp32


class _FakePlayback:
    instances: list["_FakePlayback"] = []
    fail = False

    def __init__(self, pcm: bytes, sample_rate: int, device: str | None) -> None:
        self.pcm, self.sample_rate, self.device = pcm, sample_rate, device
        self.started = self.waited = self.closed = False
        _FakePlayback.instances.append(self)

    lead_in_s = 0.0

    def start(self) -> None:
        if _FakePlayback.fail:
            raise RuntimeError("no PC audio output matches 'PartyBox'")
        self.started = True

    async def wait(self) -> None:
        self.waited = True

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def speaker(monkeypatch: pytest.MonkeyPatch) -> type[_FakePlayback]:
    import stackchan_mcp.tts.orchestrator as orchestrator

    def fake_encode(pcm: bytes, **kwargs: Any):
        per_frame = DEVICE_SAMPLE_RATE * DEVICE_FRAME_DURATION_MS // 1000 * 2
        return iter([b"f"] * max(1, len(pcm) // per_frame))

    monkeypatch.setattr(orchestrator, "encode_opus_frames", fake_encode)
    monkeypatch.setattr(orchestrator, "SpeakerPlayback", _FakePlayback)
    monkeypatch.setenv(local_speaker.DELAY_ENV, "0")
    _FakePlayback.instances = []
    _FakePlayback.fail = False
    return _FakePlayback


PCM_48K = b"\x10\x00" * 4800  # 0.1 s at 48 kHz


@pytest.mark.asyncio
async def test_device_output_is_the_default_and_never_opens_a_speaker(speaker, monkeypatch):
    monkeypatch.delenv(local_speaker.OUTPUT_ENV, raising=False)
    esp32 = _FakeESP32()
    await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)
    assert speaker.instances == []
    assert ("tts_state", ("start", False)) in esp32.events


@pytest.mark.asyncio
async def test_speaker_output_plays_full_rate_audio_on_the_pc_and_mutes_the_device(speaker, monkeypatch):
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "speaker")
    monkeypatch.setenv(local_speaker.SPEAKER_ENV, "PartyBox")
    esp32 = _FakeESP32()
    await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)

    (playback,) = speaker.instances
    assert (playback.pcm, playback.sample_rate, playback.device) == (PCM_48K, 48000, "PartyBox")
    assert playback.started and playback.waited and playback.closed
    assert esp32.events[0] == ("tts_state", ("start", True))
    assert esp32.events[-1] == ("tts_state", ("stop", False))


@pytest.mark.asyncio
async def test_both_output_keeps_the_device_audible(speaker, monkeypatch):
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "both")
    esp32 = _FakeESP32()
    await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)
    assert len(speaker.instances) == 1
    assert esp32.events[0] == ("tts_state", ("start", False))


@pytest.mark.asyncio
async def test_missing_speaker_falls_back_to_the_device_speaking_aloud(speaker, monkeypatch):
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "speaker")
    speaker.fail = True
    esp32 = _FakeESP32()
    result = await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)
    assert result["frame_count"] >= 1
    assert esp32.events[0] == ("tts_state", ("start", False))


def test_output_and_delay_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, " Speaker ")
    assert local_speaker.tts_output() == "speaker"
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "bluetooth")
    assert local_speaker.tts_output() == "device"
    monkeypatch.delenv(local_speaker.DELAY_ENV, raising=False)
    assert local_speaker.speaker_delay_s() == local_speaker.DEFAULT_DELAY_MS / 1000
    monkeypatch.setenv(local_speaker.DELAY_ENV, "350")
    assert local_speaker.speaker_delay_s() == 0.35
    monkeypatch.setenv(local_speaker.DELAY_ENV, "fast")
    assert local_speaker.speaker_delay_s() == local_speaker.DEFAULT_DELAY_MS / 1000


def test_feed_plays_the_samples_then_silence() -> None:
    feed = local_speaker._feed(array.array("h", [1, 2, 3]))
    next(feed)
    assert list(feed.send(2)) == [1, 2]
    assert list(feed.send(2)) == [3, 0]
    assert list(feed.send(3)) == [0, 0, 0]


@pytest.mark.asyncio
async def test_device_abort_stops_the_pc_speaker(speaker, monkeypatch):
    """A touch or wake word cuts speech short on the device; the PC speaker stops too."""
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "speaker")

    async def long_wait(self: _FakePlayback) -> None:
        await asyncio.sleep(30)  # the rest of a long sentence

    monkeypatch.setattr(_FakePlayback, "wait", long_wait)

    esp32 = _FakeESP32()
    aborted = asyncio.Event()
    esp32.connection = type("Conn", (), {"speech_aborted": aborted})()  # type: ignore[attr-defined]

    async def abort_soon() -> None:
        await asyncio.sleep(0.05)
        aborted.set()

    loop = asyncio.get_event_loop()
    started = loop.time()
    task = asyncio.create_task(abort_soon())
    await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)
    await task
    assert loop.time() - started < 5
    (playback,) = speaker.instances
    assert playback.closed


@pytest.mark.asyncio
async def test_tts_start_clears_an_earlier_abort():
    from stackchan_mcp.esp32_client import ESP32Connection

    sent: list[str] = []

    class _WS:
        async def send(self, message: str) -> None:
            sent.append(message)

    conn = ESP32Connection(_WS(), session_id="s")  # type: ignore[arg-type]
    conn.speech_aborted.set()
    await conn.send_tts_state("start", muted=True)
    assert not conn.speech_aborted.is_set()
    assert '"muted": true' in sent[-1]


@pytest.mark.asyncio
async def test_leftover_abort_does_not_silence_the_next_say(speaker, monkeypatch):
    """An abort from earlier speech must not close the next utterance's PC speaker."""
    monkeypatch.setenv(local_speaker.OUTPUT_ENV, "speaker")
    monkeypatch.setenv(local_speaker.DELAY_ENV, "30")
    closed_early: list[bool] = []

    async def record_wait(self: _FakePlayback) -> None:
        closed_early.append(self.closed)

    monkeypatch.setattr(_FakePlayback, "wait", record_wait)
    esp32 = _FakeESP32()
    aborted = asyncio.Event()
    aborted.set()  # left over from an interrupted sentence
    esp32.connection = type("Conn", (), {"speech_aborted": aborted})()  # type: ignore[attr-defined]

    await send_pcm_audio(_FakeGateway(esp32), PCM_48K, source_rate=48000)
    assert closed_early == [False]


class _FakeMiniaudioDevice:
    fail_start = False

    def __init__(self, **kwargs: Any) -> None:
        self.closed = False

    def start(self, feed: Any) -> None:
        if _FakeMiniaudioDevice.fail_start:
            raise RuntimeError("device busy")

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_miniaudio(monkeypatch: pytest.MonkeyPatch) -> type[_FakeMiniaudioDevice]:
    import sys
    import types

    module = types.SimpleNamespace(
        PlaybackDevice=_FakeMiniaudioDevice,
        SampleFormat=types.SimpleNamespace(SIGNED16="s16"),
    )
    monkeypatch.setitem(sys.modules, "miniaudio", module)
    monkeypatch.setattr(local_speaker, "_open_playbacks", 0)
    monkeypatch.setattr(local_speaker, "_audible_until", 0.0)
    monkeypatch.setenv(local_speaker.ECHO_TAIL_ENV, "200")
    _FakeMiniaudioDevice.fail_start = False
    return _FakeMiniaudioDevice


def test_speaker_is_audible_while_playing_and_for_the_echo_tail(fake_miniaudio) -> None:
    import time

    assert not local_speaker.speaker_audible()
    playback = local_speaker.SpeakerPlayback(PCM_48K, 48000, None)
    playback.start()
    assert local_speaker.speaker_audible(time.monotonic() + 60)  # however long it plays
    playback.close()
    closed_at = time.monotonic()
    assert local_speaker.speaker_audible(closed_at)
    assert not local_speaker.speaker_audible(closed_at + 0.25)
    playback.close()  # closing twice does not extend or unbalance anything
    assert local_speaker._open_playbacks == 0


def test_overlapping_playbacks_keep_the_speaker_audible(fake_miniaudio) -> None:
    import time

    first = local_speaker.SpeakerPlayback(PCM_48K, 48000, None)
    second = local_speaker.SpeakerPlayback(PCM_48K, 48000, None)
    first.start()
    second.start()
    first.close()
    assert local_speaker.speaker_audible(time.monotonic() + 60)
    second.close()
    assert not local_speaker.speaker_audible(time.monotonic() + 0.25)


def test_failed_start_leaves_the_speaker_silent(fake_miniaudio) -> None:
    import time

    fake_miniaudio.fail_start = True
    playback = local_speaker.SpeakerPlayback(PCM_48K, 48000, None)
    with pytest.raises(RuntimeError):
        playback.start()
    assert local_speaker._open_playbacks == 0
    assert not local_speaker.speaker_audible(time.monotonic() + 0.25)


def test_playback_closed_before_it_started_never_plays(fake_miniaudio) -> None:
    """A say cancelled while the speaker was opening in a thread."""
    playback = local_speaker.SpeakerPlayback(PCM_48K, 48000, None)
    playback.close()
    with pytest.raises(RuntimeError):
        playback.start()
    assert local_speaker._open_playbacks == 0


def test_echo_tail_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_speaker.ECHO_TAIL_ENV, raising=False)
    assert local_speaker.echo_tail_s() == local_speaker.DEFAULT_ECHO_TAIL_MS / 1000
    monkeypatch.setenv(local_speaker.ECHO_TAIL_ENV, "450")
    assert local_speaker.echo_tail_s() == 0.45
    monkeypatch.setenv(local_speaker.ECHO_TAIL_ENV, "-5")
    assert local_speaker.echo_tail_s() == 0.0
    monkeypatch.setenv(local_speaker.ECHO_TAIL_ENV, "long")
    assert local_speaker.echo_tail_s() == local_speaker.DEFAULT_ECHO_TAIL_MS / 1000
