"""Gateway-owned voice mode: always-on wake phrase over any STT engine.

While active, the gateway keeps the device microphone open (like beat mode),
decodes the inbound Opus frames and streams the PCM into a live recognition
session from :func:`stackchan_mcp.stt.open_utterance_stream`. The session
yields finished utterances: engines with native streaming (Soniox) decide
where an utterance ends, batch engines (faster-whisper, OpenAI) are cut on
silence. :class:`~stackchan_mcp.voice.wake.WakeTracker` decides whether the
robot was addressed. A command is POSTed as JSON to ``hook_url`` for whatever
answers it (for example a local agent that asks Claude Code and replies with
``say``).

Design notes:

* The capture slot is re-armed by a watchdog whenever audio stops arriving,
  so speech (``say``), device reconnects and gateway-started-before-device all
  recover on their own.
* Utterances that finish while the gateway is playing TTS are dropped, so the
  robot does not answer itself.
* While speech plays on a PC speaker (and for a short echo tail after), the
  microphone audio is replaced with silence before recognition: a Bluetooth
  speaker is still playing when the device turns its microphone back on, and
  a misheard echo cannot be told from the user by its text.
* The engine is chosen by name (``STACKCHAN_VOICE_STT_ENGINE``); nothing here
  depends on a particular ASR backend. Cloud engines may bill for the whole
  time the stream is open (Soniox does).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import count
from typing import Any

import aiohttp

from ..audio_stream import is_recording, recording_owner, start_recording, stop_recording_if_owner
from ..stt import get_registry, open_utterance_stream
from ..stt.audio_utils import StreamingOpusDecoder
from ..music_duck import DuckConfig, MusicDucker, music_duck_enabled_from_env
from .wake import DEFAULT_WAKE_WORDS, Decision, WakeTracker

logger = logging.getLogger(__name__)

VOICE_MODE_OWNER_PREFIX = "voice_mode"
OPUS_QUEUE_MAX_FRAMES = 200
PCM_QUEUE_MAX_CHUNKS = 400
LISTEN_RESTART_AFTER_S = 2.5
#: Wait at least this long after the robot stopped talking before re-arming
#: listening, so the device can finish playing what it has queued.
SPEECH_END_GRACE_S = 1.0
LISTEN_RESTART_MAX_BACKOFF_S = 8.0
ASR_KEEPALIVE_INTERVAL_S = 5.0
ASR_RECONNECT_MAX_BACKOFF_S = 30.0
RECENT_UTTERANCES = 20
WAKE_LOG_SIZE = 50
DEFAULT_CONVERSATION_S = 20.0
#: A conversation window opens when the robot stops talking within this many
#: seconds of a request (so unprompted chatter long after does not open one).
CONVERSATION_AFTER_COMMAND_S = 90.0
#: None by default: what the robot says, and when, is left to the agent
#: behind the voice hook. ``STACKCHAN_VOICE_ACK_PHRASES`` can add some.
DEFAULT_ACK_PHRASES: tuple[str, ...] = ()


#: How long after the robot spoke its words may come back through the
#: microphone (PC-speaker latency + recogniser end-of-speech wait).
OWN_VOICE_WINDOW_S = 6.0
#: Share of a phrase the robot said that an utterance must cover to count
#: as its echo (recognisers split long echoes at pauses).
OWN_VOICE_MIN_SHARE = 0.4
#: ...or be at least this long: a long reply's echo comes back split into
#: clause-sized pieces, each a small share of the phrase. Short answers
#: ("コウチャ") stay below it.
OWN_VOICE_MIN_CHARS = 7
#: Where speech pauses, so where a recogniser splits an echo into pieces.
#: Punctuation only: names such as "stack chan" contain a space.
_CLAUSE_SPLIT = re.compile(r"[、。，．,.！!？?…]+")


def _speech_key(text: str) -> str:
    """Comparable form of a phrase: no punctuation, spaces or emoji; one kana script."""
    from ..tts.emoji_expression import strip_emoji_for_plain_tts
    from .wake import _to_katakana, normalize

    norm = _to_katakana(normalize(strip_emoji_for_plain_tts(text)))
    return "".join(ch for ch in norm if ch.isalnum())


def _is_own_voice(text: str, wake_words: tuple[str, ...] = ()) -> bool:
    """Did the microphone just hear the robot itself?

    Only when speech also plays on a PC speaker: the robot's own speaker is
    not heard back (its microphone is off while it talks). The utterance
    must be part of something the robot said a moment ago and either a
    large share of it (``OWN_VOICE_MIN_SHARE``) or at least
    ``OWN_VOICE_MIN_CHARS`` long: echoes of long replies come back split
    at pauses. A short answer such as "紅茶" to
    "コーヒーと紅茶どっちがいい？" stays the user's, and so does a bare
    call of the robot's name, which it often says itself (see
    ``_name_echo_tails`` for the rest of such a sentence).
    """
    from ..tts.local_speaker import tts_output
    from ..tts.orchestrator import recent_robot_speech

    if tts_output() == "device":
        return False
    heard = _speech_key(text)
    if not heard or heard in {_speech_key(word) for word in wake_words}:
        return False
    for said in recent_robot_speech(OWN_VOICE_WINDOW_S):
        key = _speech_key(said)
        if key and heard in key and len(heard) >= min(OWN_VOICE_MIN_SHARE * len(key), OWN_VOICE_MIN_CHARS):
            return True
    return False


def _name_echo_tails(text: str) -> list[list[str]]:
    """If the bare call ``text`` is also the robot's own name in what it just
    said, the clauses that followed the name there (comparable form).

    Those clauses may come back as further pieces of the same echo (a
    recogniser splits speech at pauses, i.e. at punctuation); they must not
    become the request that follows the call.
    """
    from ..tts.local_speaker import tts_output
    from ..tts.orchestrator import recent_robot_speech

    if tts_output() == "device":
        return []
    heard = _speech_key(text)
    tails: list[list[str]] = []
    if not heard:
        return tails
    for said in recent_robot_speech(OWN_VOICE_WINDOW_S):
        clauses = [k for k in (_speech_key(c) for c in _CLAUSE_SPLIT.split(said)) if k]
        for i, clause in enumerate(clauses):
            at = clause.find(heard)
            while at >= 0:  # every place the robot said its name
                rest = clause[at + len(heard):]
                tail = ([rest] if rest else []) + clauses[i + 1:]
                if tail:
                    tails.append(tail)
                at = clause.find(heard, at + 1)
    return tails


def _match_clauses(heard: str, clauses: list[str], *, pieces_skipped: bool) -> tuple[int, bool] | None:
    """``(index just past the match, whether clauses were skipped)`` for
    consecutive whole clauses that spell ``heard``, or None.

    A match at the front of ``clauses`` may be short (the next piece of the
    echo). A short match further on counts only when ``pieces_skipped``
    (the echo moved on unseen since the call: an utterance dropped while
    the robot spoke or by the general own-voice check, or an earlier match
    that skipped clauses); otherwise it must be at
    least ``OWN_VOICE_MIN_CHARS`` long, so naming a choice the robot listed
    ("コーヒー、紅茶、どっちがすき？" -> "紅茶") stays the user's. Text alone
    cannot always tell: naming the first choice, or any choice after a
    dropped utterance, is taken for the echo. Pieces a recogniser cuts
    inside a clause (no punctuation) are not matched here.
    """
    for i in range(len(clauses)):
        if i > 0 and not pieces_skipped and len(heard) < OWN_VOICE_MIN_CHARS:
            break
        joined = ""
        for j in range(i, len(clauses)):
            joined += clauses[j]
            if joined == heard:
                return j + 1, i > 0
            if len(joined) >= len(heard):
                break
    return None


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


def _env_int(name: str) -> int | None:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        logger.warning("%s=%r is not an integer; ignoring it", name, raw)
        return None


def _ack_phrases_from_env() -> tuple[str, ...]:
    """``STACKCHAN_VOICE_ACK_PHRASES``: comma-separated; ``off`` disables."""
    raw = os.getenv("STACKCHAN_VOICE_ACK_PHRASES")
    if raw is None or not raw.strip():
        return DEFAULT_ACK_PHRASES
    if raw.strip().lower() in {"off", "none", "0", "false"}:
        return ()
    return tuple(p.strip() for p in raw.split(",") if p.strip())

_owner_counter = count(1)


def is_voice_mode_owner(owner: str | None) -> bool:
    return bool(owner) and str(owner).startswith(VOICE_MODE_OWNER_PREFIX)


def default_voice_engine() -> str:
    """Soniox when its key is configured, otherwise local faster-whisper."""
    if (os.getenv("SONIOX_API_KEY") or os.getenv("STACKCHAN_SONIOX_API_KEY") or "").strip():
        return "soniox"
    return "faster-whisper"


@dataclass
class VoiceModeConfig:
    engine: str = "faster-whisper"
    hook_url: str = ""
    hook_token: str = ""
    language: str = "ja"
    model: str | None = None
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS
    follow_up_s: float = 8.0
    extra_terms: tuple[str, ...] = field(default_factory=tuple)
    #: Keep a streaming engine's connection open all the time. Off by default:
    #: the stream opens only while someone is talking (cloud engines such as
    #: Soniox bill for the time a stream is open).
    always_stream: bool = False
    #: After the robot answers a request, the next utterance within this many
    #: seconds is taken as a request without saying the robot's name again
    #: (0 turns it off).
    conversation_s: float = DEFAULT_CONVERSATION_S
    #: Short phrases played at once when the robot is called, while the reply
    #: is still being made (none by default). Synthesised once at start.
    ack_phrases: tuple[str, ...] = DEFAULT_ACK_PHRASES
    #: How long the recogniser waits for silence before ending an utterance
    #: (engines that support it; None = engine default).
    endpoint_ms: int | None = None
    #: Turn YouTube Music in Pear Desktop down while the robot is being
    #: talked to or is talking (see :mod:`stackchan_mcp.music_duck`). On by
    #: default from the environment; off when the config is built directly.
    music_duck: bool = False

    @classmethod
    def from_env(cls) -> "VoiceModeConfig":
        words = tuple(
            w.strip() for w in os.getenv("STACKCHAN_VOICE_WAKE_WORDS", "").split(",") if w.strip()
        )
        return cls(
            engine=(os.getenv("STACKCHAN_VOICE_STT_ENGINE") or "").strip() or default_voice_engine(),
            hook_url=(os.getenv("STACKCHAN_VOICE_HOOK_URL") or "").strip(),
            hook_token=(
                os.getenv("STACKCHAN_VOICE_HOOK_TOKEN")
                or os.getenv("STACKCHAN_TOKEN")
                or os.getenv("BEARER_TOKEN")
                or ""
            ).strip(),
            language=(os.getenv("STACKCHAN_LISTEN_LANGUAGE") or "ja").strip(),
            model=(os.getenv("STACKCHAN_VOICE_STT_MODEL") or "").strip() or None,
            wake_words=words or DEFAULT_WAKE_WORDS,
            always_stream=os.getenv("STACKCHAN_VOICE_ALWAYS_STREAM", "").strip().lower() in {"1", "on", "true", "yes"},
            conversation_s=_env_float("STACKCHAN_VOICE_CONVERSATION_S", DEFAULT_CONVERSATION_S),
            ack_phrases=_ack_phrases_from_env(),
            endpoint_ms=_env_int("STACKCHAN_VOICE_ENDPOINT_MS"),
            music_duck=music_duck_enabled_from_env(),
        )

    def stream_options(self) -> dict[str, Any]:
        """Uniform STT options for :func:`open_utterance_stream`."""
        opts: dict[str, Any] = {
            "gated": not self.always_stream,
            "language": self.language or None,
            # Bias recognition towards the robot's name.
            "terms": list(dict.fromkeys([*self.wake_words, "Stack Chan", *self.extra_terms])),
        }
        if self.model:
            opts["model"] = self.model
        if self.endpoint_ms:
            opts["max_endpoint_delay_ms"] = self.endpoint_ms
        return opts


class VoiceMode:
    def __init__(self, gateway: Any, config: VoiceModeConfig) -> None:
        if get_registry().get(config.engine) is None:
            available = ", ".join(get_registry().names()) or "none"
            raise ValueError(f"STT engine {config.engine!r} is not available (installed: {available})")
        self._gateway = gateway
        self._config = config
        self._owner = f"{VOICE_MODE_OWNER_PREFIX}-{next(_owner_counter)}"
        self._wake = WakeTracker(config.wake_words, follow_up_s=config.follow_up_s)
        # (frame, heard while the PC speaker was audible)
        self._opus_queue: asyncio.Queue[tuple[bytes, bool]] = asyncio.Queue(maxsize=OPUS_QUEUE_MAX_FRAMES)
        self._pcm_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=PCM_QUEUE_MAX_CHUNKS)
        self._decoder: StreamingOpusDecoder | None = None
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._background: set[asyncio.Task[None]] = set()
        self._active = False
        self._session_id: str | None = None
        self._last_audio_at: float | None = None
        self._last_listen_start_at: float | None = None
        self._was_speaking = False
        self._speech_ended_at: float | None = None
        self._last_command_at: float | None = None
        # Quick acknowledgements ("うん！"), synthesised once at start.
        self._ack_clips: list[tuple[str, bytes]] = []
        self._ack_next = 0
        self._ack_playing = False
        # True once the robot speaks something other than an acknowledgement.
        self._reply_spoken = False
        self._dropped_echo = 0
        # After a call that may have been the robot saying its own name: the
        # words that followed it, and until when they may come back.
        self._echo_tails: list[list[str]] = []
        self._echo_tails_until = 0.0
        self._echo_skipped_since_call = False
        self._restart_backoff_s = 1.0
        # status
        self._capture_state = "stopped"
        self._asr_state = "disconnected"
        self._session: Any = None
        self._frames = 0
        self._utterances = 0
        self._commands = 0
        self._wakes = 0
        self._dropped_while_speaking = 0
        self._muted_frames = 0
        self._last_utterance: str | None = None
        self._last_utterance_at: float | None = None
        self._last_command: str | None = None
        # Recent utterances and what was decided, for tuning wake words.
        self._recent: deque[dict[str, Any]] = deque(maxlen=RECENT_UTTERANCES)
        # Only the utterances that woke the robot, so room chatter cannot push
        # them out; used to find what caused an unexpected reply.
        self._wake_log: deque[dict[str, Any]] = deque(maxlen=WAKE_LOG_SIZE)
        self._last_error: str | None = None
        self._started_wall: float | None = None
        self._ducker: MusicDucker | None = (
            MusicDucker(self._speaking, DuckConfig.from_env()) if config.music_duck else None
        )

    # --- lifecycle --------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._active

    async def start(self) -> dict[str, Any]:
        if self._active:
            return self.status()
        self._decoder = StreamingOpusDecoder()
        self._stop_event.clear()
        self._active = True
        self._started_wall = time.time()
        self._tasks = [
            asyncio.create_task(self._decode_loop(), name="stackchan-voice-decode"),
            asyncio.create_task(self._listen_watchdog_loop(), name="stackchan-voice-watchdog"),
            asyncio.create_task(self._asr_loop(), name="stackchan-voice-asr"),
        ]
        if self._ducker is not None:
            self._tasks.append(
                asyncio.create_task(self._ducker.run(self._stop_event), name="stackchan-voice-music-duck")
            )
        if self._config.ack_phrases and not self._ack_clips:
            self._spawn(self._prepare_ack_clips())
        logger.info("voice mode started (engine=%s, wake=%s)", self._config.engine, ",".join(self._config.wake_words))
        return self.status()

    async def stop(self) -> dict[str, Any]:
        if not self._active:
            return self.status()
        self._stop_event.set()
        for task in [*self._tasks, *self._background]:
            task.cancel()
        for task in [*self._tasks, *self._background]:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        self._background.clear()
        if self._ducker is not None:
            try:
                await asyncio.wait_for(self._ducker.restore(), timeout=5.0)
            except Exception as exc:  # best effort
                logger.debug("voice mode music restore failed: %s", exc)
        stop_recording_if_owner(self._owner)
        try:
            await asyncio.wait_for(self._send_listen_stop(), timeout=3.0)
        except Exception as exc:  # best effort
            logger.debug("voice mode listen.stop failed: %s", exc)
        self._active = False
        self._capture_state = "stopped"
        self._asr_state = "disconnected"
        logger.info("voice mode stopped")
        return self.status()

    def status(self) -> dict[str, Any]:
        now = self._now_or_none()
        return {
            "active": self._active,
            "engine": self._config.engine,
            "capture_state": self._capture_state,
            "asr_state": self._asr_state,
            # Gated sessions: whether the engine stream is open right now, and
            # how many times it was opened (each opening is billed time for
            # cloud engines).
            "stream_open": getattr(self._session, "streaming", None),
            "streams_opened": getattr(self._session, "streams_opened", None),
            "wake_words": list(self._config.wake_words),
            "hook_configured": bool(self._config.hook_url),
            "armed": self._wake.armed_at(now) if now is not None else False,
            "conversation_s": self._config.conversation_s,
            "ack_clips": len(self._ack_clips),
            "frames": self._frames,
            "utterances": self._utterances,
            "wakes": self._wakes,
            "commands": self._commands,
            "dropped_while_speaking": self._dropped_while_speaking,
            "dropped_own_voice": self._dropped_echo,
            # Microphone frames silenced because the PC speaker was audible.
            "muted_frames": self._muted_frames,
            "last_audio_age_ms": int((now - self._last_audio_at) * 1000)
            if now is not None and self._last_audio_at is not None
            else None,
            "last_utterance": self._last_utterance,
            "last_command": self._last_command,
            "recent": list(self._recent),
            "wake_log": list(self._wake_log),
            "last_error": self._last_error,
            "running_since": self._started_wall,
            "music_duck": self._ducker.status() if self._ducker is not None else None,
        }

    def recently_heard(self, within_s: float) -> bool:
        """Whether someone spoke or the robot is waiting for a follow-up.

        Lets other gateway features (autonomous speech) stay quiet while a
        conversation is going on.
        """
        now = self._now_or_none()
        if now is None or not self._active:
            return False
        if self._wake.armed_at(now):
            return True
        return self._last_utterance_at is not None and now - self._last_utterance_at < within_s

    # --- device capture (mirrors beat mode) -------------------------------

    def _device_connected(self) -> bool:
        return bool(getattr(self._gateway.esp32, "device_connected", False))

    async def _arm_listen(self) -> None:
        if not self._device_connected():
            raise RuntimeError("no device connected")
        owner = recording_owner()
        if is_recording() and owner != self._owner:
            raise RuntimeError(f"audio capture is held by {owner}")
        lock = getattr(self._gateway.esp32, "listen_lock", None)
        if lock is None:
            await self._arm_listen_unlocked()
            return
        async with lock:
            await self._arm_listen_unlocked()

    async def _arm_listen_unlocked(self) -> None:
        connection = self._gateway.esp32.connection
        session_id = getattr(connection, "session_id", "") if connection else ""
        if self._session_id is not None and self._session_id != session_id:
            self._decoder = StreamingOpusDecoder()
            self._drain(self._opus_queue)
        start_recording(session_id, owner=self._owner, frame_hook=self._enqueue_opus, buffer_frames=False)
        await self._gateway.esp32.send_listen_state("start", mode="manual", continuous=True)
        self._session_id = session_id
        self._last_listen_start_at = asyncio.get_running_loop().time()
        self._capture_state = "listening"

    async def _send_listen_stop(self) -> None:
        if not self._device_connected():
            return
        lock = getattr(self._gateway.esp32, "listen_lock", None)
        if lock is None:
            await self._send_listen_stop_unlocked()
            return
        async with lock:
            await self._send_listen_stop_unlocked()

    async def _send_listen_stop_unlocked(self) -> None:
        # Another capture (a listen() call) owns the microphone: voice mode
        # was only waiting for it, and stopping the device would cut it off.
        if is_recording() and recording_owner() != self._owner:
            return
        await self._gateway.esp32.send_listen_state("stop")

    def _enqueue_opus(self, frame: bytes) -> None:
        from ..tts.local_speaker import speaker_audible

        self._frames += 1
        # Judged on arrival: the queue may hold frames past the end of playback.
        item = (frame, speaker_audible())
        try:
            self._opus_queue.put_nowait(item)
        except asyncio.QueueFull:
            self._drain_one(self._opus_queue)
            self._opus_queue.put_nowait(item)

    async def _decode_loop(self) -> None:
        while not self._stop_event.is_set():
            frame, muted = await self._opus_queue.get()
            try:
                pcm = self._decoder.decode_frame(frame) if self._decoder else b""
            except Exception as exc:
                self._last_error = f"Opus decode failed: {exc}"
                continue
            if not pcm:
                continue
            if muted:
                # Decoded anyway to keep the decoder's state; equal-length
                # silence keeps the recogniser's timing and lets it end an
                # utterance that was open.
                self._muted_frames += 1
                pcm = bytes(len(pcm))
            self._last_audio_at = asyncio.get_running_loop().time()
            self._restart_backoff_s = 1.0
            try:
                self._pcm_queue.put_nowait(pcm)
            except asyncio.QueueFull:
                # The recognition session is not draining (reconnecting); keep the newest audio.
                self._drain_one(self._pcm_queue)
                self._pcm_queue.put_nowait(pcm)

    def _echo_tail_match(self, text: str, now: float) -> bool | None:
        """Is ``text`` a piece of the robot's own sentence that followed an
        echoed call of its name?

        A piece is one or more whole clauses; pieces may be skipped
        (dropped while the robot spoke, or by another check), so a match
        anywhere in what is left counts and the tail continues after it. A
        word that is only part of a clause (an answer such as "紅茶") is not
        an echo piece.

        Returns None when it is not, else whether clauses were skipped to
        reach it.
        """
        if not self._echo_tails or now > self._echo_tails_until:
            self._echo_tails = []
            return None
        heard = _speech_key(text)
        if not heard:
            return None
        remaining: list[list[str]] = []
        skipped = True
        for tail in self._echo_tails:
            match = _match_clauses(heard, tail, pieces_skipped=self._echo_skipped_since_call)
            if match is not None:
                remaining.append(tail[match[0]:])
                skipped = skipped and match[1]
        if not remaining:
            return None
        self._echo_tails = [t for t in remaining if t]
        return skipped

    def _open_conversation(self, now: float) -> None:
        """The robot just stopped talking: if it was answering a request, let
        the next utterance be a request without the robot's name."""
        reply_spoken, self._reply_spoken = self._reply_spoken, False
        if reply_spoken:  # not when only the acknowledgement ended
            self._echo_tails = []
            if self._ducker is not None:
                self._ducker.reply_done(now)
        if (
            reply_spoken  # not just the quick acknowledgement
            and self._config.conversation_s > 0
            and self._last_command_at is not None
            and now - self._last_command_at < CONVERSATION_AFTER_COMMAND_S
        ):
            self._wake.arm(now, self._config.conversation_s)

    async def _prepare_ack_clips(self) -> None:
        from ..tts.orchestrator import synthesize_pcm

        clips: list[tuple[str, bytes]] = []
        for phrase in self._config.ack_phrases:
            try:
                clips.append((phrase, await synthesize_pcm(phrase)))
            except Exception as exc:  # acknowledgements are optional
                logger.warning("voice mode: could not prepare acknowledgement %r: %s", phrase, exc)
        self._ack_clips = clips
        logger.info("voice mode: %d acknowledgement clip(s) ready", len(clips))

    async def _play_ack(self) -> None:
        """Answer at once ("うん！") while the real reply is being made."""
        if not self._ack_clips or not self._device_connected() or self._speaking():
            return
        phrase, clip = self._ack_clips[self._ack_next % len(self._ack_clips)]
        self._ack_next += 1
        from ..tts.orchestrator import note_robot_speech, send_pcm_audio

        self._ack_playing = True
        try:
            await send_pcm_audio(self._gateway, clip, source_label="voice-ack")
            note_robot_speech(phrase)  # only what was actually played
        except Exception as exc:  # feedback only
            logger.debug("voice mode acknowledgement failed: %s", exc)
        finally:
            self._ack_playing = False

    def _rearm_due(self, now: float) -> bool:
        """Should the watchdog start device listening again at ``now``?"""
        if self._speaking():
            self._was_speaking = True
            if not self._ack_playing:
                self._reply_spoken = True
            return False  # the device is talking; re-arm once it is done
        if self._was_speaking:
            # First check since the robot stopped talking. The clock starts
            # here, not at the last check that saw it talking: the watchdog
            # only looks once a second, so that time is already >= 1 s old.
            self._was_speaking = False
            self._speech_ended_at = now
            self._open_conversation(now)
            return False
        if self._speech_ended_at is not None and now - self._speech_ended_at < SPEECH_END_GRACE_S:
            # The TTS lock is released a moment before the device finishes
            # playing. A listen start in that moment makes the device abort
            # its speech and drop the end of the sentence.
            return False
        refs = [t for t in (self._last_audio_at, self._last_listen_start_at) if t is not None]
        return not refs or now - max(refs) >= LISTEN_RESTART_AFTER_S

    async def _listen_watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep(1.0)
            if not self._rearm_due(asyncio.get_running_loop().time()):
                continue
            try:
                await self._arm_listen()
            except Exception as exc:
                self._capture_state = "waiting_device" if not self._device_connected() else "retrying"
                self._last_error = f"listen.start failed: {exc}"
                await self._sleep(self._restart_backoff_s)
                self._restart_backoff_s = min(self._restart_backoff_s * 2, LISTEN_RESTART_MAX_BACKOFF_S)

    # --- recognition (engine-agnostic) ---------------------------------------

    async def _asr_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            engine = get_registry().get(self._config.engine)
            try:
                if engine is None:
                    raise RuntimeError(f"STT engine {self._config.engine!r} is not available")
                self._asr_state = "connecting"
                session = await open_utterance_stream(engine, **self._config.stream_options())
                self._session = session
                self._asr_state = "streaming"
                backoff = 1.0
                pump = asyncio.create_task(self._pump_audio(session))
                try:
                    async for utterance in session.utterances():
                        await self.handle_utterance(utterance.text)
                finally:
                    pump.cancel()
                    try:
                        await pump
                    except (asyncio.CancelledError, Exception):
                        pass
                    await session.close()
                self._asr_state = "reconnecting"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._asr_state = "error"
                self._last_error = f"{self._config.engine}: {exc}"
                logger.warning("voice mode recognition failed (%s): %s", self._config.engine, exc)
            await self._sleep(backoff)
            backoff = min(backoff * 2, ASR_RECONNECT_MAX_BACKOFF_S)

    async def _pump_audio(self, session: Any) -> None:
        """Move decoded PCM into the session; keep it alive during silence."""
        loop = asyncio.get_running_loop()
        last_keepalive = loop.time()
        try:
            while True:
                try:
                    pcm = await asyncio.wait_for(self._pcm_queue.get(), timeout=1.0)
                    await session.send_audio(pcm)
                except asyncio.TimeoutError:
                    pass
                if loop.time() - last_keepalive >= ASR_KEEPALIVE_INTERVAL_S:
                    await session.keepalive()
                    last_keepalive = loop.time()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A dead connection: end the session so the loop reconnects.
            self._last_error = f"{self._config.engine} send failed: {exc}"
            await session.close()

    # --- utterances -> commands ---------------------------------------------

    async def handle_utterance(self, text: str) -> Decision:
        self._utterances += 1
        self._last_utterance = text
        self._last_utterance_at = asyncio.get_running_loop().time()
        if self._speaking():
            self._dropped_while_speaking += 1
            self._echo_skipped_since_call = True
            logger.debug("voice mode dropped utterance while speaking: %s", text)
            self._recent.append({"at": time.time(), "text": text, "decision": "dropped_while_speaking"})
            return Decision("ignore")
        now = asyncio.get_running_loop().time()
        # The echo-tail check first: it also moves past pieces the general
        # own-voice check would catch, so later short pieces still match.
        tail_match = self._echo_tail_match(text, now)
        own_voice = tail_match is None and _is_own_voice(text, self._config.wake_words)
        if tail_match is not None or own_voice:
            # The microphone heard the robot (e.g. from a PC speaker) after
            # it finished; taken as a request it would answer itself.
            self._dropped_echo += 1
            if own_voice or tail_match:
                # The echo moved on past pieces the tail did not see.
                self._echo_skipped_since_call = True
            logger.info("voice mode ignored its own voice: %s", text)
            self._recent.append({"at": time.time(), "text": text, "decision": "own_voice"})
            return Decision("ignore")
        decision = self._wake.on_utterance(text, now)
        entry = {
            "at": time.time(),
            "text": text,
            "decision": decision.kind,
            "command": decision.text or None,
            "matched": decision.matched,
            "how": decision.how,
        }
        self._recent.append(entry)
        if decision.kind != "ignore":
            self._wake_log.append(entry)
        logger.info("voice mode heard (%s): %s", decision.kind, text)
        if decision.kind == "wake":
            self._echo_tails = _name_echo_tails(text)
            self._echo_skipped_since_call = False
            self._echo_tails_until = now + self._wake.follow_up_s
        else:
            self._echo_tails = []
        if decision.kind == "wake":
            self._wakes += 1
            logger.info("voice mode: called (%s)", text)
            if self._ducker is not None:
                self._ducker.hold(now, self._wake.follow_up_s)
            self._spawn(self._play_ack())
        elif decision.kind == "command":
            self._commands += 1
            self._last_command = decision.text
            self._last_command_at = asyncio.get_running_loop().time()
            logger.info("voice mode command: %s", decision.text)
            if self._ducker is not None:
                self._ducker.hold(now)
            self._spawn(self._play_ack())
            self._spawn(self._dispatch(decision.text, text))
        return decision

    async def _dispatch(self, command: str, utterance: str) -> None:
        body = {
            "type": "voice_command",
            "text": command,
            "utterance": utterance,
            "engine": self._config.engine,
            "device_id": getattr(getattr(self._gateway.esp32, "connection", None), "device_id", None),
            "at": time.time(),
        }
        if _command_listeners:
            # A connected voice agent (the voice relay in commands mode) answers
            # instead of the hook, so the robot does not reply twice.
            for listener in list(_command_listeners):
                try:
                    await listener(body)
                except Exception as exc:
                    self._last_error = f"voice command listener failed: {exc}"
                    logger.warning("voice command listener failed: %s", exc)
            return
        if not self._config.hook_url:
            logger.warning("voice mode command not delivered (STACKCHAN_VOICE_HOOK_URL unset): %s", command)
            return
        headers = {"Authorization": f"Bearer {self._config.hook_token}"} if self._config.hook_token else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(self._config.hook_url, json=body, headers=headers) as resp:
                    if resp.status >= 300:
                        self._last_error = f"voice hook HTTP {resp.status}"
                        logger.warning("voice hook returned HTTP %s", resp.status)
        except Exception as exc:
            self._last_error = f"voice hook failed: {exc}"
            logger.warning("voice hook failed: %s", exc)

    # --- helpers ------------------------------------------------------------

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _speaking(self) -> bool:
        esp32 = self._gateway.esp32
        for obj in (getattr(esp32, "connection", None), esp32):
            lock = getattr(obj, "tts_lock", None)
            if isinstance(lock, asyncio.Lock) and lock.locked():
                return True
        return False

    @staticmethod
    def _drain(queue: asyncio.Queue[Any]) -> None:
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    @staticmethod
    def _drain_one(queue: asyncio.Queue[Any]) -> None:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

    async def _sleep(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    def _now_or_none() -> float | None:
        try:
            return asyncio.get_running_loop().time()
        except RuntimeError:
            return None


_mode: VoiceMode | None = None
_lock: asyncio.Lock | None = None

CommandListener = Callable[[dict[str, Any]], Awaitable[None]]
#: While any listener is registered, commands go to the listeners and not to
#: ``STACKCHAN_VOICE_HOOK_URL``.
_command_listeners: list[CommandListener] = []


def add_command_listener(listener: CommandListener) -> None:
    _command_listeners.append(listener)


def remove_command_listener(listener: CommandListener) -> None:
    if listener in _command_listeners:
        _command_listeners.remove(listener)


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def start_voice_mode(gateway: Any, config: VoiceModeConfig | None = None) -> dict[str, Any]:
    global _mode
    async with _get_lock():
        if _mode is not None and _mode.active:
            return _mode.status()
        _mode = VoiceMode(gateway, config or VoiceModeConfig.from_env())
        return await _mode.start()


async def stop_voice_mode() -> dict[str, Any]:
    async with _get_lock():
        if _mode is None:
            return {"active": False}
        return await _mode.stop()


def voice_recently_heard(within_s: float) -> bool:
    """True while voice mode heard speech within ``within_s`` or awaits a follow-up."""
    return _mode is not None and _mode.recently_heard(within_s)


def get_voice_mode_status() -> dict[str, Any]:
    if _mode is None:
        return {"active": False}
    return _mode.status()
