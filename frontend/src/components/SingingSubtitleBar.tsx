import {computed, useSignal, type Signal} from "@preact/signals";
import type {LrcWord, SongCuePayload} from "../services/apiSongs";
import {composerDraft} from "../state/conversationDraft";
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import {
  currentSong,
  getLiveSongTime,
  pendingSong,
  singingStatus, songBuffering, songSettling,
  songGameMode,
  seekSong,
  songLyrics,
  songPaused,
  songTime,
  stopSinging,
  toggleSongPause,
} from "../services/singingControls";
import { findActiveLrcState } from "../services/songPlayer";
import {cancelSongGame, continueGame, gameEndingSoon, gameNames, hearFullSong, hintGuess, recoverableAnswer,
  replayGuess, restoreGameInput, revealSong, songEncore, songRound, songQueue, gameDraft,
  exitGameKeepingInput, sendGameInputAsChat, relayLimit} from "../services/songGames";
import { configSignal } from "../state/appStore";
import type { SingingBarAnchor } from "../types";
import { handleStarlightSheenLeave, handleStarlightSheenMove } from "../utils/glassSheen";

export interface SingingSubtitleBarProps {
  anchor?: SingingBarAnchor;
  onAnchorChange?: (next: SingingBarAnchor) => void;
  isMiniMode?: boolean;
  isGalgame?: boolean;
}

const ANCHOR_META: ReadonlyArray<{ id: SingingBarAnchor; label: string }> = [
  { id: "top_left", label: "左上角" },
  { id: "top_center", label: "顶端居中" },
  { id: "top_right", label: "右上角" },
  { id: "bottom_left", label: "左下角" },
  { id: "composer", label: "输入框上方" },
  { id: "bottom_right", label: "右下角" },
];

function formatClock(seconds: number): string {
  const s = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, "0")}`;
}

function resolveNearestAnchor(
  clientX: number,
  clientY: number,
  allowComposer: boolean,
): SingingBarAnchor {
  const w = Math.max(1, window.innerWidth);
  const h = Math.max(1, window.innerHeight);
  const rx = clientX / w;
  const ry = clientY / h;
  if (ry < 0.38) {
    if (rx < 0.3) return "top_left";
    if (rx > 0.7) return "top_right";
    return "top_center";
  }
  if (allowComposer && rx >= 0.28 && rx <= 0.72) return "composer";
  return rx < 0.5 ? "bottom_left" : "bottom_right";
}

interface DragState {
  pointerId: number;
  startX: number;
  startY: number;
  started: boolean;
  candidate: SingingBarAnchor;
  baseTransform: string;
}

const lyricState = computed(() => findActiveLrcState(songLyrics.value, songTime.value));
const activeLine = computed(() => lyricState.value.current);
const nextLine = computed(() => lyricState.value.next);
const countdownDots = computed(() => lyricState.value.countdownDots);

function KaraokeLine({words}: {words: LrcWord[]}) {
  const ref = useRef<HTMLElement>(null);
  const paused = songPaused.value || songBuffering.value;
  useLayoutEffect(() => {
    const nodes = ref.current!.children;
    // End times can interleave. Cross each boundary once on normal playback,
    // and undo only the crossed boundaries when seeking backwards.
    const boundaries = words.flatMap((word, index) => [
      {time: word.start_s, index, start: true},
      {time: word.end_s, index, start: false},
    ]).sort((a, b) => a.time - b.time);
    const active = new Set<number>();
    let cursor = 0;
    const last: string[] = [];
    const paint = (i: number, value: string) => {
      if (last[i] === value) return;
      last[i] = value;
      (nodes[i] as HTMLElement).style.setProperty("--ktv-fill", value);
    };
    for (let i = 0; i < words.length; i++) paint(i, "0%");
    function update(time: number) {
      while (cursor && time < boundaries[cursor - 1].time) {
        const {index, start} = boundaries[--cursor];
        if (start) { active.delete(index); paint(index, "0%"); }
        else active.add(index);
      }
      while (cursor < boundaries.length && time >= boundaries[cursor].time) {
        const {index, start} = boundaries[cursor++];
        if (start) active.add(index);
        else { active.delete(index); paint(index, "100%"); }
      }
      for (const index of active) {
        const word = words[index];
        const fraction = (time - word.start_s) / Math.max(.04, word.end_s - word.start_s);
        paint(index, (fraction * 100).toFixed(1) + "%");
      }
    }
    if (paused) return songTime.subscribe(update);
    update(getLiveSongTime());
    let frame = 0, previous = 0;
    const step = (ts: number) => {
      if (ts - previous >= 32) {
        previous = ts;
        update(getLiveSongTime());
      }
      frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [words, paused]);
  return <strong ref={ref} class="ktv-line">
    {words.map((word, index) => <span key={index} class="ktv-word">{word.text}</span>)}
  </strong>;
}

function Lyrics({title}: {title: string}) {
  const active = activeLine.value, next = nextLine.value;
  if (!active?.text && !next?.text) return null;
  return <div class="singing-bar-lyrics">
    {active?.words?.length && !active.is_meta ? <KaraokeLine words={active.words} /> :
      <strong class={active?.is_meta ? "ktv-meta" : "ktv-plain"}>{active?.text || title}</strong>}
    {next?.text && <span class="ktv-next">{next.text}</span>}
  </div>;
}

function Countdown() {
  const dots = countdownDots.value;
  return dots ? <span class="ktv-countdown" aria-label="即将开唱">
    {[1, 2, 3].map(n => <i key={n} class={`ktv-dot${dots >= n ? " active" : ""}`} />)}
  </span> : null;
}

function SongLabel({cue, compact, showLyrics}: {cue: SongCuePayload; compact: boolean; showLyrics: boolean}) {
  const game = songGameMode.value;
  const status = singingStatus.value;
  const active = showLyrics && (game === "relay" || compact) ? activeLine.value : null;
  if (compact) {
    const line = active?.text || (game === "relay" && nextLine.value?.text) || cue.title;
    return <span class="singing-bar-songname singing-capsule-summary" title={`${cue.title} · ${status} · ${line}`}>
      {status !== "播放中" && status + " · "}{line}
    </span>;
  }
  const lines = songLyrics.value;
  const mode = game === "relay" ? "我来接" + (lines.length ? ` · ${active ? lines.indexOf(active) + 1 : 1}/${lines.length}` : "")
    : game ? gameNames[game] : cue.cue_id ? {full:"正式演唱", acapella:"清唱", hum:"哼唱"}[cue.mode] : "片段试听";
  return <>
    <small class="singing-mode-pill" title={mode + " · " + status}>{status === "播放中" ? mode : status}</small>
    <span class="singing-bar-songname" title={cue.title}>{cue.title}</span>
  </>;
}

interface ProgressProps { cue: SongCuePayload; preview: Signal<number | null> }

const clockSeconds = computed(() => Math.floor(songTime.value - (currentSong.value?.start_s ?? 0)));
function SongClock({cue, preview}: ProgressProps) {
  const length = cue.end_s - cue.start_s;
  const now = preview.value ?? clockSeconds.value;
  return <span class="singing-bar-clock" aria-hidden="true">{formatClock(Math.min(length, now))} / {formatClock(length)}</span>;
}

function SongProgress({cue, preview}: ProgressProps) {
  const pointer = useRef<number | null>(null);
  const span = Math.max(.001, cue.end_s - cue.start_s);
  const clamp = (n: number) => Math.min(span, Math.max(0, n));
  const elapsed = preview.value ?? clamp(songTime.value - cue.start_s);
  const percent = elapsed * 100 / span;
  const label = `${formatClock(elapsed)} / ${formatClock(span)}`;
  useLayoutEffect(() => {
    pointer.current = null;
    preview.value = null;
  }, [cue]);
  function position(el: HTMLElement, x: number) {
    const rect = el.getBoundingClientRect();
    return rect.width ? clamp((x - rect.left) * span / rect.width) : elapsed;
  }
  function cancel(id: number) {
    if (pointer.current !== id) return;
    pointer.current = null;
    preview.value = null;
  }
  return <div class="singing-bar-rail" role="slider" tabIndex={0} aria-label="演唱进度"
    aria-valuemin={0} aria-valuemax={span} aria-valuenow={Math.min(span, Number(elapsed.toFixed(2)))}
    aria-valuetext={label} title={`${label} · 拖动或按左右键跳转`} style={{touchAction:"none"}}
    onKeyDown={e => {
      const step = e.shiftKey ? 10 : 5;
      const next = e.key === "ArrowRight" || e.key === "ArrowUp" ? elapsed + step
        : e.key === "ArrowLeft" || e.key === "ArrowDown" ? elapsed - step
        : e.key === "Home" ? 0 : e.key === "End" ? span : null;
      if (next === null) return;
      e.preventDefault();
      e.stopPropagation();
      seekSong(cue.start_s + clamp(next));
    }}
    onPointerDown={e => {
      if (e.button !== 0 || !e.isPrimary) return;
      e.stopPropagation();
      e.currentTarget.focus({preventScroll:true});
      e.currentTarget.setPointerCapture(e.pointerId);
      pointer.current = e.pointerId;
      preview.value = position(e.currentTarget, e.clientX);
    }}
    onPointerMove={e => {
      if (pointer.current !== e.pointerId) return;
      e.stopPropagation();
      preview.value = position(e.currentTarget, e.clientX);
    }}
    onPointerUp={e => {
      if (pointer.current !== e.pointerId) return;
      e.stopPropagation();
      cancel(e.pointerId);
      if (cue === currentSong.peek()) seekSong(cue.start_s + position(e.currentTarget, e.clientX));
    }}
    onPointerCancel={e => cancel(e.pointerId)} onLostPointerCapture={e => cancel(e.pointerId)}>
    <span aria-hidden="true" style={{position:"absolute", inset:"-6px 0"}} />
    <div class="singing-bar-rail-fill" style={{transform:`scaleX(${elapsed / span})`}} />
    <span class="singing-bar-rail-thumb-track" style={{transform:`translate3d(${percent.toFixed(2)}%, 0, 0)`}} aria-hidden="true">
      <span class="singing-bar-rail-thumb" />
    </span>
    {preview.value !== null && <output style={{position:"absolute", bottom:"10px", left:`${Math.max(10, Math.min(90, percent))}%`,
      transform:"translateX(-50%)", padding:"2px 7px", background:"var(--surface-menu)", borderRadius:"6px"}}>
      {formatClock(elapsed)}
    </output>}
  </div>;
}

function SongControls({cue, preview, showFullBody, isTopCapsule, capsuleExpanded, toggleCapsule}: ProgressProps & {
  showFullBody: boolean; isTopCapsule: boolean; capsuleExpanded: boolean; toggleCapsule: () => void;
}) {
  const paused = songPaused.value;
  return (
    <div class="singing-bar-actions">
      {showFullBody && <SongClock cue={cue} preview={preview} />}
      {isTopCapsule && (
        <button
          type="button"
          class="btn-ghost singing-bar-btn singing-bar-expand"
          aria-expanded={capsuleExpanded}
          aria-label={capsuleExpanded ? "收起歌词" : "展开歌词"}
          onClick={toggleCapsule}
        >
          {capsuleExpanded ? "收起" : "歌词"}
        </button>
      )}
      <button
        type="button"
        class="btn-ghost singing-bar-btn singing-bar-primary"
        aria-label={paused ? "继续演唱" : "暂停演唱"}
        onClick={() => toggleSongPause()}
      >
        {paused ? "继续" : "暂停"}
      </button>
      <button
        type="button"
        class="btn-ghost singing-bar-btn singing-bar-stop"
        aria-label="停止演唱"
        onClick={() => stopSinging()}
      >
        停止
      </button>
    </div>
  );
}

function GameInputActions() {
  const draft = composerDraft.value;
  const typed = !!draft.text.trim();
  const relay = songRound.value?.kind === "relay";
  return <>
    {relay && <small>接唱每句最多 {relayLimit} 字{typed && `（已输入 ${Array.from(draft.text.trim()).length} 字）`}</small>}
    {!typed && gameDraft.value && <small style={{maxWidth:"12em", overflow:"hidden", whiteSpace:"nowrap", textOverflow:"ellipsis"}}
      title={gameDraft.value}>上次输入 · {gameDraft.value}</small>}
    {(typed || gameDraft.value) && !draft.attachments.length && <button class="btn-ghost singing-bar-btn" type="button"
      onClick={sendGameInputAsChat}>作为聊天发送</button>}
    {(typed || gameDraft.value) && <button class="btn-ghost singing-bar-btn" type="button"
      onClick={exitGameKeepingInput}>退出并保留输入</button>}
  </>;
}

export function SingingSubtitleBar(props: SingingSubtitleBarProps = {}) {
  const {
    anchor = "composer",
    onAnchorChange,
    isMiniMode = false,
    isGalgame = false,
  } = props;
  const waiting = pendingSong.value;
  const round = songRound.value;
  const encore = songEncore.value;
  const recover = !!recoverableAnswer.value;
  const game = songGameMode.value;
  const cue = currentSong.value;
  const paused = songPaused.value;
  const nextPending = songSettling.value && !!songQueue.value.length;
  const preview = useSignal<number | null>(null);
  const showLyrics = !!cue && game !== "guess" && (game === "relay" ||
    (cue.mode === "full" && (game === "duet" || configSignal.value?.singing_settings?.subtitle_enabled !== false)));
  const [capsuleExpanded, setCapsuleExpanded] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [hoverAnchor, setHoverAnchor] = useState<SingingBarAnchor | null>(null);

  const barRef = useRef<HTMLElement>(null);
  const dragRef = useRef<DragState | null>(null);
  const dragCleanupRef = useRef<(() => void) | null>(null);

  const effectiveAnchor: SingingBarAnchor = isMiniMode
    ? "composer"
    : isGalgame && anchor === "composer"
      ? "top_center"
      : anchor;
  const canDrag = !isMiniMode && Boolean(onAnchorChange);
  const isTopCapsule = effectiveAnchor === "top_center";
  const showFullBody = !isTopCapsule || capsuleExpanded;

  useEffect(() => {
    return () => {
      dragCleanupRef.current?.();
      dragCleanupRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!isDragging) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      dragCleanupRef.current?.();
      dragCleanupRef.current = null;
      dragRef.current = null;
      if (barRef.current) barRef.current.style.transform = "";
      setIsDragging(false);
      setHoverAnchor(null);
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [isDragging]);

  if (!waiting && !nextPending && !cue && !round && !encore && !recover) return null;

  const beginDrag = (ev: PointerEvent) => {
    if (!canDrag || ev.button !== 0 || !ev.isPrimary) return;
    const target = ev.target as Element | null;
    if (target?.closest("button, input, select, a, .singing-bar-rail")) return;
    const el = barRef.current;
    if (!el) return;
    dragCleanupRef.current?.();
    const state: DragState = {
      pointerId: ev.pointerId,
      startX: ev.clientX,
      startY: ev.clientY,
      started: false,
      candidate: effectiveAnchor,
      baseTransform: effectiveAnchor === "top_center" ? "translateX(-50%) " : "",
    };
    dragRef.current = state;

    const onMove = (moveEv: PointerEvent) => {
      const drag = dragRef.current;
      const node = barRef.current;
      if (!drag || !node || moveEv.pointerId !== drag.pointerId) return;
      const dx = moveEv.clientX - drag.startX;
      const dy = moveEv.clientY - drag.startY;
      if (!drag.started) {
        if (Math.hypot(dx, dy) < 6) return;
        drag.started = true;
        setIsDragging(true);
      }
      node.style.transform = `${drag.baseTransform}translate3d(${Math.round(dx)}px, ${Math.round(dy)}px, 0)`;
      const nextCandidate = resolveNearestAnchor(moveEv.clientX, moveEv.clientY, !isGalgame);
      if (nextCandidate !== drag.candidate) {
        drag.candidate = nextCandidate;
        setHoverAnchor(nextCandidate);
      }
    };

    const finish = (endEv: PointerEvent, commit: boolean) => {
      const drag = dragRef.current;
      if (!drag || endEv.pointerId !== drag.pointerId) return;
      cleanup();
      dragRef.current = null;
      if (barRef.current) barRef.current.style.transform = "";
      const wasDragging = drag.started;
      const chosen = drag.candidate;
      setIsDragging(false);
      setHoverAnchor(null);
      if (wasDragging) {
        if (commit && chosen !== anchor) onAnchorChange?.(chosen);
      } else if (commit && isTopCapsule) {
        const upTarget = endEv.target as Element | null;
        if (!upTarget?.closest("button, .singing-bar-rail")) {
          setCapsuleExpanded((v) => !v);
        }
      }
    };

    const onUp = (upEv: PointerEvent) => finish(upEv, true);
    const onCancel = (cancelEv: PointerEvent) => finish(cancelEv, false);
    const cleanup = () => {
      window.removeEventListener("pointermove", onMove, true);
      window.removeEventListener("pointerup", onUp, true);
      window.removeEventListener("pointercancel", onCancel, true);
      if (dragCleanupRef.current === cleanup) dragCleanupRef.current = null;
    };
    dragCleanupRef.current = cleanup;
    window.addEventListener("pointermove", onMove, true);
    window.addEventListener("pointerup", onUp, true);
    window.addEventListener("pointercancel", onCancel, true);
  };

  const ghostOverlay = isDragging ? (
    <div class="singing-snap-overlay" aria-hidden="true">
      {ANCHOR_META.filter((m) => !isGalgame || m.id !== "composer").map((zone) => (
        <div
          key={zone.id}
          class={`singing-snap-zone zone-${zone.id}${hoverAnchor === zone.id ? " is-target" : ""}`}
        >
          <span>{zone.label}</span>
        </div>
      ))}
    </div>
  ) : null;

  const guessActions = round?.kind === "guess" && <>
    <button class="btn-ghost singing-bar-btn" type="button" onClick={replayGuess}>再听</button>
    <button class="btn-ghost singing-bar-btn" type="button" onClick={hintGuess}>给提示</button>
    <button class="btn-ghost singing-bar-btn" type="button" onClick={revealSong}>揭晓</button>
  </>;
  if (!cue && !waiting && !nextPending && round?.phase !== "playing") {
    const activity = round || encore;
    const name = activity ? gameNames[activity.kind] : "游戏已结束";
    return <section ref={barRef} class="singing-bar singing-bar-waiting song-round" data-anchor={effectiveAnchor}
      aria-label={name} onPointerDown={beginDrag}>
      <div class="singing-bar-head">
        <small class="singing-mode-pill">{name}</small>
        <span class="song-round-hint" role="status">{round?.hint || encore?.hint || "刚才想发消息？"}
          {gameEndingSoon.value && " 还有约 15 秒，随后返回聊天。"}
        </span>
        <div class="singing-bar-actions" style={{flexWrap:"wrap", maxWidth:"100%"}}>
          {guessActions}
          {round && <GameInputActions />}
          {encore && <button class="btn-ghost singing-bar-btn" type="button" onClick={continueGame}>
            {encore.kind === "guess" ? "下一题" : "继续接唱"}</button>}
          {encore?.kind === "guess" && encore.song.full_audio &&
            <button class="btn-ghost singing-bar-btn" type="button" onClick={hearFullSong}>听完整首</button>}
          {!round && !encore && recover &&
            <button class="btn-ghost singing-bar-btn" type="button" onClick={restoreGameInput}>恢复到输入框</button>}
          <button class="btn-ghost singing-bar-btn" type="button" onClick={() => {
            if (round || encore) cancelSongGame();
            else recoverableAnswer.value = "";
          }}>{round || encore ? "退出" : "忽略"}</button>
        </div>
      </div>
    </section>;
  }
  if (waiting || nextPending) {
    return (
      <>
        {ghostOverlay}
        <section
          ref={barRef}
          class={`singing-bar singing-bar-waiting${isDragging ? " is-dragging" : ""}${canDrag ? " is-draggable" : ""}`}
          data-anchor={effectiveAnchor}
          aria-label={singingStatus.value}
          onPointerDown={beginDrag}
        >
          <div class="singing-bar-head">
            <div class="singing-bar-meta">
              {canDrag && <span class="singing-drag-grip" aria-hidden="true" title="拖动可调整播放器停靠位置" />}
              <span class="singing-pulse-dot" aria-hidden="true" />
              <small>{singingStatus.value}</small>
              {waiting && <><span class="singing-bar-sep" aria-hidden="true">·</span>
                <strong class="singing-bar-title">{waiting.title}</strong></>}
            </div>
            <div class="singing-bar-actions">
              <button type="button" class="btn-ghost singing-bar-btn" onClick={() => stopSinging()}>取消演唱</button>
            </div>
          </div>
        </section>
      </>
    );
  }

  if (!cue) return null;

  return (
    <>
      {ghostOverlay}
      <section
        ref={barRef}
        class={`singing-bar${paused ? " is-paused" : ""}${isDragging ? " is-dragging" : ""}${canDrag ? " is-draggable" : ""}${isTopCapsule && capsuleExpanded ? " is-expanded" : ""}${isTopCapsule && !capsuleExpanded ? " is-compact-island" : ""}`}
        data-anchor={effectiveAnchor}
        aria-label="正在演唱"
        aria-description={singingStatus.value}
        onPointerDown={beginDrag}
        onPointerMove={handleStarlightSheenMove}
        onPointerLeave={handleStarlightSheenLeave}
      >
        <div class="singing-bar-layout">
          <div class="singing-vinyl-wrap" aria-hidden="true">
            <div class="singing-vinyl-disc">
              <span class="singing-vinyl-label">♪</span>
            </div>
            <span class="singing-vinyl-sheen" />
          </div>

          <div class="singing-bar-body">
            <div class="singing-bar-head">
              <div class="singing-bar-meta" title={canDrag ? "按住拖动可吸附至顶部或四角" : undefined}>
                {canDrag && <span class="singing-drag-grip" aria-hidden="true" />}
                <span class={`singing-pulse-dot${paused ? " is-paused" : ""}`} aria-hidden="true" />
                <SongLabel cue={cue} compact={!showFullBody} showLyrics={showLyrics} />
                <span class={`singing-eq${paused ? " is-paused" : ""}`} aria-hidden="true">
                  <i /><i /><i /><i />
                </span>
                {showLyrics && <Countdown />}
              </div>
              <SongControls cue={cue} preview={preview} showFullBody={showFullBody}
                isTopCapsule={isTopCapsule} capsuleExpanded={capsuleExpanded}
                toggleCapsule={() => setCapsuleExpanded(value => !value)} />
            </div>

            {guessActions && <div class="singing-bar-actions" style={{flexWrap:"wrap"}}>
              {guessActions}<GameInputActions />
            </div>}
            {showFullBody && showLyrics && <Lyrics title={cue.title} />}
          </div>
        </div>
        <SongProgress cue={cue} preview={preview} />
      </section>
    </>
  );
}
