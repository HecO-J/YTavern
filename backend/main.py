# -*- coding: utf-8 -*-
"""本地酒馆 FastAPI 入口、配置迁移和运行时生命周期。"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT_CAND = Path(__file__).resolve().parents[1]
if str(ROOT_CAND) not in sys.path:
    sys.path.insert(0, str(ROOT_CAND))

from backend.core.audio_runtime import prepare_audio_math

prepare_audio_math()

from backend.avatar.stage_director import StageDirector
from backend.core.config_manager import load_user_config, migrate_and_save_config
from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.core.logging_setup import get_logger, setup_logging
from backend.core.local_data import LocalDataError
from backend.core.model_selection import ModelSelectionError
from backend.llm.transport import verified_model_tls
from backend.core.security import LocalOriginGuardMiddleware
from backend.core.paths import (
    APP_ROOT,
    AUDIO_CACHE_DIR,
    DB_PATH,
    FRONTEND_DIST_DIR,
    REMOTE_DEVICES_FILE,
    REMOTE_RUNTIME_DIR,
    SECRETS_FILE,
    USER_DATA_DIR,
    ensure_app_dirs,
)
from backend.memory.manager import MemoryManager
from backend.memory.onnx_embedder import OnnxEmbeddingProvider
from backend.remote.auth import RemoteAccessMiddleware, RemoteAuthStore
from backend.remote.manager import RemoteManager
from backend.routes.about import router as about_router
from backend.routes.assets import router as assets_router
from backend.routes.bgm import router as bgm_router
from backend.routes.singing import router as singing_router
from backend.routes.chat import router as chat_router
from backend.routes.logs import router as logs_router
from backend.routes.memory import router as memory_router
from backend.plugins.manager import PluginManager
from backend.routes.plugins import router as plugins_router
from backend.routes.providers import router as providers_router
from backend.routes.remote import router as remote_router
from backend.routes.sessions import router as sessions_router
from backend.routes.songs import router as songs_router
from backend.routes.stage import router as stage_router
from backend.routes.vision import router as vision_router
from backend.routes.system import HardwareProbes, router as system_router
from backend.routes.themes import asset_router as pack_asset_router, router as themes_router
from backend.routes.voice import release_retiring_voice, replace_engine, router as voice_router
from backend.services.runtime import AppRuntime, create_tts_song_pause_controller, stage_for_pack
from backend.services.updates import UpdateManager
from backend.services.demucs_installer import DemucsInstaller
from backend.services.lyrics_installer import LyricsInstaller
from backend.services.vocal_separator import VocalSeparationManager
from backend.storage.db import TavernDB
from backend.voice.funasr_cpu_asr import FunASRCpuEngine

_LOGGER = get_logger("main")


class _FrontendStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        norm = path.replace("\\", "/").lstrip("/")
        if norm.startswith("assets/"):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(init_tts: Optional[bool] = None, db_path: Optional[Path] = None) -> FastAPI:
    ensure_app_dirs()
    setup_logging()
    plugin_manager = PluginManager(APP_ROOT, USER_DATA_DIR)
    plugin_manager.prepare_startup()
    migrate_and_save_config()
    load_tts = (os.environ.get("YTAVERN_SKIP_TTS", "0") != "1") if init_tts is None else bool(init_tts)

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        async def prepare_certificates() -> None:
            try:
                await asyncio.to_thread(verified_model_tls)
            except Exception as exc:
                _LOGGER.warning("模型证书预加载失败，将在发起请求时重试 (%s)", type(exc).__name__)

        def load_embedder():
            try:
                embedder = OnnxEmbeddingProvider()
                return embedder if embedder.is_ready() else None
            except Exception as exc:
                _LOGGER.warning("CPU ONNX 语义向量加载失败（已降级纯 FTS5 全文检索）: %s", exc)
                return None

        # Overlap independent startup work, but bind the final retriever before
        # activating the character so even the first turn sees the same index.
        main_loop = asyncio.get_running_loop()
        embedding = main_loop.run_in_executor(None, load_embedder)
        app_inst.state.song_installer = DemucsInstaller()
        app_inst.state.lyrics_installer = LyricsInstaller()
        db = TavernDB(db_path or DB_PATH)
        broker = SessionEventBroker()
        broker.bind_loop(main_loop)
        guard = TurnEpochGuard()
        certificates = asyncio.create_task(prepare_certificates())
        embedder = await embedding
        mm = MemoryManager(db, embedder)
        stop_backfill = threading.Event()

        def backfill() -> None:
            try:
                n = mm.backfill_missing_embeddings(limit=200, cancel=stop_backfill)
                if n > 0:
                    _LOGGER.info("后台已为 %d 颗历史记忆胶囊补全 CPU 向量索引", n)
            except Exception as exc:
                _LOGGER.warning("历史记忆向量补算异常 (%s)", type(exc).__name__)

        asr_eng = FunASRCpuEngine()

        rt = AppRuntime(
            db=db,
            broker=broker,
            guard=guard,
            memory=mm,
            recipes={},
            asr_engine=asr_eng,
            remote_notifications=app_inst.state.remote_notifications,
        )
        app_inst.state.remote_notifications.bind_loop(main_loop)
        app_inst.state.rt = rt
        rt.track_task(certificates)

        async def _forward_stage_frame(frame: dict) -> None:
            await app_inst.state.unity_stage.send_command(frame)

        def song_audio(clip: str) -> Optional[Path]:
            from backend.services.song_store import resolve_audio_path
            _, character_id, song_id, track = clip.split(":")
            if character_id != rt.active_pack.id:
                return None
            return resolve_audio_path(character_id, song_id, track)

        app_inst.state.unity_stage = stage_for_pack(rt.active_pack)
        app_inst.state.stage_director = StageDirector(AUDIO_CACHE_DIR, _forward_stage_frame, extra_audio_resolver=song_audio)

        rt.plugin_manager = app_inst.state.plugin_manager = plugin_manager
        await rt.plugin_manager.start(app_inst)

        def _on_tts_yield_gpu(active: bool) -> None:
            stage = getattr(app_inst.state, "unity_stage", None)
            if stage is None or main_loop.is_closed():
                return
            try:
                main_loop.call_soon_threadsafe(lambda: asyncio.create_task(stage.set_tts_yield(active)))
            except RuntimeError:
                pass

        rt.on_tts_yield_gpu = _on_tts_yield_gpu

        shutting_down = {"flag": False}
        _pause_tts_for_songs, _resume_tts_after_songs = create_tts_song_pause_controller(
            rt, main_loop, shutting_down
        )
        app_inst.state.vocal_separator.bind_tts_controller(_pause_tts_for_songs, _resume_tts_after_songs)

        rt.tts_loading = load_tts
        boot = asyncio.create_task(replace_engine(rt, None)) if load_tts else None
        config = load_user_config()
        app_inst.state.updates = UpdateManager(rt, config["update_settings"])
        await app_inst.state.remote_manager.auto_resume_on_startup(config)
        app_inst.state.remote_manager.proactive.start()
        rt.sleep_scheduler.start()
        updater = asyncio.create_task(app_inst.state.updates.run(), name="ytavern-updates")
        indexing = asyncio.create_task(asyncio.to_thread(backfill), name="ytavern-vec-backfill") if embedder else None
        rt.indexing = indexing
        try:
            yield
        finally:
            shutting_down["flag"] = True
            rt.begin_shutdown()
            stop_backfill.set()
            updater.cancel()
            await asyncio.gather(updater, return_exceptions=True)
            await app_inst.state.remote_manager.proactive.stop()
            await rt.drain_turns()
            await rt.sleep_scheduler.close()
            if indexing is not None:
                await indexing
            await asyncio.to_thread(mm.retriever_v2.close)
            await app_inst.state.remote_manager.close()
            await asyncio.to_thread(rt.plugin_manager.close)
            await asyncio.to_thread(app_inst.state.song_installer.close)
            await asyncio.to_thread(app_inst.state.lyrics_installer.close)
            await asyncio.to_thread(app_inst.state.vocal_separator.close)
            if boot is not None:
                await boot
            await app_inst.state.stage_director.close()
            await app_inst.state.unity_stage.close()
            async with rt.tts_switch_lock:
                if rt.pipeline is not None:
                    rt.retiring_pipeline = rt.pipeline
                    rt.pipeline = None
                if rt.tts_engine is not None:
                    rt.retiring_engine = rt.tts_engine
                    rt.tts_engine = None
                rt.tts_ready = False
                for error in await release_retiring_voice(rt):
                    _LOGGER.error("%s", error)
            if rt.asr_engine is not None:
                await asyncio.to_thread(rt.asr_engine.unload)

    app_inst = FastAPI(title="YTavern", version="1.5.0", lifespan=lifespan)

    @app_inst.exception_handler(RequestValidationError)
    async def _invalid_request(_request, exc: RequestValidationError):
        # Pydantic's "input" may contain the entire request, including passwords
        # and chat attachments, even when just one required field is missing.
        detail = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    @app_inst.exception_handler(ModelSelectionError)
    async def _model_unavailable(_request, exc: ModelSelectionError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app_inst.exception_handler(LocalDataError)
    async def _local_data_unavailable(_request, exc: LocalDataError):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    app_inst.state.hardware_probes = HardwareProbes()
    app_inst.state.vocal_separator = VocalSeparationManager()
    auth_store = RemoteAuthStore(REMOTE_DEVICES_FILE, SECRETS_FILE)
    remote_manager = RemoteManager(app_inst, auth_store, REMOTE_RUNTIME_DIR, USER_DATA_DIR)
    app_inst.state.remote_auth = auth_store
    app_inst.state.remote_manager = remote_manager
    app_inst.state.remote_notifications = remote_manager.notifications

    app_inst.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app_inst.add_middleware(LocalOriginGuardMiddleware)
    app_inst.add_middleware(
        RemoteAccessMiddleware,
        auth_store_getter=lambda: getattr(app_inst.state, "remote_auth", None),
    )

    for router in (
        system_router,
        about_router,
        remote_router,
        plugins_router,
        logs_router,
        themes_router,
        pack_asset_router,
        assets_router,
        bgm_router,
        singing_router,
        providers_router,
        voice_router,
        stage_router,
        vision_router,
        memory_router,
        sessions_router,
        songs_router,
        chat_router,
    ):
        app_inst.include_router(router)

    if FRONTEND_DIST_DIR.is_dir() and (FRONTEND_DIST_DIR / "index.html").is_file():
        app_inst.mount("/", _FrontendStaticFiles(directory=str(FRONTEND_DIST_DIR), html=True), name="frontend_spa")
    else:
        @app_inst.get("/")
        def _dev_placeholder():
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;padding:32px;background:#fff7f3;color:#3d2420'>"
                "<h2>YTavern 后端已启动</h2>"
                "<p>前端静态资源目录 <code>frontend_dist/</code> 尚未编译，请运行前端构建或访问 <code>/docs</code> 查看接口。</p>"
                "</body></html>"
            )

    return app_inst


app = create_app()


def main() -> None:
    import uvicorn
    from backend.core.server_loop import server_loop

    parser = argparse.ArgumentParser(description="启动 YTavern 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18790)
    args = parser.parse_args()
    loop = server_loop() if hasattr(uvicorn.Config, "get_loop_factory") else "auto"

    class TavernServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # Uvicorn drains connections *before* lifespan teardown. Idle SSE
            # and a pending Unity handshake must be woken while still connected.
            app.state.rt.begin_shutdown()
            app.state.unity_stage.request_shutdown()
            await super().shutdown(sockets=sockets)

    server = TavernServer(uvicorn.Config(app, host=args.host, port=args.port, log_level="info", loop=loop,
                                         ws_per_message_deflate=False, proxy_headers=False))
    # Consume the per-run secret before lifespan starts any Unity or voice children.
    app.state.shutdown_token = os.environ.pop("YTAVERN_DESKTOP_SHUTDOWN_TOKEN", os.environ.pop("YOUSATAVERN_DESKTOP_SHUTDOWN_TOKEN", ""))
    def request_shutdown():
        server.should_exit = True
        app.state.rt.begin_shutdown()

    app.state.request_shutdown = request_shutdown
    app.state.update_port = args.port
    server.run()


if __name__ == "__main__":
    main()
