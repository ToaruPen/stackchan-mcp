"""Music ducking: turn Pear Desktop down while the robot is talked to."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from stackchan_mcp import music
from stackchan_mcp.music import MusicError, slider_for_player_volume
from stackchan_mcp.music_duck import (
    DUCK_ENV,
    DUCK_LEVEL_ENV,
    DuckConfig,
    MusicDucker,
    music_duck_enabled_from_env,
)
from stackchan_mcp.stt import get_registry
from stackchan_mcp.voice.mode import VoiceMode, VoiceModeConfig


class FakeClient:
    def __init__(self, *, playing: bool = True, player_volume: int = 100) -> None:
        self.state: dict[str, Any] = {
            "playing": playing,
            "player_volume": player_volume,
            "muted": False,
        }
        self.volumes: list[int] = []
        self.fail = False
        self.authorize_flags: list[bool] = []
        #: Runs inside set_volume, before it returns (to model a slow call).
        self.during_set: Any = None

    async def now_playing(self, *, authorize: bool = True) -> dict[str, Any]:
        self.authorize_flags.append(authorize)
        if self.fail:
            raise MusicError("not reachable")
        return dict(self.state)

    async def set_volume(self, volume: int, *, authorize: bool = True) -> int:
        self.authorize_flags.append(authorize)
        self.volumes.append(volume)
        if self.during_set is not None:
            hook, self.during_set = self.during_set, None
            await hook()
        return volume


class Speaking:
    def __init__(self) -> None:
        self.on = False

    def __call__(self) -> bool:
        return self.on


def make_ducker(client: FakeClient, speaking: Speaking | None = None) -> MusicDucker:
    return MusicDucker(
        speaking or Speaking(),
        DuckConfig(level=30, release_s=1.5, reply_wait_s=20.0),
        client_getter=lambda: client,  # type: ignore[arg-type,return-value]
    )


@pytest.mark.parametrize(
    ("player", "slider"),
    [(0, 0), (8, 30), (20, 50), (29, 60), (55, 80), (100, 100), (150, 100)],
)
def test_slider_for_player_volume_inverts_measured_curve(player: int, slider: int) -> None:
    assert slider_for_player_volume(player) == slider


@pytest.mark.asyncio
async def test_request_ducks_then_restores_previous_slider() -> None:
    client = FakeClient(player_volume=29)  # slider 60
    ducker = make_ducker(client)

    ducker.hold(0.0)
    await ducker.tick(0.1)
    assert client.volumes == [30]
    assert ducker.ducked

    await ducker.tick(5.0)  # still waiting for the reply
    assert client.volumes == [30]

    await ducker.tick(20.5)  # no reply came
    assert client.volumes == [30, 60]
    assert not ducker.ducked


@pytest.mark.asyncio
async def test_stays_down_while_speaking_and_comes_back_after_reply() -> None:
    client = FakeClient()
    speaking = Speaking()
    ducker = make_ducker(client, speaking)

    ducker.hold(0.0)
    await ducker.tick(0.0)
    speaking.on = True
    await ducker.tick(25.0)  # past the reply wait, but the robot is talking
    assert client.volumes == [30]

    speaking.on = False
    ducker.reply_done(26.0)
    await ducker.tick(26.5)
    assert client.volumes == [30]
    await ducker.tick(27.6)
    assert client.volumes == [30, 100]


@pytest.mark.asyncio
async def test_robot_speech_alone_ducks() -> None:
    client = FakeClient()
    speaking = Speaking()
    ducker = make_ducker(client, speaking)

    speaking.on = True
    await ducker.tick(0.0)
    speaking.on = False
    await ducker.tick(1.0)
    await ducker.tick(1.6)
    assert client.volumes == [30, 100]


@pytest.mark.asyncio
async def test_quiet_or_muted_music_is_left_alone() -> None:
    muted = FakeClient()
    muted.state["muted"] = True
    for client in (FakeClient(player_volume=5), muted):
        ducker = make_ducker(client)
        ducker.hold(0.0)
        await ducker.tick(0.0)
        await ducker.tick(30.0)
        assert client.volumes == []


@pytest.mark.asyncio
async def test_music_reported_paused_is_still_ducked() -> None:
    # Pear Desktop can report isPaused while a song plays.
    client = FakeClient(playing=False)
    ducker = make_ducker(client)
    ducker.hold(0.0)
    await ducker.tick(0.0)
    await ducker.tick(30.0)
    assert client.volumes == [30, 100]


@pytest.mark.asyncio
async def test_volume_set_during_duck_is_kept() -> None:
    client = FakeClient()
    ducker = make_ducker(client)
    music.add_volume_listener(ducker.forget_restore)
    try:
        ducker.hold(0.0)
        await ducker.tick(0.0)

        pear = music.PearMusicClient("http://127.0.0.1:9")

        async def no_request(*_args: Any, **_kwargs: Any) -> None:
            return None

        pear._request = no_request  # type: ignore[method-assign]
        await pear.control("volume", 45)

        await ducker.tick(30.0)
        assert client.volumes == [30]  # 45 stays; no restore to 100
    finally:
        music.remove_volume_listener(ducker.forget_restore)


@pytest.mark.asyncio
async def test_unreachable_pear_is_tried_once_per_hold() -> None:
    client = FakeClient()
    client.fail = True
    ducker = make_ducker(client)
    ducker.hold(0.0)
    await ducker.tick(0.0)
    await ducker.tick(1.0)
    await ducker.tick(30.0)
    assert client.volumes == []
    assert ducker.last_error == "not reachable"


@pytest.mark.asyncio
async def test_ducking_never_asks_pear_for_authorization() -> None:
    client = FakeClient()
    ducker = make_ducker(client)
    ducker.hold(0.0)
    await ducker.tick(0.0)
    await ducker.tick(25.0)
    assert client.volumes == [30, 100]
    assert client.authorize_flags and not any(client.authorize_flags)


@pytest.mark.asyncio
async def test_volume_set_while_the_duck_is_in_flight_is_kept() -> None:
    client = FakeClient()
    ducker = make_ducker(client)

    async def user_sets_volume() -> None:
        ducker.forget_restore()  # what music_control("volume") triggers

    client.during_set = user_sets_volume
    ducker.hold(0.0)
    await ducker.tick(0.0)
    await ducker.tick(25.0)
    assert client.volumes == [30]  # nothing to restore over the user's level


@pytest.mark.asyncio
async def test_duck_cancelled_mid_call_still_restores() -> None:
    client = FakeClient()
    ducker = make_ducker(client)

    async def cancelled() -> None:
        raise asyncio.CancelledError

    client.during_set = cancelled
    ducker.hold(0.0)
    with pytest.raises(asyncio.CancelledError):
        await ducker.tick(0.0)
    await ducker.restore()  # voice mode stopping
    assert client.volumes == [30, 100]


@pytest.mark.asyncio
async def test_now_playing_reports_the_level_the_music_returns_to() -> None:
    client = FakeClient()
    ducker = make_ducker(client)
    assert ducker.duck_state() is None
    ducker.hold(0.0)
    await ducker.tick(0.0)
    assert ducker.duck_state() == {"ducked": True, "restore_slider": 100}
    await ducker.tick(25.0)
    assert ducker.duck_state() is None


@pytest.mark.asyncio
async def test_run_loop_restores_on_stop() -> None:
    client = FakeClient()
    speaking = Speaking()
    speaking.on = True
    ducker = MusicDucker(
        speaking,
        DuckConfig(),
        client_getter=lambda: client,  # type: ignore[arg-type,return-value]
        poll_interval_s=0.01,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(ducker.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await task
    await ducker.restore()
    assert client.volumes == [30, 100]


def test_env_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DUCK_ENV, raising=False)
    assert music_duck_enabled_from_env()
    monkeypatch.setenv(DUCK_ENV, "off")
    assert not music_duck_enabled_from_env()
    monkeypatch.setenv(DUCK_LEVEL_ENV, "250")
    assert DuckConfig.from_env().level == 100
    monkeypatch.setenv(DUCK_LEVEL_ENV, "loud")
    assert DuckConfig.from_env().level == 30


class _Recorder:
    def __init__(self) -> None:
        self.holds: list[float | None] = []
        self.replies = 0

    def hold(self, now: float, seconds: float | None = None) -> None:
        self.holds.append(seconds)

    def reply_done(self, now: float) -> None:
        self.replies += 1

    def status(self) -> dict[str, Any]:
        return {}


class _FakeESP32:
    def __init__(self) -> None:
        self.device_connected = True
        self.connection = type(
            "Conn", (), {"session_id": "s1", "device_id": "dev-1", "tts_lock": asyncio.Lock()}
        )()

    async def call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], None]:
        return {}, None


class _FakeGateway:
    def __init__(self) -> None:
        self.esp32 = _FakeESP32()


@pytest.mark.asyncio
async def test_voice_mode_holds_music_for_wake_and_request(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_dispatch(self: VoiceMode, command: str, utterance: str) -> None:
        return None

    monkeypatch.setattr(VoiceMode, "_dispatch", fake_dispatch)
    engine = next(iter(get_registry().names()))
    mode = VoiceMode(_FakeGateway(), VoiceModeConfig(engine=engine, music_duck=True))
    assert isinstance(mode._ducker, MusicDucker)
    recorder = _Recorder()
    mode._ducker = recorder  # type: ignore[assignment]

    await mode.handle_utterance("スタックチャン")
    await mode.handle_utterance("次の曲")
    assert recorder.holds == [mode._wake.follow_up_s, None]

    mode._reply_spoken = True
    mode._last_command_at = 0.0
    mode._open_conversation(1.0)
    assert recorder.replies == 1


def test_voice_mode_without_music_duck_has_no_ducker() -> None:
    engine = next(iter(get_registry().names()))
    mode = VoiceMode(_FakeGateway(), VoiceModeConfig(engine=engine))
    assert mode._ducker is None
    assert mode.status()["music_duck"] is None
