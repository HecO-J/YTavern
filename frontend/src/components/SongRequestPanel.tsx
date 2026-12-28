import {useMemo, useRef, useState} from "preact/hooks";
import {activeCharacterSignal, activeSessionSignal, captureCharacterContext, configSignal, isBusySignal, patchCurrentConfig, switchingCharacterSignal} from "../state/appStore";
import {indexSongs, requestedSongId, searchSongs} from "./settings/useSongSelection";
import {useSongImport, songFileTypes} from "../services/songImport";
import {currentSong, pendingSong, refreshSongbook, setSingingVolumes, songbook, songbookError, stopSinging} from "../services/singingControls";
import type {SongMode} from "../services/apiSongs";
import {BgmLevelSlider} from "./BgmPopover";
import {modeNames, playNextQueuedSong, playRequest, queueLimit, queueSong, recentSongIds, songModes, songQueue, songRound, startSongGame} from "../services/songGames";

// Opening settings unmounts the popover before the songbook renders.
function manageTrack(id: string, open: () => void) {
  const current = captureCharacterContext();
  requestedSongId.value = id;
  open();
  const observer = new MutationObserver(() => {
    if (!current()) { stop(); return; }
    const toggle = document.querySelector<HTMLButtonElement>(`.song-row[data-song-id="${CSS.escape(id)}"] .song-row-toggle`);
    if (!toggle) return;
    stop();
    if (toggle.getAttribute("aria-expanded") !== "true") toggle.click();
    toggle.focus({preventScroll: true});
    toggle.scrollIntoView({block:"center"});
  });
  const timer = window.setTimeout(stop, 4000);
  function stop() {
    observer.disconnect();
    window.clearTimeout(timer);
    if (requestedSongId.peek() === id) requestedSongId.value = "";
  }
  observer.observe(document.body, {childList:true, subtree:true});
}

export function SongImportStatus({importing, report, retry}: ReturnType<typeof useSongImport>) {
  if (!report) return null;
  return <div style={{overflowWrap:"anywhere"}}>
    {!!report.processed || importing ? <p class="bgm-caption" role="status">
      {importing ? "正在导入" : "导入结束"} {report.processed}/{report.total} · 成功 {report.succeeded} 个文件
      {report.notice && <> · <span>{report.notice}</span></>}
    </p> : null}
    {report.error && <p role="alert" class="bgm-error">{report.failed.length > 0 && "导入歌曲失败。"}{report.error}</p>}
    {!!report.failed.length && <>
      <details><summary>失败文件（{report.failed.length}）</summary>
        <ul>{report.failed.map((file, i) => <li key={i}>{file.name}</li>)}</ul>
      </details>
      <button type="button" disabled={importing} onClick={retry}>仅重试失败文件</button>
    </>}
  </div>;
}

export function SongRequestPanel({onManage, onStarted}:{onManage:()=>void; onStarted?:()=>void}) {
  const [id,select] = useState("");
  const [query, setQuery] = useState("");
  const [mode,setMode] = useState<SongMode>("full");
  const [requesting,setRequesting] = useState(false);
  const importer = useSongImport(activeCharacterSignal.value?.id ?? "", true);
  const fileInput = useRef<HTMLInputElement>(null);
  const [error,setError] = useState("");
  const entries = songbook.value;
  const index = useMemo(() => indexSongs(entries), [entries]);
  const matches = useMemo(() => searchSongs(index, query), [index, query]);
  const options = useMemo(() => matches.map(row => <option key={row.id} value={row.id}>{row.title}</option>), [matches]);
  const selected = index.byId.get(id);
  const song = selected && matches.includes(selected) ? selected : matches[0];
  const canGuess = useMemo(() => entries.some(s => s.kind === "song" && (s.full_audio || s.vocal_audio)), [entries]);
  const allowed = song ? songModes(song) : [];
  const selectedMode = allowed.includes(mode) ? mode : allowed[0];
  const recent = recentSongIds.value.flatMap(id => index.byId.get(id) ?? []);
  const queue = songQueue.value;
  const disabled = !activeSessionSignal.value || isBusySignal.value || switchingCharacterSignal.value || requesting;
  async function play(next = false) {
    const current = captureCharacterContext(activeSessionSignal.peek()?.id);
    setRequesting(true);
    setError("");
    try {
      const started = next ? await playNextQueuedSong() : await playRequest(song, selectedMode);
      if (current()) {
        if (started) onStarted?.();
        else setError("未能开始演唱，请稍后重试。");
      }
    } catch {
      if (current()) setError("未能点播这首歌，请检查音频后重试。");
    } finally { setRequesting(false); }
  }
  const ss = configSignal.value?.singing_settings;
  const fullVol = ss?.volume ?? 0.72;
  const acapellaVol = ss?.acapella_volume ?? 0.55;
  const disabledGames = [!ss?.relay_enabled && "接唱", !ss?.duet_enabled && "合唱"].filter(Boolean).join("、");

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
    <SongImportStatus {...importer} />
    {songbookError.value && <p role="alert">{songbookError.value}<button type="button" onClick={()=>void refreshSongbook()}>重试</button></p>}
    {!!entries.length && <>
      <label class="field-label">搜索歌曲<input type="search" placeholder="曲名或别名" value={query}
        onInput={e=>{setQuery(e.currentTarget.value);setError("");}}/></label>
      {!!recent.length && <div class="bgm-row-actions"><small>最近点过</small>
        {recent.map(row => <button key={row.id} type="button" class="ghost-btn" style={{maxWidth:"100%", overflowWrap:"anywhere"}}
          onClick={()=>{setQuery("");select(row.id);setError("");}}>{row.title}</button>)}
      </div>}
      {!!queue.length && <details>
        <summary>下一首 · {index.byId.get(queue[0].id)?.title}（本次对话 {queue.length}/{queueLimit}）</summary>
        {queue.map((item,position) => <div class="bgm-row-actions" key={position}>
          <span style={{overflowWrap:"anywhere"}}>{position+1}. {index.byId.get(item.id)?.title} · {modeNames[item.mode]}</span>
          <button type="button" disabled={requesting} aria-label={`移除第 ${position+1} 首`}
            onClick={()=>{songQueue.value=queue.filter(row=>row!==item);}}>移除</button>
        </div>)}
        <button type="button" disabled={disabled || !!songRound.value || !!pendingSong.value}
          onClick={()=>void play(true)}>播放下一首</button>
        <small> 点播自然结束且没有输入、录音或回复时自动接唱。可手动播放，切换对话或分支后清空。</small>
      </details>}
    </>}
    {song ? <>
      <label class="field-label">曲目<select value={song.id} onChange={e=>{select(e.currentTarget.value); setError("");}}>
        {options}</select></label>
      <label class="field-label">唱法<select value={selectedMode} onChange={e=>setMode(e.currentTarget.value as SongMode)}>
        {allowed.map(m=><option value={m} key={m}>{modeNames[m]}</option>)}</select></label>
      {selectedMode === "hum" && song.kind === "song" && <p class="bgm-caption">这首歌将使用清唱片段。</p>}
      {song.kind==="song" && <p class="bgm-caption">
        {song.vocal_audio ? "已有纯人声，可清唱。" : "原曲可直接点播。在「管理曲库」提取或导入纯人声后可清唱。"}
        {song.lrc_file ? "已有同步歌词。" : "接唱和字幕需要同步歌词，可导入 .lrc 或对轴。"}
        {!song.vocal_audio && "哼唱也需要纯人声。"}
        {(!song.lrc_file || !song.vocal_audio) && <button type="button" class="ghost-btn"
          onClick={()=>manageTrack(song.id, onManage)}>管理这首歌</button>}
      </p>}
      <div class="bgm-row-actions"><button type="button" class="primary-btn" aria-label="开始演唱" disabled={disabled}
        onClick={()=>void play()}>立即唱</button>
        <button type="button" disabled={disabled || queue.length >= queueLimit}
          onClick={()=>queueSong(song,selectedMode)}>{queue.length >= queueLimit ? "队列已满" : "接着唱"}</button>
        {currentSong.value && <button type="button" onClick={()=>stopSinging()}>停止演唱</button>}</div>

      {song.kind === "song" && disabledGames && <p class="bgm-caption">{disabledGames}已关闭，可在「管理曲库」的「演唱与处理偏好」开启。</p>}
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
    </> : entries.length ? <p role="status">没有匹配的曲目。<button type="button" onClick={()=>setQuery("")}>清除搜索</button></p> : !songbookError.value && <>
      <p class="bgm-caption">这个角色还没有歌曲。导入原曲就能点歌，无需安装额外组件。</p>
      <button type="button" class="primary-btn" disabled={importer.importing || switchingCharacterSignal.value || !activeCharacterSignal.value}
        onClick={() => fileInput.current?.click()}>{importer.importing ? "正在导入…" : "导入歌曲"}</button>
      <input ref={fileInput} hidden type="file" multiple accept={songFileTypes} aria-label="导入歌曲和同名歌词"
        onChange={e => {
          const files = Array.from(e.currentTarget.files || []);
          e.currentTarget.value = "";
          void importer.upload(files, "song");
        }} />
      <p class="bgm-caption">支持 MP3、WAV、FLAC、OGG。可同时选择同名 .lrc 同步歌词。</p>
    </>}
    {canGuess && <div class="bgm-row-actions" role="group" aria-label="互动玩法">
      <button type="button" class="ghost-btn" disabled={disabled}
        onClick={() => {if (startSongGame("guess")) onStarted?.();}}>随机猜歌</button>
      {song?.kind === "song" && ss?.relay_enabled && <button type="button" class="ghost-btn" disabled={!song.lrc_file || disabled}
        onClick={() => {if (startSongGame("relay", song)) onStarted?.();}}>接唱</button>}
      {song?.kind === "song" && ss?.duet_enabled && <button type="button" class="ghost-btn" disabled={disabled}
        onClick={() => {if (startSongGame("duet", song)) onStarted?.();}}>合唱</button>}
    </div>}
    {error && <p class="bgm-error" role="alert">{error}</p>}
  </div>;
}
