import {useEffect, useRef, useState} from "preact/hooks";
import {getSongDraft, songDraftKey} from "./songDraftStore";
import {alignmentFailure, apiSongs, type LrcLine, type SeparationStatus, type SongEntry, type VocalMouth} from "../../services/apiSongs";
import {vocalFrameAt} from "../../services/songPlayer";
import {addSongTrackToBgm, deleteBgmTrack} from "../../services/bgmControls";
import {
  currentSong,
  previewHighlight,
  previewTrack,
  previewTrackKind,
  seekSong,
  singingStatus,
  songbook,
  stopDeletedSongs,
  songPaused,
  songTime,
  stopSinging,
  toggleSongPause,
} from "../../services/singingControls";
import {bgmTracksSignal, isBusySignal, switchingCharacterSignal} from "../../state/appStore";
import {ConfirmDeleteButton} from "./SettingsShared";

// Remounted rows reconcile immediately, even while the post-write list is
// pending. Publish just the saved fields against the same recording.
function publishSongEdit(song: SongEntry, patch: Partial<SongEntry>) {
  const rows = songbook.peek();
  const index = rows.findIndex(row => row.id === song.id && row.character_id === song.character_id);
  if (index < 0 || songDraftKey(rows[index]) !== songDraftKey(song)) return;
  const row = rows[index];
  if ("vocal_offset_ms" in patch &&
      (row.vocal_audio !== song.vocal_audio || row.vocal_revision !== song.vocal_revision)) return;
  const next = rows.slice();
  next[index] = {...row, ...patch};
  songbook.value = next;
}

function formatDuration(seconds?: number) {
  if (!seconds || !Number.isFinite(seconds)) return "0:00";
  const total = Math.max(0, Math.round(seconds));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function formatMmSs(seconds: number) {
  const total = Math.max(0, Math.floor(seconds));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

const TRACK_LABELS: Record<string, string> = {
  full: "原曲",
  vocal: "纯人声",
  vocal_raw: "清唱原版",
  instrumental: "纯伴奏",
};

function OffsetPreview({song, start, end, offset, reset}: {
  song: SongEntry; start: number; end: number; offset: number; reset: () => void;
}) {
  const saved = song.vocal_offset_ms ?? 0;
  // Keep the same mix segment for both sides of the comparison.
  const from = Math.max(0, start - saved / 1000);
  const to = Math.min(song.duration_s, end - saved / 1000);
  const [preview, setPreview] = useState<typeof currentSong.value>(null);
  const [compare, setCompare] = useState(false);
  const [curve, setCurve] = useState<VocalMouth>();
  const [error, setError] = useState("");
  const playing = !!preview && currentSong.value === preview;
  useEffect(() => {
    if (!preview) return;
    const controller = new AbortController();
    const {signal} = controller;
    setError("");
    setCurve(undefined);
    void apiSongs.vocalMouth(song.character_id, song.id, signal).then(data => {
      if (signal.aborted) return;
      if (!data.levels?.length) throw Error();
      setCurve(data);
    }).catch(() => { if (!signal.aborted) setError("口型曲线读取失败，请停止后重新试听。"); });
    const detach = songTime.subscribe(time => {
      if (currentSong.peek() === preview && !songPaused.peek() && time >= preview.end_s - 0.12) {
        seekSong(preview.start_s);
      }
    });
    return () => {
      controller.abort();
      detach();
      if (currentSong.peek() === preview) stopSinging();
    };
  }, [preview]);
  useEffect(() => {
    if (!playing) { setPreview(null); setCompare(false); }
  }, [playing]);
  const actual = compare ? saved : offset;
  const level = playing ? vocalFrameAt(curve, songTime.value, actual)?.vocalLevel ?? 0 : 0;
  return <>
    <div class="bgm-row-actions">
      <button type="button" disabled={!playing && (!(to - from >= 0.5) || isBusySignal.value || switchingCharacterSignal.value)}
        onClick={() => {
          if (playing) { setPreview(null); return; }
          const before = currentSong.peek();
          previewTrack(song, "full", from, to);
          const cue = currentSong.peek();
          if (cue && cue !== before && !cue.cue_id && cue.song_id === song.id) setPreview(cue);
        }}>{playing ? "停止循环" : "循环试听选段"}</button>
      <button type="button" disabled={!playing || offset === saved} aria-pressed={compare}
        onClick={() => setCompare(!compare)}>{compare ? "对比调整值" : "对比原值"}</button>
      <button type="button" disabled={offset === saved} onClick={() => { setCompare(false); reset(); }}>恢复已保存偏移</button>
    </div>
    <p class="bgm-caption">已保存 {saved} ms。试听时拖动滑块，观察下方开口幅度。保存后才应用到舞台。</p>
    {playing && (error ? <p role="alert">{error}</p> : !curve ? <p role="status">读取口型中…</p> :
      <label>口型预览 · {compare ? "原值" : "调整值"} {actual} ms{" "}
        <svg width="44" height="28" viewBox="0 0 44 28" style={{verticalAlign:"middle"}} aria-hidden="true">
          <ellipse cx="22" cy="14" rx="17" ry={1+level*11} fill="currentColor"/>
        </svg>
        <meter min={0} max={1} value={level}/>
      </label>)}
  </>;
}

function TrackPreview({playingCue, activeTrackLabel}: {
  playingCue: NonNullable<typeof currentSong.value>; activeTrackLabel: string;
}) {
  const [scrubTime, setScrubTime] = useState<number | null>(null);
  return (
    <div class="song-preview-bar" role="region" aria-label="试听控制">
      <span class="song-preview-tag">
        {`${singingStatus.value} · ${activeTrackLabel}`}
      </span>
      <button type="button" class="ghost-btn" onClick={() => toggleSongPause()}>
        {songPaused.value ? "继续" : "暂停"}
      </button>
      <input
        type="range"
        class="song-preview-seek"
        aria-label="试听进度"
        min={playingCue.start_s}
        max={Math.max(playingCue.start_s + 0.1, playingCue.end_s)}
        step={0.1}
        value={Math.min(playingCue.end_s, Math.max(playingCue.start_s, scrubTime ?? songTime.value))}
        onInput={e => setScrubTime(Number(e.currentTarget.value))}
        onChange={e => {
          const target = Number(e.currentTarget.value);
          setScrubTime(null);
          seekSong(target);
        }}
      />
      <span class="song-preview-time">
        {formatMmSs(scrubTime ?? songTime.value)} / {formatMmSs(playingCue.end_s)}
      </span>
      <button type="button" class="ghost-btn" onClick={() => { setScrubTime(null); stopSinging(); }}>
        停止
      </button>
    </div>
  );
}

export function SongTrackCard({
  song,
  index,
  total,
  busy,
  isQueuedJob,
  status,
  useCpu,
  pauseTtsForGpu,
  onPickAttachment,
  onSeparate,
  onDereverb,
  onInstallDereverb,
  onStartLyricsJob,
  onLyricsQueued,
  onMove,
  onDeleteSong,
  change,
}: {
  song: SongEntry;
  index: number;
  total: number;
  busy: boolean;
  isQueuedJob: boolean;
  status: SeparationStatus | null;
  useCpu: boolean;
  pauseTtsForGpu: boolean;
  onPickAttachment: (type: "vocal" | "lrc", songId: string) => void;
  onSeparate: (song: SongEntry, overwrite: boolean) => void;
  onDereverb: (song: SongEntry, overwrite: boolean) => void;
  onInstallDereverb: () => void;
  onStartLyricsJob: (song: SongEntry, stage: "transcribe" | "align", audioSource?: "auto" | "vocal" | "full", afterSave?: boolean) => void;
  onLyricsQueued: () => void;
  onMove: (song: SongEntry, nextIndex: number) => void;
  onDeleteSong: (song: SongEntry) => Promise<void>;
  change: (op: () => Promise<unknown>, okText?: string, bgm?: boolean) => Promise<void>;
}) {
  const draft = getSongDraft(song);
  const {title, aliases, start, end, spontaneous, offsetMs, rawLyrics} = draft.values.value;
  const dirty = draft.dirty.value;
  const dirtyLyrics = dirty.lyrics;
  const alignment = draft.alignment.value;
  const setStart = (value: string) => draft.edit("start", value);
  const setEnd = (value: string) => draft.edit("end", value);
  const setOffsetMs = (value: number) => draft.edit("offsetMs", value);
  const [alignInfo, setAlignInfo] = useState("");
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorLoading, setEditorLoading] = useState(false);
  const lyricsRead = useRef(0);
  const [readError, setReadError] = useState("");
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [parsedLines, setParsedLines] = useState<(LrcLine & {clip_start_s?: number; clip_end_s?: number})[]>([]);
  const [hasBackup, setHasBackup] = useState(false);
  const [forceFullAudio, setForceFullAudio] = useState(false);
  const [clipVocalVersion, setClipVocalVersion] = useState<"vocal_raw" | "vocal">("vocal");
  async function loadLyricsEditor() {
    const read = ++lyricsRead.current;
    const revision = draft.snapshot();
    setReadError("");
    setEditorLoading(!draft.values.peek().rawLyrics && !draft.dirty.peek().lyrics);
    try {
      const payload = await apiSongs.lyrics(song.character_id, song.id);
      if (read !== lyricsRead.current || !draft.reconcileLyrics(revision, payload.raw_text ?? "")) return;
      setParsedLines((payload.clip_lines ?? payload.lyrics ?? []).filter(line => !line.is_meta && line.text));
      setHasBackup(!!payload.has_backup);
    } catch (error) {
      if (read === lyricsRead.current) setReadError("歌词读取失败，已保留当前内容。");
      throw error;
    } finally {
      if (read === lyricsRead.current) setEditorLoading(false);
    }
  }

  useEffect(() => { setAlignInfo(""); }, [song.vocal_audio, song.vocal_revision]);
  const isActiveJob = status?.active_song_id === song.id;
  useEffect(() => {
    if (editorOpen) void loadLyricsEditor().catch(() => {});
    return () => { ++lyricsRead.current; };
  }, [editorOpen, song.lrc_file, song.plain_draft, song.lyrics_mode, isActiveJob, draft.refreshLyrics.value]);

  function saveLyrics(align: boolean) {
    void change(async () => {
      const at = draft.snapshot();
      const result = await apiSongs.editLyrics(song.character_id, song.id, {
        text: rawLyrics, align, ...(align ? {
          prefer_cpu: useCpu, pause_tts_for_gpu: pauseTtsForGpu, audio_source: lyricsSourceChoice,
        } : {}),
      });
      if (result.lyrics_saved === false) throw new Error(result.error || "歌词保存失败，请重试。");
      draft.commit(at, {rawLyrics});
      draft.alignment.value = null;
      if (align) {
        const message = alignmentFailure(result);
        if (message) {
          draft.alignment.value = {message, afterSave: true, source: lyricsSourceChoice};
          return "歌词已保存，对轴未排队";
        }
        onLyricsQueued();
        return draft.dirty.peek().lyrics ? "上一稿已加入对轴队列，当前修改尚未保存" : "歌词已保存并加入字字对轴队列";
      }
      if (draft.dirty.peek().lyrics) return "上一稿已保存，当前修改尚未保存";
      try { await loadLyricsEditor(); }
      catch { return "歌词已保存，刷新列表失败"; }
      return "歌词已保存";
    });
  }

  function saveInfo(rangeOnly = false) {
    void change(async () => {
      const at = draft.snapshot();
      const names = aliases.split(/[,，、\n]/).map(a => a.trim()).filter(Boolean);
      const result = await apiSongs.edit(song.character_id, song.id, {
        ...(!rangeOnly ? {title: title.trim(), aliases: names, allow_spontaneous: spontaneous} : {}),
        ...(changedRange ? {highlight_start_s: startNum, highlight_end_s: endNum} : {}),
      });
      const info = rangeOnly ? null : {title: result.title ?? title.trim(), aliases: result.aliases ?? names,
        allow_spontaneous: result.allow_spontaneous ?? spontaneous};
      const range = changedRange ? {highlight_start_s: result.highlight_start_s ?? startNum,
        highlight_end_s: result.highlight_end_s ?? endNum} : null;
      draft.commit(at, {
        ...(info && {title: info.title, aliases: info.aliases.join("，"), spontaneous: info.allow_spontaneous}),
        ...(range && {start: String(range.highlight_start_s), end: String(range.highlight_end_s)}),
      });
      publishSongEdit(song, {...info, ...range});
    }, rangeOnly ? "已锁定清唱选段" : "曲目信息已保存", !rangeOnly && !!(fullBgm || instBgm));
  }

  const duration = song.vocal_duration_s || song.duration_s;
  const startNum = Number(start);
  const endNum = Number(end);
  const validRange = start.trim() && end.trim() && startNum >= 0 && endNum > startNum && endNum <= duration + 0.01;
  const changedRange = song.kind === "song" && dirty.range;

  const bgmList = bgmTracksSignal.value;
  const instBgm = bgmList.find(t => t.source === "song" && t.song_id === song.id && t.song_track === "instrumental");
  const fullBgm = bgmList.find(t => t.source === "song" && t.song_id === song.id && t.song_track === "full");
  useEffect(() => {
    if (isActiveJob && status?.active_stage === "align") draft.alignment.value = null;
  }, [draft, isActiveJob, status?.active_stage]);
  const playingCue = currentSong.value;
  const isPlayingThis = playingCue?.song_id === song.id;
  const hasDualVocal = Boolean(song.vocal_audio && song.vocal_dereverbed && song.vocal_raw_backup);
  const effectiveClipTrack: "vocal" | "vocal_raw" | "full" = !song.vocal_audio
    ? "full"
    : hasDualVocal
      ? clipVocalVersion
      : "vocal";
  const activeTrackLabel = previewTrackKind.value
    ? (previewTrackKind.value === "vocal" && hasDualVocal
        ? "去混响版"
        : TRACK_LABELS[previewTrackKind.value] || "音频")
    : (playingCue?.mode === "acapella" ? "清唱" : "演唱");

  useEffect(() => {
    if (!hasDualVocal) setClipVocalVersion("vocal");
  }, [hasDualVocal]);

  function selectClipVocalVersion(next: "vocal_raw" | "vocal") {
    setClipVocalVersion(next);
    if (
      isPlayingThis &&
      validRange &&
      (previewTrackKind.value === "vocal" || previewTrackKind.value === "vocal_raw")
    ) {
      previewHighlight(song, startNum, endNum, next);
    }
  }

  const vocalLabel = !song.vocal_audio
    ? "未提取"
    : song.vocal_dereverbed
      ? "干声（已去混响）"
      : song.vocal_source === "manual"
        ? "手动导入"
        : song.separator_model
          ? `已分离（${song.separator_model}）`
          : "已分离";
  const hasLyrics = Boolean(song.lrc_file || song.plain_draft);
  const lyricsLabel = song.plain_draft
    ? "纯文本草稿，待对轴"
    : !song.lrc_file
    ? "未导入"
    : song.lyrics_mode === "word"
      ? "逐字歌词"
      : "逐行歌词";
  const lyricsSourceChoice: "auto" | "full" = forceFullAudio ? "full" : "auto";

  const stageLabel =
    status?.active_stage === "transcribe"
      ? "正在生成歌词"
      : status?.active_stage === "align"
        ? "正在字字对轴"
        : status?.active_stage === "dereverb"
          ? "正在清唱去混响"
          : "正在提取人声";

  return (
    <div class="song-track-card">
      {isPlayingThis && playingCue && <TrackPreview playingCue={playingCue} activeTrackLabel={activeTrackLabel} />}
      <p class="bgm-caption" role="status">
        {dirty.info ? "基本信息未保存" : "基本信息已保存"}
        {(hasLyrics || editorOpen || dirtyLyrics) && (dirtyLyrics ? " · 歌词未保存" : hasLyrics ? " · 歌词已保存" : "")}
        {song.kind === "song" && (dirty.range ? " · 选段未保存" : " · 选段已保存")}
        {song.vocal_source === "manual" && (dirty.offset ? " · 偏移未保存" : " · 偏移已保存")}
      </p>

      {isActiveJob && (
        <p class="bgm-caption song-active-hint">
          {stageLabel} · {(status?.progress ?? 0) === 0 && status?.active_detail ? status.active_detail : `${status?.progress ?? 0}%`}
          {isQueuedJob ? "（完成后将继续下一阶段）" : ""}
        </p>
      )}
      {isQueuedJob && !isActiveJob && <p class="bgm-caption song-active-hint">排队等待处理…</p>}

      <div class="song-subtracks" aria-label="轨道管理">
        <div class="song-subtrack-row">
          <div class="song-subtrack-meta">
            <strong>原曲</strong>
            <small>{formatDuration(song.duration_s)}</small>
          </div>
          <div class="bgm-row-actions">
            <button type="button" disabled={busy} onClick={() => previewTrack(song, "full")}>试听</button>
            {fullBgm ? (
              <button
                type="button"
                class="song-bgm-active"
                disabled={busy}
                onClick={() => void change(() => deleteBgmTrack(fullBgm.id), "已从背景音乐移出")}
              >
                移出原曲BGM
              </button>
            ) : (
              <button
                type="button"
                disabled={busy}
                onClick={() => void change(() => addSongTrackToBgm(song.id, "full"), "原曲已加入背景音乐")}
              >
                原曲入BGM
              </button>
            )}
          </div>
        </div>

        {song.kind === "song" && (
          <div class="song-subtrack-row">
            <div class="song-subtrack-meta">
              <strong>纯人声</strong>
              <small>{vocalLabel}</small>
            </div>
            <div class="bgm-row-actions">
              {song.vocal_audio && (hasDualVocal ? (
                <>
                  <button
                    type="button"
                    class={isPlayingThis && previewTrackKind.value === "vocal_raw" ? "song-bgm-active" : undefined}
                    aria-pressed={isPlayingThis && previewTrackKind.value === "vocal_raw"}
                    disabled={busy}
                    onClick={() => previewTrack(song, "vocal_raw")}
                  >
                    试听清唱原版
                  </button>
                  <button
                    type="button"
                    class={isPlayingThis && previewTrackKind.value === "vocal" ? "song-bgm-active" : undefined}
                    aria-pressed={isPlayingThis && previewTrackKind.value === "vocal"}
                    disabled={busy}
                    onClick={() => previewTrack(song, "vocal")}
                  >
                    试听去混响版
                  </button>
                </>
              ) : (
                <button type="button" disabled={busy} onClick={() => previewTrack(song, "vocal")}>试听</button>
              ))}
              {status?.runtime_installed && (
                <button
                  type="button"
                  disabled={busy || isActiveJob || isQueuedJob}
                  onClick={() => onSeparate(song, !!song.vocal_audio)}
                >
                  {song.vocal_status === "error"
                    ? "重试提取"
                    : song.vocal_audio
                      ? "重新提取"
                      : "提取纯人声"}
                </button>
              )}
              {song.vocal_audio && status?.dereverb_installed && (
                <>
                  <button
                    type="button"
                    disabled={busy || isActiveJob || isQueuedJob}
                    onClick={() => onDereverb(song, !!song.vocal_dereverbed)}
                  >
                    {song.vocal_dereverbed ? "重新去混响" : "清唱去混响"}
                  </button>
                  {song.vocal_raw_backup && (
                    <button
                      type="button"
                      disabled={busy || isActiveJob || isQueuedJob}
                      onClick={() =>
                        void change(async () => {
                          if (currentSong.peek()?.song_id === song.id) stopSinging();
                          await apiSongs.restoreVocal(song.character_id, song.id);
                        }, "已还原去混响前原人声")
                      }
                    >
                      还原原人声
                    </button>
                  )}
                </>
              )}
              {song.vocal_audio && status?.runtime_installed && status.dereverb_installed === false && status.installation?.state !== "local_required" && (
                <button
                  type="button"
                  disabled={busy || status.installation?.state === "running"}
                  onClick={() => onInstallDereverb()}
                >
                  安装去混响
                </button>
              )}
            </div>
          </div>
        )}

        {song.kind === "song" && (
          <div class="song-subtrack-row">
            <div class="song-subtrack-meta">
              <strong>纯伴奏</strong>
              <small>{song.instrumental_audio ? formatDuration(song.instrumental_duration_s || song.duration_s) : "提取人声后自动生成"}</small>
            </div>
            <div class="bgm-row-actions">
              {song.instrumental_audio && (
                <>
                  <button type="button" disabled={busy} onClick={() => previewTrack(song, "instrumental")}>试听</button>
                  {instBgm ? (
                    <button
                      type="button"
                      class="song-bgm-active"
                      disabled={busy}
                      onClick={() => void change(() => deleteBgmTrack(instBgm.id), "已从背景音乐移出")}
                    >
                      移出伴奏BGM
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void change(() => addSongTrackToBgm(song.id, "instrumental"), "纯伴奏已加入背景音乐")}
                    >
                      伴奏入BGM
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        )}

        <div class="song-subtrack-row">
          <div class="song-subtrack-meta">
            <strong>歌词</strong>
            <small>{lyricsLabel}</small>
          </div>
          <div class="bgm-row-actions">
            <button
              type="button"
              disabled={busy}
              onClick={() => onPickAttachment("lrc", song.id)}
            >
              {hasLyrics ? "替换歌词" : "导入歌词"}
            </button>
            <button
              type="button"
              aria-expanded={editorOpen}
              onClick={() => setEditorOpen(open => !open)}
            >
              编辑 / 选段
            </button>
            {status?.lyrics_installed && (
              <>
                <button
                  type="button"
                  disabled={busy || isActiveJob || isQueuedJob}
                  onClick={() => onStartLyricsJob(song, "transcribe", lyricsSourceChoice)}
                >
                  AI 生成歌词
                </button>
                {hasLyrics && (
                  <button
                    type="button"
                    disabled={busy || isActiveJob || isQueuedJob}
                    onClick={() => onStartLyricsJob(song, "align", lyricsSourceChoice)}
                  >
                    字字对轴
                  </button>
                )}
              </>
            )}
          </div>
        </div>
        {song.kind === "song" && !song.vocal_audio && status?.lyrics_installed && (
          <p class="bgm-caption song-vocal-tip">提示：先提取纯人声再生成或字字对轴，准确度会明显更高。</p>
        )}
      </div>

      {alignment && <div role="alert" class="bgm-error">
        <span>{alignment.afterSave ? "歌词已保存，对轴未排队。" : "对轴未排队。"}{alignment.message}</span>
        {dirtyLyrics && " 当前修改尚未保存，重试只处理已保存的版本。"}
        <button type="button" disabled={busy || isActiveJob || isQueuedJob}
          onClick={() => onStartLyricsJob(song, "align", alignment.source, alignment.afterSave)}>重试对轴</button>
      </div>}
      {editorOpen && (
        <div class="song-lyrics-editor" aria-label="歌词编辑与选段">
          {readError && <p role="alert" class="bgm-error">{readError}
            <button type="button" onClick={() => void loadLyricsEditor().catch(() => {})}>重读歌词</button>
          </p>}
          {editorLoading ? (
            <p class="bgm-caption">正在读取歌词…</p>
          ) : (
            <>
              <label class="field-label">
                歌词内容（可粘贴纯文本或 LRC 时间轴，改错字后可重新字字对轴）
                <textarea
                  aria-label="歌词文本"
                  rows={6}
                  value={rawLyrics}
                  onInput={e => draft.edit("rawLyrics", e.currentTarget.value)}
                />
              </label>
              <div class="bgm-row-actions">
                <button
                  type="button"
                  disabled={busy || !rawLyrics.trim()}
                  onClick={() => saveLyrics(false)}
                >
                  直接保存歌词
                </button>
                {status?.lyrics_installed && (
                  <button
                    type="button"
                    class="primary-btn"
                    disabled={busy || !rawLyrics.trim() || isActiveJob || isQueuedJob}
                    onClick={() => saveLyrics(true)}
                  >
                    保存并字字对轴
                  </button>
                )}
                {hasBackup && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() =>
                      void change(async () => {
                        const revision = draft.snapshot();
                        await apiSongs.restoreLyrics(song.character_id, song.id);
                        draft.alignment.value = null;
                        if (revision.rawLyrics !== draft.snapshot().rawLyrics) return "已还原上次歌词，当前修改尚未保存";
                        draft.commit(revision, {rawLyrics: ""});
                        await loadLyricsEditor();
                        return "已还原上次歌词";
                      }, "已还原上次歌词")
                    }
                  >
                    还原上次歌词
                  </button>
                )}
                {song.vocal_audio && status?.lyrics_installed && (
                  <label class="song-inline-check">
                    <input
                      type="checkbox"
                      checked={forceFullAudio}
                      onChange={e => setForceFullAudio(e.currentTarget.checked)}
                    />{" "}
                    改用原曲对轴
                  </label>
                )}
              </div>

              {song.kind === "song" && (song.vocal_audio || parsedLines.length > 0) && (
                <div class="song-clip-picker">
                  <div class="song-clip-picker-head">
                    <p class="bgm-caption">
                      清唱选段 · {changedRange ? "待保存" : song.highlight_manual ? "已锁定" : "自动"}{" "}
                      {formatMmSs(Number.isFinite(startNum) ? startNum : song.highlight_start_s)} – {formatMmSs(Number.isFinite(endNum) ? endNum : song.highlight_end_s)}
                    </p>
                    <div class="bgm-row-actions">
                      {hasDualVocal && (
                        <div class="song-version-switch" role="group" aria-label="选段试听版本">
                          <button
                            type="button"
                            disabled={busy}
                            aria-pressed={clipVocalVersion === "vocal_raw"}
                            onClick={() => selectClipVocalVersion("vocal_raw")}
                          >
                            清唱原版
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            aria-pressed={clipVocalVersion === "vocal"}
                            onClick={() => selectClipVocalVersion("vocal")}
                          >
                            去混响版
                          </button>
                        </div>
                      )}
                      <button
                        type="button"
                        disabled={busy || !validRange}
                        onClick={() => previewHighlight(song, startNum, endNum, effectiveClipTrack)}
                      >
                        试听选段
                      </button>
                      {changedRange && (
                        <button
                          type="button"
                          class="primary-btn"
                          disabled={busy || !validRange}
                          onClick={() => saveInfo(true)}
                        >
                          保存并锁定
                        </button>
                      )}
                    </div>
                  </div>
                  {song.vocal_audio && (
                    <>
                      <div class="bgm-row-actions">
                        <button
                          type="button"
                          disabled={busy || changedRange || dirtyLyrics || isActiveJob}
                          onClick={() => void change(
                            () => apiSongs.edit(song.character_id, song.id, {reanalyze_highlight: true}),
                            song.highlight_manual ? "候选已更新，已锁定的选段保持不变" : "已按当前人声和歌词重新选段",
                          )}
                        >
                          重新分析选段
                        </button>
                        {song.highlight_manual && (
                          <button
                            type="button"
                            disabled={busy || changedRange || dirtyLyrics || isActiveJob}
                            onClick={() => void change(
                              () => apiSongs.edit(song.character_id, song.id, {resume_auto: true}),
                              "已恢复自动选段",
                            )}
                          >
                            恢复自动选段
                          </button>
                        )}
                        {changedRange && (
                          <button type="button" disabled={busy} onClick={() => {
                            setStart(String(song.highlight_start_s));
                            setEnd(String(song.highlight_end_s));
                          }}>撤销选段更改</button>
                        )}
                      </div>
                      <p class="bgm-caption">
                        {song.highlight_manual
                          ? "清唱时固定使用已锁定的选段。重新分析只会更新候选。"
                          : "自动选段参考歌词和换气停顿。想每次都唱同一段，可以试听后锁定。"}
                      </p>
                      {song.highlight_candidates?.map((clip, i) => {
                        const locked = song.highlight_manual && clip.start_s === song.highlight_start_s && clip.end_s === song.highlight_end_s;
                        return (
                          <div class="song-clip-picker-head" key={clip.start_s}>
                            <span class="bgm-caption">{clip.label} · {formatMmSs(clip.start_s)} – {formatMmSs(clip.end_s)}</span>
                            <div class="bgm-row-actions">
                              <button type="button" aria-label={`试听候选 ${i + 1}`} disabled={busy}
                                onClick={() => previewHighlight(song, clip.start_s, clip.end_s, effectiveClipTrack)}>
                                试听
                              </button>
                              <button type="button" aria-label={`锁定候选 ${i + 1}`} aria-pressed={!!locked}
                                disabled={busy || locked || changedRange || dirtyLyrics || isActiveJob}
                                onClick={() => void change(
                                  () => apiSongs.edit(song.character_id, song.id, {highlight_start_s: clip.start_s, highlight_end_s: clip.end_s}),
                                  "已锁定清唱选段",
                                )}>
                                {locked ? "已锁定" : "锁定"}
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </>
                  )}
                  {parsedLines.length > 0 && <ul class="song-clip-lines">
                    {parsedLines
                      .map((ln, idx) => {
                        const mmss = formatMmSs(ln.time_s);
                        const startVal = String(ln.clip_start_s ?? ln.time_s);
                        const endBase = ln.end_s && ln.end_s > ln.time_s ? ln.end_s : parsedLines[idx + 1]?.time_s ?? duration;
                        const endVal = String(Math.min(duration, ln.clip_end_s ?? endBase));
                        const inClip = validRange && ln.time_s >= startNum - 0.05 && ln.time_s < endNum;
                        return (
                          <li key={`${idx}-${ln.time_s}`} class={`song-clip-line${inClip ? " is-selected" : ""}`}>
                            <span>
                              <code>[{mmss}]</code> {ln.text}
                            </span>
                            <span class="bgm-row-actions">
                              <button
                                type="button"
                                class="ghost-btn"
                                aria-label={`设为起点 ${mmss}`}
                                onClick={() => setStart(startVal)}
                              >
                                起点
                              </button>
                              <button
                                type="button"
                                class="ghost-btn"
                                aria-label={`设为终点 ${mmss}`}
                                onClick={() => setEnd(endVal)}
                              >
                                终点
                              </button>
                            </span>
                          </li>
                        );
                      })}
                  </ul>}
                </div>
              )}
            </>
          )}
        </div>
      )}

      <details class="song-more-details" onToggle={e => setAdvancedOpen(e.currentTarget.open)}>
        <summary>曲目信息与高级操作</summary>
        <div class="song-more-body">
          <form
            class="song-form"
            onSubmit={e => {
              e.preventDefault();
              saveInfo();
            }}
          >
            <div class="form-grid">
              <label class="field-label">
                曲名
                <input value={title} required onInput={e => draft.edit("title", e.currentTarget.value)} />
              </label>
              <label class="field-label">
                别名（用逗号分隔）
                <input value={aliases} onInput={e => draft.edit("aliases", e.currentTarget.value)} />
              </label>
            </div>
            {song.kind === "song" && (
              <div class="form-grid">
                <label class="field-label">
                  清唱起点（秒）
                  <input type="number" min={0} step="any" value={start} onInput={e => setStart(e.currentTarget.value)} />
                </label>
                <label class="field-label">
                  清唱终点（秒）
                  <input type="number" max={duration} step="any" value={end} onInput={e => setEnd(e.currentTarget.value)} />
                </label>
              </div>
            )}
            <label class="song-inline-check">
              <input type="checkbox" checked={spontaneous} onChange={e => draft.edit("spontaneous", e.currentTarget.checked)} /> 允许角色自发唱这首歌
            </label>
            <div class="bgm-row-actions">
              <button type="submit" class="primary-btn" disabled={busy || !title.trim() || (song.kind === "song" && !validRange)}>
                保存曲目
              </button>
              {song.kind === "song" && hasDualVocal ? (
                <>
                  <button
                    type="button"
                    disabled={busy || !validRange}
                    onClick={() => previewHighlight(song, startNum, endNum, "vocal_raw")}
                  >
                    试听清唱原版片段
                  </button>
                  <button
                    type="button"
                    disabled={busy || !validRange}
                    onClick={() => previewHighlight(song, startNum, endNum, "vocal")}
                  >
                    试听去混响版片段
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  disabled={busy || (song.kind === "song" && !validRange)}
                  onClick={() => previewHighlight(song, song.kind === "song" ? startNum : 0, song.kind === "song" ? endNum : song.duration_s)}
                >
                  试听片段
                </button>
              )}
              <button type="button" disabled={busy || index === 0} onClick={() => onMove(song, index - 1)}>上移</button>
              <button type="button" disabled={busy || index >= total - 1} onClick={() => onMove(song, index + 1)}>下移</button>
            </div>
          </form>

          <div class="song-advanced-files">
            <div class="bgm-row-actions">
              {song.kind === "song" && (
                <button type="button" disabled={busy} onClick={() => onPickAttachment("vocal", song.id)}>
                  {song.vocal_audio ? "替换纯人声" : "导入纯人声"}
                </button>
              )}
              <button type="button" disabled={busy} onClick={() => onPickAttachment("lrc", song.id)}>
                {hasLyrics ? "替换歌词" : "导入歌词"}
              </button>
              {song.vocal_audio && (
                <ConfirmDeleteButton
                  label="删纯人声"
                  disabled={busy}
                  onConfirm={() =>
                    change(async () => {
                      await apiSongs.deleteTrack(song.character_id, song.id, "vocal");
                      stopDeletedSongs(song.character_id, new Set([song.id]), "vocal");
                    }, "已删除纯人声")
                  }
                />
              )}
              {song.instrumental_audio && (
                <ConfirmDeleteButton
                  label="删纯伴奏"
                  disabled={busy}
                  onConfirm={() =>
                    change(async () => {
                      await apiSongs.deleteTrack(song.character_id, song.id, "instrumental");
                      stopDeletedSongs(song.character_id, new Set([song.id]), "instrumental");
                    }, "已删除纯伴奏", true)
                  }
                />
              )}
              {hasLyrics && (
                <ConfirmDeleteButton
                  label="删歌词"
                  disabled={busy}
                  onConfirm={() =>
                    change(async () => {
                      const revision = draft.snapshot();
                      await apiSongs.deleteTrack(song.character_id, song.id, "lrc");
                      draft.alignment.value = null;
                      setParsedLines([]);
                      setHasBackup(false);
                      draft.commit(revision, {rawLyrics: ""});
                      if (draft.dirty.peek().lyrics) return "已删除原歌词，当前修改尚未保存";
                    }, "已删除歌词")
                  }
                />
              )}
              <ConfirmDeleteButton label="删除曲目" disabled={busy} onConfirm={() => onDeleteSong(song)} />
            </div>
          </div>

          {song.kind === "song" && song.vocal_audio && (
            <div class="song-offset-box">
              {song.vocal_source === "manual" ? (
                <>
                  <div class="bgm-row-actions">
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void change(async () => {
                          const at = draft.snapshot();
                          const res = await apiSongs.alignVocalOffset(song.character_id, song.id);
                          draft.commit(at, {offsetMs: res.vocal_offset_ms ?? 0});
                          publishSongEdit(song, {vocal_offset_ms: res.vocal_offset_ms ?? 0});
                          setAlignInfo(`已自动对齐 ${res.vocal_offset_ms ?? 0} ms（置信度 ${Math.round((res.confidence || 0) * 100)}%）`);
                        }, "已更新人声口型对轴")
                      }
                    >
                      自动对齐人声
                    </button>
                    <button
                      type="button"
                      disabled={busy || !dirty.offset}
                      onClick={() =>
                        void change(async () => {
                          const at = draft.snapshot();
                          const result = await apiSongs.edit(song.character_id, song.id, {vocal_offset_ms: offsetMs});
                          draft.commit(at, {offsetMs: result.vocal_offset_ms ?? offsetMs});
                          publishSongEdit(song, {vocal_offset_ms: result.vocal_offset_ms ?? offsetMs});
                        }, "已保存偏移")
                      }
                    >
                      保存偏移
                    </button>
                  </div>
                  <label class="field-label reading-slider">
                    <span>
                      口型人声偏移<output>{offsetMs} ms</output>
                    </span>
                    <input
                      type="range"
                      aria-label="口型人声偏移"
                      min={-2000}
                      max={2000}
                      step={10}
                      value={offsetMs}
                      onInput={e => setOffsetMs(Number(e.currentTarget.value))}
                    />
                  </label>
                  {advancedOpen && <OffsetPreview key={song.vocal_revision || song.vocal_audio} song={song} start={validRange ? startNum : NaN}
                    end={endNum} offset={offsetMs} reset={() => setOffsetMs(song.vocal_offset_ms ?? 0)} />}
                  {alignInfo && <p class="bgm-caption">{alignInfo}</p>}
                </>
              ) : (
                <p class="bgm-caption">3D 口型已自动 0ms 对齐（同源分离纯人声）。</p>
              )}
            </div>
          )}
        </div>
      </details>
    </div>
  );
}
