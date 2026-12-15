"""Autonomous behaviour: look at people, greet them, talk unprompted.

While autonomy is on, the gateway

* keeps :class:`~stackchan_mcp.face_follow.FaceFollowService` running whenever
  a device is connected and a face model is configured, restarting it after
  the device reconnects, so the robot turns towards a face it sees;
* greets a person whose face shows up after nobody was seen for a while;
* says something on its own every few minutes (by default only while
  someone was seen recently, when face follow is running).

What to say, and whether to say anything, is left to the agent behind the
voice hook: the gateway POSTs ``{"type": "autonomous_speech", "reason":
"face_seen" | "idle", "prompt": ...}`` to ``STACKCHAN_VOICE_HOOK_URL`` and the
receiver answers with ``say`` (for example a local agent that asks Claude
Code). Without a hook the robot only follows faces: it has no lines of its own.

The robot stays quiet while it is already talking, and for a while after
someone spoke to it or it last spoke, so it does not talk over a conversation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import aiohttp

logger = logging.getLogger(__name__)

SpeechMode = Literal["auto", "hook", "off"]
Reason = Literal["face_seen", "idle"]

TICK_S = 0.25
#: A face must be seen this long without a gap before it counts as a person.
PRESENT_AFTER_S = 1.0
#: Short detector misses (looking away, blur) within this gap keep presence.
LOST_AFTER_S = 5.0
FACE_FOLLOW_RETRY_MIN_S = 5.0
FACE_FOLLOW_RETRY_MAX_S = 60.0
RECENT_EVENTS = 20

HOOK_PROMPTS: dict[str, str] = {
    "face_seen": (
        "（カメラに人の顔が映りました。しばらく誰もいなかったところに来たようです。"
        "あなたから先に、短くあいさつか一言話しかけてください。）"
    ),
    "idle": (
        "（しばらく誰も話していません。あなたから自発的に、短いひとりごとか、"
        "近くにいる人への軽い話しかけを一言してください。同じ話題はくり返さないでください。）"
    ),
}


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "on", "true", "yes"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("ignoring %s=%r (not a number)", name, raw)
        return default
    return max(0.0, value)


def autonomy_requested() -> bool:
    """``STACKCHAN_AUTONOMY`` turns on autonomy at gateway startup."""
    return _env_flag("STACKCHAN_AUTONOMY", False)


@dataclass(frozen=True)
class AutonomyConfig:
    #: Keep face follow running while a device is connected.
    face_follow: bool = True
    #: Greet a face that shows up after nobody was seen for ``absent_s``.
    greet: bool = True
    absent_s: float = 60.0
    greet_cooldown_s: float = 300.0
    #: Talk unprompted every ``chatter_min_s``..``chatter_max_s``; 0 disables.
    chatter_min_s: float = 300.0
    chatter_max_s: float = 900.0
    #: With face follow running, talk unprompted only if someone was seen
    #: within ``chatter_face_window_s``.
    chatter_needs_face: bool = True
    chatter_face_window_s: float = 120.0
    #: Stay quiet this long after anyone (robot or person) spoke.
    quiet_after_talk_s: float = 45.0
    speech: SpeechMode = "auto"
    hook_url: str = ""
    hook_token: str = ""

    @classmethod
    def from_env(cls) -> "AutonomyConfig":
        speech = (os.getenv("STACKCHAN_AUTONOMY_SPEECH") or "auto").strip().lower()
        if speech not in ("auto", "hook", "off"):
            logger.warning("ignoring STACKCHAN_AUTONOMY_SPEECH=%r", speech)
            speech = "auto"
        chatter_min = _env_float("STACKCHAN_AUTONOMY_CHATTER_MIN_S", 300.0)
        chatter_max = _env_float("STACKCHAN_AUTONOMY_CHATTER_MAX_S", max(900.0, chatter_min))
        return cls(
            face_follow=_env_flag("STACKCHAN_AUTONOMY_FACE_FOLLOW", True),
            greet=_env_flag("STACKCHAN_AUTONOMY_GREET", True),
            absent_s=_env_float("STACKCHAN_AUTONOMY_ABSENT_S", 60.0),
            greet_cooldown_s=_env_float("STACKCHAN_AUTONOMY_GREET_COOLDOWN_S", 300.0),
            chatter_min_s=chatter_min,
            chatter_max_s=max(chatter_min, chatter_max),
            chatter_needs_face=_env_flag("STACKCHAN_AUTONOMY_CHATTER_NEEDS_FACE", True),
            speech=speech,  # type: ignore[arg-type]
            hook_url=(
                os.getenv("STACKCHAN_AUTONOMY_HOOK_URL")
                or os.getenv("STACKCHAN_VOICE_HOOK_URL")
                or ""
            ).strip(),
            hook_token=(
                os.getenv("STACKCHAN_VOICE_HOOK_TOKEN")
                or os.getenv("STACKCHAN_TOKEN")
                or os.getenv("BEARER_TOKEN")
                or ""
            ).strip(),
        )

    @property
    def chatter_enabled(self) -> bool:
        return self.chatter_min_s > 0 and self.speech != "off"

    def resolved_speech(self) -> SpeechMode:
        if self.speech == "off" or not self.hook_url:
            return "off"
        return "hook"


@dataclass
class _Presence:
    """Debounced "someone is in front of the robot" from per-frame visibility."""

    visible_since: float | None = None
    last_seen: float | None = None
    present: bool = False
    #: When the previous presence ended (last frame with a face).
    absent_since: float | None = None
    arrivals: int = 0

    def update(self, visible: bool, now: float, absent_s: float) -> bool:
        """Feed one observation; return True when a person newly arrives."""
        if visible:
            if self.visible_since is None or (
                self.last_seen is not None and now - self.last_seen > LOST_AFTER_S
            ):
                self.visible_since = now
            self.last_seen = now
            if not self.present and now - self.visible_since >= PRESENT_AFTER_S:
                self.present = True
                arrived = self.absent_since is None or self.visible_since - self.absent_since >= absent_s
                self.absent_since = None
                if arrived:
                    self.arrivals += 1
                return arrived
            return False
        if self.last_seen is not None and now - self.last_seen > LOST_AFTER_S:
            if self.present:
                self.present = False
                self.absent_since = self.last_seen
            self.visible_since = None
        return False

    def seen_within(self, now: float, window_s: float) -> bool:
        return self.last_seen is not None and now - self.last_seen <= window_s


@dataclass
class _Counters:
    greetings: int = 0
    chatter: int = 0
    skipped_busy: int = 0
    face_follow_starts: int = 0
    face_follow_failures: int = 0
    recent: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=RECENT_EVENTS))


class Autonomy:
    def __init__(
        self,
        gateway: Any,
        config: AutonomyConfig,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        post_hook: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        recently_heard: Callable[[float], bool] | None = None,
    ) -> None:
        self._gateway = gateway
        self._config = config
        self._now = monotonic
        self._rng = rng or random.Random()
        self._post_hook = post_hook or self._default_post_hook
        self._recently_heard = recently_heard or _voice_recently_heard
        self._presence = _Presence()
        self._counters = _Counters()
        self._active = False
        self._task: asyncio.Task[None] | None = None
        self._speech_tasks: set[asyncio.Task[None]] = set()
        self._stop_event = asyncio.Event()
        self._last_talk_at: float | None = None
        self._last_greet_at: float | None = None
        self._next_chatter_at: float | None = None
        self._started_face_follow = False
        self._face_follow_session: str | None = None
        self._face_follow_retry_at = 0.0
        self._face_follow_backoff_s = FACE_FOLLOW_RETRY_MIN_S
        self._face_follow_error: str | None = None
        self._last_error: str | None = None
        self._started_wall: float | None = None

    # --- lifecycle --------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._active

    async def start(self) -> dict[str, Any]:
        if self._active:
            return self.status()
        self._active = True
        self._started_wall = time.time()
        self._stop_event.clear()
        self._schedule_chatter(self._now())
        self._task = asyncio.create_task(self._run(), name="stackchan-autonomy")
        logger.info(
            "autonomy started (face_follow=%s, speech=%s)",
            self._face_follow_wanted(),
            self._config.resolved_speech(),
        )
        return self.status()

    async def stop(self) -> dict[str, Any]:
        if not self._active:
            return self.status()
        self._stop_event.set()
        tasks = [t for t in (self._task, *self._speech_tasks) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._speech_tasks.clear()
        if self._started_face_follow:
            try:
                await self._face_follow().stop()
            except Exception as exc:  # best effort
                logger.debug("autonomy face follow stop failed: %s", exc)
            self._started_face_follow = False
        self._active = False
        logger.info("autonomy stopped")
        return self.status()

    def status(self) -> dict[str, Any]:
        now = self._now()
        face_follow = getattr(self._gateway, "face_follow", None)
        return {
            "active": self._active,
            "speech": self._config.resolved_speech(),
            "hook_configured": bool(self._config.hook_url),
            "face_follow": {
                "wanted": self._face_follow_wanted(),
                "phase": getattr(face_follow, "phase", None),
                "started_by_autonomy": self._started_face_follow,
                "starts": self._counters.face_follow_starts,
                "failures": self._counters.face_follow_failures,
                "last_error": self._face_follow_error,
            },
            "presence": {
                "present": self._presence.present,
                "seen_ago_s": None
                if self._presence.last_seen is None
                else round(now - self._presence.last_seen, 1),
                "arrivals": self._presence.arrivals,
            },
            "greetings": self._counters.greetings,
            "chatter": self._counters.chatter,
            "skipped_busy": self._counters.skipped_busy,
            "next_chatter_in_s": None
            if self._next_chatter_at is None or not self._config.chatter_enabled
            else max(0, round(self._next_chatter_at - now)),
            "recent": list(self._counters.recent),
            "last_error": self._last_error,
            "running_since": self._started_wall,
            "config": {
                "greet": self._config.greet,
                "absent_s": self._config.absent_s,
                "greet_cooldown_s": self._config.greet_cooldown_s,
                "chatter_min_s": self._config.chatter_min_s,
                "chatter_max_s": self._config.chatter_max_s,
                "chatter_needs_face": self._config.chatter_needs_face,
                "quiet_after_talk_s": self._config.quiet_after_talk_s,
            },
        }

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("autonomy tick failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=TICK_S)
            except asyncio.TimeoutError:
                pass

    # --- one step ---------------------------------------------------------

    async def tick(self) -> None:
        now = self._now()
        await self._supervise_face_follow(now)
        if self._speaking():
            self._last_talk_at = now
        face_follow = getattr(self._gateway, "face_follow", None)
        visible = bool(getattr(face_follow, "target_visible", False))
        arrived = self._presence.update(visible, now, self._config.absent_s)
        if self._config.resolved_speech() == "off" or not self._device_connected():
            return
        if arrived and self._config.greet:
            if self._last_greet_at is None or now - self._last_greet_at >= self._config.greet_cooldown_s:
                if self._busy(now):
                    self._counters.skipped_busy += 1
                    self._note("face_seen", "skipped_busy")
                else:
                    self._last_greet_at = now
                    self._counters.greetings += 1
                    self._talk("face_seen", now)
                    return
        if self._config.chatter_enabled and self._next_chatter_at is not None and now >= self._next_chatter_at:
            if self._chatter_needs_face() and not self._presence.seen_within(now, self._config.chatter_face_window_s):
                return  # wait for someone; a greeting resets the timer
            if self._busy(now):
                return  # try again once the conversation quiets down
            self._counters.chatter += 1
            self._talk("idle", now)

    def _talk(self, reason: Reason, now: float) -> None:
        self._last_talk_at = now
        self._schedule_chatter(now)
        if self._config.resolved_speech() == "hook":
            payload = {
                "type": "autonomous_speech",
                "reason": reason,
                "prompt": HOOK_PROMPTS[reason],
                "face_visible": self._presence.present,
                "device_id": getattr(getattr(self._gateway.esp32, "connection", None), "device_id", None),
                "at": time.time(),
            }
            self._note(reason, "hook")
            self._spawn(self._post_hook(payload))

    # --- face follow supervision -----------------------------------------

    def _face_follow(self) -> Any:
        return self._gateway.face_follow

    def _face_follow_wanted(self) -> bool:
        if not self._config.face_follow or getattr(self._gateway, "face_follow", None) is None:
            return False
        return bool((os.getenv("STACKCHAN_FACE_FOLLOW_MODEL") or "").strip())

    def _chatter_needs_face(self) -> bool:
        """Require a recent face only when face follow can actually see one."""
        face_follow = getattr(self._gateway, "face_follow", None)
        return self._config.chatter_needs_face and getattr(face_follow, "phase", None) == "running"

    async def _supervise_face_follow(self, now: float) -> None:
        if not self._face_follow_wanted():
            return
        face_follow = self._face_follow()
        phase = face_follow.phase
        connected = self._device_connected()
        session = self._session_id()
        if phase == "running" and self._started_face_follow:
            if not connected or session != self._face_follow_session:
                # The device went away or came back as a new session: the
                # camera stream and head lane belong to the old connection.
                logger.info("autonomy: restarting face follow after device reconnect")
                await face_follow.stop()
                self._face_follow_retry_at = now
            return
        if phase != "stopped" or not connected or now < self._face_follow_retry_at:
            return
        try:
            await face_follow.start()
        except Exception as exc:
            self._counters.face_follow_failures += 1
            self._face_follow_error = str(exc)
            self._face_follow_retry_at = now + self._face_follow_backoff_s
            self._face_follow_backoff_s = min(self._face_follow_backoff_s * 2, FACE_FOLLOW_RETRY_MAX_S)
            logger.warning("autonomy: face follow start failed: %s", exc)
            return
        self._started_face_follow = True
        self._face_follow_session = session
        self._face_follow_backoff_s = FACE_FOLLOW_RETRY_MIN_S
        self._face_follow_error = None
        self._counters.face_follow_starts += 1
        logger.info("autonomy: face follow started")

    # --- helpers ----------------------------------------------------------

    def _busy(self, now: float) -> bool:
        if self._speaking():
            return True
        if self._last_talk_at is not None and now - self._last_talk_at < self._config.quiet_after_talk_s:
            return True
        return self._recently_heard(self._config.quiet_after_talk_s)

    def _schedule_chatter(self, now: float) -> None:
        low, high = self._config.chatter_min_s, self._config.chatter_max_s
        self._next_chatter_at = now + (self._rng.uniform(low, high) if high > low else low)

    def _device_connected(self) -> bool:
        return bool(getattr(self._gateway.esp32, "device_connected", False))

    def _session_id(self) -> str | None:
        connection = getattr(self._gateway.esp32, "connection", None)
        return getattr(connection, "session_id", None) if connection is not None else None

    def _speaking(self) -> bool:
        esp32 = self._gateway.esp32
        for obj in (getattr(esp32, "connection", None), esp32):
            lock = getattr(obj, "tts_lock", None)
            if isinstance(lock, asyncio.Lock) and lock.locked():
                return True
        return False

    def _note(self, reason: str, how: str, text: str | None = None) -> None:
        entry: dict[str, Any] = {"at": time.time(), "reason": reason, "how": how}
        if text:
            entry["text"] = text
        self._counters.recent.append(entry)
        logger.info("autonomy %s (%s)%s", reason, how, f": {text}" if text else "")

    def _spawn(self, coro: Awaitable[Any]) -> None:
        async def run() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("autonomy speech failed: %s", exc)

        task = asyncio.create_task(run())
        self._speech_tasks.add(task)
        task.add_done_callback(self._speech_tasks.discard)

    async def _default_post_hook(self, payload: dict[str, Any]) -> None:
        headers = {"Authorization": f"Bearer {self._config.hook_token}"} if self._config.hook_token else {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.post(self._config.hook_url, json=payload, headers=headers) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"autonomy hook HTTP {resp.status}")


def _voice_recently_heard(within_s: float) -> bool:
    from .voice import relay_active, voice_recently_heard

    # A realtime voice agent holding the microphone relay runs its own
    # conversation; unprompted speech would talk over it.
    return relay_active() or voice_recently_heard(within_s)


_autonomy: Autonomy | None = None
_lock: asyncio.Lock | None = None


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def start_autonomy(gateway: Any, config: AutonomyConfig | None = None) -> dict[str, Any]:
    global _autonomy
    async with _get_lock():
        if _autonomy is not None and _autonomy.active:
            return _autonomy.status()
        _autonomy = Autonomy(gateway, config or AutonomyConfig.from_env())
        return await _autonomy.start()


async def stop_autonomy() -> dict[str, Any]:
    async with _get_lock():
        if _autonomy is None:
            return {"active": False}
        return await _autonomy.stop()


def get_autonomy_status() -> dict[str, Any]:
    if _autonomy is None:
        return {"active": False}
    return _autonomy.status()
