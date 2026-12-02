"""Wake-phrase decisions for voice mode."""

from __future__ import annotations

import pytest

from stackchan_mcp.voice.wake import WakeTracker, split_wake


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("スタックチャン、今日の天気は？", "今日の天気は"),
        ("ねえスタックチャン 電気をつけて", "電気をつけて"),
        ("はい、Stack Chan。マイクのテストです。", "マイクのテストです"),
        ("ｽﾀｯｸﾁｬﾝ、こんにちは", "こんにちは"),
        ("stack-chan what time is it", "what time is it"),
        ("スタックちゃん、ねえ、歌って", "歌って"),
    ],
)
def test_split_wake_extracts_command_after_name(text: str, command: str) -> None:
    addressed, got = split_wake(text)
    assert addressed is True
    assert got == command


@pytest.mark.parametrize(
    ("text", "command"),
    [
        # Real faster-whisper large-v3 output for "はい、スタックチャン。マイクのテストです".
        ("はいスタッフちゃんマイクのテストです", "マイクのテストです"),
        ("スタッチャン、電気消して", "電気消して"),
        ("すたっくちゃん おはよう", "おはよう"),
    ],
)
def test_split_wake_accepts_one_sound_misheard(text: str, command: str) -> None:
    assert split_wake(text) == (True, command)


@pytest.mark.parametrize(
    "text",
    ["スタッフさんに聞いてみて", "スタンプちゃんかわいい", "タックスの話をしよう", "今日はスタジオに行く"],
)
def test_split_wake_rejects_similar_but_different_words(text: str) -> None:
    assert split_wake(text) == (False, "")


def test_split_wake_uses_last_occurrence() -> None:
    assert split_wake("スタックチャンって知ってる？スタックチャン、踊って") == (True, "踊って")


def test_split_wake_name_only_and_unrelated() -> None:
    assert split_wake("スタックチャン！") == (True, "")
    assert split_wake("今日は晴れだね") == (False, "")


def test_tracker_command_in_same_utterance() -> None:
    tracker = WakeTracker()
    decision = tracker.on_utterance("スタックチャン、時間を教えて", now=0.0)
    assert decision.kind == "command"
    assert decision.text == "時間を教えて"
    assert not tracker.armed


def test_tracker_name_then_follow_up_within_window() -> None:
    tracker = WakeTracker(follow_up_s=8.0)
    assert tracker.on_utterance("スタックチャン", now=10.0).kind == "wake"
    decision = tracker.on_utterance("音楽をかけて。", now=14.0)
    assert decision.kind == "command"
    assert decision.text == "音楽をかけて"
    # The window is consumed by the follow-up.
    assert tracker.on_utterance("もう一回", now=15.0).kind == "ignore"


def test_tracker_follow_up_after_window_is_ignored() -> None:
    tracker = WakeTracker(follow_up_s=8.0)
    tracker.on_utterance("スタックチャン", now=0.0)
    assert tracker.on_utterance("音楽をかけて", now=9.0).kind == "ignore"
    assert not tracker.armed


def test_tracker_ignores_room_conversation() -> None:
    tracker = WakeTracker()
    assert tracker.on_utterance("今日のご飯なに？", now=0.0).kind == "ignore"
    assert tracker.on_utterance("", now=1.0).kind == "ignore"


def test_tracker_custom_wake_words() -> None:
    tracker = WakeTracker(["ロボくん"])
    assert tracker.on_utterance("ロボくん、こんにちは", now=0.0).text == "こんにちは"
    assert tracker.on_utterance("スタックチャン、こんにちは", now=1.0).kind == "ignore"


# --- only a name used as a call counts ---------------------------------------

from stackchan_mcp.voice.wake import find_wake  # noqa: E402


@pytest.mark.parametrize(
    "text",
    [
        "スタックチャンって知ってる？",
        "昨日スタックチャンが動いてさ",
        "スタックちゃんの顔かわいいよね",
        "うちのスタッフちゃんが来たときに",  # near miss inside a sentence
        "それでスタッフちゃんに頼んだ",
    ],
)
def test_mentions_without_a_pause_do_not_wake(text: str) -> None:
    assert find_wake(text) is None
    assert split_wake(text) == (False, "")


@pytest.mark.parametrize(
    ("text", "how"),
    [
        ("スタックチャン、こんにちは", "exact"),
        ("はい、スタックチャン。マイクのテストです", "exact"),
        ("ねえスタックちゃん 電気つけて", "exact"),
        ("今日もありがとう、スタックチャン", "exact"),  # name at the end
        ("はいスタッフちゃんマイクのテストです", "fuzzy"),  # opens the utterance
        ("スタッチャン、電気消して", "fuzzy"),
    ],
)
def test_calls_wake_and_report_how(text: str, how: str) -> None:
    match = find_wake(text)
    assert match is not None and match.how == how


def test_tracker_decision_carries_match_details() -> None:
    decision = WakeTracker().on_utterance("スタッチャン、電気消して", now=0.0)
    assert (decision.kind, decision.text, decision.how) == ("command", "電気消して", "fuzzy")
    assert decision.matched == "スタッチャン"
