"""Shared sentence cues and wire payloads. No engine or audio device required."""
from __future__ import annotations

from backend.avatar.cue_extractor import resolve_avatar_cue
from backend.core.events import AvatarStateEvent


def sentence_cue(seg, emotion, profile):
    return resolve_avatar_cue(emotion, seg.display_text or seg.tts_text,
                              f"[expr:{seg.expr}]", extra_profile=profile)


def text_avatar_event(seg, turn_id, epoch, client, profile):
    cue = sentence_cue(seg, seg.emotion, profile)
    flags = {"text_only_cue": True, "mouth_closed": True, "mouth_open": 0.0}
    data = AvatarStateEvent(
        state="idle", emotion=seg.emotion, turn_id=turn_id, seg_idx=seg.seg_idx,
        gaze_target=cue["gaze_target"], motion_cue=cue["motion_cue"],
        blink_suppress=cue["blink_suppress"], mouth_form=0.0,
        extras={**cue["extras"], "expr": cue["expr"], "playback_client": client,
                "text_only": True, **flags},
    ).to_dict()
    return {"type": "avatar_state", "epoch": epoch, "data": {**data, "epoch": epoch, **flags}}


def segment_event(task, emotion, audio_url, duration_ms, cue, synthesis_ms, pause_after_ms, *, chunk_count=None):
    seg = task.seg
    event = ({"type": "segment_ready", "is_reroll": task.is_reroll} if chunk_count is None else
             {"type": "segment_stream_end", "chunk_count": chunk_count})
    return {
        **event, "turn_id": task.turn_id, "branch_id": task.branch_id,
        "message_id": task.message_id, "swipe_id": task.swipe_id,
        "seg_idx": seg.seg_idx, "revision": task.revision,
        "display_text": seg.display_text, "tts_text": seg.tts_text,
        "emotion": emotion, "intent": seg.intent,
        "pause_after_ms": int(seg.pause_after_ms if pause_after_ms is None else pause_after_ms),
        "duration_ms": duration_ms, "synthesis_ms": synthesis_ms, "audio_url": audio_url,
        "avatar_cue": cue or resolve_avatar_cue(emotion, seg.display_text or seg.tts_text),
        "playback_client": task.playback_client,
    }
