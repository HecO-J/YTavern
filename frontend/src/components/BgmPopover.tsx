import { useEffect, useId, useLayoutEffect, useRef, useState } from "preact/hooks";
import { bgmLibraryErrorSignal, bgmPlayer, refreshBgmTracks, updateBgmSettings } from "../services/bgmControls";
import { bgmCurrentTrackIdSignal, bgmPlayingSignal, bgmRequestedSignal, bgmTracksSignal, characterGeneration } from "../state/appStore";
import type { BgmSettings } from "../types";
import { uiError } from "../utils/uiError";
import { UiIcon } from "./UiIcon";
import { SongRequestPanel } from "./SongRequestPanel";

export function BgmLevelSlider({label, value, preview, save, setError}: {
  label: string;
  value: number;
  preview?: (value: number) => void;
  save: (value: number) => Promise<boolean | void>;
  setError?: (message: string) => void;
}) {
  const [level, setLevel] = useState(value);
  const saved = useRef(value);
  const editRevision = useRef(0);
  const editing = useRef(false);
  useLayoutEffect(() => {
    saved.current = value;
    if (!editing.current) setLevel(value);
  }, [value]);
  useLayoutEffect(() => () => { editRevision.current++; }, []);
  async function commit(next: number) {
    const revision = editRevision.current;
    setError?.("");
    let ok = false;
    let warning = "";
    try {
      ok = await save(next) !== false;
      if (ok) saved.current = next;
    } catch (error) {
      warning = uiError("音乐设置未能保存，请重试。", error);
    }
    if (revision !== editRevision.current) return;
    editing.current = false;
    if (!ok) {
      // Roll back the live preview and the thumb in the same render as the alert.
      setLevel(saved.current);
      preview?.(saved.current);
      if (warning) setError?.(warning);
    }
  }
  const percent = Math.round(level * 100) + "%";
  return <label class="field-label reading-slider">
    <span>{label}<output>{percent}</output></span>
    <input type="range" min="0" max="1" step="0.01" value={level} aria-label={label} aria-valuetext={percent}
      onInput={e => {
        editRevision.current++;
        editing.current = true;
        const n = Number(e.currentTarget.value);
        setLevel(n);
        preview?.(n);
      }}
      onChange={e => void commit(Number(e.currentTarget.value))} />
  </label>;
}

export function BgmPopover({settings, onOpenSettings, onOpenSongbook}: {
  settings?: BgmSettings;
  onOpenSettings: () => void;
  onOpenSongbook: () => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<"music"|"songs">("music");
  const [mood, setMood] = useState("");
  const [error, setError] = useState("");
  const widget = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const card = useRef<HTMLDivElement>(null);
  const tracks = bgmTracksSignal.value;
  const currentId = bgmCurrentTrackIdSignal.value;
  const current = tracks.find(track => track.id === currentId);
  const moods = [...new Set(tracks.map(track => track.mood_tag).filter(Boolean))];
  const filter = moods.includes(mood) ? mood : "";
  const requested = bgmRequestedSignal.value;
  const playing = bgmPlayingSignal.value;
  const single = settings?.loop_mode === "single";

  useLayoutEffect(() => { if (open) card.current?.focus({preventScroll: true}); }, [open]);
  useEffect(() => {
    if (!open) return;
    const outside = (e: PointerEvent) => {
      if (!widget.current?.contains(e.target as Node)) setOpen(false);
    };
    const hasOpenSelect = () => {
      try { return Boolean(widget.current?.querySelector("select:open")); }
      catch { return false; }
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.defaultPrevented || hasOpenSelect()) return;
      e.preventDefault(); setOpen(false); trigger.current?.focus();
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  async function perform(task: () => Promise<void>, hint: string) {
    setError("");
    try { await task(); return true; }
    catch (err) { setError(uiError(hint, err)); return false; }
  }
  function save(patch: Partial<BgmSettings>) {
    return perform(() => updateBgmSettings(patch), "音乐设置未能保存，请重试。");
  }
  function play(task: () => Promise<void>) {
    void perform(task, "无法播放这首曲目，请检查文件或选择另一首。");
  }

  return <div class="bgm-widget" ref={widget}
    onFocusOut={e => { if (e.relatedTarget && !widget.current?.contains(e.relatedTarget as Node)) setOpen(false); }}
    onKeyDown={e => {
      if (!open || e.key !== "Escape" || e.isComposing) return;
      try { if (widget.current?.querySelector("select:open")) return; } catch { /* ignore */ }
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    }}>
    <button ref={trigger} class="top-tool bgm-toggle" type="button" aria-label="音乐与点歌" title={playing ? "音乐与点歌 · 背景音乐播放中" : "音乐与点歌"}
      aria-expanded={open} aria-controls={open ? id : undefined} aria-haspopup="dialog" data-playing={playing}
      onClick={() => setOpen(!open)}><UiIcon name="music" /><span>音乐与点歌</span></button>
    {open && <div class="bgm-card" ref={card} role="dialog" aria-label="音乐与点歌" id={id} tabIndex={-1}>
      <div class="song-menu-tabs" role="group" aria-label="音乐面板">
        <button aria-label="切换到背景音乐" aria-pressed={tab==="music"} onClick={()=>setTab("music")}>背景音乐</button>
        <button aria-pressed={tab==="songs"} onClick={()=>setTab("songs")}>点歌</button>
      </div>
      {tab==="songs" ? <SongRequestPanel key={characterGeneration.value} onManage={()=>{trigger.current?.focus();setOpen(false);onOpenSongbook();}} onStarted={()=>setOpen(false)} /> : <>
      <header class="bgm-heading"><h2>背景音乐</h2>
        <button type="button" class="ghost-btn" onClick={() => {
          trigger.current?.focus();
          setOpen(false);
          onOpenSettings();
        }}>管理歌单</button>
      </header>
      {bgmLibraryErrorSignal.value && <div class="bgm-error" role="alert">{bgmLibraryErrorSignal.value}
        <button type="button" onClick={() => void refreshBgmTracks().catch(() => {})}>重试</button></div>}
      {tracks.length === 0 ? !bgmLibraryErrorSignal.value && <p class="bgm-caption">想听背景音乐？在「管理歌单」里导入本地音乐。想让角色唱歌？切换到「点歌」。</p> : <>
        <div class="bgm-now"><small>{playing ? "正在播放" : requested ? "等待恢复播放" : current ? "已暂停" : "当前曲目"}</small>
          <strong>{(current || tracks[0]).title}</strong></div>
        <div class="bgm-transport">
          <button type="button" aria-label="上一首" title="上一首" onClick={() => play(() => bgmPlayer.prev())}><UiIcon name="previous" /></button>
          <button type="button" class="primary-btn" aria-label={requested ? "暂停" : "播放"} title={requested ? "暂停" : "播放"}
            onClick={() => requested ? bgmPlayer.pause() : play(() => bgmPlayer.play())}><UiIcon name={requested ? "pause" : "play"} /></button>
          <button type="button" aria-label="下一首" title="下一首" onClick={() => play(() => bgmPlayer.next())}><UiIcon name="next" /></button>
          <button type="button" class="bgm-loop" aria-label="单曲循环" aria-pressed={single} title={single ? "切换为列表循环" : "切换为单曲循环"}
            onClick={() => save({loop_mode: single ? "list" : "single"})}>{single ? "单曲循环" : "列表循环"}</button>
        </div>
        <BgmLevelSlider label="音乐音量" value={settings?.volume ?? .35}
          preview={v => bgmPlayer.setVolume(v)} save={volume => updateBgmSettings({volume})} setError={setError} />
        <div class="bgm-list-head"><span>歌单</span>
          {moods.length > 0 && <select aria-label="按心情筛选" value={filter} onChange={e => setMood(e.currentTarget.value)}>
            <option value="">全部心情</option>
            {moods.map(tag => <option key={tag} value={tag}>{tag}</option>)}
          </select>}
        </div>
        <ul class="bgm-picks">{tracks.filter(track => !filter || track.mood_tag === filter).map(track =>
          <li key={track.id}><button type="button" aria-pressed={track.id === currentId}
            onClick={() => play(() => bgmPlayer.play(track.id))}>{track.title}</button></li>)}</ul>
      </>}
      {error && <p class="bgm-error" role="alert">{error}</p>}
      </>}
    </div>}
  </div>;
}
