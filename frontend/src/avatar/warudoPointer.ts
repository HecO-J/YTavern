/** Hit-test the displayed Warudo pixels and drive the 3-zone tap/hold touch state machine. */
export type TouchZone = "head" | "cheek" | "shoulder" | "collar";
export type TouchPhase = "tap" | "start" | "hold" | "end";
export type WarudoCursorState = "idle" | "hover" | "holding";

export interface StageInteraction {
  kind: "pet";
  zone: TouchZone;
  phase: TouchPhase;
  x: number;
  y: number;
  distance: 0;
}

export interface WarudoPointerVisualEvent {
  phase: "tap" | "start" | "move" | "end";
  zone: TouchZone;
  clientX: number;
  clientY: number;
}

export interface WarudoPointerOptions {
  enableCursor?: boolean;
  onVisual?: (event: WarudoPointerVisualEvent) => void;
}

const BACKGROUND = ".app-shell,.chat-stage-full,.chat-scroll,.chat-track,.composer-dock-floating,.character-output";
const OVERLAY = "dialog[open],[role=dialog],.apple-select-menu[role=listbox],.floor-dropdown,.composer-inner button[aria-expanded=true]";
// Midpoint of both irises in the 1280 × 720 front camera with the conversational chin lift.
const EYES = { x: 0.493, y: 0.468 };
const HEAD_VISUAL_CENTER = { x: 0.493, y: 0.28 };
const VISIBLE_ALPHA = 16;
const TAP_SLOP = 8; // CSS pixels, independent of character size or screen density.
const HOLD_DELAY_MS = 240;
const HOLD_THROTTLE_MS = 80; // 12.5 Hz (10–15 Hz) during head strokes.
const HOLD_KEEPALIVE_MS = 200; // Well under the backend 0.6s missing-heartbeat timeout.

interface ActivePress {
  id: number;
  pointerType: string;
  startX: number;
  startY: number;
  lastX: number;
  lastY: number;
  holding: boolean;
  lastSentAt: number;
  zone: TouchZone;
  x: number;
  y: number;
}

/** Map a native camera pixel coordinate onto one of the calibrated Warudo touch zones. */
export function classifyTouchZone(u: number, v: number, width: number, height: number): TouchZone {
  if (width <= 0 || height <= 0) return "head";
  const nx = u / width;
  const ny = v / height;
  if (ny < 0.455) return "head";
  if (ny <= 0.625 && ((nx - 0.493) / 0.088) ** 2 + ((ny - 0.518) / 0.105) ** 2 <= 1) return "cheek";
  if (ny < 0.68) return Math.abs(nx - 0.493) > 0.065 ? "head" : "collar";
  return Math.abs(nx - 0.493) <= 0.085 ? "collar" : "shoulder";
}

export function bindWarudoPointer(
  canvas: HTMLCanvasElement,
  send: (input: StageInteraction) => void,
  options?: WarudoPointerOptions,
) {
  const enableCursor = options?.enableCursor !== false;
  const onVisual = options?.onVisual;

  // Sample the native hit pixel on a 1x1 scratch canvas so the stream canvas stays on its fast path.
  const pixel = document.createElement("canvas");
  pixel.width = pixel.height = 1;
  const sample = pixel.getContext("2d", { willReadFrequently: true });
  if (sample) {
    sample.imageSmoothingEnabled = false;
    sample.globalCompositeOperation = "copy";
  }

  let press: ActivePress | null = null;
  let startTimer = 0;
  let keepaliveTimer = 0;
  let hoverRaf = 0;
  let hoverX = 0;
  let hoverY = 0;
  let moveVisualRaf = 0;
  let hasPendingVisualMove = false;
  let cursorState: WarudoCursorState = "idle";
  let observingOverlay = false;

  function isStageSurfaceTarget(target: EventTarget | null): target is Element {
    return target instanceof Element && (target === canvas || target.matches(BACKGROUND));
  }

  function onSurface(event: PointerEvent): boolean {
    return event.isPrimary && event.button === 0 && !event.defaultPrevented &&
      !event.ctrlKey && !event.altKey && !event.shiftKey && !event.metaKey &&
      isStageSurfaceTarget(event.target);
  }

  function getCanvasFrame(): { left: number; top: number; scale: number } | null {
    if (!canvas.width || !canvas.height) return null;
    const rect = canvas.getBoundingClientRect();
    const scale = Math.min(rect.width / canvas.width, rect.height / canvas.height);
    if (scale <= 0) return null;
    const width = canvas.width * scale;
    const height = canvas.height * scale;
    return {
      left: rect.left + (rect.width - width) / 2,
      top: rect.top + (rect.height - height) / 2,
      scale,
    };
  }

  function hitTest(clientX: number, clientY: number): { zone: TouchZone; x: number; y: number } | null {
    if (!sample) return null;
    const frame = getCanvasFrame();
    if (!frame) return null;
    const u = (clientX - frame.left) / frame.scale;
    const v = (clientY - frame.top) / frame.scale;
    if (u < 0 || v < 0 || u >= canvas.width || v >= canvas.height) return null;
    sample.drawImage(canvas, Math.floor(u), Math.floor(v), 1, 1, 0, 0, 1, 1);
    if (sample.getImageData(0, 0, 1, 1).data[3] < VISIBLE_ALPHA) return null;
    const dx = u - canvas.width * EYES.x;
    const dy = canvas.height * EYES.y - v;
    return {
      zone: classifyTouchZone(u, v, canvas.width, canvas.height),
      x: Math.max(-1, Math.min(1, dx / (canvas.height * 0.32))),
      y: Math.max(-1, Math.min(1, dy / (canvas.height * 0.5))),
    };
  }

  function emit(phase: TouchPhase, zone: TouchZone, x: number, y: number): void {
    send({ kind: "pet", zone, phase, x, y, distance: 0 });
  }

  const overlayObserver = new MutationObserver(() => {
    if (document.querySelector(OVERLAY)) {
      clearHover();
      endOrCancel();
    }
  });

  function syncOverlayObserver(): void {
    const shouldObserve = press !== null || cursorState !== "idle" || hoverRaf !== 0;
    if (shouldObserve && !observingOverlay) {
      overlayObserver.observe(document.documentElement, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ["open", "aria-expanded", "role", "class"],
      });
      observingOverlay = true;
    } else if (!shouldObserve && observingOverlay) {
      overlayObserver.disconnect();
      observingOverlay = false;
    }
  }

  function setCursorState(next: WarudoCursorState): void {
    if (!enableCursor) return;
    if (cursorState === next) {
      syncOverlayObserver();
      return;
    }
    cursorState = next;
    if (next === "idle") {
      delete document.documentElement.dataset.warudoCursor;
    } else {
      document.documentElement.dataset.warudoCursor = next;
    }
    syncOverlayObserver();
  }

  function cancelHoverRaf(): void {
    if (hoverRaf) {
      window.cancelAnimationFrame(hoverRaf);
      hoverRaf = 0;
    }
  }

  function clearHover(): void {
    cancelHoverRaf();
    if (!press) setCursorState("idle");
    syncOverlayObserver();
  }

  function clearTimers(): void {
    window.clearTimeout(startTimer);
    window.clearInterval(keepaliveTimer);
    if (moveVisualRaf) {
      window.cancelAnimationFrame(moveVisualRaf);
      moveVisualRaf = 0;
    }
    hasPendingVisualMove = false;
    startTimer = 0;
    keepaliveTimer = 0;
    delete document.documentElement.dataset.warudoPressing;
  }

  function cancelPress(): void {
    clearTimers();
    press = null;
    setCursorState("idle");
    syncOverlayObserver();
  }

  function endHold(): void {
    if (!press) return;
    const active = press;
    clearTimers();
    press = null;
    setCursorState("idle");
    syncOverlayObserver();
    if (active.holding) {
      emit("end", active.zone, active.x, active.y);
      onVisual?.({ phase: "end", zone: active.zone, clientX: active.lastX, clientY: active.lastY });
    }
  }

  function endOrCancel(): void {
    if (press?.holding) endHold();
    else cancelPress();
  }

  function emitVisualMove(zone: TouchZone, clientX: number, clientY: number): void {
    if (!onVisual) return;
    if (moveVisualRaf === 0) {
      onVisual({ phase: "move", zone, clientX, clientY });
      moveVisualRaf = window.requestAnimationFrame(() => {
        moveVisualRaf = 0;
        if (hasPendingVisualMove && press?.holding) {
          hasPendingVisualMove = false;
          onVisual({ phase: "move", zone: press.zone, clientX: press.lastX, clientY: press.lastY });
        } else {
          hasPendingVisualMove = false;
        }
      });
    } else {
      hasPendingVisualMove = true;
    }
  }

  function beginHold(): void {
    window.clearTimeout(startTimer);
    startTimer = 0;
    if (!press || press.holding) return;
    if (document.hidden || document.querySelector(OVERLAY)) {
      cancelPress();
      return;
    }
    const hit = hitTest(press.lastX, press.lastY);
    if (!hit) {
      cancelPress();
      return;
    }
    press.holding = true;
    press.zone = hit.zone;
    press.x = hit.x;
    press.y = hit.y;
    press.lastSentAt = performance.now();
    if (press.pointerType === "mouse") setCursorState("holding");
    emit("start", press.zone, press.x, press.y);
    onVisual?.({ phase: "start", zone: press.zone, clientX: press.lastX, clientY: press.lastY });
    keepaliveTimer = window.setInterval(() => {
      if (!press || !press.holding) return;
      if (document.hidden || document.querySelector(OVERLAY) || !hitTest(press.lastX, press.lastY)) {
        endHold();
        return;
      }
      const now = performance.now();
      if (now - press.lastSentAt >= HOLD_KEEPALIVE_MS) {
        press.lastSentAt = now;
        emit("hold", press.zone, press.x, press.y);
      }
    }, HOLD_THROTTLE_MS);
  }

  function updateHover(event: PointerEvent): void {
    if (!enableCursor) return;
    if (event.pointerType !== "mouse" || !event.isPrimary) return;
    if (event.buttons !== 0 || document.hidden || document.querySelector(OVERLAY) || !isStageSurfaceTarget(event.target)) {
      clearHover();
      return;
    }
    hoverX = event.clientX;
    hoverY = event.clientY;
    if (hoverRaf) return;
    hoverRaf = window.requestAnimationFrame(() => {
      hoverRaf = 0;
      if (press || document.hidden || document.querySelector(OVERLAY)) {
        if (!press) setCursorState("idle");
        syncOverlayObserver();
        return;
      }
      setCursorState(hitTest(hoverX, hoverY) ? "hover" : "idle");
    });
    syncOverlayObserver();
  }

  function onDown(event: PointerEvent): void {
    if (press) endOrCancel();
    if (!onSurface(event) || document.querySelector(OVERLAY)) {
      clearHover();
      return;
    }
    const hit = hitTest(event.clientX, event.clientY);
    if (!hit) {
      clearHover();
      return;
    }
    cancelHoverRaf();
    if (event.pointerType === "mouse") {
      event.preventDefault();
      const selection = window.getSelection();
      if (selection && selection.toString()) selection.removeAllRanges();
      document.documentElement.dataset.warudoPressing = "1";
      setCursorState("hover");
    } else {
      setCursorState("idle");
    }
    press = {
      id: event.pointerId,
      pointerType: event.pointerType,
      startX: event.clientX,
      startY: event.clientY,
      lastX: event.clientX,
      lastY: event.clientY,
      holding: false,
      lastSentAt: 0,
      zone: hit.zone,
      x: hit.x,
      y: hit.y,
    };
    syncOverlayObserver();
    startTimer = window.setTimeout(beginHold, HOLD_DELAY_MS);
  }

  function onMove(event: PointerEvent): void {
    if (!press) {
      updateHover(event);
      return;
    }
    if (press.id !== event.pointerId) return;
    if (event.pointerType === "mouse" && (event.buttons & 1) === 0) {
      clearHover();
      endOrCancel();
      return;
    }
    press.lastX = event.clientX;
    press.lastY = event.clientY;
    if (document.querySelector(OVERLAY)) {
      clearHover();
      endOrCancel();
      return;
    }
    if (!press.holding) {
      if (Math.hypot(event.clientX - press.startX, event.clientY - press.startY) > TAP_SLOP) {
        if (event.pointerType === "mouse" && press.zone === "head" && hitTest(event.clientX, event.clientY)) {
          beginHold();
        } else {
          cancelPress(); // Dragging out and back is still a drag/scroll.
        }
      }
      return;
    }
    const hit = hitTest(event.clientX, event.clientY);
    if (!hit) {
      endHold();
      return;
    }
    // Non-head zones stay in a calm hold without chasing pointer strokes.
    if (press.zone !== "head") return;
    emitVisualMove(press.zone, event.clientX, event.clientY);
    const now = performance.now();
    if (now - press.lastSentAt >= HOLD_THROTTLE_MS) {
      press.x = hit.x;
      press.y = hit.y;
      press.lastSentAt = now;
      emit("hold", press.zone, press.x, press.y);
    }
  }

  function onUp(event: PointerEvent): void {
    if (!press || press.id !== event.pointerId) return;
    press.lastX = event.clientX;
    press.lastY = event.clientY;
    if (press.holding) {
      endHold();
    } else {
      const moved = Math.hypot(event.clientX - press.startX, event.clientY - press.startY);
      cancelPress();
      if (moved <= TAP_SLOP && onSurface(event) && !document.querySelector(OVERLAY)) {
        const hit = hitTest(event.clientX, event.clientY);
        if (hit) {
          // Tilt toward the actual touch. A tap between both eyes shouldn't pull the head to one side.
          emit("tap", hit.zone, hit.x, hit.y);
          onVisual?.({ phase: "tap", zone: hit.zone, clientX: event.clientX, clientY: event.clientY });
        }
      }
    }
    if (
      event.pointerType === "mouse" &&
      !document.hidden &&
      !document.querySelector(OVERLAY) &&
      isStageSurfaceTarget(event.target) &&
      hitTest(event.clientX, event.clientY)
    ) {
      setCursorState("hover");
    }
  }

  function onCancel(event: PointerEvent): void {
    if (!press || press.id !== event.pointerId) return;
    clearHover();
    endOrCancel();
  }

  function onSelectStart(event: Event): void {
    if (press && press.pointerType === "mouse") {
      event.preventDefault();
    }
  }

  function onHoverLeave(): void {
    clearHover();
  }

  function onInterrupt(): void {
    clearHover();
    endOrCancel();
  }

  function onVisibility(): void {
    if (document.hidden) {
      clearHover();
      endOrCancel();
    }
  }

  function onKey(event: KeyboardEvent): void {
    if ((event.key === "Enter" || event.key === " ") && !event.repeat && !event.defaultPrevented &&
        !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && !document.querySelector(OVERLAY)) {
      event.preventDefault();
      emit("tap", "head", 0, 1);
      if (onVisual) {
        const frame = getCanvasFrame();
        if (frame) {
          onVisual({
            phase: "tap",
            zone: "head",
            clientX: frame.left + canvas.width * HEAD_VISUAL_CENTER.x * frame.scale,
            clientY: frame.top + canvas.height * HEAD_VISUAL_CENTER.y * frame.scale,
          });
        } else {
          const rect = canvas.getBoundingClientRect();
          onVisual({
            phase: "tap",
            zone: "head",
            clientX: rect.left + rect.width * HEAD_VISUAL_CENTER.x,
            clientY: rect.top + rect.height * HEAD_VISUAL_CENTER.y,
          });
        }
      }
    }
  }

  document.addEventListener("pointerdown", onDown, { capture: true, passive: false });
  document.addEventListener("pointermove", onMove, { capture: true, passive: true });
  document.addEventListener("pointerup", onUp, { capture: true, passive: true });
  document.addEventListener("pointercancel", onCancel, { capture: true, passive: true });
  document.addEventListener("selectstart", onSelectStart, true);
  document.addEventListener("mouseleave", onHoverLeave);
  document.documentElement.addEventListener("mouseleave", onHoverLeave);
  document.addEventListener("contextmenu", onInterrupt);
  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("blur", onInterrupt);
  canvas.addEventListener("keydown", onKey);
  return () => {
    clearHover();
    endOrCancel();
    document.removeEventListener("pointerdown", onDown, true);
    document.removeEventListener("pointermove", onMove, true);
    document.removeEventListener("pointerup", onUp, true);
    document.removeEventListener("pointercancel", onCancel, true);
    document.removeEventListener("selectstart", onSelectStart, true);
    document.removeEventListener("mouseleave", onHoverLeave);
    document.documentElement.removeEventListener("mouseleave", onHoverLeave);
    document.removeEventListener("contextmenu", onInterrupt);
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("blur", onInterrupt);
    canvas.removeEventListener("keydown", onKey);
  };
}
