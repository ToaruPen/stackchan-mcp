"""Voice mode: utterance handling, engine selection and configuration."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from stackchan_mcp.stt import get_registry
from stackchan_mcp.voice import mode as voice_mode
from stackchan_mcp.voice.mode import VoiceMode, VoiceModeConfig, default_voice_engine


class FakeESP32:
    def __init__(self) -> None:
        self.device_connected = True
        self.connection = type("Conn", (), {"session_id": "s1", "device_id": "dev-1", "tts_lock": asyncio.Lock()})()
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], None]:
        self.tool_calls.append((name, args))
        return {}, None


class FakeGateway:
    def __init__(self) -> None:
        self.esp32 = FakeESP32()


def make_mode(monkeypatch: pytest.MonkeyPatch) -> tuple[VoiceMode, list[str]]:
    sent: list[str] = []

    async def fake_dispatch(self: VoiceMode, command: str, utterance: str) -> None:
        sent.append(command)

    monkeypatch.setattr(VoiceMode, "_dispatch", fake_dispatch)
    engine = next(iter(get_registry().names()))
    return VoiceMode(FakeGateway(), VoiceModeConfig(engine=engine, hook_url="http://hook")), sent


@pytest.mark.asyncio
async def test_command_is_dispatched_without_a_reaction_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    decision = await mode.handle_utterance("スタックチャン、今日の予定は？")
    await asyncio.sleep(0)
    assert decision.kind == "command"
    assert sent == ["今日の予定は"]
    # The face, words and moves are the agent's to choose.
    assert mode._gateway.esp32.tool_calls == []
    assert mode.status()["commands"] == 1


@pytest.mark.asyncio
async def test_utterances_while_speaking_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    async with lock:
        decision = await mode.handle_utterance("スタックチャン、こんにちは")
    await asyncio.sleep(0)
    assert decision.kind == "ignore"
    assert sent == []
    assert mode.status()["dropped_while_speaking"] == 1


@pytest.mark.asyncio
async def test_name_only_then_follow_up(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    mode._active = True
    assert (await mode.handle_utterance("スタックチャン")).kind == "wake"
    assert (await mode.handle_utterance("歌って")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["歌って"]
    assert mode._gateway.esp32.tool_calls == []


@pytest.mark.asyncio
async def test_stop_leaves_another_capture_running(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp import audio_stream

    mode, _ = make_mode(monkeypatch)
    states: list[str] = []

    async def send_listen_state(state: str, **_: Any) -> None:
        states.append(state)

    mode._gateway.esp32.send_listen_state = send_listen_state
    mode._active = True
    audio_stream.start_recording("s1", owner="listen-tool")
    try:
        await mode.stop()
        assert states == []  # the listen() capture keeps the microphone
        assert audio_stream.recording_owner() == "listen-tool"
    finally:
        audio_stream.stop_recording_if_owner("listen-tool")
    mode._active = True
    await mode.stop()
    assert states == ["stop"]  # nobody else recording: the device stops


def test_unknown_engine_is_rejected() -> None:
    with pytest.raises(ValueError, match="not available"):
        VoiceMode(FakeGateway(), VoiceModeConfig(engine="no-such-engine"))


def test_default_engine_follows_soniox_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SONIOX_API_KEY", raising=False)
    monkeypatch.delenv("STACKCHAN_SONIOX_API_KEY", raising=False)
    assert default_voice_engine() == "faster-whisper"
    monkeypatch.setenv("SONIOX_API_KEY", "k")
    assert default_voice_engine() == "soniox"


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKCHAN_VOICE_STT_ENGINE", "openai-whisper")
    monkeypatch.setenv("STACKCHAN_VOICE_WAKE_WORDS", "ロボくん, スタックチャン")
    monkeypatch.setenv("STACKCHAN_VOICE_HOOK_URL", "http://127.0.0.1:7872/voice")
    monkeypatch.setenv("STACKCHAN_TOKEN", "tok")
    monkeypatch.delenv("STACKCHAN_VOICE_HOOK_TOKEN", raising=False)
    cfg = VoiceModeConfig.from_env()
    assert cfg.engine == "openai-whisper"
    assert cfg.wake_words == ("ロボくん", "スタックチャン")
    assert cfg.hook_url == "http://127.0.0.1:7872/voice"
    assert cfg.hook_token == "tok"
    opts = cfg.stream_options()
    assert opts["gated"] is True
    assert opts["language"] == "ja"
    assert "ロボくん" in opts["terms"] and "Stack Chan" in opts["terms"]


@pytest.mark.asyncio
async def test_module_api_without_mode() -> None:
    voice_mode._mode = None
    assert voice_mode.get_voice_mode_status() == {"active": False}
    assert await voice_mode.stop_voice_mode() == {"active": False}


@pytest.mark.asyncio
async def test_wake_log_keeps_wakes_past_room_chatter(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, _ = make_mode(monkeypatch)
    await mode.handle_utterance("スタックチャン、こんにちは")
    for i in range(30):
        await mode.handle_utterance(f"関係ない会話 {i}")
    status = mode.status()
    assert len(status["recent"]) == 20  # chatter pushed the call out of "recent"
    assert [e["text"] for e in status["wake_log"]] == ["スタックチャン、こんにちは"]
    assert status["wake_log"][0]["how"] == "exact"


@pytest.mark.asyncio
async def test_recently_heard_tracks_utterances_and_follow_up(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, _ = make_mode(monkeypatch)
    mode._active = True
    assert mode.recently_heard(30.0) is False
    await mode.handle_utterance("えーと")
    assert mode.recently_heard(30.0) is True
    assert mode.recently_heard(0.0) is False
    await mode.handle_utterance("スタックチャン")
    assert mode.recently_heard(0.0) is True  # waiting for the follow-up


@pytest.mark.asyncio
async def test_rearm_waits_until_speech_has_finished_playing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No listen start while the robot talks, nor right after: it would cut the reply short."""
    mode, _ = make_mode(monkeypatch)
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    mode._last_audio_at = 0.0  # mic quiet for a long time: re-arm is otherwise due
    # Watchdog ticks one second apart, as in the real loop.
    async with lock:
        assert mode._rearm_due(10.0) is False
    assert mode._rearm_due(11.0) is False  # first tick after speech: device may still be playing
    assert mode._rearm_due(11.0 + voice_mode.SPEECH_END_GRACE_S) is True


def test_rearm_waits_for_recent_audio_or_listen_start(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, _ = make_mode(monkeypatch)
    assert mode._rearm_due(0.0) is True  # never armed
    mode._last_audio_at = 5.0
    assert mode._rearm_due(6.0) is False
    assert mode._rearm_due(5.0 + voice_mode.LISTEN_RESTART_AFTER_S) is True


# --- seamless conversation ----------------------------------------------------


@pytest.mark.asyncio
async def test_reply_opens_a_conversation_without_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    await mode.handle_utterance("スタックチャン、今日の天気は？")
    now = asyncio.get_running_loop().time()
    async with lock:  # the robot answers
        assert mode._rearm_due(now) is False
    mode._rearm_due(now + 1)  # first check after the answer: opens the window
    decision = await mode.handle_utterance("明日はどう？")
    await asyncio.sleep(0)
    assert (decision.kind, decision.how) == ("command", "follow_up")
    assert sent == ["今日の天気は", "明日はどう"]


@pytest.mark.asyncio
async def test_unprompted_speech_does_not_open_a_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    now = asyncio.get_running_loop().time()
    async with lock:  # e.g. autonomous chatter, no request before it
        mode._rearm_due(now)
    mode._rearm_due(now + 1)
    assert (await mode.handle_utterance("今日のご飯なに？")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_conversation_window_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, _ = make_mode(monkeypatch)
    mode._config.conversation_s = 0
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    await mode.handle_utterance("スタックチャン、こんにちは")
    now = asyncio.get_running_loop().time()
    async with lock:
        mode._rearm_due(now)
    mode._rearm_due(now + 1)
    assert (await mode.handle_utterance("元気？")).kind == "ignore"


@pytest.mark.asyncio
async def test_call_plays_a_cached_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    import stackchan_mcp.tts.orchestrator as orchestrator

    mode, _ = make_mode(monkeypatch)
    played: list[tuple[bytes, str]] = []

    async def fake_send(gateway: Any, pcm: bytes, **kw: Any) -> dict[str, Any]:
        played.append((pcm, kw.get("source_label", "")))
        return {}

    monkeypatch.setattr(orchestrator, "send_pcm_audio", fake_send)
    mode._ack_clips = [("うん！", b"un"), ("えっとね", b"etto")]
    await mode.handle_utterance("スタックチャン、歌って")
    await mode.handle_utterance("スタックチャン")
    for _ in range(3):
        await asyncio.sleep(0)
    assert played == [(b"un", "voice-ack"), (b"etto", "voice-ack")]


@pytest.mark.asyncio
async def test_acknowledgement_clips_are_synthesised_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import stackchan_mcp.tts.orchestrator as orchestrator

    mode, _ = make_mode(monkeypatch)
    mode._config.ack_phrases = ("うん！", "えっとね")
    texts: list[str] = []

    async def fake_synth(text: str, **kw: Any) -> bytes:
        texts.append(text)
        return text.encode()

    monkeypatch.setattr(orchestrator, "synthesize_pcm", fake_synth)
    await mode._prepare_ack_clips()
    assert texts == ["うん！", "えっとね"]
    assert mode.status()["ack_clips"] == 2


def test_conversation_ack_and_endpoint_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKCHAN_VOICE_CONVERSATION_S", "15")
    monkeypatch.setenv("STACKCHAN_VOICE_ACK_PHRASES", "うん！, まかせて")
    monkeypatch.setenv("STACKCHAN_VOICE_ENDPOINT_MS", "600")
    config = VoiceModeConfig.from_env()
    assert config.conversation_s == 15
    assert config.ack_phrases == ("うん！", "まかせて")
    assert config.stream_options()["max_endpoint_delay_ms"] == 600
    monkeypatch.setenv("STACKCHAN_VOICE_ACK_PHRASES", "off")
    monkeypatch.delenv("STACKCHAN_VOICE_ENDPOINT_MS")
    config = VoiceModeConfig.from_env()
    assert config.ack_phrases == ()
    monkeypatch.delenv("STACKCHAN_VOICE_ACK_PHRASES")
    assert VoiceModeConfig.from_env().ack_phrases == ()  # none unless asked for
    assert "max_endpoint_delay_ms" not in config.stream_options()


@pytest.fixture(autouse=True)
def _clear_robot_speech():
    from stackchan_mcp.tts import orchestrator

    orchestrator._robot_speech.clear()
    yield
    orchestrator._robot_speech.clear()


@pytest.mark.asyncio
async def test_own_voice_heard_after_speaking_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")  # the robot is heard from a PC speaker
    mode, sent = make_mode(monkeypatch)
    mode._wake.arm(asyncio.get_running_loop().time(), 20)  # in a conversation
    note_robot_speech("うん！")
    note_robot_speech("😊 スタックちゃん、ホットケーキがすきます。")
    assert (await mode.handle_utterance("うん。")).kind == "ignore"
    assert (await mode.handle_utterance("ホットケーキがすきます")).kind == "ignore"
    assert mode.status()["dropped_own_voice"] == 2
    assert (await mode.handle_utterance("明日は晴れる？")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["明日は晴れる"]


@pytest.mark.asyncio
async def test_acknowledgement_alone_does_not_open_a_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    mode, sent = make_mode(monkeypatch)
    lock: asyncio.Lock = mode._gateway.esp32.connection.tts_lock
    await mode.handle_utterance("スタックチャン、歌って")
    now = asyncio.get_running_loop().time()
    mode._ack_playing = True
    async with lock:  # only the quick "うん！" so far
        mode._rearm_due(now)
    mode._ack_playing = False
    mode._rearm_due(now + 1)
    assert (await mode.handle_utterance("ねえねえ")).kind == "ignore"


@pytest.mark.asyncio
async def test_short_answer_inside_the_robots_question_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    mode._wake.arm(asyncio.get_running_loop().time(), 20)
    note_robot_speech("🤔 スタックちゃん、コーヒーとこうちゃ、どっちがいい？")
    assert (await mode.handle_utterance("こうちゃ")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["こうちゃ"]


@pytest.mark.asyncio
async def test_own_voice_check_is_off_without_a_pc_speaker(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.delenv("STACKCHAN_TTS_OUTPUT", raising=False)
    mode, sent = make_mode(monkeypatch)
    mode._wake.arm(asyncio.get_running_loop().time(), 20)
    note_robot_speech("うん！")
    assert (await mode.handle_utterance("うん。")).kind == "command"


@pytest.mark.asyncio
async def test_acknowledgement_records_the_phrase_it_played(monkeypatch: pytest.MonkeyPatch) -> None:
    import stackchan_mcp.tts.orchestrator as orchestrator

    mode, _ = make_mode(monkeypatch)
    mode._config.ack_phrases = ("うん！", "えっとね")

    async def synth(text: str, **kw: Any) -> bytes:
        if text == "うん！":
            raise RuntimeError("engine hiccup")
        return text.encode()

    async def fake_send(gateway: Any, pcm: bytes, **kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(orchestrator, "synthesize_pcm", synth)
    monkeypatch.setattr(orchestrator, "send_pcm_audio", fake_send)
    await mode._prepare_ack_clips()
    await mode._play_ack()
    assert orchestrator.recent_robot_speech(5) == ["えっとね"]


@pytest.mark.asyncio
async def test_clause_of_a_long_reply_echo_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recognisers split a long echo at pauses; each clause is still the robot's voice."""
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    mode._wake.arm(asyncio.get_running_loop().time(), 20)
    note_robot_speech(
        "😊 スタックちゃん、きょうはこうえんにいって、ブランコにのって、ハトにパンをあげたます。"
    )
    assert (await mode.handle_utterance("ブランコにのって")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_bare_call_right_after_a_reply_naming_the_robot_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The robot says its own name; the user's bare call is still a call."""
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, _ = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、こんにちは！きょうはいいてんきだね")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"


@pytest.mark.asyncio
async def test_echoed_name_does_not_turn_the_sentence_tail_into_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """The robot's own "スタックちゃん、こんにちは" heard back in pieces is not a call plus request."""
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、こんにちは！")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    assert (await mode.handle_utterance("こんにちは")).kind == "ignore"
    # A real request after the call still goes through.
    assert (await mode.handle_utterance("今日の天気は？")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["今日の天気は"]


@pytest.mark.asyncio
async def test_short_answer_after_an_echoed_name_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only words right after the robot's own name count as its echo, not any part of its question."""
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃんはコーヒーとこうちゃ、どっちがいい？")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    assert (await mode.handle_utterance("こうちゃ")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["こうちゃ"]


@pytest.mark.asyncio
async def test_echo_tail_check_ends_with_the_follow_up_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, _ = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、こんにちは！")
    await mode.handle_utterance("スタックちゃん")
    later = asyncio.get_running_loop().time() + mode._wake.follow_up_s + 1
    assert mode._echo_tail_match("こんにちは", later) is None
    assert mode._echo_tails == []


@pytest.mark.asyncio
async def test_echo_tail_survives_skipped_pieces_and_the_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long middle piece caught elsewhere, then the ack ending, still leave the tail tracked."""
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、きょうはいいてんきだね、さんぽしよう")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    now = asyncio.get_running_loop().time()
    mode._ack_playing = True
    async with mode._gateway.esp32.connection.tts_lock:  # the "うん！"
        mode._rearm_due(now)
    mode._ack_playing = False
    mode._rearm_due(now + 1)
    assert (await mode.handle_utterance("きょうはいいてんきだね")).kind == "ignore"
    assert (await mode.handle_utterance("さんぽしよう")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_echo_tail_after_a_second_mention_of_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃんはね、スタックちゃん、ねむい")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    assert (await mode.handle_utterance("ねむい")).kind == "ignore"


@pytest.mark.asyncio
async def test_choice_named_after_an_echoed_name_is_the_users(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃんクイズ！コーヒー、こうちゃ、どっちがすき？")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    assert (await mode.handle_utterance("こうちゃ")).kind == "command"
    await asyncio.sleep(0)
    assert sent == ["こうちゃ"]


@pytest.mark.asyncio
async def test_echo_tail_with_a_spaced_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("Stack Chan, it is a very nice day today, go")
    assert (await mode.handle_utterance("stack chan")).kind == "wake"
    assert mode._echo_tails == [["itisaverynicedaytoday", "go"]]
    assert (await mode.handle_utterance("it is a very nice day today")).kind == "ignore"
    assert (await mode.handle_utterance("go")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_short_echo_clause_after_a_piece_dropped_during_the_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、こんにちは、げんき？")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    async with mode._gateway.esp32.connection.tts_lock:  # the "うん！" plays
        assert (await mode.handle_utterance("こんにちは")).kind == "ignore"
    assert (await mode.handle_utterance("げんき")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_tracked_echo_piece_does_not_swallow_a_later_short_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、おはよう、コーヒー、こうちゃ、どっちがすき？")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    assert (await mode.handle_utterance("おはよう")).kind == "ignore"  # the echo, followed
    assert (await mode.handle_utterance("こうちゃ")).kind == "command"  # the user's answer
    await asyncio.sleep(0)
    assert sent == ["こうちゃ"]


@pytest.mark.asyncio
async def test_long_skip_ahead_match_loosens_later_short_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、あさ、きょうはいいてんきだね、げんき？")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    # "あさ" was never heard; this 7+ character clause skips past it.
    assert (await mode.handle_utterance("きょうはいいてんきだね")).kind == "ignore"
    assert (await mode.handle_utterance("げんき")).kind == "ignore"
    assert sent == []


@pytest.mark.asyncio
async def test_own_voice_catch_loosens_later_short_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    from stackchan_mcp.tts.orchestrator import note_robot_speech

    monkeypatch.setenv("STACKCHAN_TTS_OUTPUT", "speaker")
    mode, sent = make_mode(monkeypatch)
    note_robot_speech("スタックちゃん、あさ、げんき？")
    note_robot_speech("きょうはとってもいいてんきだね")
    assert (await mode.handle_utterance("スタックちゃん")).kind == "wake"
    # Caught by the general check (another recent phrase), not the tail.
    assert (await mode.handle_utterance("きょうはとってもいいてんきだね")).kind == "ignore"
    assert mode._echo_skipped_since_call is True
    assert (await mode.handle_utterance("げんき")).kind == "ignore"
    assert sent == []



class _FakeDecoder:
    def decode_frame(self, frame: bytes) -> bytes:
        return b"\x01\x02" * 4  # speech-like, never silence


@pytest.mark.asyncio
async def test_microphone_is_silenced_while_the_pc_speaker_is_audible(monkeypatch: pytest.MonkeyPatch) -> None:
    """The robot's own speech from a Bluetooth speaker never reaches recognition."""
    from stackchan_mcp.tts import local_speaker

    mode, _ = make_mode(monkeypatch)
    mode._decoder = _FakeDecoder()  # type: ignore[assignment]
    audible = True
    monkeypatch.setattr(local_speaker, "speaker_audible", lambda now=None: audible)

    mode._enqueue_opus(b"echo")
    audible = False
    # Queued while audible, decoded after playback ended: still silenced.
    mode._enqueue_opus(b"user")
    task = asyncio.create_task(mode._decode_loop())
    try:
        first = await asyncio.wait_for(mode._pcm_queue.get(), 1)
        second = await asyncio.wait_for(mode._pcm_queue.get(), 1)
    finally:
        task.cancel()
    assert first == bytes(8)
    assert second == b"\x01\x02" * 4
    assert mode.status()["muted_frames"] == 1
