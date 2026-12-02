"""Always-on voice mode: wake phrase and commands over Soniox real-time STT."""

from .mode import (
    VoiceMode,
    VoiceModeConfig,
    get_voice_mode_status,
    is_voice_mode_owner,
    start_voice_mode,
    stop_voice_mode,
)
from .wake import DEFAULT_WAKE_WORDS, Decision, WakeTracker, split_wake

__all__ = [
    "DEFAULT_WAKE_WORDS",
    "Decision",
    "VoiceMode",
    "VoiceModeConfig",
    "WakeTracker",
    "get_voice_mode_status",
    "is_voice_mode_owner",
    "split_wake",
    "start_voice_mode",
    "stop_voice_mode",
]
