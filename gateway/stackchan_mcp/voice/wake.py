"""Wake-phrase detection on finished transcript utterances.

Voice mode streams the device microphone to a cloud speech-to-text service
and receives one finished utterance at a time. This module decides, per
utterance, whether the robot was addressed and what the request was:

* "スタックチャン、今日の天気は？" -> a command ("今日の天気は？").
* "スタックチャン" alone -> the robot was called; the next utterance within
  ``follow_up_s`` seconds is taken as the command, without repeating the name.
* Anything else -> ignored (people talking in the room).

The logic is pure (no I/O, injectable clock) so it can be tested directly.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Sequence

DEFAULT_WAKE_WORDS: tuple[str, ...] = (
    "スタックチャン",
    "スタックちゃん",
    "すたっくちゃん",
    "stackchan",
    "stack chan",
)

#: Characters stripped from the edges of an extracted command.
_EDGE_PUNCT = " \t\r\n　、。,.!！?？「」『』…・-ー~〜:：;；"

#: Particles / fillers commonly said right after the name ("スタックチャン、ねえ").
_LEADING_FILLERS = ("ねえ", "ねぇ", "あのね", "あの")


def normalize(text: str) -> str:
    """NFKC-normalise (full-width -> half-width, compatibility forms) and casefold."""
    return unicodedata.normalize("NFKC", text).casefold()


def _wake_pattern(word: str) -> re.Pattern[str]:
    # Allow spaces, hyphens and middle dots between the characters, so
    # "Stack-Chan", "stack chan" and "スタック・チャン" all match.
    chars = [re.escape(c) for c in normalize(word) if not c.isspace()]
    return re.compile(r"[\s\-・]*".join(chars))


def _to_katakana(text: str) -> str:
    # Hiragana and katakana are one code point apart (ぁ U+3041 .. ゖ U+3096).
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in text)


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _fuzzy_last_end(norm: str, wake_words: Sequence[str]) -> int:
    """End index of the last near-miss of a kana wake word, or -1.

    Speech recognisers often get one sound of a made-up name wrong
    ("スタッフちゃん", "スタッチャン"). Hiragana and katakana count as the
    same, and one inserted, deleted or substituted character is allowed for
    names of five or more characters.
    """
    kata = _to_katakana(norm)  # same length as ``norm``
    last_end = -1
    for word in wake_words:
        target = _to_katakana(normalize(word)).replace(" ", "")
        if len(target) < 5 or target.isascii():
            continue
        for size in (len(target) - 1, len(target), len(target) + 1):
            for start in range(0, len(kata) - size + 1):
                if _edit_distance(kata[start : start + size], target) <= 1:
                    last_end = max(last_end, start + size)
    return last_end


def split_wake(text: str, wake_words: Sequence[str] = DEFAULT_WAKE_WORDS) -> tuple[bool, str]:
    """Return ``(addressed, command)`` for one utterance.

    ``command`` is the text after the last wake phrase, with punctuation and
    a leading filler word removed. It is empty when the utterance was only
    the name. Exact matches are tried first, then near misses (see
    :func:`_fuzzy_last_end`).
    """
    norm = normalize(text)
    last_end = -1
    for word in wake_words:
        for match in _wake_pattern(word).finditer(norm):
            last_end = max(last_end, match.end())
    if last_end < 0:
        last_end = _fuzzy_last_end(norm, wake_words)
    if last_end < 0:
        return False, ""
    command = norm[last_end:].strip(_EDGE_PUNCT)
    for filler in _LEADING_FILLERS:
        if command.startswith(filler):
            command = command[len(filler):].strip(_EDGE_PUNCT)
            break
    return True, command


@dataclass(frozen=True)
class Decision:
    kind: Literal["ignore", "wake", "command"]
    text: str = ""


class WakeTracker:
    """Turns finished utterances into wake / command / ignore decisions."""

    def __init__(
        self,
        wake_words: Sequence[str] = DEFAULT_WAKE_WORDS,
        *,
        follow_up_s: float = 8.0,
        min_command_chars: int = 2,
    ) -> None:
        self.wake_words = tuple(w for w in wake_words if w.strip()) or DEFAULT_WAKE_WORDS
        self.follow_up_s = follow_up_s
        self.min_command_chars = min_command_chars
        self._armed_until: float | None = None

    @property
    def armed(self) -> bool:
        return self._armed_until is not None

    def armed_at(self, now: float) -> bool:
        return self._armed_until is not None and now <= self._armed_until

    def reset(self) -> None:
        self._armed_until = None

    def on_utterance(self, text: str, now: float) -> Decision:
        text = text.strip()
        if not text:
            return Decision("ignore")
        addressed, command = split_wake(text, self.wake_words)
        if addressed:
            if len(command) >= self.min_command_chars:
                self._armed_until = None
                return Decision("command", command)
            self._armed_until = now + self.follow_up_s
            return Decision("wake")
        if self.armed_at(now):
            self._armed_until = None
            follow_up = normalize(text).strip(_EDGE_PUNCT)
            if len(follow_up) >= self.min_command_chars:
                return Decision("command", follow_up)
            return Decision("ignore")
        self._armed_until = None
        return Decision("ignore")
