import { useEffect, useRef, useState } from "preact/hooks";
import {
  currentSong,
  getLiveSongTime,
  pendingSong,
  songPreparing,
  songGameMode,
  seekSong,
  songLyrics,
  songPaused,
  songTime,
  stopSinging,
  toggleSongPause,
} from "../services/singingControls";
import { findActiveLrcState } from "../services/songPlayer";
import {cancelSongGame, gameNames, revealSong, songRound} from "../services/songGames";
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

export function SingingSubtitleBar(props: SingingSubtitleBarProps = {}) {
  const {
    anchor = "composer",
    onAnchorChange,
    isMiniMode = false,
    isGalgame = false,
  } = props;
  const waiting = pendingSong.value;
  const round = songRound.value;
  const game = songGameMode.value;
  const cue = currentSong.value;
  const paused = songPaused.value;
  const lines = songLyrics.value;
  const showLyrics = !!cue && game !== "guess" && (game === "relay" ||
    (cue.mode === "full" && (game === "duet" || configSignal.value?.singing_settings?.subtitle_enabled !== false)));
  const hasWordTimings = showLyrics && lines.some(ln => ln.words && ln.words.length > 0);
  const [rafState, setRafState] = useState<{ cue: typeof cue; time: number }>({ cue, time: songTime.peek() });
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
  const useSmoothRaf = hasWordTimings && showFullBody && !paused;

  useEffect(() => {
    return () => {
      dragCleanupRef.current?.();
      dragCleanupRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!useSmoothRaf || !cue) {
      setRafState({ cue, time: getLiveSongTime() });
      return;
    }
    let lastTs = 0;
    let lastTime = getLiveSongTime();
    setRafState({ cue, time: lastTime });
    let rafId = 0;
    const step = (ts: number) => {
      if (ts - lastTs >= 32) {
        const live = getLiveSongTime();
        if (Math.abs(live - lastTime) >= 0.015) {
          lastTs = ts;
          lastTime = live;
          setRafState({ cue, time: live });
        }
      }
      rafId = window.requestAnimationFrame(step);
    };
    rafId = window.requestAnimationFrame(step);
    return () => window.cancelAnimationFrame(rafId);
  }, [useSmoothRaf, cue]);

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

  if (!waiting && !cue && !round) return null;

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

  if (round && round.phase !== "playing" && !cue && !waiting) {
    return <section ref={barRef} class="singing-bar singing-bar-waiting song-round" data-anchor={effectiveAnchor}
      aria-label={gameNames[round.kind]} onPointerDown={beginDrag}>
      <div class="singing-bar-head">
        <small class="singing-mode-pill">{gameNames[round.kind]}</small>
        <span class="song-round-hint" role="status">{round.hint}</span>
        <div class="singing-bar-actions">
          {round.kind === "guess" && <button class="btn-ghost singing-bar-btn" type="button" onClick={revealSong}>揭晓</button>}
          <button class="btn-ghost singing-bar-btn" type="button" onClick={() => cancelSongGame()}>退出</button>
        </div>
      </div>
    </section>;
  }
  if (waiting) {
    return (
      <>
        {ghostOverlay}
        <section
          ref={barRef}
          class={`singing-bar singing-bar-waiting${isDragging ? " is-dragging" : ""}${canDrag ? " is-draggable" : ""}`}
          data-anchor={effectiveAnchor}
          aria-label={songPreparing.value ? "准备开唱" : "等待报幕"}
          onPointerDown={beginDrag}
        >
          <div class="singing-bar-head">
            <div class="singing-bar-meta">
              {canDrag && <span class="singing-drag-grip" aria-hidden="true" title="拖动可调整播放器停靠位置" />}
              <span class="singing-pulse-dot" aria-hidden="true" />
              <small>{paused ? "已暂停" : songPreparing.value ? (waiting.mode === "full" ? "找歌中" : "准备开唱") : "即将开唱"}</small>
              <span class="singing-bar-sep" aria-hidden="true">·</span>
              <strong class="singing-bar-title">{waiting.title}</strong>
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

  const now = useSmoothRaf ? (rafState.cue === cue ? rafState.time : getLiveSongTime()) : songTime.value;
  const span = Math.max(0.1, cue.end_s - cue.start_s);
  const elapsed = Math.max(0, Math.min(span, now - cue.start_s));
  const progressPct = Math.max(0, Math.min(100, (elapsed / span) * 100));
  const state = showLyrics ? findActiveLrcState(lines, now) : null;
  const active = state?.current ?? null;
  const next = state?.next ?? null;
  const countdown = state?.countdownDots ?? 0;
  const modeLabel = game === "relay" ? "我来接" + (lines.length ? ` · ${active ? lines.indexOf(active) + 1 : 1}/${lines.length}` : "")
    : game ? gameNames[game] : cue.cue_id ? { full: "正式演唱", acapella: "清唱", hum: "哼唱" }[cue.mode] : "片段试听";
  const hasLyricDisplay = Boolean(active?.text || next?.text);
  const compactLine = active?.text || (game === "relay" ? next?.text : "") || cue.title;

  const handleTrackSeek = (ev: MouseEvent) => {
    const target = ev.currentTarget as HTMLElement | null;
    if (!target) return;
    const rect = target.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    seekSong(cue.start_s + ratio * span);
  };

  return (
    <>
      {ghostOverlay}
      <section
        ref={barRef}
        class={`singing-bar${paused ? " is-paused" : ""}${isDragging ? " is-dragging" : ""}${canDrag ? " is-draggable" : ""}${isTopCapsule && capsuleExpanded ? " is-expanded" : ""}${isTopCapsule && !capsuleExpanded ? " is-compact-island" : ""}`}
        data-anchor={effectiveAnchor}
        aria-label="正在演唱"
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
                {showFullBody ? (
                  <>
                    <small class="singing-mode-pill">{modeLabel}</small>
                    <span class="singing-bar-songname" title={cue.title}>{cue.title}</span>
                  </>
                ) : (
                  <span class="singing-bar-songname singing-capsule-summary" title={`${cue.title}${active?.text ? " · " + active.text : ""}`}>
                    {compactLine}
                  </span>
                )}
                <span class={`singing-eq${paused ? " is-paused" : ""}`} aria-hidden="true">
                  <i /><i /><i /><i />
                </span>
                {countdown > 0 && (
                  <span class="ktv-countdown" aria-label="即将开唱">
                    {[1, 2, 3].map(n => (
                      <i key={n} class={`ktv-dot${countdown >= n ? " active" : ""}`} />
                    ))}
                  </span>
                )}
              </div>
              <div class="singing-bar-actions">
                {showFullBody && (
                  <span class="singing-bar-clock" aria-hidden="true">{formatClock(elapsed)} / {formatClock(span)}</span>
                )}
                {isTopCapsule && (
                  <button
                    type="button"
                    class="btn-ghost singing-bar-btn singing-bar-expand"
                    aria-expanded={capsuleExpanded}
                    aria-label={capsuleExpanded ? "收起歌词" : "展开歌词"}
                    onClick={() => setCapsuleExpanded((v) => !v)}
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
            </div>

            {showFullBody && hasLyricDisplay && (
              <div class="singing-bar-lyrics">
                {active?.words?.length && !active.is_meta ? (
                  <strong class="ktv-line">
                    {active.words.map((w, idx) => {
                      const wSpan = Math.max(0.04, w.end_s - w.start_s);
                      const pct = Math.max(0, Math.min(100, ((now - w.start_s) / wSpan) * 100));
                      return (
                        <span key={`${idx}-${w.start_s}`} class="ktv-word" style={`--ktv-fill:${pct.toFixed(1)}%`}>
                          {w.text}
                        </span>
                      );
                    })}
                  </strong>
                ) : (
                  <strong class={active?.is_meta ? "ktv-meta" : "ktv-plain"}>
                    {active?.text || cue.title}
                  </strong>
                )}
                {next?.text && <span class="ktv-next">{next.text}</span>}
              </div>
            )}
          </div>
        </div>

        <div
          class="singing-bar-rail"
          role="presentation"
          title="点击跳转进度"
          onClick={handleTrackSeek}
        >
          <div class="singing-bar-rail-fill" style={{ transform: `scaleX(${progressPct / 100})` }} />
          <span
            class="singing-bar-rail-thumb-track"
            style={{ transform: `translate3d(${progressPct.toFixed(2)}%, 0, 0)` }}
            aria-hidden="true"
          >
            <span class="singing-bar-rail-thumb" />
          </span>
        </div>
      </section>
    </>
  );
}
