import type { TouchPhase, TouchZone, WarudoPointerVisualEvent } from "./warudoPointer";
import { playWarudoTouchSfx } from "./warudoTouchSfx";

export interface WarudoReactionAck {
  type: "reaction";
  accepted: boolean;
  kind: "pet" | "miffed" | "";
  zone: TouchZone;
  phase: TouchPhase;
}

const HEAD_ANCHOR = { nx: 0.635, ny: 0.145 };
const RIPPLE_TTL_MS = 460;
const HALO_FADE_MS = 220;
const BUBBLE_FADE_MS = 220;
const TAP_BUBBLE_TTL_MS = 1350;
const HOLD_END_BUBBLE_TTL_MS = 850;
const SUSTAINED_HOLD_MS = 1000;
const REFRESH_CLASS_MS = 260;

const CUE_POOLS: Record<TouchZone, readonly string[]> = {
  head: ["♪", "嗯~", "嘿嘿"],
  cheek: ["唔…", "诶？", "呀"],
  shoulder: ["嗯？", "咦？", "唔？"],
  collar: ["唔", "嗯…"],
};

const HEAD_SUSTAINED_CUES: readonly string[] = ["嗯~", "♪~", "呼…"];
const MIFFED_CUES: readonly string[] = ["停~", "唔!", "好啦~"];

/** Render local ripples, hold halo, and single-slot mood cue overlay for Warudo chat touches. */
export class WarudoTouchFeedback {
  private readonly overlay: HTMLDivElement;
  private readonly halo: HTMLDivElement;
  private bubble: HTMLDivElement | null = null;
  private speaking = false;
  private disposed = false;
  private holdActive = false;
  private holdZone: TouchZone | null = null;
  private holdMiffed = false;
  private sustainedTimer = 0;
  private bubbleHideTimer = 0;
  private bubbleFadeTimer = 0;
  private refreshClearTimer = 0;
  private haloHideTimer = 0;
  private readonly rippleTimers = new Set<number>();
  private lastCue = "";

  constructor(
    private readonly getCanvas: () => HTMLCanvasElement | null,
    private readonly host: HTMLElement | null = null,
  ) {
    this.overlay = document.createElement("div");
    this.overlay.className = "warudo-touch-overlay";
    this.overlay.setAttribute("aria-hidden", "true");

    this.halo = document.createElement("div");
    this.halo.className = "warudo-hold-halo";
    this.halo.hidden = true;

    this.overlay.appendChild(this.halo);
    const mountTarget = this.host && this.host.isConnected ? this.host : document.body;
    mountTarget?.appendChild(this.overlay);
    document.addEventListener("visibilitychange", this.onVisibility);
  }

  onPointerVisual(event: WarudoPointerVisualEvent): void {
    if (this.disposed) return;
    if (event.phase === "tap" || event.phase === "start") {
      this.spawnRipple(event.clientX, event.clientY, this.speaking);
    }
    if (event.phase === "start") {
      this.holdActive = true;
      this.holdZone = event.zone;
      this.holdMiffed = false;
      if (this.speaking) {
        this.hideHalo(true);
      } else {
        this.showHalo(event.clientX, event.clientY);
      }
      return;
    }
    if (event.phase === "move") {
      if (this.holdActive && !this.speaking) {
        this.positionHalo(event.clientX, event.clientY);
      }
      return;
    }
    if (event.phase === "end") {
      this.holdActive = false;
      this.holdZone = null;
      this.holdMiffed = false;
      this.clearSustainedTimer();
      this.hideHalo(false);
      if (this.bubble && !this.speaking && !this.bubbleHideTimer) {
        this.scheduleBubbleHide(HOLD_END_BUBBLE_TTL_MS);
      }
    }
  }

  onReactionAck(ack: WarudoReactionAck): void {
    if (this.disposed || !ack || ack.type !== "reaction" || !ack.accepted) return;
    const zone: TouchZone = ack.zone in CUE_POOLS ? ack.zone : "head";
    if (ack.phase === "end") {
      this.clearSustainedTimer();
      this.holdActive = false;
      this.holdZone = null;
      this.holdMiffed = false;
      if (this.bubble && !this.speaking) {
        this.scheduleBubbleHide(HOLD_END_BUBBLE_TTL_MS);
      }
      return;
    }

    const isMiffed = ack.kind === "miffed";
    const shouldReact = ack.phase === "tap" || ack.phase === "start" || (ack.phase === "hold" && isMiffed);
    if (!shouldReact) return;

    this.clearSustainedTimer();
    if (this.speaking) {
      this.hideBubble(true);
      return;
    }

    if (ack.phase === "start") {
      this.holdActive = true;
      this.holdZone = zone;
      this.holdMiffed = isMiffed;
    } else if (isMiffed) {
      this.holdMiffed = true;
    }

    const pool = isMiffed ? MIFFED_CUES : CUE_POOLS[zone];
    this.showBubble(this.pickCue(pool), isMiffed);

    if (ack.phase === "tap") {
      this.scheduleBubbleHide(TAP_BUBBLE_TTL_MS);
    } else {
      this.clearBubbleHideTimer();
    }

    if (ack.phase === "start" && zone === "head" && !isMiffed) {
      this.sustainedTimer = window.setTimeout(() => {
        this.sustainedTimer = 0;
        if (this.disposed || this.speaking || !this.holdActive || this.holdZone !== "head" || this.holdMiffed) {
          return;
        }
        this.showBubble(this.pickCue(HEAD_SUSTAINED_CUES), false);
      }, SUSTAINED_HOLD_MS);
    }

    playWarudoTouchSfx(zone, isMiffed ? "miffed" : "pet");
  }

  setSpeaking(speaking: boolean): void {
    if (this.disposed) return;
    const next = Boolean(speaking);
    if (this.speaking === next) return;
    this.speaking = next;
    if (next) {
      this.clearSustainedTimer();
      this.hideHalo(true);
      this.hideBubble(true);
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    document.removeEventListener("visibilitychange", this.onVisibility);
    this.clearSustainedTimer();
    this.clearBubbleTimers();
    this.clearHaloTimer();
    for (const timer of this.rippleTimers) {
      window.clearTimeout(timer);
    }
    this.rippleTimers.clear();
    this.bubble?.remove();
    this.bubble = null;
    this.overlay.remove();
  }

  private onVisibility = (): void => {
    if (!document.hidden) return;
    this.holdActive = false;
    this.holdZone = null;
    this.holdMiffed = false;
    this.clearSustainedTimer();
    this.hideHalo(true);
    this.hideBubble(true);
  };

  private spawnRipple(clientX: number, clientY: number, subdued: boolean): void {
    const ripple = document.createElement("div");
    ripple.className = subdued ? "warudo-touch-ripple is-subdued" : "warudo-touch-ripple";
    ripple.style.left = `${clientX}px`;
    ripple.style.top = `${clientY}px`;
    this.overlay.appendChild(ripple);

    let removed = false;
    let timer = 0;
    const cleanup = () => {
      if (removed) return;
      removed = true;
      if (timer) {
        window.clearTimeout(timer);
        this.rippleTimers.delete(timer);
        timer = 0;
      }
      ripple.remove();
    };
    ripple.addEventListener("animationend", cleanup, { once: true });
    timer = window.setTimeout(cleanup, RIPPLE_TTL_MS);
    this.rippleTimers.add(timer);
  }

  private clearHaloTimer(): void {
    if (this.haloHideTimer) {
      window.clearTimeout(this.haloHideTimer);
      this.haloHideTimer = 0;
    }
  }

  private positionHalo(clientX: number, clientY: number): void {
    this.halo.style.setProperty("--halo-x", `${clientX}px`);
    this.halo.style.setProperty("--halo-y", `${clientY}px`);
  }

  private showHalo(clientX: number, clientY: number): void {
    this.clearHaloTimer();
    this.positionHalo(clientX, clientY);
    this.halo.hidden = false;
    void this.halo.offsetWidth;
    this.halo.classList.add("is-active");
  }

  private hideHalo(immediate: boolean): void {
    this.clearHaloTimer();
    this.halo.classList.remove("is-active");
    if (immediate) {
      this.halo.hidden = true;
      return;
    }
    this.haloHideTimer = window.setTimeout(() => {
      this.haloHideTimer = 0;
      if (!this.holdActive) {
        this.halo.hidden = true;
      }
    }, HALO_FADE_MS);
  }

  private clearSustainedTimer(): void {
    if (this.sustainedTimer) {
      window.clearTimeout(this.sustainedTimer);
      this.sustainedTimer = 0;
    }
  }

  private clearBubbleHideTimer(): void {
    if (this.bubbleHideTimer) {
      window.clearTimeout(this.bubbleHideTimer);
      this.bubbleHideTimer = 0;
    }
  }

  private clearBubbleTimers(): void {
    this.clearBubbleHideTimer();
    if (this.bubbleFadeTimer) {
      window.clearTimeout(this.bubbleFadeTimer);
      this.bubbleFadeTimer = 0;
    }
    if (this.refreshClearTimer) {
      window.clearTimeout(this.refreshClearTimer);
      this.refreshClearTimer = 0;
    }
  }

  private pickCue(pool: readonly string[]): string {
    const candidates = pool.length > 1 ? pool.filter((item) => item !== this.lastCue) : pool;
    const chosen = candidates[Math.floor(Math.random() * candidates.length)] ?? pool[0] ?? "♪";
    this.lastCue = chosen;
    return chosen;
  }

  private computeBubbleAnchor(): { left: number; top: number } {
    const canvas = this.getCanvas();
    let rawLeft = window.innerWidth * HEAD_ANCHOR.nx;
    let rawTop = window.innerHeight * HEAD_ANCHOR.ny;
    if (canvas && canvas.width > 0 && canvas.height > 0) {
      const rect = canvas.getBoundingClientRect();
      const scale = Math.min(rect.width / canvas.width, rect.height / canvas.height);
      if (scale > 0) {
        const drawnWidth = canvas.width * scale;
        const drawnHeight = canvas.height * scale;
        const frameLeft = rect.left + (rect.width - drawnWidth) / 2;
        const frameTop = rect.top + (rect.height - drawnHeight) / 2;
        rawLeft = frameLeft + drawnWidth * HEAD_ANCHOR.nx;
        rawTop = frameTop + drawnHeight * HEAD_ANCHOR.ny;
      }
    }
    const minLeft = 12;
    const maxLeft = Math.max(minLeft, window.innerWidth - 76);
    const minTop = 64;
    const maxTop = Math.max(minTop, window.innerHeight - 80);
    return {
      left: Math.min(maxLeft, Math.max(minLeft, rawLeft)),
      top: Math.min(maxTop, Math.max(minTop, rawTop)),
    };
  }

  private showBubble(cue: string, isMiffed: boolean): void {
    if (this.bubbleFadeTimer) {
      window.clearTimeout(this.bubbleFadeTimer);
      this.bubbleFadeTimer = 0;
    }
    if (this.refreshClearTimer) {
      window.clearTimeout(this.refreshClearTimer);
      this.refreshClearTimer = 0;
    }
    if (!this.bubble) {
      this.bubble = document.createElement("div");
      this.bubble.className = "warudo-mood-bubble";
      this.overlay.appendChild(this.bubble);
    } else if (!this.bubble.isConnected) {
      this.overlay.appendChild(this.bubble);
    }

    const { left, top } = this.computeBubbleAnchor();
    this.bubble.style.left = `${left}px`;
    this.bubble.style.top = `${top}px`;
    this.bubble.textContent = cue;
    this.bubble.classList.toggle("is-miffed", isMiffed);
    this.bubble.classList.add("is-visible");
    this.bubble.classList.remove("is-refreshing");
    void this.bubble.offsetWidth;
    this.bubble.classList.add("is-refreshing");
    this.refreshClearTimer = window.setTimeout(() => {
      this.refreshClearTimer = 0;
      this.bubble?.classList.remove("is-refreshing");
    }, REFRESH_CLASS_MS);
  }

  private scheduleBubbleHide(delayMs: number): void {
    this.clearBubbleHideTimer();
    this.bubbleHideTimer = window.setTimeout(() => {
      this.bubbleHideTimer = 0;
      this.hideBubble(false);
    }, delayMs);
  }

  private hideBubble(immediate: boolean): void {
    this.clearBubbleTimers();
    if (!this.bubble) return;
    this.bubble.classList.remove("is-visible", "is-refreshing", "is-miffed");
    if (immediate) {
      this.bubble.remove();
      this.bubble = null;
      return;
    }
    this.bubbleFadeTimer = window.setTimeout(() => {
      this.bubbleFadeTimer = 0;
      this.bubble?.remove();
      this.bubble = null;
    }, BUBBLE_FADE_MS);
  }
}
