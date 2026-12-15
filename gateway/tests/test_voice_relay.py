"""Microphone relay for external realtime voice agents (``/voice/relay``)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from stackchan_mcp import audio_stream
from stackchan_mcp.http_server import VOICE_RELAY_BUSY_CODE, build_app
from stackchan_mcp.queue import CommandQueue
from stackchan_mcp.stt import audio_utils
from stackchan_mcp.voice import relay as relay_module
from stackchan_mcp.voice.relay import MicRelay, relay_active, run_relay_session


class FakeDecoder:
    def decode_frame(self, frame: bytes) -> bytes:
        return b"pcm:" + frame


class FakeESP32:
    def __init__(self) -> None:
        self.device_connected = True
        self.connection = type("Conn", (), {"session_id": "s1", "tts_lock": asyncio.Lock()})()
        self.listen_states: list[str] = []

    async def send_listen_state(self, state: str, **_kwargs: Any) -> None:
        self.listen_states.append(state)


class FakeGateway:
    def __init__(self) -> None:
        self.esp32 = FakeESP32()


@pytest.fixture(autouse=True)
def _fast_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_utils, "StreamingOpusDecoder", FakeDecoder)
    monkeypatch.setattr(relay_module, "WATCHDOG_INTERVAL_S", 0.01)
    monkeypatch.setattr(relay_module, "SPEECH_END_GRACE_S", 0.05)
    audio_stream.stop_recording()


async def _until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def _sinks() -> tuple[list[bytes], list[dict[str, Any]], Any, Any]:
    pcm: list[bytes] = []
    events: list[dict[str, Any]] = []

    async def send_pcm(data: bytes) -> None:
        pcm.append(data)

    async def send_event(event: dict[str, Any]) -> None:
        events.append(event)

    return pcm, events, send_pcm, send_event


@pytest.mark.asyncio
async def test_relay_forwards_decoded_audio_and_releases_the_slot() -> None:
    gateway = FakeGateway()
    pcm, events, send_pcm, send_event = _sinks()
    relay = MicRelay(gateway, send_pcm, send_event)
    task = asyncio.create_task(relay.run())

    await _until(lambda: gateway.esp32.listen_states == ["start"])
    assert events[0] == {"type": "hello", "sample_rate": 16000, "channels": 1, "format": "s16le"}
    assert audio_stream.recording_owner() == relay.owner

    await audio_stream.handle_audio_frame(b"frame-1", "s1")
    await audio_stream.handle_audio_frame(b"other-session", "s2")
    await _until(lambda: pcm == [b"pcm:frame-1"])

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not audio_stream.is_recording()
    assert gateway.esp32.listen_states[-1] == "stop"


@pytest.mark.asyncio
async def test_relay_reports_speaking_and_rearms_after_the_robot_talked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay_module, "LISTEN_RESTART_AFTER_S", 0.0)
    gateway = FakeGateway()
    _pcm, events, send_pcm, send_event = _sinks()
    task = asyncio.create_task(MicRelay(gateway, send_pcm, send_event).run())
    await _until(lambda: "start" in gateway.esp32.listen_states)

    lock: asyncio.Lock = gateway.esp32.connection.tts_lock
    async with lock:
        await _until(lambda: {"type": "speaking", "active": True} in events)
        starts_while_speaking = gateway.esp32.listen_states.count("start")
        await asyncio.sleep(0.05)
        assert gateway.esp32.listen_states.count("start") == starts_while_speaking
    await _until(lambda: {"type": "speaking", "active": False} in events)
    await _until(lambda: gateway.esp32.listen_states.count("start") > starts_while_speaking)

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_relay_does_not_take_a_capture_held_by_someone_else() -> None:
    gateway = FakeGateway()
    _pcm, _events, send_pcm, send_event = _sinks()
    audio_stream.start_recording("s1", owner="listen")
    relay = MicRelay(gateway, send_pcm, send_event)
    task = asyncio.create_task(relay.run())
    await _until(lambda: relay.last_error is not None)
    assert "held by listen" in relay.last_error
    assert gateway.esp32.listen_states == []

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert audio_stream.recording_owner() == "listen"


@pytest.mark.asyncio
async def test_session_pauses_voice_mode_and_allows_one_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.voice import mode

    calls: list[str] = []

    async def fake_stop() -> dict[str, Any]:
        calls.append("stop")
        return {"active": False}

    async def fake_start(_gateway: Any) -> dict[str, Any]:
        calls.append("start")
        return {"active": True}

    monkeypatch.setattr(mode, "get_voice_mode_status", lambda: {"active": True})
    monkeypatch.setattr(mode, "stop_voice_mode", fake_stop)
    monkeypatch.setattr(mode, "start_voice_mode", fake_start)

    gateway = FakeGateway()
    _pcm, _events, send_pcm, send_event = _sinks()
    closed = asyncio.Event()
    first = asyncio.create_task(run_relay_session(gateway, send_pcm, send_event, closed.wait()))
    await _until(relay_active)
    assert calls == ["stop"]

    second_closed = asyncio.Event()
    assert await run_relay_session(gateway, send_pcm, send_event, second_closed.wait()) is False

    closed.set()
    assert await first is True
    assert calls == ["stop", "start"]
    assert not relay_active()


def _fake_voice_mode(monkeypatch: pytest.MonkeyPatch, active: bool) -> list[str]:
    from stackchan_mcp.voice import mode

    calls: list[str] = []
    state = {"active": active}

    async def fake_stop() -> dict[str, Any]:
        calls.append("stop")
        state["active"] = False
        return {"active": False}

    async def fake_start(_gateway: Any) -> dict[str, Any]:
        calls.append("start")
        state["active"] = True
        return {"active": True}

    monkeypatch.setattr(mode, "get_voice_mode_status", lambda: dict(state))
    monkeypatch.setattr(mode, "stop_voice_mode", fake_stop)
    monkeypatch.setattr(mode, "start_voice_mode", fake_start)
    return calls


@pytest.mark.asyncio
async def test_commands_mode_forwards_voice_commands_instead_of_the_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.stt import get_registry
    from stackchan_mcp.voice import mode
    from stackchan_mcp.voice.mode import VoiceMode, VoiceModeConfig

    calls = _fake_voice_mode(monkeypatch, active=True)
    gateway = FakeGateway()
    pcm, events, send_pcm, send_event = _sinks()
    closed = asyncio.Event()
    session = asyncio.create_task(run_relay_session(gateway, send_pcm, send_event, closed.wait(), mode="commands"))
    await _until(lambda: bool(mode._command_listeners))
    assert events[0] == {"type": "hello", "mode": "commands"}
    assert calls == []  # voice mode keeps running: it is what hears the requests
    assert audio_stream.recording_owner() is None  # no capture of its own

    posted: list[Any] = []
    monkeypatch.setattr(mode.aiohttp, "ClientSession", lambda *a, **k: posted.append(a) or None)
    engine = next(iter(get_registry().names()))
    voice = VoiceMode(gateway, VoiceModeConfig(engine=engine, hook_url="http://hook"))
    await voice._dispatch("今日の天気は？", "スタックチャン、今日の天気は？")
    assert events[-1] == {
        "type": "voice_command", "text": "今日の天気は？", "utterance": "スタックチャン、今日の天気は？",
    }
    assert posted == []  # the hook is not called while a relay client answers

    closed.set()
    assert await session is True
    assert mode._command_listeners == []
    assert pcm == []
    assert calls == []


@pytest.mark.asyncio
async def test_commands_mode_starts_voice_mode_for_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_voice_mode(monkeypatch, active=False)
    _pcm, _events, send_pcm, send_event = _sinks()
    closed = asyncio.Event()
    session = asyncio.create_task(
        run_relay_session(FakeGateway(), send_pcm, send_event, closed.wait(), mode="commands")
    )
    await _until(relay_active)
    assert calls == ["start"]
    closed.set()
    await session
    assert calls == ["start", "stop"]


@pytest.mark.asyncio
async def test_commands_mode_reports_speaking() -> None:
    gateway = FakeGateway()
    _pcm, events, _send_pcm, send_event = _sinks()
    relay = relay_module.CommandRelay(gateway, send_event)
    task = asyncio.create_task(relay.run())
    await _until(lambda: len(events) == 1)
    async with gateway.esp32.connection.tts_lock:
        await _until(lambda: events[-1] == {"type": "speaking", "active": True})
    await _until(lambda: events[-1] == {"type": "speaking", "active": False})
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


RELAY_URL = "ws://127.0.0.1:8767/voice/relay"


def _app(token: str | None = None):
    return build_app(CommandQueue(), gateway=FakeGateway(), owner_id="o", host="127.0.0.1", port=8767, token=token)


def test_websocket_requires_the_bearer_token() -> None:
    client = TestClient(_app(token="secret"), base_url="http://127.0.0.1:8767")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(RELAY_URL):
            pass
    assert excinfo.value.code == 1008

    headers = {"authorization": "Bearer secret"}
    with client.websocket_connect(RELAY_URL, headers=headers) as ws:
        hello = json.loads(ws.receive_text())
    assert hello["type"] == "hello"


def test_websocket_rejects_a_foreign_origin() -> None:
    client = TestClient(_app(), base_url="http://127.0.0.1:8767")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(RELAY_URL, headers={"origin": "http://evil.example"}):
            pass
    assert excinfo.value.code == 1008


def test_websocket_rejects_an_unknown_mode() -> None:
    client = TestClient(_app(), base_url="http://127.0.0.1:8767")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(RELAY_URL + "?mode=video"):
            pass
    assert excinfo.value.code == 1003


def test_websocket_commands_mode_says_hello(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_voice_mode(monkeypatch, active=True)
    client = TestClient(_app(), base_url="http://127.0.0.1:8767")
    with client.websocket_connect(RELAY_URL + "?mode=commands") as ws:
        assert json.loads(ws.receive_text()) == {"type": "hello", "mode": "commands"}


def test_second_websocket_client_is_turned_away() -> None:
    client = TestClient(_app(), base_url="http://127.0.0.1:8767")
    with client.websocket_connect(RELAY_URL) as first:
        assert json.loads(first.receive_text())["type"] == "hello"
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(RELAY_URL):
                pass
        assert excinfo.value.code == VOICE_RELAY_BUSY_CODE
