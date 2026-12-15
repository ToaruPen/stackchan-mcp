"""Live microphone relay for an external voice agent.

A realtime voice agent (for example one that talks to a speech-to-speech
model) needs the robot's microphone as a continuous stream, not finished
utterances. While a client is connected to the gateway's ``/voice/relay``
WebSocket, this module keeps the device microphone open the same way voice
mode does and forwards the audio:

* binary messages: decoded PCM, signed 16-bit little-endian, mono, 16 kHz,
  one message per device frame (60 ms);
* text messages (JSON): ``{"type": "hello", ...}`` once with the audio
  format, then ``{"type": "speaking", "active": bool}`` whenever the robot
  starts or stops talking through the gateway's TTS.

The client answers by calling the gateway's ``say`` tool over MCP as usual.

The device does not listen while it plays speech, so the relay is half
duplex: no audio arrives while the robot talks, and listening is re-armed a
moment after it stops. The ``speaking`` events let the client hold its own
input meanwhile.

Only one client at a time. Voice mode is paused while a client is connected
(both need the single capture slot) and resumed when it leaves.

Commands mode (``/voice/relay?mode=commands``) sends no audio. Voice mode
keeps the microphone and its wake phrase, and every request it hears goes to
the client as ``{"type": "voice_command", "text": ..., "utterance": ...}``
instead of to ``STACKCHAN_VOICE_HOOK_URL``. This suits a room where people
talk all the time: a speech-to-speech model's own turn detection then never
finds the end of a turn, while voice mode only passes on what was said to
the robot. Voice mode is started for the session if it was not running.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from itertools import count
from typing import Any

from ..audio_stream import is_recording, recording_owner, start_recording, stop_recording_if_owner

logger = logging.getLogger(__name__)

RELAY_OWNER_PREFIX = "voice_relay"
SAMPLE_RATE = 16000
CHANNELS = 1
OPUS_QUEUE_MAX_FRAMES = 200
#: Re-arm listening when no audio arrived for this long.
LISTEN_RESTART_AFTER_S = 2.5
#: Wait this long after the robot stopped talking before listening again, so
#: the device can finish playing what it has queued (a listen start during
#: playback makes the device drop the end of the sentence).
SPEECH_END_GRACE_S = 1.0
LISTEN_RESTART_MAX_BACKOFF_S = 8.0
WATCHDOG_INTERVAL_S = 0.25

_owner_counter = count(1)

SendPcm = Callable[[bytes], Awaitable[None]]
SendEvent = Callable[[dict[str, Any]], Awaitable[None]]


class MicRelay:
    """Keeps the device microphone open and hands decoded PCM to ``send_pcm``."""

    def __init__(self, gateway: Any, send_pcm: SendPcm, send_event: SendEvent) -> None:
        self._gateway = gateway
        self._send_pcm = send_pcm
        self._send_event = send_event
        self._owner = f"{RELAY_OWNER_PREFIX}-{next(_owner_counter)}"
        self._opus_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=OPUS_QUEUE_MAX_FRAMES)
        self._decoder: Any = None
        self._session_id: str | None = None
        self._last_audio_at: float | None = None
        self._last_listen_start_at: float | None = None
        self._speaking_reported = False
        self._speech_ended_at: float | None = None
        self._restart_backoff_s = 1.0
        self.frames = 0
        self.last_error: str | None = None

    @property
    def owner(self) -> str:
        return self._owner

    async def run(self) -> None:
        """Relay until cancelled. Releases the capture slot on the way out."""
        from ..stt.audio_utils import StreamingOpusDecoder

        self._decoder = StreamingOpusDecoder()
        await self._send_event(
            {"type": "hello", "sample_rate": SAMPLE_RATE, "channels": CHANNELS, "format": "s16le"}
        )
        tasks = [
            asyncio.create_task(self._decode_loop(), name="stackchan-relay-decode"),
            asyncio.create_task(self._watchdog_loop(), name="stackchan-relay-watchdog"),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._release()

    async def _release(self) -> None:
        stop_recording_if_owner(self._owner)
        if not self._device_connected():
            return
        try:
            await asyncio.wait_for(self._send_listen_state("stop"), timeout=3.0)
        except Exception as exc:  # best effort
            logger.debug("voice relay listen.stop failed: %s", exc)

    # --- capture ------------------------------------------------------------

    def _device_connected(self) -> bool:
        return bool(getattr(self._gateway.esp32, "device_connected", False))

    async def _send_listen_state(self, state: str, **kwargs: Any) -> None:
        lock = getattr(self._gateway.esp32, "listen_lock", None)
        if lock is None:
            await self._gateway.esp32.send_listen_state(state, **kwargs)
            return
        async with lock:
            await self._gateway.esp32.send_listen_state(state, **kwargs)

    async def _arm_listen(self) -> None:
        if not self._device_connected():
            raise RuntimeError("no device connected")
        owner = recording_owner()
        if is_recording() and owner != self._owner:
            raise RuntimeError(f"audio capture is held by {owner}")
        connection = self._gateway.esp32.connection
        session_id = getattr(connection, "session_id", "") if connection else ""
        if self._session_id is not None and self._session_id != session_id:
            # A new device connection: its Opus stream starts fresh.
            from ..stt.audio_utils import StreamingOpusDecoder

            self._decoder = StreamingOpusDecoder()
            _drain(self._opus_queue)
        start_recording(session_id, owner=self._owner, frame_hook=self._enqueue_opus, buffer_frames=False)
        await self._send_listen_state("start", mode="manual", continuous=True)
        self._session_id = session_id
        self._last_listen_start_at = asyncio.get_running_loop().time()

    def _enqueue_opus(self, frame: bytes) -> None:
        self.frames += 1
        try:
            self._opus_queue.put_nowait(frame)
        except asyncio.QueueFull:
            _drain_one(self._opus_queue)
            self._opus_queue.put_nowait(frame)

    async def _decode_loop(self) -> None:
        while True:
            frame = await self._opus_queue.get()
            try:
                pcm = self._decoder.decode_frame(frame) if self._decoder else b""
            except Exception as exc:
                self.last_error = f"Opus decode failed: {exc}"
                continue
            if not pcm:
                continue
            self._last_audio_at = asyncio.get_running_loop().time()
            self._restart_backoff_s = 1.0
            await self._send_pcm(pcm)

    # --- speaking state and re-arming ---------------------------------------

    async def _update_speaking(self, now: float) -> bool:
        """Report speaking changes; return whether listening may be re-armed."""
        speaking = robot_speaking(self._gateway)
        if speaking != self._speaking_reported:
            self._speaking_reported = speaking
            if not speaking:
                self._speech_ended_at = now
            await self._send_event({"type": "speaking", "active": speaking})
        if speaking:
            return False
        if self._speech_ended_at is not None and now - self._speech_ended_at < SPEECH_END_GRACE_S:
            return False
        refs = [t for t in (self._last_audio_at, self._last_listen_start_at) if t is not None]
        return not refs or now - max(refs) >= LISTEN_RESTART_AFTER_S

    async def _watchdog_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_arm_at = 0.0
        while True:
            now = loop.time()
            if await self._update_speaking(now) and now >= next_arm_at:
                try:
                    await self._arm_listen()
                except Exception as exc:
                    self.last_error = f"listen.start failed: {exc}"
                    next_arm_at = now + self._restart_backoff_s
                    self._restart_backoff_s = min(self._restart_backoff_s * 2, LISTEN_RESTART_MAX_BACKOFF_S)
            await asyncio.sleep(WATCHDOG_INTERVAL_S)


def robot_speaking(gateway: Any) -> bool:
    """True while the gateway plays TTS on the robot."""
    esp32 = gateway.esp32
    for obj in (getattr(esp32, "connection", None), esp32):
        lock = getattr(obj, "tts_lock", None)
        if isinstance(lock, asyncio.Lock) and lock.locked():
            return True
    return False


class CommandRelay:
    """Commands mode: forwards voice mode's requests and the speaking state."""

    def __init__(self, gateway: Any, send_event: SendEvent) -> None:
        self._gateway = gateway
        self._send_event = send_event
        self._speaking_reported = False
        self.commands = 0
        self.last_error: str | None = None
        self.frames = 0  # no audio in this mode; kept for the session log line
        self.owner = f"{RELAY_OWNER_PREFIX}-commands-{next(_owner_counter)}"

    async def _on_command(self, body: dict[str, Any]) -> None:
        self.commands += 1
        await self._send_event(
            {"type": "voice_command", "text": body.get("text", ""), "utterance": body.get("utterance", "")}
        )

    async def run(self) -> None:
        from .mode import add_command_listener, remove_command_listener

        await self._send_event({"type": "hello", "mode": "commands"})
        add_command_listener(self._on_command)
        try:
            while True:
                speaking = robot_speaking(self._gateway)
                if speaking != self._speaking_reported:
                    self._speaking_reported = speaking
                    await self._send_event({"type": "speaking", "active": speaking})
                await asyncio.sleep(WATCHDOG_INTERVAL_S)
        finally:
            remove_command_listener(self._on_command)


def _drain(queue: asyncio.Queue[Any]) -> None:
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return


def _drain_one(queue: asyncio.Queue[Any]) -> None:
    try:
        queue.get_nowait()
    except asyncio.QueueEmpty:
        pass


# --- one client at a time, voice mode paused meanwhile ------------------------

_active: MicRelay | CommandRelay | None = None

RELAY_MODES = ("audio", "commands")


def relay_active() -> bool:
    """True while an external voice agent holds the microphone relay."""
    return _active is not None


async def run_relay_session(
    gateway: Any,
    send_pcm: SendPcm,
    send_event: SendEvent,
    closed: Awaitable[Any],
    mode: str = "audio",
) -> bool:
    """Relay the microphone (or, in commands mode, voice mode's requests) until ``closed`` resolves.

    Returns ``False`` without doing anything when another client already
    holds the relay. In audio mode voice mode, if running, is paused for the
    session and started again afterwards; in commands mode it is started if
    it was not running and stopped again afterwards.
    """
    global _active
    if mode not in RELAY_MODES:
        raise ValueError(f"unknown relay mode: {mode}")
    if _active is not None:
        if inspect.iscoroutine(closed):
            closed.close()
        return False
    relay: MicRelay | CommandRelay = (
        CommandRelay(gateway, send_event) if mode == "commands" else MicRelay(gateway, send_pcm, send_event)
    )
    _active = relay
    from .mode import get_voice_mode_status, start_voice_mode, stop_voice_mode

    voice_was_active = bool(get_voice_mode_status().get("active"))
    resume_voice = mode == "audio" and voice_was_active
    stop_voice_after = False
    try:
        if resume_voice:
            await stop_voice_mode()
            logger.info("voice mode paused for the voice relay")
        if mode == "commands" and not voice_was_active:
            await start_voice_mode(gateway)
            stop_voice_after = True
            logger.info("voice mode started for the voice relay (commands mode)")
        logger.info("voice relay connected (%s, %s mode)", relay.owner, mode)
        runner = asyncio.create_task(relay.run(), name="stackchan-voice-relay")
        closed_task = asyncio.ensure_future(closed)
        try:
            await asyncio.wait({runner, closed_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (runner, closed_task):
                task.cancel()
            # asyncio.wait, not gather(return_exceptions=True): if this task
            # is itself being cancelled (the server closing the connection),
            # gather on Python 3.14 can swallow that cancellation.
            await asyncio.wait({runner, closed_task})
        runner_error = None if runner.cancelled() else runner.exception()
        if isinstance(runner_error, Exception):
            logger.warning("voice relay stopped: %s", runner_error)
        if relay.last_error:
            logger.info("voice relay last error: %s", relay.last_error)
        if isinstance(relay, CommandRelay):
            logger.info("voice relay disconnected after %d commands", relay.commands)
        else:
            logger.info("voice relay disconnected after %d frames", relay.frames)
    finally:
        _active = None
        if stop_voice_after:
            try:
                await stop_voice_mode()
            except Exception as exc:
                logger.warning("voice mode could not stop after the voice relay: %s", exc)
        if resume_voice:
            try:
                await start_voice_mode(gateway)
                logger.info("voice mode resumed after the voice relay")
            except Exception as exc:
                logger.warning("voice mode could not resume after the voice relay: %s", exc)
    return True
