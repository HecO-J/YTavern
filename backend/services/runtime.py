# -*- coding: utf-8 -*-
"""后端共享运行时状态容器：聚合仓储、事件总线、世代锁、记忆管理器与双语音引擎。"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from backend.core.character_pack import (CharacterPack, compile_pack_hotwords, list_character_packs, pack_persona,
                                         resolve_active_character_pack, resolve_pack_soundboard_dir,
                                         resolve_pack_stage_outfits_dir)
from backend.core.config_manager import load_user_config
from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.core.logging_setup import get_logger
from backend.core.paths import STAGE_OVERRIDES_FILE, USER_STAGE_DIR, USER_STAGE_OUTFITS_DIR
from backend.memory.manager import MemoryManager
from backend.prompt.living_memory import PromptSnapshots
from backend.prompt.world_info import WorldInfoState
from backend.storage.db import TavernDB
from backend.storage.backup import DatabaseBackups
from backend.services.sleep_scheduler import SleepScheduler
from backend.services.update_activity import PlaybackPresence
from backend.storage.repositories import (
    MemoryRepository,
    MemoryV2Repository,
    MessageRepository,
    PersonaRepository,
    SessionRepository,
)
from backend.voice.base import BaseTTSEngine, EmotionRecipe
from backend.voice.emotion_registry import list_soundboard_clips, load_emotion_recipes
from backend.voice.speech_pipeline import SpeechPipeline

_LOGGER = get_logger("services.runtime")


def public_voice_state(rt: AppRuntime) -> dict:
    """SSE goes to remote listeners too. Never include paths or engine errors."""
    engine = getattr(rt, "tts_engine", None)
    return {
        "engine": getattr(engine, "engine_id", None),
        "ready": rt.tts_ready,
        "loading": getattr(rt, "tts_loading", False),
        "failed": bool(getattr(rt, "tts_error", "")),
        "lora_available": bool(getattr(engine, "lora_available", False)),
        "character": getattr(getattr(rt, "active_pack", None), "id", None),
    }


@dataclass
class AppRuntime:
    db: TavernDB
    broker: SessionEventBroker
    guard: TurnEpochGuard
    memory: MemoryManager
    recipes: Dict[str, EmotionRecipe]
    tts_engine: Optional[BaseTTSEngine] = None
    pipeline: Optional[SpeechPipeline] = None
    asr_engine: Optional[Any] = None
    wi_states: Dict[str, WorldInfoState] = field(default_factory=dict)
    tts_switch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    asr_lock: asyncio.Lock = field(init=False, default_factory=asyncio.Lock)
    # Revokes recordings already in the queue, including a quick off/on cycle.
    asr_epoch: int = field(init=False, default=0)
    asr_enabled: bool = field(init=False, default=True)
    turn_admission: asyncio.Lock = field(init=False, default_factory=asyncio.Lock)
    shutting_down: bool = field(init=False, default=False)
    plugin_manager: Optional[Any] = None
    active_expression_profile: Optional[Any] = None
    active_character_id: str = ""
    active_pack: CharacterPack = field(init=False)
    retiring_pipeline: Optional[SpeechPipeline] = None
    retiring_engine: Optional[BaseTTSEngine] = None
    warming_engine: Optional[BaseTTSEngine] = field(init=False, default=None, repr=False)
    pack_voice_task: Optional[asyncio.Task] = field(init=False, default=None, repr=False)
    tts_loading: bool = False
    tts_ready: bool = False
    tts_error: str = ""
    voice_requested: bool = False
    tts_paused_for_songs: bool = False
    song_runtime_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    on_tts_yield_gpu: Optional[Callable[[bool], None]] = None
    remote_notifications: Optional[Any] = None
    _turn_tasks: set[asyncio.Task] = field(init=False, default_factory=set, repr=False)
    _summary_tasks: set[asyncio.Task] = field(init=False, default_factory=set, repr=False)
    indexing: Optional[asyncio.Task] = field(init=False, default=None, repr=False)
    playback_presence: PlaybackPresence = field(init=False, default_factory=PlaybackPresence, repr=False)

    @property
    def turns_pending(self) -> bool:
        return self.turn_admission.locked() or bool(self._turn_tasks or self._summary_tasks)

    def track_task(self, task: asyncio.Task, *, summary: bool = False) -> None:
        tasks = self._summary_tasks if summary else self._turn_tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def begin_shutdown(self) -> None:
        """Wake requests before the server waits for HTTP streams to finish."""
        if self.shutting_down:
            return
        self.shutting_down = True
        self.guard.abort_all(keep_generated=True)
        self.broker.broadcast({"type": "server_shutdown"})
        if self.remote_notifications is not None:
            self.remote_notifications.disconnect_all()
        for engine in (self.warming_engine, self.tts_engine, self.retiring_engine, self.asr_engine):
            stop = getattr(engine, "request_stop", None)
            if stop is not None:
                stop()

    async def drain_turns(self) -> None:
        """Close model streams before the retriever, plugin hosts or voice engines go away."""
        self.begin_shutdown()
        # A writer may already have passed its admission check when shutdown began.
        async with self.turn_admission:
            self.guard.abort_all(keep_generated=True)
        for task in self._summary_tasks:
            task.cancel()
        tasks = self._turn_tasks | self._summary_tasks
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def __post_init__(self) -> None:
        self.playback_subscribers = {}
        self.prompt_snapshots = PromptSnapshots()
        self.memory_v2 = MemoryV2Repository(self.db)
        self.legacy_names = {p.legacy_default_user_name for p in list_character_packs() if p.legacy_data_fallback}
        config = load_user_config()
        self.asr_enabled = config.get("voice_settings", {}).get("asr_enabled", True)
        self.apply_character_pack(resolve_active_character_pack(config))
        self.sessions = SessionRepository(self.db, on_branch_switch=self.guard.abort_session,
                                          on_delete=self.guard.forget_session)
        self.messages = MessageRepository(self.db, on_change=self.guard.abort_session)
        from backend.storage.repositories.playback import settle_disconnected
        with self.messages.write_transaction() as conn:
            settle_disconnected(conn)
        self.memory_repo = MemoryRepository(self.db)
        self.personas = PersonaRepository(self.db)
        self.sleep_scheduler = SleepScheduler(self)

    def cancel_disconnected_playback(self, session, branch, message, swipe, pending):
        from backend.core.events import PlaybackTarget
        target = PlaybackTarget(branch, message, swipe, self.db.maintenance.restore_revision, pending["client"])
        try:
            self.guard.abort_playback(session, target, pending["turn"])
        except ValueError:
            pass  # A newer turn already replaced this generation.

    def apply_character_pack(self, pack: CharacterPack, resources=None) -> None:
        self.recipes, self.hotwords, self.soundboard = resources or pack_voice_resources(pack)
        self.active_pack, self.active_character_id = pack, pack.id
        self.wi_states.clear()
        self.prompt_snapshots.clear()
        self.memory.retriever_v2.clear()
        settings = load_user_config().get("memory_settings") or {}
        if settings.get("engine_version", "v2") == "v2":
            self.memory.retriever_v2.activate(pack, seed_enabled=settings.get("seed_memory_enabled", True))

    def restore_memory_backup(self, name: str) -> None:
        def reset_caches():
            self.wi_states.clear()
            self.prompt_snapshots.clear()
            self.memory.retriever_v2.clear()
            self.memory.invalidate_sticky_cache()
        def stop_work():
            self.guard.abort_all()
            self.sleep_scheduler.cancel_for_restore()
        DatabaseBackups(self.db).restore(name, stop_work=stop_work, reset_caches=reset_caches)

    def display_persona(self, persona, pack=None):
        return pack_persona(persona, pack or self.active_pack, self.legacy_names)

    def pack_for_session(self, session):
        selected = session.get("character_id") or self.active_pack.id
        if selected == self.active_pack.id:
            return self.active_pack
        return resolve_active_character_pack({"active_character_id": selected})

    def reload_recipes(self) -> Dict[str, EmotionRecipe]:
        self.recipes = load_emotion_recipes(pack=self.active_pack)
        if self.pipeline is not None:
            self.pipeline.reload_recipes(self.recipes)
            self.pipeline.hotwords = self.hotwords
        if self.tts_engine is not None:
            try:
                self.tts_engine.warmup(self.recipes, anchor_id=self.active_pack.default_emotion)
            except Exception as exc:
                _LOGGER.warning("重新加载情绪配方后，语音预热未完成 (%s)", type(exc).__name__)
        return self.recipes


def stage_for_pack(pack: CharacterPack):
    from backend.avatar.unity_stage_process import UnityStageProcess
    return UnityStageProcess(builtin_outfits_dir=resolve_pack_stage_outfits_dir(pack),
                             user_outfits_dir=USER_STAGE_OUTFITS_DIR / pack.id,
                             overrides_file=USER_STAGE_DIR / pack.id / "outfit_overrides.json",
                             legacy_user_dir=USER_STAGE_OUTFITS_DIR if pack.legacy_data_fallback else None,
                             legacy_overrides=STAGE_OVERRIDES_FILE if pack.legacy_data_fallback else None,
                             preferred_id=pack.default_stage_outfit_id, reference_id=pack.reference_stage_outfit_id)


def pack_voice_resources(pack: CharacterPack):
    return (load_emotion_recipes(pack=pack), compile_pack_hotwords(pack),
            list_soundboard_clips(resolve_pack_soundboard_dir(pack)))


async def switch_active_pack(request, target: CharacterPack) -> None:
    from backend.core.config_manager import switch_character_config
    from backend.routes.voice import change_engine_locked
    state = request.app.state
    rt = state.rt

    def prepare_voice():
        if not rt.voice_requested or rt.tts_paused_for_songs or rt.shutting_down:
            return
        pack = rt.active_pack

        async def warm():
            # Another character, manual engine switch or song may have won the
            # lock before this task starts. Never publish a superseded voice.
            async with rt.tts_switch_lock:
                if rt.pack_voice_task is not asyncio.current_task():
                    return
                try:
                    if (rt.active_pack is pack and rt.voice_requested and rt.tts_loading
                            and not rt.tts_paused_for_songs and not rt.shutting_down):
                        await change_engine_locked(rt, None, persist=False)
                finally:
                    rt.tts_loading = False
                    rt.pack_voice_task = None

        rt.tts_loading = True
        rt.tts_error = ""
        rt.pack_voice_task = asyncio.create_task(warm(), name="character-voice-warmup")

    async def apply():
        async with rt.tts_switch_lock:
            if target == rt.active_pack:
                return
            # Resolve resources before releasing an otherwise healthy active session.
            new_stage = stage_for_pack(target)
            resources = pack_voice_resources(target)
            if rt.tts_engine or rt.pipeline or rt.retiring_engine or rt.retiring_pipeline:
                await change_engine_locked(rt, "none", persist=False)
                if rt.retiring_engine or rt.retiring_pipeline:
                    raise RuntimeError(rt.tts_error)
            try:
                switch_character_config(target)
            except OSError:
                prepare_voice()
                raise
            rt.guard.abort_all()
            old_stage = state.unity_stage
            rt.apply_character_pack(target, resources)
            if rt.plugin_manager:
                rt.plugin_manager.sync_active_pack_profile(rt, state.stage_director)
            state.unity_stage = new_stage
            await old_stage.close()
            prepare_voice()
    operation = asyncio.create_task(apply())
    try:
        await asyncio.shield(operation)
    except asyncio.CancelledError:
        await operation
        raise


def create_tts_song_pause_controller(
    rt: AppRuntime,
    main_loop: asyncio.AbstractEventLoop,
    shutting_down: dict[str, bool],
    *,
    change_engine_fn=None,
):
    """Build thread-safe pause/resume callbacks for VocalSeparationManager using rt.tts_engine.engine_id."""
    if change_engine_fn is None:
        from backend.routes.voice import change_engine_locked as change_engine_fn

    saved = {"engine": ""}

    async def _pause_async(aborted: dict[str, bool]) -> bool:
        if shutting_down.get("flag") or aborted["flag"]:
            return False
        async with rt.tts_switch_lock:
            if shutting_down.get("flag") or aborted["flag"]:
                return False
            engine_id = str(getattr(rt.tts_engine, "engine_id", "") or "")
            if not engine_id or engine_id == "none":
                return False
            saved["engine"] = engine_id
            rt.tts_paused_for_songs = True
            await change_engine_fn(rt, "none", persist=False)
            if aborted["flag"]:
                saved["engine"] = ""
                rt.tts_paused_for_songs = False
                if not shutting_down.get("flag") and getattr(rt, "voice_requested", True) and rt.tts_engine is None:
                    await change_engine_fn(rt, engine_id, persist=False)
                return False
            return True

    async def _resume_async() -> None:
        target = saved["engine"]
        saved["engine"] = ""
        async with rt.tts_switch_lock:
            rt.tts_paused_for_songs = False
            if shutting_down.get("flag") or not target or target == "none":
                return
            if not getattr(rt, "voice_requested", True):
                return
            if rt.tts_engine is None:
                await change_engine_fn(rt, target, persist=False)

    def pause_fn() -> bool:
        if main_loop.is_closed() or shutting_down.get("flag"):
            return False
        aborted = {"flag": False}
        fut = asyncio.run_coroutine_threadsafe(_pause_async(aborted), main_loop)
        try:
            return bool(fut.result(timeout=30.0))
        except Exception:
            aborted["flag"] = True
            fut.cancel()
            return False

    def resume_fn() -> None:
        if main_loop.is_closed():
            return
        fut = asyncio.run_coroutine_threadsafe(_resume_async(), main_loop)
        try:
            fut.result(timeout=60.0)
        except Exception:
            _LOGGER.warning("批量分离结束后恢复本地语音失败", exc_info=True)

    return pause_fn, resume_fn
