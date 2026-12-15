"""Turn YouTube Music (Pear Desktop) down while someone talks to the robot.

Voice mode drives a :class:`MusicDucker`:

* when the robot is called or given a request, the music goes down to
  ``level`` (a volume-slider value) and stays down while the reply is being
  made, up to ``reply_wait_s``;
* it stays down while the robot talks (any speech: replies, ``say``,
  autonomous chatter);
* ``release_s`` after the reply ends, the slider goes back to where it was.

The music is turned down only when it is louder than ``level`` and not
muted. If someone sets the volume (``music_control``) while the music is
down, that level is kept instead of the old one. When Pear Desktop is not
running, ducking quietly does nothing. Ducking never opens Pear Desktop's
allow dialog: it works once a music command has authorized the gateway (the
token is kept across restarts).

Settings:

* ``STACKCHAN_MUSIC_DUCK`` — ``off`` turns ducking off (default on).
* ``STACKCHAN_MUSIC_DUCK_LEVEL`` — slider value while ducked (default 30,
  about a twelfth of full loudness).
* ``STACKCHAN_MUSIC_DUCK_RELEASE_S`` — seconds after the robot stops talking
  before the music comes back (default 1.5).
* ``STACKCHAN_MUSIC_DUCK_REPLY_WAIT_S`` — how long to keep the music down
  after a request while no reply has been spoken (default 20).
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .music import (
    MusicError,
    PearMusicClient,
    add_volume_listener,
    set_duck_state_provider,
    get_music_client,
    remove_volume_listener,
    slider_for_player_volume,
)

logger = logging.getLogger(__name__)

DUCK_ENV = "STACKCHAN_MUSIC_DUCK"
DUCK_LEVEL_ENV = "STACKCHAN_MUSIC_DUCK_LEVEL"
DUCK_RELEASE_ENV = "STACKCHAN_MUSIC_DUCK_RELEASE_S"
DUCK_REPLY_WAIT_ENV = "STACKCHAN_MUSIC_DUCK_REPLY_WAIT_S"
POLL_INTERVAL_S = 0.25


def music_duck_enabled_from_env() -> bool:
    return os.getenv(DUCK_ENV, "").strip().lower() not in {"0", "off", "false", "no"}


def _env_number(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


@dataclass(frozen=True)
class DuckConfig:
    level: int = 30
    release_s: float = 1.5
    reply_wait_s: float = 20.0

    @classmethod
    def from_env(cls) -> "DuckConfig":
        return cls(
            level=max(0, min(100, int(_env_number(DUCK_LEVEL_ENV, cls.level)))),
            release_s=max(0.0, _env_number(DUCK_RELEASE_ENV, cls.release_s)),
            reply_wait_s=max(0.0, _env_number(DUCK_REPLY_WAIT_ENV, cls.reply_wait_s)),
        )


class MusicDucker:
    """Keeps the music down while a hold is open or the robot is talking."""

    def __init__(
        self,
        speaking: Callable[[], bool],
        config: DuckConfig | None = None,
        *,
        client_getter: Callable[[], PearMusicClient] = get_music_client,
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> None:
        self._speaking = speaking
        self._config = config or DuckConfig()
        self._client_getter = client_getter
        self._poll_interval_s = poll_interval_s
        self._hold_until = float("-inf")
        self._ducked = False
        #: Slider value to go back to; None when nothing was turned down.
        self._restore_to: int | None = None
        self.ducks = 0
        self.last_error: str | None = None

    @property
    def ducked(self) -> bool:
        return self._ducked

    # -- events from voice mode -------------------------------------------

    def hold(self, now: float, seconds: float | None = None) -> None:
        """Someone called the robot or asked something: keep the music down."""
        wait = self._config.reply_wait_s if seconds is None else seconds
        self._hold_until = max(self._hold_until, now + wait)

    def reply_done(self, now: float) -> None:
        """The robot finished its reply: bring the music back soon."""
        self._hold_until = now + self._config.release_s

    def forget_restore(self) -> None:
        """Someone set the volume: keep it rather than the pre-duck level."""
        self._restore_to = None

    # -- loop -------------------------------------------------------------

    async def tick(self, now: float) -> None:
        if self._speaking():
            self._hold_until = max(self._hold_until, now + self._config.release_s)
        want_down = now < self._hold_until
        if want_down and not self._ducked:
            await self._duck()
        elif not want_down and self._ducked:
            await self.restore()

    def duck_state(self) -> dict[str, Any] | None:
        """For ``now_playing``: the slider value the music goes back to."""
        if not self._ducked or self._restore_to is None:
            return None
        return {"ducked": True, "restore_slider": self._restore_to}

    async def run(self, stop_event: asyncio.Event) -> None:
        add_volume_listener(self.forget_restore)
        set_duck_state_provider(self.duck_state)
        loop = asyncio.get_running_loop()
        try:
            while not stop_event.is_set():
                await self.tick(loop.time())
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self._poll_interval_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            remove_volume_listener(self.forget_restore)
            set_duck_state_provider(None)

    async def _duck(self) -> None:
        # Marked first so a failure is not retried on every tick of this hold.
        self._ducked = True
        self._restore_to = None
        client = self._client_getter()
        try:
            # Paused music is turned down too: Pear Desktop's isPaused can stay
            # true while a song plays (after replaying from the queue's end).
            state = await client.now_playing(authorize=False)
            current = state.get("player_volume")
            if state.get("muted") or not isinstance(current, (int, float)):
                return
            slider = slider_for_player_volume(current)
            if slider <= self._config.level:
                return
            # Recorded before the call: a volume the user sets meanwhile
            # (forget_restore) clears it, and a duck cancelled mid-call
            # (voice mode stopping) still restores it.
            self._restore_to = slider
            try:
                await client.set_volume(self._config.level, authorize=False)
            except MusicError:
                self._restore_to = None
                raise
            self.ducks += 1
            logger.info("music ducked: slider %d -> %d", slider, self._config.level)
        except MusicError as exc:
            self.last_error = str(exc)
            logger.debug("music duck skipped: %s", exc)

    async def restore(self) -> None:
        """Put the slider back (also when voice mode stops)."""
        self._ducked = False
        target, self._restore_to = self._restore_to, None
        if target is None:
            return
        try:
            await self._client_getter().set_volume(target, authorize=False)
            logger.info("music restored: slider %d", target)
        except MusicError as exc:
            self.last_error = str(exc)
            logger.warning("music volume restore failed: %s", exc)

    def status(self) -> dict[str, Any]:
        return {
            "ducked": self._ducked,
            "restore_to": self._restore_to,
            "level": self._config.level,
            "ducks": self.ducks,
            "last_error": self.last_error,
        }
