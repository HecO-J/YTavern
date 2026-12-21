import {useLayoutEffect, useMemo, useRef, useState} from "preact/hooks";
import {apiSongs, type SeparationStatus, type SongEntry} from "../../services/apiSongs";
import {importSongFiles, songFileTypes} from "../../services/songImport";
import {refreshBgmTracks} from "../../services/bgmControls";
import {
  currentSong,
  previewTrack,
  refreshSongbook,
  setSingingVolumes,
  songbook,
  songbookError,
  songBuffering,
  stopSinging,
} from "../../services/singingControls";
import {
  activeCharacterSignal,
  bgmTracksSignal,
  captureCharacterContext,
  patchCurrentConfig,
  switchingCharacterSignal,
} from "../../state/appStore";
import type {SingingSettings} from "../../types";
import {BgmLevelSlider} from "../BgmPopover";
import {TermTip} from "../TermTip";
import {UiIcon} from "../UiIcon";
import {ConfirmDeleteButton} from "./SettingsShared";
import {SongTrackCard} from "./SongTrackCard";

const installCommand = ".\\.venv\\Scripts\\python.exe -B tools/songs/prepare_demucs.py";
type FilterMode = "all" | "unseparated" | "no_lrc" | "in_bgm" | "error";

function formatShortDuration(seconds?: number) {
  if (!seconds || !Number.isFinite(seconds)) return "0:00";
  const total = Math.max(0, Math.round(seconds));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function SongbookSection({character, settings}: {character: string; settings?: SingingSettings}) {
  const rows = songbook.value;
  const bgmList = bgmTracksSignal.value;
  const [expandedIds, setExpandedIds] = useState<string[]>([]);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<FilterMode>("all");
  const [overwriteBatch, setOverwriteBatch] = useState(false);

  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [status, setStatus] = useState<SeparationStatus | null>(null);
  const [statusRead, setStatusRead] = useState<"pending" | "slow" | "ready" | "error">("pending");
  const [statusRevision, setStatusRevision] = useState(0);
  const wasPending = useRef(false);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const [useCpu, setUseCpu] = useState(false);
  const [asrSize, setAsrSize] = useState<"1.7b" | "0.6b">("1.7b");
  const [kind, setKind] = useState<SongEntry["kind"]>("song");
  const batchUploadRef = useRef<HTMLInputElement>(null);
  const folderUploadRef = useRef<HTMLInputElement>(null);
  const attachRef = useRef<HTMLInputElement>(null);
  const attachment = useRef<{type: "lrc" | "vocal"; id: string} | null>(null);
  const initial = captureCharacterContext();
  const switching = switchingCharacterSignal.value;
  const here = () => mounted.current && initial();
  const installing = status?.installation?.state === "running";
  const installingLyrics = status?.lyrics_installation?.state === "running";
  const runtimeHint = installing || installingLyrics ? "正在安装…"
    : status?.installation?.state === "failed" || status?.lyrics_installation?.state === "failed" ? "安装失败，展开重试"
    : status?.runtime_installed ? "人声分离已就绪" + (status.lyrics_installed ? " · 歌词处理已就绪" : "")
    : "可选 · 人声分离与歌词处理";
  const pauseTtsForGpu = settings?.pause_tts_for_gpu !== false;

  useLayoutEffect(() => {
    if (switching) return;
    const controller = new AbortController();
    let pollTimer: number;
    let slowTimer: number;
    async function poll() {
      slowTimer = window.setTimeout(() => { if (here()) setStatusRead("slow"); }, 200);
      try {
        const next = await apiSongs.separation(character, controller.signal);
        if (controller.signal.aborted || !here()) return;
        setStatus(next);
        setStatusRead("ready");
        const pending =
          !!next.active_song_id ||
          !!next.queue?.length ||
          next.installation?.state === "running" ||
          next.lyrics_installation?.state === "running";
        if (pending) pollTimer = window.setTimeout(poll, 1300);
        else if (wasPending.current) void refreshSongbook();
        wasPending.current = pending;
      } catch {
        if (controller.signal.aborted || !here()) return;
        setStatus(null);
        setStatusRead("error");
      } finally { window.clearTimeout(slowTimer); }
    }
    setStatusRead("pending");
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(slowTimer);
      window.clearTimeout(pollTimer);
    };
  }, [character, switching, statusRevision]);

  const bgmSongIds = useMemo(() => {
    const set = new Set<string>();
    for (const t of bgmList) {
      if (t.source === "song" && t.song_id) set.add(t.song_id);
    }
    return set;
  }, [bgmList]);

  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(s => {
      if (q && !s.title.toLowerCase().includes(q) && !s.aliases.some(a => a.toLowerCase().includes(q))) {
        return false;
      }
      if (filter === "unseparated") return s.kind === "song" && !s.vocal_audio;
      if (filter === "no_lrc") return !s.lrc_file;
      if (filter === "in_bgm") return bgmSongIds.has(s.id);
      if (filter === "error") return s.vocal_status === "error";
      return true;
    });
  }, [rows, search, filter, bgmSongIds]);

  const validExpanded = useMemo(() => {
    const visible = new Set(filteredRows.map(r => r.id));
    return expandedIds.filter(id => visible.has(id));
  }, [expandedIds, filteredRows]);

  const validChecked = useMemo(() => {
    const visible = new Set(filteredRows.map(r => r.id));
    return checkedIds.filter(id => visible.has(id));
  }, [checkedIds, filteredRows]);

  function toggleExpanded(id: string) {
    setExpandedIds(prev => (prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]));
  }

  async function change(op: () => Promise<unknown>, okText = "已保存") {
    if (busy || !initial() || activeCharacterSignal.peek()?.id !== character) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await op();
      if (initial()) {
        await refreshSongbook();
        await refreshBgmTracks().catch(() => {});
        if (here()) setNotice(typeof result === "string" && result ? result : okText);
      }
    } catch (e) {
      if (here()) setError(e instanceof Error ? e.message : "操作未能完成，请重试。");
    } finally {
      if (here()) setBusy(false);
    }
  }

  async function install(options?: {upgrade?: boolean; dereverb_only?: boolean}) {
    if (busy || installing) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const installation = await apiSongs.install(options);
      if (here()) {
        setStatus(previous => (previous ? {...previous, installation} : previous));
        setStatusRevision(value => value + 1);
      }
    } catch (e) {
      if (here()) setError(e instanceof Error ? e.message : "未能启动安装，请重试。");
    } finally {
      if (here()) setBusy(false);
    }
  }

  async function installLyrics() {
    if (busy || installingLyrics) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const lyrics_installation = await apiSongs.installLyrics(asrSize);
      if (here()) {
        setStatus(previous => (previous ? {...previous, lyrics_installation} : previous));
        setStatusRevision(value => value + 1);
      }
    } catch (e) {
      if (here()) setError(e instanceof Error ? e.message : "未能启动歌词组件安装，请重试。");
    } finally {
      if (here()) setBusy(false);
    }
  }

  function startLyricsJob(song: SongEntry, stage: "transcribe" | "align", audioSource: "auto" | "vocal" | "full" = "auto") {
    void change(async () => {
      const opts = {prefer_cpu: useCpu, pause_tts_for_gpu: pauseTtsForGpu, audio_source: audioSource};
      if (stage === "transcribe") await apiSongs.transcribe(character, song.id, opts);
      else await apiSongs.alignLyrics(character, song.id, opts);
      if (here()) {
        wasPending.current = true;
        setStatusRevision(v => v + 1);
      }
      return stage === "transcribe" ? "已加入 AI 歌词生成队列" : "已加入字字对轴队列";
    }, stage === "transcribe" ? "已加入 AI 歌词生成队列" : "已加入字字对轴队列");
  }

  function onLyricsQueued() {
    if (here()) {
      wasPending.current = true;
      setStatusRevision(v => v + 1);
    }
  }

  async function handleBatchFiles(fileList: FileList | null) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    await change(async () => {
      const result = await importSongFiles(character, files, kind, initial);
      if (here()) setError(result.error);
      return result.notice;
    }, "");
  }

  function pickAttachment(type: "vocal" | "lrc", songId: string) {
    if (!attachRef.current) return;
    attachment.current = {type, id: songId};
    attachRef.current.accept = type === "lrc" ? ".lrc,.txt" : ".wav,.mp3,.flac,.ogg";
    attachRef.current.click();
  }

  function startSeparate(song: SongEntry, overwrite: boolean) {
    void change(async () => {
      await apiSongs.separate(character, song.id, {
        prefer_cpu: useCpu,
        overwrite,
        protect_manual: false,
        pause_tts_for_gpu: pauseTtsForGpu,
      });
      if (here()) {
        wasPending.current = true;
        setStatusRevision(v => v + 1);
      }
    }, "已加入分离队列");
  }

  function startDereverb(song: SongEntry, overwrite: boolean) {
    void change(async () => {
      await apiSongs.dereverb(character, song.id, {
        prefer_cpu: useCpu,
        overwrite,
        pause_tts_for_gpu: pauseTtsForGpu,
      });
      if (here()) {
        wasPending.current = true;
        setStatusRevision(v => v + 1);
      }
    }, "已加入清唱去混响队列");
  }

  function toggleChecked(id: string) {
    setCheckedIds(prev => (prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]));
  }

  async function saveSingingSetting(patch: Partial<SingingSettings>) {
    try {
      await patchCurrentConfig({singing_settings: patch});
      return true;
    } catch {
      return false;
    }
  }

  const allSelected = filteredRows.length > 0 && validChecked.length === filteredRows.length;
  const activeSong = rows.find(r => r.id === status?.active_song_id);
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
  const formatBatchQueueNotice = (prefix: string, res: Record<string, unknown>, unit = "首") => {
    const queued = Number(res.queued || 0);
    const skipped = Number(res.skipped || 0);
    if (queued > 0) return skipped > 0 ? `${prefix} ${queued} ${unit}（跳过 ${skipped} 项）` : `${prefix} ${queued} ${unit}`;
    if (skipped > 0) return `已跳过 ${skipped} 项（已有结果或条件不满足，如需重跑请勾选“覆盖已有”）`;
    return "没有可处理的曲目";
  };

  return (
    <section class="settings-group songbook-section" aria-label="演唱曲库">
      <header class="panel-heading">
        <h3 class="section-heading">演唱曲库</h3>
        <div class="bgm-row-actions">
          <button type="button" class="primary-btn" disabled={busy} onClick={() => batchUploadRef.current?.click()}>
            <UiIcon name="upload" />导入音频 / 歌词
          </button>
          <button type="button" disabled={busy} onClick={() => folderUploadRef.current?.click()}>
            导入文件夹
          </button>
        </div>
      </header>

      <div class="song-import-note">
        <span class="bgm-caption">支持 MP3、WAV、FLAC、OGG，可同时导入同名 .lrc 歌词。</span>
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
            void handleBatchFiles(files).finally(() => {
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
            void handleBatchFiles(files).finally(() => {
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
                const res = await apiSongs.attach(character, dest.id, dest.type, file) as SongEntry & {plain_draft?: boolean};
                if (dest.type === "lrc") {
                  return res?.plain_draft
                    ? "已导入纯文本歌词（可点“编辑 / 选段”查看，或直接点“字字对轴”）"
                    : "歌词已导入并替换（已保留旧歌词备份）";
                }
                return "纯人声已导入";
              }, "已保存");
            }
          }}
        />
      </div>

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
                  disabled={busy}
                  onClick={() =>
                    void change(async () => {
                      await apiSongs.cancelQueue(character, status.active_song_id);
                      setStatusRevision(v => v + 1);
                    }, "已取消当前曲目")
                  }
                >
                  取消当前
                </button>
              )}
              <button
                type="button"
                class="ghost-btn"
                disabled={busy}
                onClick={() =>
                  void change(async () => {
                    await apiSongs.cancelQueue(character);
                    setStatusRevision(v => v + 1);
                  }, "已清空队列")
                }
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
              {validExpanded.length > 0 && (
                <button type="button" class="ghost-btn song-collapse-all" onClick={() => setExpandedIds([])}>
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
                onChange={e =>
                  setCheckedIds(e.currentTarget.checked ? filteredRows.map(r => r.id) : [])
                }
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
                      disabled={busy}
                      onClick={() =>
                        void change(async () => {
                          const res = await apiSongs.batchAction(character, {
                            action: "pipeline",
                            song_ids: validChecked,
                            prefer_cpu: useCpu,
                            overwrite: overwriteBatch,
                            protect_manual: true,
                            pause_tts_for_gpu: pauseTtsForGpu,
                          });
                          if (here()) {
                            wasPending.current = true;
                            setStatusRevision(v => v + 1);
                          }
                          return Number(res.queued || 0) > 0
                            ? `已启动一键全流程（入队 ${Number(res.queued || 0)} 项）`
                            : formatBatchQueueNotice("已启动一键全流程", res, "项");
                        }, "已启动一键全流程")
                      }
                    >
                      一键全流程
                    </button>
                  )}
                  {status?.runtime_installed && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void change(async () => {
                          const res = await apiSongs.batchAction(character, {
                            action: "separate",
                            song_ids: validChecked,
                            prefer_cpu: useCpu,
                            overwrite: overwriteBatch,
                            protect_manual: true,
                            pause_tts_for_gpu: pauseTtsForGpu,
                          });
                          if (here()) {
                            wasPending.current = true;
                            setStatusRevision(v => v + 1);
                          }
                          return formatBatchQueueNotice("已加入分离队列", res);
                        }, "已加入分离队列")
                      }
                    >
                      批量分离
                    </button>
                  )}
                  {status?.dereverb_installed && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void change(async () => {
                          const res = await apiSongs.batchAction(character, {
                            action: "dereverb",
                            song_ids: validChecked,
                            prefer_cpu: useCpu,
                            overwrite: overwriteBatch,
                            pause_tts_for_gpu: pauseTtsForGpu,
                          });
                          if (here()) {
                            wasPending.current = true;
                            setStatusRevision(v => v + 1);
                          }
                          return formatBatchQueueNotice("已加入清唱去混响队列", res);
                        }, "已加入清唱去混响队列")
                      }
                    >
                      批量去混响
                    </button>
                  )}
                  {status?.lyrics_installed && (
                    <>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void change(async () => {
                            const res = await apiSongs.batchAction(character, {
                              action: "transcribe",
                              song_ids: validChecked,
                              prefer_cpu: useCpu,
                              overwrite: overwriteBatch,
                              protect_manual: true,
                              pause_tts_for_gpu: pauseTtsForGpu,
                            });
                            if (here()) {
                              wasPending.current = true;
                              setStatusRevision(v => v + 1);
                            }
                            return formatBatchQueueNotice("已加入歌词生成队列", res);
                          }, "已加入歌词生成队列")
                        }
                      >
                        批量生成歌词
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void change(async () => {
                            const res = await apiSongs.batchAction(character, {
                              action: "align",
                              song_ids: validChecked,
                              prefer_cpu: useCpu,
                              overwrite: overwriteBatch,
                              protect_manual: true,
                              pause_tts_for_gpu: pauseTtsForGpu,
                            });
                            if (here()) {
                              wasPending.current = true;
                              setStatusRevision(v => v + 1);
                            }
                            return formatBatchQueueNotice("已加入字字对轴队列", res);
                          }, "已加入字字对轴队列")
                        }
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
                    disabled={busy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "add_to_bgm", song_ids: validChecked, track: "instrumental"}),
                        "已将可用纯伴奏加入背景音乐",
                      )
                    }
                  >
                    伴奏入BGM
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={busy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "add_to_bgm", song_ids: validChecked, track: "full"}),
                        "已将原曲加入背景音乐",
                      )
                    }
                  >
                    原曲入BGM
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={busy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "set_spontaneous", song_ids: validChecked, allow_spontaneous: true}),
                        "已允许自发唱",
                      )
                    }
                  >
                    允许自发
                  </button>
                  <button
                    type="button"
                    class="ghost-btn"
                    disabled={busy}
                    onClick={() =>
                      void change(
                        () => apiSongs.batchAction(character, {action: "set_spontaneous", song_ids: validChecked, allow_spontaneous: false}),
                        "已禁止自发唱",
                      )
                    }
                  >
                    禁止自发
                  </button>
                  <ConfirmDeleteButton
                    label="批量删除"
                    disabled={busy}
                    onConfirm={() =>
                      change(async () => {
                        await apiSongs.batchAction(character, {action: "delete", song_ids: validChecked});
                        if (initial()) {
                          if (currentSong.peek() && validChecked.includes(currentSong.peek()!.song_id)) stopSinging();
                          setCheckedIds([]);
                        }
                      }, "已批量删除")
                    }
                  />
                </div>
              </div>
            )}
          </div>

          <ul class="songbook-list" aria-label="曲目列表">
            {filteredRows.map(row => {
              const expanded = validExpanded.includes(row.id);
              const isQueued = !!status?.queue?.includes(row.id);
              const isRunning = status?.active_song_id === row.id;
              const isPlayingRow = currentSong.value?.song_id === row.id;
              return (
                <li key={row.id} class={`song-row${expanded ? " expanded" : ""}`} data-song-id={row.id}>
                  <div class="song-row-head">
                    <input
                      type="checkbox"
                      aria-label={`选择 ${row.title}`}
                      checked={validChecked.includes(row.id)}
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
                        {row.lrc_file && (
                          <small class="song-badge">{row.lyrics_mode === "word" ? "逐字词" : "歌词"}</small>
                        )}
                        {bgmSongIds.has(row.id) && <small class="song-badge accent">BGM</small>}
                        {isRunning && (
                          <small class="song-badge accent">
                            {progressPct === 0 && status?.active_detail ? "准备中" : `${status?.progress ?? 0}%`}
                          </small>
                        )}
                        {isQueued && !isRunning && <small class="song-badge">排队中</small>}
                        {row.vocal_status === "error" && <small class="song-badge error">失败</small>}
                      </span>
                    </button>
                    <button
                      type="button"
                      class="ghost-btn song-row-quick-play"
                      aria-label={isPlayingRow ? `停止试听 ${row.title}` : `试听 ${row.title}`}
                      disabled={busy}
                      onClick={() => (isPlayingRow ? stopSinging() : previewTrack(row, "full"))}
                    >
                      {isPlayingRow ? (songBuffering.value ? "缓冲…" : "停止") : "试听"}
                    </button>
                  </div>
                  {expanded && (
                    <SongTrackCard
                      key={row.id}
                      song={row}
                      index={rows.indexOf(row)}
                      total={rows.length}
                      busy={busy}
                      status={status}
                      useCpu={useCpu}
                      pauseTtsForGpu={pauseTtsForGpu}
                      onPickAttachment={pickAttachment}
                      onSeparate={startSeparate}
                      onDereverb={startDereverb}
                      onInstallDereverb={() => void install({dereverb_only: true})}
                      onStartLyricsJob={startLyricsJob}
                      onLyricsQueued={onLyricsQueued}
                      onMove={(item, nextPos) =>
                        void change(() => apiSongs.edit(character, item.id, {position: nextPos}))
                      }
                      onDeleteSong={item =>
                        change(async () => {
                          await apiSongs.remove(character, item.id);
                          if (initial()) {
                            if (currentSong.peek()?.song_id === item.id) stopSinging();
                            songbook.value = songbook.peek().filter(r => r.id !== item.id);
                          }
                        }, "已删除曲目")
                      }
                      change={change}
                    />
                  )}
                </li>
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
          <button type="button" onClick={() => setStatusRevision(value => value + 1)}>重新读取提取状态</button>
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
                    <button type="button" disabled={busy} onClick={() => void install({upgrade: true})}>
                      升级到高质量 RoFormer / GPU 版
                    </button>
                  )}
                  {status.dereverb_installed === false && status.installation?.state !== "local_required" && (
                    <button type="button" disabled={busy} onClick={() => void install({dereverb_only: true})}>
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
                      <button type="button" disabled={busy} onClick={() => void installLyrics()}>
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
                    <button type="button" disabled={busy} onClick={() => void install()}>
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
      {busy && <p class="bgm-caption" role="status">正在处理…</p>}
      {notice && <p class="bgm-caption" role="status">{notice}</p>}
      {error && <p class="bgm-error" role="alert">{error}</p>}
    </section>
  );
}
