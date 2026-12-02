"""Wake-phrase detection on finished transcript utterances.

Voice mode streams the device microphone to a speech-to-text engine and
receives one finished utterance at a time. This module decides, per
utterance, whether the robot was addressed and what the request was:

* "スタックチャン、今日の天気は？" -> a command ("今日の天気は？").
* "スタックチャン" alone -> the robot was called; the next utterance within
  ``follow_up_s`` seconds is taken as the command, without repeating the name.
* Anything else -> ignored (people talking in the room).

Only a name used *as a call* counts. It must open the utterance (optionally
after a filler such as "はい" or "ねえ") or be followed by a pause:
punctuation, a space, or the end of the text. "スタックチャンって知ってる？"
mentions the robot without calling it and is ignored. Recognisers sometimes
get one sound of the name wrong ("スタッフちゃん"); such near misses are
accepted under the same rule.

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

#: Characters that mark a pause right after the name.
_PAUSE_CHARS = set(" \t\r\n　、。,.!！?？…〜~")

#: Fillers said right before ("はい、スタックチャン") or after the name.
_LEADING_FILLERS = ("あのね", "あの", "ねえ", "ねぇ", "はい", "おい", "ちょっと", "えっと", "ほら")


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


def _opening_length(norm: str) -> int:
    """Length of leading punctuation and fillers ("はい、", "ねえ ") in ``norm``."""
    pos = 0
    while True:
        while pos < len(norm) and norm[pos] in _EDGE_PUNCT:
            pos += 1
        for filler in _LEADING_FILLERS:
            if norm.startswith(filler, pos):
                pos += len(filler)
                break
        else:
            return pos


#: Particles that make the name part of a sentence ("スタックチャンって", "…の顔").
_PARTICLES = ("って", "の", "が", "は", "を", "に", "も", "と", "で", "から", "まで", "より", "みたい", "さん", "くん")


def _is_call(norm: str, start: int, end: int) -> bool:
    """Is the name at ``norm[start:end]`` used to call the robot?

    Yes when a pause follows it (punctuation, space, end of text). Also when
    it opens the utterance and is not followed by a particle: recognisers do
    not always write the comma in "スタックチャン今日の天気は".
    """
    if end >= len(norm) or norm[end] in _PAUSE_CHARS:
        return True
    return start <= _opening_length(norm) and not norm.startswith(_PARTICLES, end)


@dataclass(frozen=True)
class WakeMatch:
    """Where the robot's name was found in an utterance."""

    start: int
    end: int
    matched: str
    #: "exact" or "fuzzy" (one sound off).
    how: Literal["exact", "fuzzy"]


def find_wake(text: str, wake_words: Sequence[str] = DEFAULT_WAKE_WORDS) -> WakeMatch | None:
    """Return the last call of the robot's name in ``text`` (see module doc), or None."""
    norm = normalize(text)
    best: WakeMatch | None = None

    def consider(start: int, end: int, how: Literal["exact", "fuzzy"]) -> None:
        nonlocal best
        if _is_call(norm, start, end) and (best is None or end > best.end):
            best = WakeMatch(start, end, norm[start:end], how)

    exact_spans: list[tuple[int, int]] = []
    for word in wake_words:
        for match in _wake_pattern(word).finditer(norm):
            exact_spans.append((match.start(), match.end()))
            consider(match.start(), match.end(), "exact")
    if best is not None:
        return best

    # Near misses: kana names of five or more characters, one character off.
    # A window overlapping a correctly heard name is not a second candidate:
    # "スタックチャンって" must not become "スタックチャンっ" + "て…".
    kata = _to_katakana(norm)  # same length as ``norm``
    for word in wake_words:
        target = _to_katakana(normalize(word)).replace(" ", "")
        if len(target) < 5 or target.isascii():
            continue
        for size in (len(target) - 1, len(target), len(target) + 1):
            for start in range(0, len(kata) - size + 1):
                end = start + size
                if any(start < e and s < end for s, e in exact_spans):
                    continue
                if _edit_distance(kata[start:end], target) <= 1:
                    consider(start, end, "fuzzy")
    return best


def _command_after(norm: str, end: int) -> str:
    command = norm[end:].strip(_EDGE_PUNCT)
    for filler in _LEADING_FILLERS:
        if command.startswith(filler):
            command = command[len(filler):].strip(_EDGE_PUNCT)
            break
    return command


def split_wake(text: str, wake_words: Sequence[str] = DEFAULT_WAKE_WORDS) -> tuple[bool, str]:
    """Return ``(addressed, command)`` for one utterance.

    ``command`` is the text after the name, with punctuation and a leading
    filler word removed. It is empty when the utterance was only the name.
    """
    match = find_wake(text, wake_words)
    if match is None:
        return False, ""
    return True, _command_after(normalize(text), match.end)


@dataclass(frozen=True)
class Decision:
    kind: Literal["ignore", "wake", "command"]
    text: str = ""
    #: The name as heard, and whether it matched exactly or one sound off.
    matched: str | None = None
    how: str | None = None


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

    def arm(self, now: float, seconds: float) -> None:
        """Take the next utterance within ``seconds`` as a request without the name."""
        until = now + seconds
        if self._armed_until is None or until > self._armed_until:
            self._armed_until = until

    def on_utterance(self, text: str, now: float) -> Decision:
        text = text.strip()
        if not text:
            return Decision("ignore")
        match = find_wake(text, self.wake_words)
        if match is not None:
            command = _command_after(normalize(text), match.end)
            if len(command) >= self.min_command_chars:
                self._armed_until = None
                return Decision("command", command, match.matched, match.how)
            self._armed_until = now + self.follow_up_s
            return Decision("wake", "", match.matched, match.how)
        if self.armed_at(now):
            self._armed_until = None
            follow_up = normalize(text).strip(_EDGE_PUNCT)
            if len(follow_up) >= self.min_command_chars:
                return Decision("command", follow_up, None, "follow_up")
            return Decision("ignore")
        self._armed_until = None
        return Decision("ignore")
