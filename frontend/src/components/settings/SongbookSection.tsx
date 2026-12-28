import {Component, type ComponentChildren} from "preact";
import {useLayoutEffect, useMemo, useRef, useState} from "preact/hooks";
import {apiSongs, type SongEntry} from "../../services/apiSongs";
import {SongImportStatus} from "../SongRequestPanel";
import {forgetSongDrafts, getSongDraft, releaseCleanDraft, songDraftKey} from "./songDraftStore";
import {useSongImport, songFileTypes} from "../../services/songImport";
import {useSongJobs} from "./useSongJobs";
import {requestedSongId, songWindow, useSongSelection} from "./useSongSelection";
import {
  currentSong,
  previewTrack,
  refreshSongbook,
  setSingingVolumes,
  songbook,
  songbookError,
  pendingSong,
  singingStatus,
  stopDeletedSongs,
  stopSinging,
} from "../../services/singingControls";
import {bgmTracksSignal, patchCurrentConfig} from "../../state/appStore";
import type {SingingSettings} from "../../types";
import {BgmLevelSlider} from "../BgmPopover";
import {TermTip} from "../TermTip";
import {UiIcon} from "../UiIcon";
import {ConfirmDeleteButton} from "./SettingsShared";
import {SongTrackCard} from "./SongTrackCard";

const installCommand = ".\\.venv\\Scripts\\python.exe -B tools/songs/prepare_demucs.py";

function formatShortDuration(seconds?: number) {
  if (!seconds || !Number.isFinite(seconds)) return "0:00";
  const total = Math.max(0, Math.round(seconds));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

// Use a native Preact boundary so range inputs keep separate input and change events.
type SongRowProps = Parameters<typeof SongRowView>[0];
class SongRow extends Component<SongRowProps> {
  shouldComponentUpdate(next: SongRowProps) {
    return (Object.keys(next) as (keyof SongRowProps)[]).some(key => next[key] !== this.props[key]);
  }
  render() { return <SongRowView {...this.props} />; }
}

function SongRowView({row, expanded, checked, inBgm, running, isQueued, isPlayingRow, busy,
    toggleChecked, toggleExpanded, children}: {
  row: SongEntry; expanded: boolean; checked: boolean; inBgm: boolean; running: string;
  isQueued: boolean; isPlayingRow: boolean; busy: boolean; children?: ComponentChildren;
  toggleChecked: (id: string) => void; toggleExpanded: (id: string) => void;
}) {
  const draft = getSongDraft(row);
  const writing = useRef(busy);
  writing.current = busy;
  useLayoutEffect(() => draft.reconcile(row), [draft, row]);
  useLayoutEffect(() => () => {
    if (!writing.current) releaseCleanDraft(row, draft);
  }, [draft]);
  return (
    <li class={`song-row${expanded ? " expanded" : ""}`} data-song-id={row.id}>
      <div class="song-row-head">
        <input
          type="checkbox"
          aria-label={`选择 ${row.title}`}
          checked={checked}
          onChange={() => toggleChecked(row.id)}
        />
        <button
          type="button"
          class="song-row-toggle"
          aria-expanded={expanded}
          aria-label={`${expanded ? "收起" : "展开"} ${row.title}`}
          onClick={() => toggleExpanded(row.id)}
        >
          <span class="song-row-chevron" aria-hidden="true">{expanded ? "▾" : "▸"}</span>
          <span class="song-row-title">{row.title}</span>
          <span class="song-row-dur">{formatShortDuration(row.duration_s)}</span>
          <span class="song-badges">
            {row.vocal_audio && (
              <small class={`song-badge${row.vocal_dereverbed ? " accent" : ""}`}>
                {row.vocal_dereverbed ? "干声" : "人声"}
              </small>
            )}
            {row.instrumental_audio && <small class="song-badge">伴奏</small>}
            {(row.lrc_file || row.plain_draft) && (
              <small class="song-badge">{row.plain_draft ? "歌词草稿" : row.lyrics_mode === "word" ? "逐字词" : "歌词"}</small>
            )}
            {inBgm && <small class="song-badge accent">BGM</small>}
            {running && (
              <small class="song-badge accent">
                {running}
              </small>
            )}
            {isQueued && !running && <small class="song-badge">排队中</small>}
            {draft.unsaved.value && <small class="song-badge accent">未保存</small>}
            {busy && <small class="song-badge">处理中…</small>}
            {row.vocal_status === "error" && <small class="song-badge error">失败</small>}
          </span>
        </button>
        <button
          type="button"
          class="ghost-btn song-row-quick-play"
          aria-label={isPlayingRow ? `停止试听 ${row.title}` : `试听 ${row.title}`}
          disabled={busy && !isPlayingRow}
          onClick={() => (isPlayingRow ? stopSinging() : previewTrack(row, "full"))}
        >
          {isPlayingRow ? (singingStatus.value === "缓冲中" ? "缓冲…" : "停止") : "试听"}
        </button>
      </div>
      {children}
    </li>
  );
}

export function SongbookSection({character, settings}: {character: string; settings?: SingingSettings}) {
  const rows = songbook.value;
  const pauseTtsForGpu = settings?.pause_tts_for_gpu !== false;
  const {
    filteredRows, index, page, pageCount, setPage, bgmSongIds, search, setSearch, filter, setFilter, overwriteBatch, setOverwriteBatch,
    validChecked, checked, expanded: expandedIds, allSelected, toggleExpanded, toggleChecked, collapseAll, selectAll,
  } = useSongSelection(rows, bgmTracksSignal.value);
  const {
    songBusy, jobBusy, notice, setNotice, error, setError, status, statusRead, reloadStatus, useCpu, setUseCpu, asrSize, setAsrSize,
    installing, installingLyrics, change, startLyricsJob, onJobQueued, startSeparate, startDereverb, startBatch, cancelQueue,
    install, installLyrics, initial,
  } = useSongJobs(character, pauseTtsForGpu);

  const batchBusy = jobBusy("batch") || validChecked.some(songBusy);
  const queued = useMemo(() => new Set(status?.queue), [status?.queue]);
  const playing = currentSong.value?.song_id;
  const pending = pendingSong.value?.song_id;
  const visible = songWindow(filteredRows, page, [requestedSongId.value, playing, pending, status?.active_song_id]
    .filter((id): id is string => !!id), expandedIds, validChecked);
  const importer = useSongImport(character);
  const [kind, setKind] = useState<SongEntry["kind"]>("song");
  const batchUploadRef = useRef<HTMLInputElement>(null);
  const folderUploadRef = useRef<HTMLInputElement>(null);
  const attachRef = useRef<HTMLInputElement>(null);
  const attachment = useRef<{type: "lrc" | "vocal"; id: string} | null>(null);
  const runtimeHint = installing || installingLyrics ? "正在安装…"
    : status?.installation?.state === "failed" || status?.lyrics_installation?.state === "failed" ? "安装失败，展开重试"
    : status?.runtime_installed ? "人声分离已就绪" + (status.lyrics_installed ? " · 歌词处理已就绪" : "")
    : "可选 · 人声分离与歌词处理";

  function deleted(ids: string[]) {
    const removed = new Set(ids);
    forgetSongDrafts(character, removed);
    if (!initial()) return;
    stopDeletedSongs(character, removed);
    songbook.value = songbook.peek().filter(row => !removed.has(row.id));
  }

  function pickAttachment(type: "vocal" | "lrc", songId: string) {
    if (!attachRef.current) return;
    attachment.current = {type, id: songId};
    attachRef.current.accept = type === "lrc" ? ".lrc,.txt" : ".wav,.mp3,.flac,.ogg";
    attachRef.current.click();
  }

  async function saveSingingSetting(patch: Partial<SingingSettings>) {
    try {
      await patchCurrentConfig({singing_settings: patch});
      return true;
    } catch {
      return false;
    }
  }

  const activeSong = index.byId.get(status?.active_song_id ?? "");
  const queueActive = !!status && (!!status.active_song_id || !!status.queue?.length);
  const batchTotal = status?.batch_total || ((status?.queue?.length || 0) + (status?.active_song_id ? 1 : 0));
  const batchIndex = Math.min(batchTotal, (status?.batch_completed || 0) + (status?.active_song_id ? 1 : 0));
  const progressPct = Math.max(0, Math.min(100, status?.progress ?? 0));
  const activeStageLabel =
    status?.active_stage === "transcribe"
      ? "正在生成歌词"
      : status?.active_stage === "align"
        ? "正在字字对轴"
        : status?.active_stage === "dereverb"
          ? "正在清唱去混响"
          : "正在分离";
  const activeProgressText =
    progressPct === 0 && status?.active_detail ? status.active_detail : `${progressPct}%`;

  return (
    <section class="settings-group songbook-section" aria-label="演唱曲库">
      <header class="panel-heading">
        <h3 class="section-heading">演唱曲库</h3>
        <div class="bgm-row-actions">
          <button type="button" class="primary-btn" disabled={importer.importing} onClick={() => batchUploadRef.current?.click()}>
            <UiIcon name="upload" />导入音频 / 歌词
          </button>
          <button type="button" disabled={importer.importing} onClick={() => folderUploadRef.current?.click()}>
            导入文件夹
          </button>
        </div>
      </header>

      <div class="song-import-note">
        <span class="bgm-caption">支持 MP3、WAV、FLAC、OGG，可同时导入同名 .lrc 或 .txt 歌词。</span>
        <label class="song-kind-inline">
          <span>导入为</span>
          <select aria-label="素材类型" value={kind} onChange={e => setKind(e.currentTarget.value as SongEntry["kind"])}>
            <option value="song">歌曲</option>
            <option value="hum_clip">哼唱片段</option>
          </select>
        </label>
        <input
          hidden
          ref={batchUploadRef}
          type="file"
          multiple
          accept={songFileTypes}
          aria-label="批量导入音频与歌词"
          onChange={e => {
            const files = e.currentTarget.files;
            void importer.upload(Array.from(files ?? []), kind).finally(() => {
              if (batchUploadRef.current) batchUploadRef.current.value = "";
            });
          }}
        />
        <input
          hidden
          ref={folderUploadRef}
          type="file"
          multiple
          {...({webkitdirectory: ""} as Record<string, string>)}
          aria-label="选择歌单文件夹"
          onChange={e => {
            const files = e.currentTarget.files;
            void importer.upload(Array.from(files ?? []), kind).finally(() => {
              if (folderUploadRef.current) folderUploadRef.current.value = "";
            });
          }}
        />
        <input
          hidden
          type="file"
          ref={attachRef}
          aria-label="歌词或纯人声文件"
          onChange={e => {
            const file = e.currentTarget.files?.[0];
            const dest = attachment.current;
            e.currentTarget.value = "";
            if (file && dest) {
              void change(async () => {
                const res = await apiSongs.attach(character, dest.id, dest.type, file);
                if (dest.type === "lrc") {
                  const row = index.byId.get(dest.id);
                  if (row) {
                    const draft = getSongDraft(row);
                    draft.alignment.value = null;
                    draft.refreshLyrics.value++;
                  }
                  return res?.plain_draft
                    ? "已导入纯文本歌词（可点“编辑 / 选段”查看，或直接点“字字对轴”）"
                    : "歌词已导入并替换（已保留旧歌词备份）";
                }
                return "纯人声已导入";
              }, "已保存", {songs: [dest.id]});
            }
          }}
        />
      </div>

      <SongImportStatus {...importer} />
      {queueActive && (
        <div class="song-queue-banner" role="status">
          <div class="song-queue-head">
            <strong>
              {activeStageLabel}（{batchIndex}/{batchTotal}）：{activeSong?.title || "处理中"} · {activeProgressText}
            </strong>
            <div class="bgm-row-actions">
              {status?.active_song_id && (
                <button
                  type="button"
                  class="ghost-btn"
                  disabled={jobBusy("cancel")}
                  onClick={() => cancelQueue(status.active_song_id)}
                >
                  取消当前
                </button>
              )}
              <button
                type="button"
                class="ghost-btn"
                disabled={jobBusy("cancel")}
                onClick={() => cancelQueue()}
              >
                清空队列
              </button>
            </div>
          </div>
          <div
            class="song-progress-track"
            role="progressbar"
            aria-label={activeStageLabel}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={progressPct}
          >
            <div class="song-progress-fill" style={{ transform: `scaleX(${progressPct / 100})` }} />
          </div>
          {status?.tts_paused_for_gpu && (
            <p class="bgm-caption">已临时暂停本地语音以启用 GPU 加速，队列结束后自动恢复。</p>
          )}
        </div>
      )}

      {songbookError.value && (
        <p class="bgm-error" role="alert">
          {songbookError.value} <button type="button" onClick={() => void refreshSongbook()}>重试</button>
        </p>
      )}

      {rows.length > 0 ? (
        <>
          <div class="song-filter-bar">
            <input
              type="search"
              placeholder="搜索曲名或别名…"
              value={search}
              onInput={e => setSearch(e.currentTarget.value)}
            />
            <div class="song-filter-row">
              <div class="song-filter-pills" role="group" aria-label="曲目筛选">
                {([
                  ["all", `全部(${rows.length})`],
                  ["unseparated", "未分离"],
                  ["no_lrc", "缺歌词"],
                  ["in_bgm", "已在BGM"],
                  ["error", "失败"],
                ] as const).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    aria-pressed={filter === key}
                    onClick={() => setFilter(key)}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {expandedIds.size > 0 && (
                <button type="button" class="ghost-btn song-collapse-all" onClick={collapseAll}>
                  全部收起
                </button>
              )}
            </div>
          </div>

          <div class="song-batch-bar">
            <label class="song-inline-check">
              <input
                type="checkbox"
                aria-label="全选曲目"
                checked={allSelected}
                onChange={e => selectAll(e.currentTarget.checked)}
              />{" "}
              全选{validChecked.length > 0 ? `（已选 ${validChecked.length} 首）` : ""}
            </label>
            {validChecked.length > 0 && (
              <div class="song-batch-groups">
                <div class="bgm-row-actions">
                  {status?.runtime_installed && status?.lyrics_installed && (
                    <button
                      type="button"
                      class="primary-btn"
                      disabled={batchBusy}
                      onClick={() => startBatch("pipeline", validChecked, overwriteBatch)}
                    >
                      一键全流程
                    </button>
                  )}
                  {status?.runtime_installed && (
                    <button
                      type="button"
                      disabled={batchBusy}
                      onClick={() => startBatch("separate", validChecked, overwriteBatch)}
                    >
                      批量分离
                    </button>
                  )}
                  {status?.dereverb_installed && (
                    <button
                      type="button"
                      disabled={batchBusy}
                      onClick={() => startBatch("dereverb", validChecked, overwriteBatch)}
                    >
                      批量去混响
                    </button>
                  )}
                  {status?.lyrics_installed && (
                    <>
                      <button
                        type="button"
                        disabled={batchBusy}
                        onClick={() => startBatch("transcribe", validChecked, overwriteBatch)}
                      >
                        批量生成歌词
                      </button>
                      <button
                        type="button"
                        disabled={batchBusy}
                        onClick={() => startBatch("align", validChecked, overwriteBatch)}
                      >
                        批量字字对轴
                      </button>
                    </>
                  )}
                  {(status?.runtime_installed || status?.lyrics_installed) && (
                    <label class="song-inline-check">
                      <input
                        type="checkbox"
                        checked={overwriteBatch}
                        onChange={e => setOverwriteBatch(e.currentTarget.checked)}
                      />{" "}
                      覆盖已有
                    </label>
                  )}
                </div>
                <div class="bgm-row-actions">
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={batchBusy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "add_to_bgm", song_ids: validChecked, track: "instrumental"}),
                        "已将可用纯伴奏加入背景音乐", {job: "batch", songs: validChecked, bgm: true, refresh: false},
                      )
                    }
                  >
                    伴奏入BGM
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={batchBusy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "add_to_bgm", song_ids: validChecked, track: "full"}),
                        "已将原曲加入背景音乐", {job: "batch", songs: validChecked, bgm: true, refresh: false},
                      )
                    }
                  >
                    原曲入BGM
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={batchBusy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "set_spontaneous", song_ids: validChecked, allow_spontaneous: true}),
                        "已允许自发唱", {job: "batch", songs: validChecked},
                      )
                    }
                  >
                    允许自发
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={batchBusy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "set_spontaneous", song_ids: validChecked, allow_spontaneous: false}),
                        "已禁止自发唱", {job: "batch", songs: validChecked},
                      )
                    }
                  >
                    禁止自发
                  </button>
                  <ConfirmDeleteButton
                    label="批量删除"
                    disabled={batchBusy}
                    onConfirm={() =>
                      change(async () => {
                        await apiSongs.batchAction(character, {action: "delete", song_ids: validChecked});
                        deleted(validChecked);
                        if (initial()) selectAll(false);
                      }, "已批量删除", {job: "batch", songs: validChecked, bgm: true})
                    }
                  />
                </div>
              </div>
            )}
          </div>

          {pageCount > 1 && <nav class="bgm-row-actions" aria-label="曲目分页">
            <button type="button" disabled={!page} onClick={() => setPage(page - 1)}>上一页</button>
            <label>第 <select aria-label="跳到曲目页" value={page} onChange={e => setPage(Number(e.currentTarget.value))}>
              {Array.from({length: pageCount}, (_, i) => <option key={i} value={i}>{i + 1}</option>)}
            </select> / {pageCount} 页</label>
            <button type="button" disabled={page + 1 >= pageCount} onClick={() => setPage(page + 1)}>下一页</button>
            <small>共 {filteredRows.length} 首 · 全选包含所有匹配页</small>
          </nav>}
          <ul class="songbook-list" aria-label="曲目列表">
            {visible.map(row => {
              const expanded = expandedIds.has(row.id);
              return (
                <SongRow key={songDraftKey(row)} row={row} checked={checked.has(row.id)} expanded={expanded}
                  toggleChecked={toggleChecked} toggleExpanded={toggleExpanded} inBgm={bgmSongIds.has(row.id)}
                  isQueued={queued.has(row.id)} busy={songBusy(row.id)} isPlayingRow={playing === row.id || pending === row.id}
                  running={status?.active_song_id === row.id ? (!progressPct && status.active_detail ? "准备中" : `${progressPct}%`) : ""}>
                  {expanded && (
                    <SongTrackCard
                      key={songDraftKey(row)}
                      song={row}
                      index={index.positions.get(row.id)!}
                      total={rows.length}
                      busy={songBusy(row.id)}
                      isQueuedJob={queued.has(row.id)}
                      status={status}
                      useCpu={useCpu}
                      pauseTtsForGpu={pauseTtsForGpu}
                      onPickAttachment={pickAttachment}
                      onSeparate={startSeparate}
                      onDereverb={startDereverb}
                      onInstallDereverb={() => void install({dereverb_only: true})}
                      onStartLyricsJob={startLyricsJob}
                      onLyricsQueued={onJobQueued}
                      onMove={(item, nextPos) =>
                        void change(() => apiSongs.edit(character, item.id, {position: nextPos}), "已更新顺序", {songs: [item.id]})
                      }
                      onDeleteSong={item =>
                        change(async () => {
                          await apiSongs.remove(character, item.id);
                          deleted([item.id]);
                        }, "已删除曲目", {songs: [item.id], bgm: true})
                      }
                      change={(op, message, bgm) => change(op, message, {songs: [row.id], bgm})}
                    />
                  )}
                </SongRow>
              );
            })}
          </ul>
          {filteredRows.length === 0 && <p class="bgm-caption">没有符合当前筛选条件的曲目。</p>}
        </>
      ) : (
        !songbookError.value && <p class="bgm-caption">
          {kind === "hum_clip" ? "哼唱片段会直接播放选中的音频。想点播整首歌，请把「导入为」切换到「歌曲」。"
            : "导入原曲就能在「音乐与点歌」里点歌，无需安装组件。清唱需要纯人声，可手动导入或从原曲提取。接唱需要同步歌词。"}
        </p>
      )}

      {status?.error && <p class="bgm-error" role="alert">{status.error}</p>}
      {statusRead === "slow" && <p class="panel-note" role="status">正在读取音频处理组件状态…</p>}
      {statusRead === "error" && (
        <div class="bgm-error" role="alert">
          未能读取人声提取状态。
          <button type="button" onClick={reloadStatus}>重新读取提取状态</button>
        </div>
      )}

      {status && (
        <details class="advanced-details">
          <summary class="advanced-summary">
            <span>离线处理组件</span>
            <span class="bgm-caption" role="status">{runtimeHint}</span>
          </summary>
          <div class="song-runtime-box">
            {status.runtime_installed && !installing ? (
              <>
                <p class="bgm-caption" role="status">
                  <TermTip id="vocal_separation" />可用
                  {status.engines?.includes("roformer")
                    ? `（Mel-Band RoFormer · ${status.runtime_device === "cuda" ? "GPU" : "CPU"}）`
                    : ""}
                  {status.dereverb_installed ? <> · 清唱<TermTip id="vocal_dereverb" />已就绪</> : ""}
                </p>
                <div class="bgm-row-actions">
                  {status.upgrade_available && status.installation?.state !== "local_required" && (
                    <button type="button" disabled={jobBusy("installation")} onClick={() => void install({upgrade: true})}>
                      升级到高质量 RoFormer / GPU 版
                    </button>
                  )}
                  {status.dereverb_installed === false && status.installation?.state !== "local_required" && (
                    <button type="button" disabled={jobBusy("installation")} onClick={() => void install({dereverb_only: true})}>
                      安装清唱去混响模型
                    </button>
                  )}
                </div>
                {status.lyrics_installed && !installingLyrics ? (
                  <p class="bgm-caption" role="status">
                    歌词与<TermTip id="lyrics_align" />已就绪（{status.asr_model || "Qwen3-ASR"} + {status.aligner_model || "Qwen3-ForcedAligner"}）
                  </p>
                ) : installingLyrics ? (
                  <p class="bgm-caption" role="status">正在安装歌词与<TermTip id="lyrics_align" />组件…</p>
                ) : status.lyrics_installed === false && status.lyrics_installation?.state === "local_required" ? (
                  <p class="bgm-caption">请在本机酒馆窗口安装歌词与<TermTip id="lyrics_align" />组件。</p>
                ) : status.lyrics_installed === false ? (
                  <div class="song-separation">
                    <p class="bgm-caption">可选安装离线 AI 歌词生成与<TermTip id="lyrics_align" />（Qwen3-ASR + Qwen3-ForcedAligner），全部保存在酒馆目录。</p>
                    {status.lyrics_installation?.state === "failed" && (
                      <p class="bgm-error" role="alert">歌词组件安装失败，详情见 .runtime/songs/lyrics_install.log。</p>
                    )}
                    <div class="bgm-row-actions">
                      <label class="field-label">
                        听写模型规格
                        <select value={asrSize} onChange={e => setAsrSize(e.currentTarget.value as "1.7b" | "0.6b")}>
                          <option value="1.7b">标准高精度（Qwen3-ASR 1.7B）</option>
                          <option value="0.6b">轻量快速（Qwen3-ASR 0.6B）</option>
                        </select>
                      </label>
                      <button type="button" disabled={jobBusy("lyrics_installation")} onClick={() => void installLyrics()}>
                        {status.lyrics_installation?.state === "failed" ? "重试安装歌词组件" : "安装歌词与字字对轴组件"}
                      </button>
                    </div>
                  </div>
                ) : null}
              </>
            ) : (
              <div class="song-separation">
                {installing ? (
                  <p class="bgm-caption" role="status">正在安装人声分离 / 去混响组件…</p>
                ) : status.installation?.state === "local_required" ? (
                  <p class="bgm-caption">请在本机酒馆窗口安装人声提取工具。</p>
                ) : (
                  <>
                    <p class="bgm-caption">安装会联网下载 Mel-Band RoFormer、Demucs <TermTip id="vocal_separation" />与清唱<TermTip id="vocal_dereverb" />组件，全部保存在酒馆目录。</p>
                    {status.installation?.state === "failed" && (
                      <p class="bgm-error" role="alert">安装失败。请检查网络和磁盘空间，详情见 .runtime/songs/install.log。</p>
                    )}
                    <button type="button" disabled={jobBusy("installation")} onClick={() => void install()}>
                      {status.installation?.state === "failed" ? "重试安装" : "安装人声提取工具"}
                    </button>
                  </>
                )}
                <details>
                  <summary>手动安装命令</summary>
                  <p class="bgm-caption">在酒馆目录运行以下命令。</p>
                  <code>{installCommand}</code>
                  <button
                    type="button"
                    onClick={() => {
                      if (!navigator.clipboard) {
                        setError("请选中上方命令并复制。");
                        return;
                      }
                      void navigator.clipboard.writeText(installCommand).then(
                        () => setNotice("已复制安装命令"),
                        () => setError("请选中上方命令并复制。"),
                      );
                    }}
                  >
                    复制安装命令
                  </button>
                </details>
              </div>
            )}
          </div>
        </details>
      )}

      {settings && (
        <details class="advanced-details">
          <summary class="advanced-summary">
            <span>演唱与处理偏好</span>
            <span class="bgm-caption">接唱{settings.relay_enabled ? "已开启" : "已关闭"} · 合唱{settings.duet_enabled ? "已开启" : "已关闭"}</span>
          </summary>
          <div class="song-prefs-block">
            <BgmLevelSlider
              label="正式演唱音量"
              value={settings.volume ?? 0.72}
              preview={v => setSingingVolumes(v, undefined)}
              save={volume => saveSingingSetting({volume})}
            />
            <BgmLevelSlider
              label="清唱音量"
              value={settings.acapella_volume ?? 0.55}
              preview={v => setSingingVolumes(undefined, v)}
              save={acapella_volume => saveSingingSetting({acapella_volume})}
            />
            <div class="check-options">
              <label>
                <input
                  type="checkbox"
                  checked={pauseTtsForGpu}
                  onChange={e => {
                    const v = e.currentTarget.checked;
                    void change(() => patchCurrentConfig({singing_settings: {pause_tts_for_gpu: v}}));
                  }}
                />{" "}
                处理时暂停本地语音以启用 GPU 加速
              </label>
              {status?.runtime_installed && status.runtime_device === "cuda" && (
                <label>
                  <input type="checkbox" checked={useCpu} onChange={e => setUseCpu(e.currentTarget.checked)} />{" "}
                  强制使用 CPU 处理（显存紧张时启用）
                </label>
              )}
              <label>
                <input
                  type="checkbox"
                  checked={settings.spontaneous_enabled}
                  onChange={e => {
                    const v = e.currentTarget.checked;
                    void change(() => patchCurrentConfig({singing_settings: {spontaneous_enabled: v}}));
                  }}
                />{" "}
                允许角色自发轻唱
              </label>
              <label>
                <input type="checkbox" checked={settings.relay_enabled === true}
                  onChange={e => void saveSingingSetting({relay_enabled: e.currentTarget.checked})} />{" "}
                开启接唱
              </label>
              <label>
                <input type="checkbox" checked={settings.duet_enabled === true}
                  onChange={e => void saveSingingSetting({duet_enabled: e.currentTarget.checked})} />{" "}
                开启合唱
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={settings.subtitle_enabled}
                  onChange={e => {
                    const v = e.currentTarget.checked;
                    void change(() => patchCurrentConfig({singing_settings: {subtitle_enabled: v}}));
                  }}
                />{" "}
                正式唱时显示歌词
              </label>
            </div>
            <p class="bgm-caption">自发轻唱每天最多两次，主动点歌不限次数。接唱和合唱只在你邀请或从点歌台选择时开始，不会自动打开麦克风。</p>
            <div class="form-grid">
              <label class="field-label">
                自发轻唱间隔（分钟）
                <input
                  type="number"
                  min={1}
                  max={1440}
                  value={settings.spontaneous_cooldown_min}
                  onChange={e => {
                    const v = e.currentTarget.valueAsNumber;
                    if (e.currentTarget.validity.valid && Number.isFinite(v)) {
                      void change(() => patchCurrentConfig({singing_settings: {spontaneous_cooldown_min: v}}));
                    }
                  }}
                />
              </label>
              <label class="field-label">
                默认清唱片段（秒）
                <input
                  type="number"
                  min={15}
                  max={25}
                  value={settings.default_clip_seconds}
                  onChange={e => {
                    const v = e.currentTarget.valueAsNumber;
                    if (e.currentTarget.validity.valid && Number.isFinite(v)) {
                      void change(() => patchCurrentConfig({singing_settings: {default_clip_seconds: v}}));
                    }
                  }}
                />
              </label>
            </div>
          </div>
        </details>
      )}
      {jobBusy("batch") && <p class="bgm-caption" role="status">正在批量处理…</p>}
      {notice && <p class="bgm-caption" role="status">{notice}</p>}
      {error && <p class="bgm-error" role="alert">{error}</p>}
    </section>
  );
}
