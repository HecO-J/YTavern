# -*- coding: utf-8 -*-
"""VTuber 皮套与 2D 立绘统一抽象接口规范，定义前端 60fps 口型直驱、MMD 3D 与 WebGL 生命周期契约。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

from backend.core.paths import resolve_stage_player_exe

PERFORMANCE_INTENTS = ("recall", "invite", "tease", "curious", "amused", "empathy")


@dataclass
class AvatarCapabilities:
    supports_3d: bool = False
    supports_live2d: bool = False
    supports_viseme_weights: bool = False  # {aa, ih, ou, ee, oh}
    supports_mouth_form: bool = False
    supports_gaze: bool = False
    supports_hotkeys: bool = False


@dataclass
class AvatarAdapterDescriptor:
    id: str
    name: str
    kind: str  # "portrait_2d" | "unity_stage" | "vrm_3d" | "live2d_web" | "vtube_studio_ws"
    enabled: bool
    capabilities: AvatarCapabilities
    emotion_mapping: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    config: Dict[str, Any] = field(default_factory=dict)


DEFAULT_EMOTION_TO_AVATAR_MAP: Dict[str, Dict[str, Any]] = {
    "default_warm": {
        "expr": "neutral_warm",
        "gaze_target": "user",
        "blink_suppress": False,
        "motion_cue": "idle_breath",
        "mouth_form": 0.25,
        "arousal": 0.35,
    },
    "soft_gentle": {
        "expr": "gentle_smile",
        "gaze_target": "user",
        "blink_suppress": False,
        "motion_cue": "head_tilt",
        "mouth_form": 0.42,
        "arousal": 0.30,
    },
    "story_calm": {
        "expr": "calm_focus",
        "gaze_target": "thinking_away",
        "blink_suppress": False,
        "motion_cue": "idle_breath",
        "mouth_form": 0.12,
        "arousal": 0.25,
    },
    "bright_smile": {
        "expr": "happy_bright",
        "gaze_target": "user",
        "blink_suppress": True,
        "motion_cue": "nod",
        "mouth_form": 0.82,
        "arousal": 0.72,
    },
    "playful_laugh": {
        "expr": "laugh_eyes",
        "gaze_target": "user",
        "blink_suppress": True,
        "motion_cue": "laugh",
        "mouth_form": 0.95,
        "arousal": 0.90,
    },
    "playful_tease": {
        "expr": "smug_tease",
        "gaze_target": "user",
        "blink_suppress": False,
        "motion_cue": "head_tilt",
        "mouth_form": 0.45,
        "arousal": 0.62,
    },
    "curious_light": {
        "expr": "curious_tilt",
        "gaze_target": "user",
        "blink_suppress": False,
        "motion_cue": "lean_in",
        "mouth_form": 0.22,
        "arousal": 0.58,
    },
    "soft_empathy": {
        "expr": "empathy_soft",
        "gaze_target": "shy_down",
        "blink_suppress": False,
        "motion_cue": "sigh",
        "mouth_form": -0.22,
        "arousal": 0.22,
    },
    "excited_hype": {
        "expr": "excited_sparkle",
        "gaze_target": "user",
        "blink_suppress": True,
        "motion_cue": "nod",
        "mouth_form": 0.90,
        "arousal": 0.92,
    },
    "whisper_soft": {
        "expr": "gentle_smile",
        "gaze_target": "shy_down",
        "blink_suppress": False,
        "motion_cue": "lean_in",
        "mouth_form": 0.28,
        "arousal": 0.24,
    },
    "sad_vulnerable": {
        "expr": "empathy_soft",
        "gaze_target": "shy_down",
        "blink_suppress": False,
        "motion_cue": "sigh",
        "mouth_form": -0.35,
        "arousal": 0.18,
    },
    "angry_pout": {
        "expr": "smug_tease",
        "gaze_target": "user",
        "blink_suppress": False,
        "motion_cue": "head_tilt",
        "mouth_form": -0.15,
        "arousal": 0.78,
    },
}

DEFAULT_AVATAR_SETTINGS: Dict[str, Any] = {
    "camera_preset": "stream_bust",  # "stream_bust" (官方直播胸上近景) | "bust" (半身特写) | "full" (全身舞台)
    "offset_x_pct": 22.0,
    "offset_y_pct": 0.0,
    "zoom_scale": 1.0,
    "fps_limit": 60,  # 30 | 60
    "physics_mode": "lite",  # "full" | "lite" | "off"
    "pause_on_hidden": True,
    "outline_enabled": True,
    "outline_thickness": 0.0012,
    "light_intensity": 1.0,
    "breath_amp": 1.0,
    "sway_amp": 1.0,
    "arm_relax_deg": 16.0,
    "blink_rate": 1.0,
    "look_at_cursor": True,
    "gaze_strength": 1.0,
    "lipsync_gain": 1.15,
    "prosody_nod_amp": 1.0,
    "gag_expr_enabled": True,
    "gag_expr_intensity": 0.85,
}


def normalize_avatar_settings(raw: Any) -> Dict[str, Any]:
    """裁剪并校验 3D 直播参数，确保前后端配置安全可靠。"""
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_AVATAR_SETTINGS)
    cam = str(src.get("camera_preset") or out["camera_preset"]).strip().lower()
    out["camera_preset"] = cam if cam in ("stream_bust", "bust", "full") else "stream_bust"
    phys = str(src.get("physics_mode") or out["physics_mode"]).strip().lower()
    out["physics_mode"] = phys if phys in ("full", "lite", "off") else "lite"
    try:
        fps = int(src.get("fps_limit", out["fps_limit"]))
    except Exception:
        fps = 60
    out["fps_limit"] = 30 if fps <= 30 else 60
    for key in ("pause_on_hidden", "outline_enabled", "look_at_cursor", "gag_expr_enabled"):
        if key in src:
            out[key] = bool(src[key])
    bounds = {
        "offset_x_pct": (-38.0, 38.0),
        "offset_y_pct": (-30.0, 30.0),
        "zoom_scale": (0.65, 1.65),
        "outline_thickness": (0.0004, 0.0045),
        "light_intensity": (0.5, 1.6),
        "breath_amp": (0.0, 2.0),
        "sway_amp": (0.0, 2.0),
        "arm_relax_deg": (0.0, 30.0),
        "blink_rate": (0.0, 2.0),
        "gaze_strength": (0.0, 2.0),
        "lipsync_gain": (0.4, 2.2),
        "prosody_nod_amp": (0.0, 2.0),
        "gag_expr_intensity": (0.0, 1.4),
    }
    for k, (lo, hi) in bounds.items():
        try:
            v = float(src.get(k, out[k]))
            out[k] = round(max(lo, min(hi, v)), 4)
        except Exception:
            pass
    return out


def get_registered_avatar_adapters() -> List[Dict[str, Any]]:
    """返回内置与开放皮套适配器描述符（严格实现 mount/onStateEvent/onAudioTick/dispose）。"""
    from backend.avatar.stage_protocol import UNITY_STAGE_ADAPTER

    player_ready = resolve_stage_player_exe() is not None
    return [
        {
            "id": "portrait_2d",
            "name": "官方立绘差分 + WebAudio 呼吸律动",
            "kind": "portrait_2d",
            "enabled": True,
            "ready": True,
            "capabilities": AvatarCapabilities(supports_mouth_form=False, supports_gaze=False).__dict__,
            "emotion_mapping": DEFAULT_EMOTION_TO_AVATAR_MAP,
        },
        {
            "id": UNITY_STAGE_ADAPTER,
            "name": "3D 舞台（内置 Unity 6）",
            "kind": UNITY_STAGE_ADAPTER,
            "enabled": player_ready,
            "ready": player_ready,
            "capabilities": AvatarCapabilities(
                supports_3d=True,
                supports_viseme_weights=True,
                supports_mouth_form=True,
                supports_gaze=True,
            ).__dict__,
            "emotion_mapping": DEFAULT_EMOTION_TO_AVATAR_MAP,
            "notes": "内置 YousaStage 播放器，原生 VRM/MToon 渲染与透明 QOI 直传，支持双轨衣橱与节能休眠。",
        },
        {
            "id": "vrm_3d",
            "name": "Web 3D VRM 皮套 (@pixiv/three-vrm · 预留接口)",
            "kind": "vrm_3d",
            "enabled": False,
            "ready": False,
            "capabilities": AvatarCapabilities(
                supports_3d=True, supports_viseme_weights=True, supports_gaze=True
            ).__dict__,
            "emotion_mapping": DEFAULT_EMOTION_TO_AVATAR_MAP,
            "notes": "预留标准 VRM 1.0/0.x 插件槽。",
        },
        {
            "id": "live2d_web",
            "name": "动态 2D（内置 P2LRT WebGL）",
            "kind": "live2d_web",
            "enabled": True,
            "ready": True,
            "capabilities": AvatarCapabilities(
                supports_live2d=True, supports_mouth_form=True, supports_gaze=True
            ).__dict__,
            "emotion_mapping": DEFAULT_EMOTION_TO_AVATAR_MAP,
            "notes": "内置 MIT 协议 WebAssembly 动态 2D 播放器，支持 .p2lrt 模型口型、视线、表情与部件开关，同时预留 .moc3 扩展接口。",
        },
        {
            "id": "vtube_studio_ws",
            "name": "VTube Studio 桌面桥接 (WS 127.0.0.1:8001 · 预留接口)",
            "kind": "vtube_studio_ws",
            "enabled": False,
            "ready": False,
            "capabilities": AvatarCapabilities(
                supports_live2d=True, supports_mouth_form=True, supports_hotkeys=True
            ).__dict__,
            "emotion_mapping": DEFAULT_EMOTION_TO_AVATAR_MAP,
            "config": {"ws_url": "ws://127.0.0.1:8001", "heartbeat_hz": 30, "auth_token_key": "vts_auth_token"},
        },
    ]
