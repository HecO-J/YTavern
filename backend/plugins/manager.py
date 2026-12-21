"""Coordinate consent, character switching and bounded worker capabilities."""
import asyncio
from dataclasses import asdict
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import wave

from fastapi import HTTPException

from backend.avatar.expression_profile import load_stage_expression_profile
from backend.core.character_pack import list_character_packs, read_character_pack, resolve_pack_reference
from backend.core.config_manager import update_user_config
from backend.core.security import redact_text
from backend.plugins.manifest import (PERMISSION_LABELS_ZH, load_plugin_manifest,
                                      safe_path, validate_plugin_id, validate_setting)
from backend.plugins.registry import PluginRegistry, atomic_bytes, write_json
from backend.plugins.worker_host import PluginWorkerHost
from backend.services.runtime import pack_voice_resources, switch_active_pack
from backend.voice.emotion_registry import resolve_active_recipes_file, save_emotion_recipes_override


def panel_items(doc, group):
    return [item for section in doc.ui["sections"] for item in section[group]]


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    if not isinstance(value, dict):
        raise ValueError("插件设置格式无效")
    return value


class PluginManager:
    def __init__(self, app_root, user_data_dir):
        self.app_root, self.user_data_dir = app_root, user_data_dir
        self.registry = PluginRegistry(user_data_dir)
        self.lock = asyncio.Lock()
        self.hosts = {}
        self.request = self.loop = None

    def plugin_root(self, plugin_id):
        return safe_path(self.user_data_dir, "plugins/" + validate_plugin_id(plugin_id))

    def data_root(self, plugin_id):
        return safe_path(self.user_data_dir, "plugin_data/" + validate_plugin_id(plugin_id))

    def manifest(self, plugin_id):
        root = self.plugin_root(plugin_id)
        if not (root / "plugin.json").is_file():
            raise HTTPException(404, "插件不存在")
        doc = load_plugin_manifest(root)
        if doc.id != plugin_id:
            raise ValueError("插件目录与清单标识不一致")
        return doc

    def _approved(self, doc):
        row = self.registry.get_record(doc.id)
        return (row.enabled and not row.tripped and not self.registry.is_safe_mode()
                and row.approved_fingerprint == doc.consent_fingerprint())

    def _settings(self, doc):
        values = {f["key"]: f["default"] for f in panel_items(doc, "fields") if "default" in f}
        path = safe_path(self.data_root(doc.id), "settings.json")
        saved = read_object(path)
        for field in panel_items(doc, "fields"):
            key = field["key"]
            if key in saved:
                validate_setting(field, saved[key])
                values[key] = saved[key]
        return values

    def get_plugin_detail(self, plugin_id):
        doc = self.manifest(plugin_id)
        record = self.registry.get_record(plugin_id)
        host = self.hosts.get(plugin_id)
        return {**asdict(doc), **asdict(record), "enabled": self._approved(doc),
                "running": bool(host and host.is_running),
                "settings": self._settings(doc), "permission_labels": [PERMISSION_LABELS_ZH[p] for p in doc.permissions],
                "permissions_fingerprint": doc.consent_fingerprint(),
                "needs_consent": record.approved_fingerprint != doc.consent_fingerprint(),
                "stderr_tail": host.stderr_tail() if host else record.stderr_tail}

    def list_plugins(self):
        rows = []
        for root in sorted(safe_path(self.user_data_dir, "plugins").glob("*/plugin.json")):
            plugin_id = root.parent.name
            try:
                rows.append(self.get_plugin_detail(plugin_id))
            except (ValueError, OSError, TypeError, KeyError) as exc:
                rows.append({"id": plugin_id, "name": plugin_id, "version": "", "enabled": False, "running": False,
                             "invalid": True, "last_error": redact_text(str(exc)), "permissions": [],
                             "permission_labels": [], "settings": {}, "ui": {"sections": []}})
        return {"plugins": rows, "safe_mode": self.registry.is_safe_mode()}

    def pack_for(self, plugin_id):
        return next((p for p in list_character_packs(self.app_root, self.user_data_dir) if p.plugin_id == plugin_id), None)

    def validate_extension(self, root, doc):
        ext = doc.pack_extension
        if not ext:
            return None
        pack = read_character_pack(safe_path(root, ext["character_pack"]), "plugin", self.app_root,
                                   self.user_data_dir, plugin_id=doc.id, extends_pack_id=ext["extends_pack_id"],
                                   stage_expressions_file=ext["stage_expressions_file"])
        if ext["stage_expressions_file"]:
            load_stage_expression_profile(safe_path(root, ext["stage_expressions_file"]))
        parents = list_character_packs(self.app_root, self.user_data_dir, include_plugins=False)
        from backend.plugins.packager import check_character_owner
        check_character_owner(self.user_data_dir, doc.id, pack.id, {p.id for p in parents})
        if pack.extends_pack_id and pack.extends_pack_id not in {p.id for p in parents}:
            raise ValueError("继承的角色包不存在")
        recipes, _, _ = pack_voice_resources(pack)
        if recipes:
            self.require(doc, "voice:emotions")
            for recipe in recipes.values():
                if recipe.ref_wav_rel:
                    resolve_pack_reference(pack, recipe.ref_wav_rel)
        return pack

    def sync_active_pack_profile(self, rt, stage_director):
        pack = rt.active_pack
        profile, strength = None, 1.0
        if pack.plugin_id and pack.stage_expressions_file:
            doc = self.manifest(pack.plugin_id)
            if self._approved(doc):
                profile = load_stage_expression_profile(safe_path(self.plugin_root(doc.id), pack.stage_expressions_file))
                strength = self._settings(doc).get("gentle_idle_strength", 1.0)
        rt.active_expression_profile = profile
        stage_director.set_expression_profile(profile, idle_strength=strength)
        if rt.pipeline:
            rt.pipeline.expression_profile = profile

    def _schedule_recovery(self, plugin_id):
        if self.loop and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.recover(plugin_id), self.loop)

    async def recover(self, plugin_id):
        async with self.lock:
            if self.registry.get_record(plugin_id).tripped:
                await self.disable_plugin(plugin_id, request=self.request)

    def prepare_startup(self):
        if self.registry.is_safe_mode():
            return
        for plugin_id, record in self.registry.list_records().items():
            if not record.enabled:
                continue
            try:
                doc = self.manifest(plugin_id)
                if not self._approved(doc):
                    self.registry.set_enabled(plugin_id, False)
                    continue
                self.validate_extension(self.plugin_root(plugin_id), doc)
                self._settings(doc)
            except (ValueError, TypeError, AttributeError, KeyError, OSError, RuntimeError, HTTPException) as exc:
                self.registry.record_failure(plugin_id, redact_text(str(exc)), [], trip_threshold=1)

    async def start(self, app):
        self.request = SimpleNamespace(app=app)
        self.loop = asyncio.get_running_loop()
        if self.registry.is_safe_mode():
            return
        for plugin_id, row in self.registry.list_records().items():
            if row.enabled:
                try:
                    await self.enable_plugin(plugin_id, approve_permissions=False, auto_switch=False, request=self.request)
                except (OSError, ValueError, KeyError, RuntimeError, HTTPException) as exc:
                    self.registry.record_failure(plugin_id, redact_text(str(exc)), [], trip_threshold=1)
                    await self.disable_plugin(plugin_id, request=self.request)
        self.sync_active_pack_profile(app.state.rt, app.state.stage_director)

    async def enable_plugin(self, plugin_id, *, approve_permissions=False, auto_switch=None, expected_fingerprint=None, request):
        if self.registry.is_safe_mode():
            raise HTTPException(409, "安全模式下已停用插件")
        doc = self.manifest(plugin_id)
        root = self.plugin_root(plugin_id)
        consent = doc.consent_fingerprint()
        if expected_fingerprint is not None and expected_fingerprint != consent:
            raise HTTPException(409, "权限清单已更新，请重新确认")
        if self.registry.get_record(plugin_id).approved_fingerprint != consent and not approve_permissions:
            raise HTTPException(409, "启用前请确认权限：" + "、".join(PERMISSION_LABELS_ZH[k] for k in doc.permissions))
        pack = self.validate_extension(root, doc)
        character_id = pack.id if pack else ""
        owner = self.registry.get_record(plugin_id).character_id
        if owner and owner != character_id:
            raise ValueError("已安装插件的角色标识发生变化")
        self._settings(doc)
        old = self.hosts.get(plugin_id)
        if old and old.manifest != doc:
            await asyncio.to_thread(old.close)
            self.hosts.pop(plugin_id, None)
        self.registry.set_enabled(plugin_id, True, consent, character_id=character_id)
        try:
            if doc.runtime and plugin_id not in self.hosts:
                host = PluginWorkerHost(doc, root, self.data_root(plugin_id), self.registry, self._schedule_recovery)
                self.hosts[plugin_id] = host
                await asyncio.to_thread(host.start)
                await asyncio.to_thread(host.health)
                if not host.is_running or self.registry.get_record(plugin_id).failures:
                    raise ValueError("后台程序未通过启动检查")
            pack = self.pack_for(plugin_id)
            if doc.pack_extension and not pack:
                raise ValueError("无法注册角色，标识冲突或清单无效")
            if pack and (doc.pack_extension["auto_switch_on_enable"] if auto_switch is None else auto_switch):
                await switch_active_pack(request, pack)
            return self.get_plugin_detail(plugin_id)
        except Exception:
            await self.disable_plugin(plugin_id, request=request)
            raise

    async def disable_plugin(self, plugin_id, *, request):
        rt = request.app.state.rt
        host = self.hosts.pop(plugin_id, None)
        if rt.active_pack.plugin_id == plugin_id:
            rt.guard.abort_all()
        if host:
            await asyncio.to_thread(host.close)
        if rt.active_pack.plugin_id == plugin_id:
            base = [p for p in list_character_packs(self.app_root, None) if p.source == "builtin"]
            target = next((p for p in base if p.is_default_pack), next((p for p in base if p.id == "_template"), base[0]))
            await switch_active_pack(request, target)
            rt.broker.broadcast({"type": "plugins_changed", "active_character_id": target.id})
        if self.registry.get_record(plugin_id).enabled:
            self.registry.set_enabled(plugin_id, False)
        return {"ok": True}

    async def disable_all(self, *, request):
        for plugin_id in set(self.registry.list_records()) | set(self.hosts):
            await self.disable_plugin(plugin_id, request=request)
        return {"ok": True}

    async def refresh(self, request):
        listing = self.list_plugins()
        if self.registry.is_safe_mode():
            return listing
        effective = {row["id"] for row in listing["plugins"] if row["enabled"]}
        tracked = {key for key, row in self.registry.list_records().items() if row.enabled} | set(self.hosts)
        for plugin_id in tracked - effective:
            await self.disable_plugin(plugin_id, request=request)
        return self.list_plugins() if tracked - effective else listing

    def _active(self, plugin_id):
        doc = self.manifest(plugin_id)
        if not self._approved(doc):
            raise HTTPException(409, "请先确认权限并启用插件")
        return doc

    @staticmethod
    def require(doc, *permissions):
        if set(permissions) - set(doc.permissions):
            raise HTTPException(403, "当前插件未获此操作所需权限")

    async def update_settings(self, plugin_id, patch, *, request):
        doc = self._active(plugin_id)
        self.require(doc, "plugin:storage")
        values = self._settings(doc)
        fields = {f["key"]: f for f in panel_items(doc, "fields")}
        for key, value in patch.items():
            if key not in fields:
                raise ValueError("未知设置项")
            validate_setting(fields[key], value)
            values[key] = value
        write_json(safe_path(self.data_root(plugin_id), "settings.json"), values)
        state = request.app.state
        if state.rt.active_pack.plugin_id == plugin_id:
            self.sync_active_pack_profile(state.rt, state.stage_director)
        if host := self.hosts.get(plugin_id):
            await asyncio.to_thread(host.call, "plugin.settings_changed", {"settings": values})
        return {"settings": values}

    async def _voice(self, doc, state, emotion, text):
        from backend.services.voice_service import audition_single_emotion
        self.require(doc, "voice:speak")
        async with state.rt.tts_switch_lock:
            if not isinstance(emotion, str) or emotion not in state.rt.recipes:
                raise ValueError("当前角色没有该情绪")
            return await audition_single_emotion(state.rt, emotion_id=emotion, text=text[:500])

    async def handle_action(self, plugin_id, action_id, payload, *, request):
        doc = self._active(plugin_id)
        action = next((a for a in panel_items(doc, "actions") if a["id"] == action_id), None)
        if not action:
            raise HTTPException(404, "未声明此操作")
        state = request.app.state
        kind = action["kind"]
        if kind == "switch_character":
            pack = self.pack_for(plugin_id)
            if not pack:
                raise ValueError("插件角色不可用")
            await switch_active_pack(request, pack)
            return {"ok": True}
        if kind == "stage_expr":
            self.require(doc, "stage:trigger")
            if doc.pack_extension and state.rt.active_pack.plugin_id != plugin_id:
                raise ValueError("请先切换到插件角色")
            if not state.stage_director.preview_expression(action.get("expr_id"), duration_s=action["duration_s"]):
                raise ValueError("当前无法试演该表情")
            return {"ok": True}
        if kind == "voice_emotion":
            self.require(doc, "voice:speak")
            if doc.pack_extension and state.rt.active_pack.plugin_id != plugin_id:
                raise ValueError("请先切换到插件角色")
            return await self._voice(doc, state, action.get("emotion_id"), state.rt.active_pack.audition_sample_text or "你好。")
        self.require(doc, "runtime:subprocess")
        host = self.hosts.get(plugin_id)
        if not host:
            raise ValueError("后台工具未就绪")
        result = await asyncio.to_thread(host.call, "plugin.handle_action", {"payload": payload,
                        "action_id": "simulate_fault" if kind == "simulate_fault" else action_id}, timeout_s=5)
        if self.registry.get_record(plugin_id).tripped:
            await self.disable_plugin(plugin_id, request=request)
        if not result and self.registry.get_record(plugin_id).last_error:
            raise HTTPException(409, self.registry.get_record(plugin_id).last_error)
        return result

    def _hook(self, name, character_id, text):
        for plugin_id, host in list(self.hosts.items()):
            doc = host.manifest
            try:
                if (name not in doc.runtime["hooks"] or self.manifest(plugin_id) != doc or not self._approved(doc)
                        or doc.pack_extension and not any(p.id == character_id and p.plugin_id == plugin_id
                                                           for p in list_character_packs(self.app_root, self.user_data_dir))):
                    continue
                params = {"settings": self._settings(doc)}
                if "chat:read_context" in doc.permissions:
                    params["text"] = text[:8192]
                result = host.call(name, params)
                if self.hosts.get(plugin_id) is host and self._approved(doc):
                    yield doc, result
            except (ValueError, OSError, HTTPException, KeyError, TypeError, RuntimeError):
                continue

    def run_before_prompt(self, character_id, text):
        context, slash = [], ""
        for doc, result in self._hook("chat.before_prompt", character_id, text):
            if "chat:inject_prompt" in doc.permissions:
                if isinstance(result.get("extra_system_context"), str):
                    context.append(result["extra_system_context"][:2000])
                if text.startswith("/") and isinstance(result.get("slash_reply"), str):
                    slash = result["slash_reply"][:2000]
        return {"extra_system_context": "\n".join(context)[:8000], "slash_reply": slash}

    async def run_after_reply(self, character_id, text, session_id, playback_client):
        results = await asyncio.to_thread(lambda: list(self._hook("chat.after_reply", character_id, text)))
        state = self.request.app.state
        for doc, result in results:
            if state.rt.active_pack.id != character_id or not self._approved(doc):
                continue
            if "stage:trigger" in doc.permissions and isinstance(result.get("stage_expr"), str):
                state.stage_director.preview_expression(result["stage_expr"])
            speech = result.get("voice_speak")
            if isinstance(speech, dict) and "voice:speak" in doc.permissions and isinstance(speech.get("text"), str):
                try:
                    clip = await self._voice(doc, state, speech.get("emotion_id"), speech["text"])
                    state.rt.broker.publish_threadsafe(session_id, {"type": "plugin_voice", **clip,
                                                       "playback_client": playback_client})
                except (OSError, RuntimeError, ValueError, HTTPException):
                    continue

    async def replace_asset_slot(self, plugin_id, slot_id, filename, raw, extra_meta, *, request):
        doc = self._active(plugin_id)
        self.require(doc, "plugin:storage")
        slot = next((s for s in panel_items(doc, "asset_slots") if s["id"] == slot_id), None)
        if not slot:
            raise HTTPException(404, "未声明此素材槽")
        pack = self.pack_for(plugin_id)
        if not pack:
            raise ValueError("插件角色不可用")
        suffix = Path(filename).suffix.lower()
        if suffix not in slot["accept"] or not raw:
            raise ValueError("文件格式与素材槽不符")
        root = self.data_root(plugin_id)
        if slot["kind"] == "emotion_ref_wav":
            self.require(doc, "voice:emotions")
            if len(raw) > 20 * 1024**2 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
                raise ValueError("需要 20 MB 以内的 PCM WAV 文件")
            try:
                with wave.open(io.BytesIO(raw)) as f:
                    if (not 0.5 <= f.getnframes()/f.getframerate() <= 30 or
                            len(f.readframes(f.getnframes())) != f.getnframes()*f.getnchannels()*f.getsampwidth()):
                        raise ValueError("需要完整的 0.5 至 30 秒录音")
            except (wave.Error, EOFError, ZeroDivisionError) as exc:
                raise ValueError("录音格式无效") from exc
            text = str(extra_meta.get("ref_text") or "").strip()
            if not 0 < len(text) <= 2000:
                raise ValueError("请填写参考录音的准确台词")
            emotion = slot["emotion_id"]
            rel = f"assets/emotions/{emotion}.wav"
            recipes = read_object(resolve_active_recipes_file(pack))
            recipe = next((r for r in recipes["presets"] if r["id"] == emotion), None)
            if not recipe:
                raise ValueError("角色缺少此情绪")
            async with request.app.state.rt.tts_switch_lock:
                atomic_bytes(safe_path(root, rel), raw)
                recipe.update(ref_text=text, ref_wav_rel="plugin_data://" + rel, description="用户参考录音")
                save_emotion_recipes_override(recipes, pack)
                if request.app.state.rt.active_pack.id == pack.id:
                    await asyncio.to_thread(request.app.state.rt.reload_recipes)
            return {"ok": True}
        signatures = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff", ".webp": b"RIFF"}
        if (len(raw) > 25 * 1024**2 or suffix not in signatures or not raw.startswith(signatures[suffix])
                or suffix == ".webp" and raw[8:12] != b"WEBP"):
            raise ValueError("需要 25 MB 以内的 PNG、JPEG 或 WebP 图片")
        kind = slot["kind"]
        rel = f"assets/{kind}{suffix}"
        atomic_bytes(safe_path(root, rel), raw)
        index_path = safe_path(root, "assets/images.json")
        images = read_object(index_path)
        old_row = images.get(kind)
        old = old_row.get("path") if isinstance(old_row, dict) else None
        images[kind] = {"path": rel, "revision": hashlib.sha256(raw).hexdigest()[:16]}
        write_json(index_path, images)
        if old and old != rel and old in {f"assets/{kind}{ext}" for ext in signatures}:
            safe_path(root, old).unlink(missing_ok=True)
        url = self.image_urls(pack)[kind]
        if request.app.state.rt.active_pack.id == pack.id:
            key = "bg_image_url" if kind == "wallpaper" else "portrait_2d_url"
            update_user_config({"theme_settings": {key: url}}, expected_character_id=pack.id)
        return {"url": url}

    def image_urls(self, pack):
        if not pack.plugin_id:
            return {}
        rows = read_object(safe_path(self.data_root(pack.plugin_id), "assets/images.json"))
        return {k: f"/api/plugins/{pack.plugin_id}/images/{k}?v={v['revision']}" for k, v in rows.items()
                if k in ("wallpaper", "portrait") and isinstance(v, dict)
                and isinstance(v.get("revision"), str) and len(v["revision"]) == 16
                and all(c in "0123456789abcdef" for c in v["revision"])}

    def image_file(self, pack, plugin_id, kind):
        if pack.plugin_id != plugin_id or kind not in ("wallpaper", "portrait"):
            raise HTTPException(404, "图片不存在")
        root = self.data_root(plugin_id)
        row = read_object(safe_path(root, "assets/images.json")).get(kind, {})
        name = row.get("path") if isinstance(row, dict) else None
        if name not in {f"assets/{kind}{ext}" for ext in (".png", ".jpg", ".jpeg", ".webp")}:
            raise HTTPException(404, "图片不存在")
        return safe_path(root, name)

    async def export_bundle(self, plugin_id, include_data, *, request):
        from backend.plugins.packager import export_plugin_bundle
        return await asyncio.to_thread(export_plugin_bundle, plugin_id, user_data_dir=self.user_data_dir,
                                       db=request.app.state.rt.db, include_data=include_data)

    async def import_bundle(self, raw, *, request):
        from backend.plugins.packager import import_plugin_bundle
        parents = [p.id for p in list_character_packs(self.app_root, self.user_data_dir, include_plugins=False)]
        return await asyncio.to_thread(import_plugin_bundle, raw, user_data_dir=self.user_data_dir,
                                       db=request.app.state.rt.db, builtin_pack_ids=parents)

    async def uninstall_plugin(self, plugin_id, *, purge_data=False, request):
        from backend.plugins.packager import uninstall_plugin_files_and_data
        root = self.plugin_root(plugin_id)
        if not root.is_dir():
            raise HTTPException(404, "插件不存在")
        character_id = self.registry.get_record(plugin_id).character_id
        if not character_id:
            try:
                pack = self.validate_extension(root, self.manifest(plugin_id))
                character_id = pack.id if pack else ""
            except (ValueError, TypeError, OSError, KeyError, AttributeError, HTTPException):
                # An unapproved, unreadable manifest cannot establish ownership of character data.
                character_id = ""
        await self.disable_plugin(plugin_id, request=request)
        return await asyncio.to_thread(uninstall_plugin_files_and_data, plugin_id, character_id,
                                       user_data_dir=self.user_data_dir, db=request.app.state.rt.db, purge_data=purge_data)

    def close(self):
        self.loop = None
        for host in list(self.hosts.values()):
            host.close()
        self.hosts.clear()
