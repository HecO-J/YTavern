import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../../services/api";
import { bgmLibraryErrorSignal, deleteBgmTrack, refreshBgmTracks, updateBgmSettings } from "../../services/bgmControls";
import { activeCharacterSignal, bgmTracksSignal, captureCharacterContext } from "../../state/appStore";
import type { BgmSettings, BgmTrackItem } from "../../types";
import { uiError } from "../../utils/uiError";
import { BgmLevelSlider } from "../BgmPopover";
import { UiIcon } from "../UiIcon";
import { ConfirmDeleteButton } from "./SettingsShared";

export function BgmSettingsSection({settings}: {settings?: BgmSettings}) {
  const tracks = bgmTracksSignal.value;
  const fileInput = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [remember, setRemember] = useState(!!settings?.remember_last);
  useEffect(() => setRemember(!!settings?.remember_last), [settings?.remember_last]);
  const [edit, setEdit] = useState<Pick<BgmTrackItem, "id" | "title" | "mood_tag"> | null>(null);

  async function change(task: () => Promise<unknown>, hint: string) {
    if (busy) return;
    const current = captureCharacterContext();
    setBusy(true);
    setStatus("");
    setError("");
    try {
      await task();
      // The library separately displays its read error and retry button.
      if (current()) await refreshBgmTracks().catch(() => {});
    } catch (err) { setError(uiError(hint, err)); }
    finally { setBusy(false); }
  }

  async function importFiles(files: File[]) {
    if (!files.length) return;
    const current = captureCharacterContext();
    const characterId = activeCharacterSignal.peek()?.id;
    await change(async () => {
      let imported = 0;
      const failed: string[] = [];
      for (const [index, file] of files.entries()) {
        if (!current()) return;
        setStatus(`正在导入 ${index + 1}/${files.length}`);
        try {
          if (file.size > 80 * 1024 * 1024 || !/\.(mp3|wav|flac|ogg)$/i.test(file.name)) {
            failed.push(file.name);
            continue;
          }
          await api.uploadBgm(file, undefined, undefined, characterId);
          imported++;
        } catch (err) {
          failed.push(file.name);
          uiError("导入背景音乐失败。", err);
        }
      }
      setStatus(imported ? `已导入 ${imported} 首曲目` : "");
      if (failed.length) setError(`未能导入${failed.join("、")}。请检查文件可播放、格式受支持且每首不超过 80 MB，再重试。`);
    }, "无法刷新歌单，请重新读取。");
  }

  async function saveSetting(patch: Partial<BgmSettings>) {
    setError("");
    try { await updateBgmSettings(patch); return true; }
    catch (err) {
      setError(uiError("音乐设置未能保存，请重试。", err));
      if (patch.remember_last !== undefined) setRemember(!!settings?.remember_last);
      return false;
    }
  }

  return <section class="settings-group bgm-library" aria-label="背景音乐">
    <header class="panel-heading"><h3 class="section-heading">背景音乐</h3>
      <button type="button" disabled={busy} onClick={() => fileInput.current?.click()}>
        <UiIcon name="upload" />导入音乐
      </button>
      <input hidden ref={fileInput} type="file" accept=".mp3,.wav,.flac,.ogg" multiple aria-label="导入音乐文件"
        onChange={e => { const files = Array.from(e.currentTarget.files || []); e.currentTarget.value = ""; void importFiles(files); }} />
    </header>
    {bgmLibraryErrorSignal.value && <div class="bgm-error" role="alert">{bgmLibraryErrorSignal.value}
      <button type="button" onClick={() => void refreshBgmTracks().catch(() => {})}>重新读取</button></div>}
    {tracks.length > 0 ? <ol class="bgm-library-tracks" aria-label="曲目顺序">{tracks.map((track, index) =>
      <li key={track.id} data-track-id={track.id}>
        {edit && edit.id === track.id ? <form class="bgm-edit" onSubmit={e => {
          e.preventDefault();
          if (!edit.title.trim()) return;
          void change(async () => {
            await api.updateBgm(track.id, {title: edit.title.trim(), mood_tag: edit.mood_tag.trim()}, activeCharacterSignal.peek()?.id);
            setEdit(null);
          }, "曲目信息未能保存，请重试。");
        }}>
          <div class="form-grid">
            <label class="field-label">曲名<input type="text" required autoFocus value={edit.title}
              onInput={e => setEdit({...edit, title: e.currentTarget.value})} /></label>
            <label class="field-label">心情标签<input type="text" placeholder="例如：放松" value={edit.mood_tag}
              onInput={e => setEdit({...edit, mood_tag: e.currentTarget.value})} /></label>
          </div>
          <div class="bgm-row-actions">
            <button type="submit" class="primary-btn" disabled={busy || !edit.title.trim()}>保存</button>
            <button type="button" disabled={busy} onClick={() => setEdit(null)}>取消</button>
          </div>
        </form> : <>
          <div class="bgm-track-info"><strong>{track.title}</strong>
            {track.source === "song" && <small>{track.song_track === "instrumental" ? "曲库伴奏" : "曲库原曲"}</small>}
            {track.mood_tag && <small>{track.mood_tag}</small>}</div>
          <div class="bgm-row-actions">
            <button type="button" disabled={busy || index === 0}
              onClick={() => void change(() => api.updateBgm(track.id, {position: index - 1}, activeCharacterSignal.peek()?.id), "调整顺序失败，请重试。")}>上移</button>
            <button type="button" disabled={busy || index === tracks.length - 1}
              onClick={() => void change(() => api.updateBgm(track.id, {position: index + 1}, activeCharacterSignal.peek()?.id), "调整顺序失败，请重试。")}>下移</button>
            <button type="button" disabled={busy || !!edit} onClick={() => setEdit({...track})}>编辑</button>
            <ConfirmDeleteButton disabled={busy} onConfirm={() => change(() => deleteBgmTrack(track.id), "删除曲目失败，请重试。")} />
          </div>
        </>}
      </li>)}</ol> : !bgmLibraryErrorSignal.value && <p class="bgm-caption">还没有曲目。</p>}
    <BgmLevelSlider label="角色说话时保留的音乐音量" value={settings?.duck_ratio ?? .25}
      save={duck_ratio => updateBgmSettings({duck_ratio})} setError={setError} />
    <div class="check-options"><label><input type="checkbox" checked={remember}
      onChange={e => { const next = e.currentTarget.checked; setRemember(next); void saveSetting({remember_last: next}); }} />启动时记住上次曲目和播放状态</label></div>
    {status && <p class="bgm-caption" role="status">{status}</p>}
    {error && <p class="bgm-error" role="alert">{error}</p>}
  </section>;
}
