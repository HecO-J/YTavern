"""Frame timing, pose defaults and audio analysis shared by the Unity stage."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from backend.avatar.warudo_performance import speech_prosody

LOGGER = logging.getLogger(__name__)
FPS = 30
PRESENCE_TIMEOUT = 6.5
PLAYBACK_TIMEOUT = 1.25
POSE_BONES = (
    "Head",
    "Neck",
    "Spine",
    "Chest",
    "LeftEye",
    "RightEye",
    "LeftShoulder",
    "RightShoulder",
)
REST_ANGLES = ((0.0, 0.0, 0.0),) * 8
CLOSED_FACE = (0.0,) * 17


@dataclass
class Viewer:
    state: str
    surface: str
    reduced: bool
    seen: float
    typing: bool = False


def _audio_name(url):
    if not isinstance(url, str) or len(url) > 1024:
        return None
    try:
        parts = urlsplit(url)
        if parts.netloc or parts.scheme or not parts.path.startswith("/api/audio/"):
            return None
        name = unquote(parts.path[len("/api/audio/"):], errors="strict")
    except ValueError:
        return None
    if not name.lower().endswith(".wav") or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name):
        return None
    return name


def _prepare(directory: Path, name: str):
    try:
        wav = (directory / name).resolve(strict=True)
        if wav.parent != directory or not wav.is_file():
            return None
        from backend.avatar.warudo_curves import speech_rows

        rows, duration = speech_rows(wav, FPS)
        return rows, duration, speech_prosody(wav)
    except Exception as error:
        # A removed cache entry or an unsupported WAV still has an actual browser audio envelope.
        LOGGER.debug("Stage WAV analysis unavailable (%s)", type(error).__name__)
        return None
