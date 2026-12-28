import {useLayoutEffect, useRef, useState} from "preact/hooks";
import {signal} from "@preact/signals";
import {getSongDraft} from "./songDraftStore";
import {alignmentFailure, apiSongs, type InstallStatus, type SeparationStatus, type SongEntry} from "../../services/apiSongs";
import {refreshBgmTracks} from "../../services/bgmControls";
import {refreshSongbook} from "../../services/singingControls";
import {activeCharacterSignal, captureCharacterContext, switchingCharacterSignal} from "../../state/appStore";

type StatusRead = "pending" | "slow" | "ready" | "error";
interface PollOptions {
  character: string;
  read: (signal: AbortSignal) => Promise<SeparationStatus>;
  current: () => boolean;
  onRead: (state: StatusRead) => void;
  onStatus: (status: SeparationStatus | null) => void;
  onComplete: () => void;
}

function hasPendingJob(status: SeparationStatus) {
  return !!status.active_song_id || !!status.queue?.length ||
    status.installation?.state === "running" || status.lyrics_installation?.state === "running";
}

// One poller per character. Preserve pending work across a failed read and a
// manual retry, even when the very next successful response is already idle.
const pendingCharacters = new Set<string>();
// A submission may finish in a hook that has already unmounted.
const jobQueued = signal<{character: string} | null>(null);

export function createSongPoller({character, read, current, onRead, onStatus, onComplete}: PollOptions) {
  let controller: AbortController | undefined;
  let nextTimer: number | undefined;

  function stop() {
    controller?.abort();
    clearTimeout(nextTimer);
  }

  async function poll(signal: AbortSignal) {
    const valid = () => !signal.aborted && current();
    if (!valid()) return;
    const slowTimer = setTimeout(() => { if (valid()) onRead("slow"); }, 200);
    const cancelSlow = () => clearTimeout(slowTimer);
    signal.addEventListener("abort", cancelSlow, {once: true});
    let status: SeparationStatus;
    try {
      status = await read(signal);
    } catch {
      if (valid()) {
        onStatus(null);
        onRead("error");
      }
      return;
    } finally {
      signal.removeEventListener("abort", cancelSlow);
      cancelSlow();
    }
    if (!valid()) return;
    onStatus(status);
    onRead("ready");
    if (hasPendingJob(status)) {
      pendingCharacters.add(character);
      nextTimer = setTimeout(() => void poll(signal), 1300);
    } else if (pendingCharacters.delete(character)) onComplete();
  }

  function restart(queued = false) {
    stop();
    if (!current()) return;
    if (queued) pendingCharacters.add(character);
    controller = new AbortController();
    onRead("pending");
    void poll(controller.signal);
  }

  return {restart, stop};
}

const batchLabels = {
  pipeline: "已启动一键全流程",
  separate: "已加入分离队列",
  dereverb: "已加入清唱去混响队列",
  transcribe: "已加入歌词生成队列",
  align: "已加入字字对轴队列",
};

type BatchJob = keyof typeof batchLabels;

function batchNotice(action: BatchJob, result: Record<string, unknown>) {
  const queued = Number(result.queued || 0);
  const skipped = Number(result.skipped || 0);
  if (queued > 0) {
    if (action === "pipeline") return `已启动一键全流程（入队 ${queued} 项）`;
    return `${batchLabels[action]} ${queued} 首` + (skipped > 0 ? `（跳过 ${skipped} 项）` : "");
  }
  if (skipped > 0) return `已跳过 ${skipped} 项（已有结果或条件不满足，如需重跑请勾选“覆盖已有”）`;
  return "没有可处理的曲目";
}

type Scope = "batch" | "installation" | "lyrics_installation" | "cancel";
interface ChangeOptions {
  job?: Scope;
  songs?: readonly string[];
  bgm?: boolean;
  refresh?: boolean;
}

// Share locks across tab remounts. A batch only reserves its target songs.
const writes = signal(new Set<string>());

export function useSongJobs(character: string, pauseTtsForGpu: boolean) {
  const pending = writes.value;
  const jobKey = (job: Scope) => JSON.stringify([character, job]);
  const trackKey = (id: string) => JSON.stringify([character, "track", id]);
  const songBusy = (id: string) => pending.has(trackKey(id));
  const jobBusy = (job: Scope) => pending.has(jobKey(job));
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [status, setStatus] = useState<SeparationStatus | null>(null);
  const [statusRead, setStatusRead] = useState<StatusRead>("pending");
  const [useCpu, setUseCpu] = useState(false);
  const [asrSize, setAsrSize] = useState<"1.7b" | "0.6b">("1.7b");
  const poller = useRef<ReturnType<typeof createSongPoller> | null>(null);
  const initial = captureCharacterContext();
  const switching = switchingCharacterSignal.value;
  const here = () => !!poller.current && initial() && activeCharacterSignal.peek()?.id === character;
  const installing = status?.installation?.state === "running";
  const installingLyrics = status?.lyrics_installation?.state === "running";
  const processing = {prefer_cpu: useCpu, pause_tts_for_gpu: pauseTtsForGpu};

  useLayoutEffect(() => {
    if (switching) return;
    const jobs = createSongPoller({
      character,
      read: signal => apiSongs.separation(character, signal),
      current: here,
      onStatus: setStatus,
      onRead: setStatusRead,
      onComplete: () => void refreshSongbook(),
    });
    poller.current = jobs;
    // subscribe fires once on mount, then only this character's submissions
    // should wake the poller. Repeated submissions each get a distinct event.
    const atMount = jobQueued.peek();
    const unsubscribe = jobQueued.subscribe(event => {
      if (event === atMount || event?.character === character) jobs.restart();
    });
    return () => {
      unsubscribe();
      poller.current = null;
      jobs.stop();
    };
  }, [character, switching]);

  function reloadStatus() {
    if (here()) poller.current?.restart();
  }

  function onJobQueued() {
    pendingCharacters.add(character);
    jobQueued.value = {character};
  }

  async function run(operation: () => Promise<void>, fallback: string, options: ChangeOptions) {
    const keys = (options.songs ?? []).map(trackKey);
    if (options.job) keys.push(jobKey(options.job));
    if (!here() || keys.some(key => writes.peek().has(key))) return;
    writes.value = new Set([...writes.peek(), ...keys]);
    setError("");
    setNotice("");
    try {
      await operation();
    } catch (e) {
      if (here()) setError(e instanceof Error ? e.message : fallback);
    } finally {
      const remaining = new Set(writes.peek());
      keys.forEach(key => remaining.delete(key));
      writes.value = remaining;
    }
  }

  function change(op: () => Promise<unknown>, okText = "已保存", options: ChangeOptions = {}) {
    return run(async () => {
      const result = await op();
      if (!initial()) return;
      if (options.refresh !== false) await refreshSongbook();
      if (initial() && options.bgm) await refreshBgmTracks().catch(() => {});
      if (here()) setNotice(typeof result === "string" ? result : okText);
    }, "操作未能完成，请重试。", options);
  }

  function startInstall(key: "installation" | "lyrics_installation", request: () => Promise<InstallStatus>) {
    const state = status?.[key]?.state;
    if (state === "running" || state === "local_required") return;
    return run(async () => {
      const result = await request();
      if (!here()) return;
      setStatus(previous => previous && {...previous, [key]: result});
      poller.current?.restart(result.state === "running");
    }, key === "installation" ? "未能启动安装，请重试。" : "未能启动歌词组件安装，请重试。", {job: key});
  }

  function startLyricsJob(song: SongEntry, stage: "transcribe" | "align", audioSource: "auto" | "vocal" | "full" = "auto",
      afterSave = false) {
    void change(async () => {
      const options = {...processing, audio_source: audioSource};
      if (stage === "transcribe") {
        await apiSongs.transcribe(character, song.id, options);
      } else {
        const draft = getSongDraft(song);
        let message: string;
        try {
          message = alignmentFailure(await apiSongs.alignLyrics(character, song.id, options));
        } catch (e) {
          message = e instanceof Error ? e.message : "请稍后重试。";
        }
        draft.alignment.value = message ? {message, afterSave, source: audioSource} : null;
        if (message) return "";
      }
      onJobQueued();
    }, stage === "transcribe" ? "已加入 AI 歌词生成队列" : batchLabels.align, {songs: [song.id], refresh: false});
  }

  function startSeparate(song: SongEntry, overwrite: boolean) {
    void change(async () => {
      await apiSongs.separate(character, song.id, {...processing, overwrite, protect_manual: false});
      onJobQueued();
    }, batchLabels.separate, {songs: [song.id], refresh: false});
  }

  function startDereverb(song: SongEntry, overwrite: boolean) {
    void change(async () => {
      await apiSongs.dereverb(character, song.id, {...processing, overwrite});
      onJobQueued();
    }, batchLabels.dereverb, {songs: [song.id], refresh: false});
  }

  function startBatch(action: BatchJob, songIds: string[], overwrite: boolean) {
    void change(async () => {
      const result = await apiSongs.batchAction(character, {
        action, song_ids: songIds, ...processing, overwrite,
        ...(action === "dereverb" ? {} : {protect_manual: true}),
      });
      if (Number(result.queued) > 0) onJobQueued();
      else reloadStatus();
      return batchNotice(action, result);
    }, batchLabels[action], {job: "batch", songs: songIds, refresh: false});
  }

  function cancelQueue(songId?: string) {
    void change(async () => {
      await apiSongs.cancelQueue(character, songId);
      reloadStatus();
    }, songId ? "已取消当前曲目" : "已清空队列", {job: "cancel"});
  }

  return {
    songBusy, jobBusy, notice, setNotice, error, setError, status, statusRead, reloadStatus, useCpu, setUseCpu, asrSize, setAsrSize,
    installing, installingLyrics, change, startLyricsJob, onJobQueued, startSeparate, startDereverb, startBatch, cancelQueue,
    install: (options?: Parameters<typeof apiSongs.install>[0]) => startInstall("installation", () => apiSongs.install(options)),
    installLyrics: () => startInstall("lyrics_installation", () => apiSongs.installLyrics(asrSize)),
    initial, here,
  };
}
