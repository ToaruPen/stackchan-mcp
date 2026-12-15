"""Autonomy: face follow supervision, greetings and unprompted talk."""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from typing import Any

import pytest

from stackchan_mcp import autonomy as autonomy_module
from stackchan_mcp.autonomy import Autonomy, AutonomyConfig


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeConnection:
    def __init__(self, session_id: str = "s1") -> None:
        self.session_id = session_id
        self.device_id = "dev-1"
        self.tts_lock = asyncio.Lock()


class FakeESP32:
    def __init__(self) -> None:
        self.device_connected = True
        self.connection = FakeConnection()


class FakeFaceFollow:
    def __init__(self, *, fail: bool = False) -> None:
        self.phase = "stopped"
        self.target_visible = False
        self.fail = fail
        self.starts = 0
        self.stops = 0

    async def start(self) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("no camera")
        self.starts += 1
        self.phase = "running"
        return {}

    async def stop(self) -> dict[str, Any]:
        self.stops += 1
        self.phase = "stopped"
        self.target_visible = False
        return {}


class FakeGateway:
    def __init__(self, face_follow: FakeFaceFollow | None = None) -> None:
        self.esp32 = FakeESP32()
        self.face_follow = face_follow or FakeFaceFollow()


BASE = AutonomyConfig(
    absent_s=60.0,
    greet_cooldown_s=300.0,
    chatter_min_s=600.0,
    chatter_max_s=600.0,
    quiet_after_talk_s=30.0,
    speech="hook",
    hook_url="http://hook",
)


def make(
    monkeypatch: pytest.MonkeyPatch,
    config: AutonomyConfig = BASE,
    *,
    gateway: FakeGateway | None = None,
    heard: list[bool] | None = None,
    model: str | None = "model.onnx",
) -> tuple[Autonomy, FakeGateway, FakeClock, list[str], list[dict[str, Any]]]:
    if model:
        monkeypatch.setenv("STACKCHAN_FACE_FOLLOW_MODEL", model)
    else:
        monkeypatch.delenv("STACKCHAN_FACE_FOLLOW_MODEL", raising=False)
    gateway = gateway or FakeGateway()
    clock = FakeClock()
    #: Why the robot was asked to talk ("face_seen" / "idle"), in order.
    spoken: list[str] = []
    posted: list[dict[str, Any]] = []
    heard_flag = heard if heard is not None else [False]

    async def post(payload: dict[str, Any]) -> None:
        posted.append(payload)
        spoken.append(payload["reason"])

    auto = Autonomy(
        gateway,
        config,
        monotonic=clock,
        rng=random.Random(1),
        post_hook=post,
        recently_heard=lambda _s: heard_flag[0],
    )
    auto._schedule_chatter(clock.now)
    return auto, gateway, clock, spoken, posted


async def run_for(auto: Autonomy, clock: FakeClock, seconds: float, step: float = 0.25) -> None:
    end = clock.now + seconds
    while clock.now < end:
        clock.now += step
        await auto.tick()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_face_follow_starts_when_device_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, _, _ = make(monkeypatch)
    await auto.tick()
    assert gateway.face_follow.phase == "running"
    assert auto.status()["face_follow"]["started_by_autonomy"] is True


@pytest.mark.asyncio
async def test_face_follow_not_started_without_model(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, _, _, _ = make(monkeypatch, model=None)
    await auto.tick()
    assert gateway.face_follow.starts == 0


@pytest.mark.asyncio
async def test_face_follow_restarts_after_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, _, _ = make(monkeypatch)
    await auto.tick()
    gateway.esp32.connection = FakeConnection("s2")
    await run_for(auto, clock, 1.0)
    assert gateway.face_follow.stops == 1
    assert gateway.face_follow.starts == 2
    assert gateway.face_follow.phase == "running"


@pytest.mark.asyncio
async def test_face_follow_start_failure_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, _, _ = make(monkeypatch, gateway=FakeGateway(FakeFaceFollow(fail=True)))
    await run_for(auto, clock, 4.0)
    assert auto.status()["face_follow"]["failures"] == 1
    await run_for(auto, clock, 2.0)
    assert auto.status()["face_follow"]["failures"] == 2
    assert auto.status()["face_follow"]["last_error"] == "no camera"


@pytest.mark.asyncio
async def test_greets_a_face_that_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch)
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 0.5)
    assert spoken == []  # not yet a steady face
    await run_for(auto, clock, 1.0)
    assert len(spoken) == 1
    assert spoken == ["face_seen"]
    assert auto.status()["greetings"] == 1


@pytest.mark.asyncio
async def test_no_second_greeting_for_short_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, replace(BASE, greet_cooldown_s=0))
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 2.0)
    gateway.face_follow.target_visible = False
    await run_for(auto, clock, 20.0)  # left briefly
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 40.0)
    assert len(spoken) == 1


@pytest.mark.asyncio
async def test_greets_again_after_long_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, replace(BASE, greet_cooldown_s=0))
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 2.0)
    gateway.face_follow.target_visible = False
    await run_for(auto, clock, 90.0)
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 2.0)
    assert len(spoken) == 2


@pytest.mark.asyncio
async def test_greeting_skipped_during_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    heard = [True]
    auto, gateway, clock, spoken, _ = make(monkeypatch, heard=heard)
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 2.0)
    assert spoken == []
    assert auto.status()["skipped_busy"] == 1


@pytest.mark.asyncio
async def test_chatter_waits_for_a_face_while_face_follow_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, replace(BASE, greet=False))
    await run_for(auto, clock, 700.0, step=5.0)
    assert spoken == []
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 10.0, step=1.0)
    assert len(spoken) == 1
    assert spoken == ["idle"]


@pytest.mark.asyncio
async def test_chatter_without_face_follow(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, _, clock, spoken, _ = make(monkeypatch, model=None)
    await run_for(auto, clock, 1300.0, step=5.0)
    assert len(spoken) == 2


@pytest.mark.asyncio
async def test_chatter_holds_while_robot_is_talking(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, model=None)
    await run_for(auto, clock, 590.0, step=5.0)
    async with gateway.esp32.connection.tts_lock:
        await run_for(auto, clock, 20.0, step=5.0)
    assert spoken == []
    await run_for(auto, clock, 20.0, step=5.0)  # still within the quiet window
    assert spoken == []
    await run_for(auto, clock, 20.0, step=5.0)
    assert len(spoken) == 1


@pytest.mark.asyncio
async def test_hook_receives_event_without_text(monkeypatch: pytest.MonkeyPatch) -> None:
    config = replace(BASE, speech="auto")
    auto, gateway, clock, _, posted = make(monkeypatch, config)
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 2.0)
    assert len(posted) == 1
    event = posted[0]
    assert event["type"] == "autonomous_speech"
    assert event["reason"] == "face_seen"
    assert event["prompt"]
    # Old voice agents queue anything with "text" as a user utterance.
    assert "text" not in event


@pytest.mark.asyncio
async def test_nothing_spoken_when_device_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, model=None)
    gateway.esp32.device_connected = False
    await run_for(auto, clock, 1300.0, step=5.0)
    assert spoken == []


@pytest.mark.asyncio
async def test_stop_stops_face_follow_it_started(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = FakeGateway()
    auto, gateway, clock, _, _ = make(monkeypatch, gateway=gateway)
    await auto.start()
    await asyncio.sleep(0.05)
    assert gateway.face_follow.phase == "running"
    status = await auto.stop()
    assert status["active"] is False
    assert gateway.face_follow.phase == "stopped"


@pytest.mark.asyncio
async def test_leaves_manually_started_face_follow_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = FakeGateway()
    gateway.face_follow.phase = "running"
    auto, gateway, clock, _, _ = make(monkeypatch, gateway=gateway)
    await auto.start()
    await asyncio.sleep(0.05)
    await auto.stop()
    assert gateway.face_follow.stops == 0


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKCHAN_VOICE_HOOK_URL", "http://127.0.0.1:7872/voice")
    monkeypatch.setenv("STACKCHAN_AUTONOMY_CHATTER_MIN_S", "120")
    monkeypatch.setenv("STACKCHAN_AUTONOMY_CHATTER_MAX_S", "60")
    monkeypatch.setenv("STACKCHAN_AUTONOMY_GREET", "off")
    cfg = AutonomyConfig.from_env()
    assert cfg.hook_url == "http://127.0.0.1:7872/voice"
    assert cfg.resolved_speech() == "hook"
    assert cfg.chatter_min_s == 120
    assert cfg.chatter_max_s == 120
    assert cfg.greet is False


def test_without_a_hook_the_robot_says_nothing_of_its_own() -> None:
    assert AutonomyConfig(speech="hook").resolved_speech() == "off"
    assert AutonomyConfig(speech="auto").resolved_speech() == "off"
    assert AutonomyConfig(speech="auto", hook_url="http://hook").resolved_speech() == "hook"
    assert AutonomyConfig(speech="off", hook_url="http://hook").resolved_speech() == "off"


@pytest.mark.asyncio
async def test_no_hook_means_face_follow_only(monkeypatch: pytest.MonkeyPatch) -> None:
    auto, gateway, clock, spoken, _ = make(monkeypatch, replace(BASE, speech="auto", hook_url=""))
    await auto.tick()
    gateway.face_follow.target_visible = True
    await run_for(auto, clock, 1300.0, step=5.0)
    assert spoken == []


def test_status_when_never_started() -> None:
    autonomy_module._autonomy = None
    assert autonomy_module.get_autonomy_status() == {"active": False}
