import {useRef, useState} from "preact/hooks";
import {activeCharacterSignal, activeSessionSignal, captureCharacterContext, configSignal, isBusySignal, patchCurrentConfig, switchingCharacterSignal} from "../state/appStore";
import {importSongFiles, songFileTypes} from "../services/songImport";
import {uiError} from "../utils/uiError";
import {currentSong, refreshSongbook, requestSong, setSingingVolumes, songbook, songbookError, stopSinging} from "../services/singingControls";
import type {SongMode} from "../services/apiSongs";
import {BgmLevelSlider} from "./BgmPopover";
import {startSongGame} from "../services/songGames";

export function SongRequestPanel({onManage, onStarted}:{onManage:()=>void; onStarted?:()=>void}) {
  const [id,select] = useState("");
  const [mode,setMode] = useState<SongMode>("full");
  const [requesting,setRequesting] = useState(false);
  const [importing,setImporting] = useState(false);
  const [notice,setNotice] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);
  const [error,setError] = useState("");
  const entries = songbook.value;
  const song = entries.find(row=>row.id===id) || entries[0];
  const allowed: SongMode[] = !song ? [] : song.kind==="hum_clip" ? ["hum"]
    : song.vocal_audio ? ["full","acapella","hum"] : ["full"];
  const selectedMode = allowed.includes(mode) ? mode : allowed[0];
  const ss = configSignal.value?.singing_settings;
  const fullVol = ss?.volume ?? 0.72;
  const acapellaVol = ss?.acapella_volume ?? 0.55;
  const disabledGames = [!ss?.relay_enabled && "接唱", !ss?.duet_enabled && "合唱"].filter(Boolean).join("、");

  async function importFirstSongs(files: File[]) {
    const character = activeCharacterSignal.peek()?.id;
    const current = captureCharacterContext();
    if (!character || !current() || !files.length || importing) return;
    setImporting(true);
    setNotice("");
    setError("");
    try {
      const result = await importSongFiles(character, files, "song", current, true);
      if (!current()) return;
      setNotice(result.notice);
      setError(result.error);
      if (result.notice) await refreshSongbook();
    } catch (e) {
      if (current()) setError(uiError("导入歌曲失败，请检查音频文件后重试。", e));
    } finally {
      if (current()) setImporting(false);
    }
  }

  async function saveVolume(patch: {volume?: number; acapella_volume?: number}) {
    try {
      await patchCurrentConfig({singing_settings: patch});
      return true;
    } catch {
      return false;
    }
  }

  return <div class="song-request">
    <div class="bgm-heading"><h2>点歌台</h2><button type="button" class="ghost-btn" onClick={onManage}>管理曲库</button></div>
    {notice && <p role="status" class="bgm-caption">{notice}</p>}
    {songbookError.value && <p role="alert">{songbookError.value}<button type="button" onClick={()=>void refreshSongbook()}>重试</button></p>}
    {song ? <>
      <label class="field-label">曲目<select value={song.id} onChange={e=>{select(e.currentTarget.value); setError("");}}>
        {entries.map(row=><option value={row.id} key={row.id}>{row.title}</option>)}</select></label>
      <label class="field-label">唱法<select value={selectedMode} onChange={e=>setMode(e.currentTarget.value as SongMode)}>
        {allowed.map(m=><option value={m} key={m}>{{full:"正式唱",acapella:"清唱片段",hum:"哼唱"}[m]}</option>)}</select></label>
      {selectedMode === "hum" && song.kind === "song" && <p class="bgm-caption">这首歌将使用清唱片段。</p>}
      {song.kind==="song" && <p class="bgm-caption">
        {song.vocal_audio ? "已有纯人声，可清唱。" : "原曲可直接点播。在「管理曲库」提取或导入纯人声后可清唱。"}
        {song.lrc_file ? "已有同步歌词。" : "导入同名 .lrc 可显示同步歌词。"}
      </p>}
      <div class="bgm-row-actions"><button type="button" class="primary-btn" disabled={!activeSessionSignal.value || isBusySignal.value || requesting}
        onClick={async()=>{setRequesting(true);setError("");try {await requestSong(song,selectedMode); onStarted?.();}
          catch {setError("未能点播这首歌，请检查音频后重试。");} finally {setRequesting(false);}}}>开始演唱</button>
        {currentSong.value && <button type="button" onClick={()=>stopSinging()}>停止演唱</button>}</div>
      {song.kind === "song" && <div class="bgm-row-actions" role="group" aria-label="互动玩法">
        <button type="button" class="ghost-btn" disabled={!activeSessionSignal.value || isBusySignal.value || requesting}
          onClick={() => {if (startSongGame("guess")) onStarted?.();}}>随机猜歌</button>
        {ss?.relay_enabled && <button type="button" class="ghost-btn" disabled={!song.lrc_file || !activeSessionSignal.value || isBusySignal.value || requesting}
          onClick={() => {if (startSongGame("relay", song)) onStarted?.();}}>接唱</button>}
        {ss?.duet_enabled && <button type="button" class="ghost-btn" disabled={!activeSessionSignal.value || isBusySignal.value || requesting}
          onClick={() => {if (startSongGame("duet", song)) onStarted?.();}}>合唱</button>}
      </div>}
      {song.kind === "song" && disabledGames && <p class="bgm-caption">{disabledGames}已关闭，可在「管理曲库」的「演唱与处理偏好」开启。</p>}
      {song.kind === "song" && ss?.relay_enabled && !song.lrc_file && <p class="bgm-caption">接唱需要同步歌词。</p>}
      {ss?.duet_enabled && song.kind === "song" && <p class="bgm-caption">
        {song.instrumental_audio ? "合唱会降低原唱，保留伴奏。" : "这首歌没有独立伴奏，合唱时会降低整曲音量。"}
      </p>}
      <div class="song-volume-sliders">
        <BgmLevelSlider label="演唱音量" value={fullVol}
          preview={v => setSingingVolumes(v, undefined)}
          save={volume => saveVolume({volume})} />
        <BgmLevelSlider label="清唱音量" value={acapellaVol}
          preview={v => setSingingVolumes(undefined, v)}
          save={acapella_volume => saveVolume({acapella_volume})} />
      </div>
    </> : !songbookError.value && <>
      <p class="bgm-caption">这个角色还没有歌曲。导入原曲就能点歌，无需安装额外组件。</p>
      <button type="button" class="primary-btn" disabled={importing || switchingCharacterSignal.value || !activeCharacterSignal.value}
        onClick={() => fileInput.current?.click()}>{importing ? "正在导入…" : "导入歌曲"}</button>
      <input ref={fileInput} hidden type="file" multiple accept={songFileTypes} aria-label="导入歌曲和同名歌词"
        onChange={e => {
          const files = Array.from(e.currentTarget.files || []);
          e.currentTarget.value = "";
          void importFirstSongs(files);
        }} />
      <p class="bgm-caption">支持 MP3、WAV、FLAC、OGG。可同时选择同名 .lrc 同步歌词。</p>
    </>}
    {error && <p class="bgm-error" role="alert">{error}</p>}
  </div>;
}
