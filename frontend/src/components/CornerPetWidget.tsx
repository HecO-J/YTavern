import { readProfileItem, writeProfileItem } from "../utils/profileStorage";
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { RefObject } from "preact";
import { activeCharacterSignal, characterNickname, isSingingSignal, themesSignal } from "../state/appStore";

interface CornerPetWidgetProps {
  imgRef: RefObject<HTMLImageElement>;
  mascotUrl: string;
  side: "left" | "right";
  sizePx: number;
  strollEnabled: boolean;
  hasRightCutout: boolean;
  isBusy: boolean;
  isSpeaking: boolean;
  stateHint: string;
  onTapSfx?: () => void;
  onToggleStroll?: () => void;
  onHide?: () => void;
}

type Offset = { x: number; y: number };

function persistOffset(offset: Offset | null) {
  try {
    writeProfileItem(localStorage, "ytavern_pet_offset", offset ? JSON.stringify(offset) : null);
  } catch { /* Read-only storage still allows dragging for this session. */ }
}

function translate({ x, y }: Offset) {
  return `translate3d(${x}px, ${y}px, 0)`;
}

const reactions = {
  idle: ["嗯？", "在呢。", "怎么啦？"],
  speaking: ["稍等一下…", "嗯嗯…"],
  singing: ["♪", "♫"],
  after_singing: ["呼…", "唱完啦。"],
};

// Packs can supply a list or state-specific lists in the theme manifest's
// shared.corner_mascot_lines, or in the active character metadata.
function petLines(config: unknown, state: keyof typeof reactions): string[] {
  if (!config || typeof config !== "object" || !("corner_mascot_lines" in config)) return [];
  const lines = config.corner_mascot_lines;
  const list: unknown = Array.isArray(lines) ? lines
    : lines && typeof lines === "object" ? (lines as Record<string, unknown>)[state] : null;
  if (!Array.isArray(list)) return [];
  return list.filter((line): line is string => typeof line === "string" && line.length <= 64)
    .map(line => line.trim()).filter(Boolean);
}

export function CornerPetWidget(props: CornerPetWidgetProps) {
  const {
    imgRef,
    mascotUrl,
    side,
    sizePx,
    strollEnabled,
    hasRightCutout,
    isBusy,
    isSpeaking,
    stateHint,
    onTapSfx,
    onToggleStroll,
    onHide,
  } = props;

  const pet = useRef<HTMLDivElement>(null);
  const bounds = useRef({left: 0, right: 0, top: 0, bottom: 0});
  const [posOffset, setPosOffset] = useState<Offset>(() => {
    try {
      const saved = readProfileItem(localStorage, "ytavern_pet_offset");
      if (saved) {
        const obj = JSON.parse(saved) as { x?: number; y?: number };
        if (typeof obj.x === "number" && Number.isFinite(obj.x) && typeof obj.y === "number" && Number.isFinite(obj.y)) {
          return { x: obj.x, y: obj.y };
        }
      }
    } catch {
      // ignore
    }
    return { x: 0, y: 0 };
  });
  const latestOffsetRef = useRef(posOffset);

  const [walkShiftX, setWalkShiftX] = useState(0);
  const [facing, setFacing] = useState<1 | -1>(1);
  const [isDragging, setIsDragging] = useState(false);
  const [isHovered, setIsHovered] = useState(false);
  const [isNarrow, setIsNarrow] = useState(() => (typeof window !== "undefined" ? window.innerWidth <= 768 : false));
  const [bouncing, setBouncing] = useState(false);
  const [bubbleText, setBubbleText] = useState("");
  const displayBubble = bubbleText || (isSpeaking ? "♪" : stateHint);
  const fallbackMeasure = useRef<() => void>();

  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    origin: Offset;
    offset: Offset;
    moved: boolean;
  } | null>(null);
  const pack = activeCharacterSignal.value;
  const singing = isSingingSignal.value;
  const lastSong = useRef({singing, ended: -Infinity});
  const recent = useRef(new Map<string, number>());
  const lastTap = useRef(-Infinity);
  const bubbleTimerRef = useRef<number | null>(null);

  useLayoutEffect(() => {
    recent.current.clear();
    lastTap.current = -Infinity;
    lastSong.current = {singing, ended: -Infinity};
    setBubbleText("");
    if (bubbleTimerRef.current !== null) window.clearTimeout(bubbleTimerRef.current);
  }, [pack?.id]);

  useLayoutEffect(() => {
    if (!singing && lastSong.current.singing) lastSong.current.ended = performance.now();
    lastSong.current.singing = singing;
  }, [singing]);

  function clampOffset(x: number, y: number): Offset {
    const {left, right, top, bottom} = bounds.current;
    return { x: Math.max(left, Math.min(right, x)), y: Math.max(top, Math.min(bottom, y)) };
  }

  function cancelDrag() {
    const drag = dragRef.current;
    if (!drag) return;
    dragRef.current = null;
    setIsDragging(false);
    if (pet.current?.hasPointerCapture(drag.pointerId)) pet.current.releasePointerCapture(drag.pointerId);
    if (pet.current) pet.current.style.transform = translate(latestOffsetRef.current);
  }

  function resetPosition() {
    cancelDrag();
    latestOffsetRef.current = {x: 0, y: 0};
    setPosOffset(latestOffsetRef.current);
    setWalkShiftX(0);
    persistOffset(null);
  }

  useLayoutEffect(() => {
    const node = pet.current;
    if (!node) return;
    const measure = () => {
      const narrow = window.innerWidth <= 768;
      setIsNarrow(narrow);
      if (narrow) {
        cancelDrag();
        setWalkShiftX(0);
        return;
      }
      // offsetLeft/Top exclude transforms, even mid-stroll. Measure the
      // toolbar, bubble and actual sprite rather than assuming a square.
      const width = node.offsetWidth, height = node.offsetHeight;
      if (!width || !height) return;
      const left = -node.offsetLeft, top = -node.offsetTop;
      bounds.current = {
        left, top, right: left + Math.max(0, window.innerWidth - width),
        bottom: top + Math.max(0, window.innerHeight - height),
      };
      const base = latestOffsetRef.current;
      const next = clampOffset(base.x, base.y);
      if (next.x !== base.x || next.y !== base.y) {
        latestOffsetRef.current = next;
        setPosOffset(next);
        persistOffset(next);
      }
      const drag = dragRef.current;
      if (drag) {
        drag.offset = clampOffset(drag.offset.x, drag.offset.y);
        node.style.transform = translate(drag.offset);
      }
      setWalkShiftX(shift => clampOffset(next.x + shift, next.y).x - next.x);
      // A resize can put the start of a 720 ms walk outside the viewport.
      // Snap only that correction, preserving normal in-bounds transitions.
      const rect = node.getBoundingClientRect();
      if (!drag && (rect.left < 0 || rect.right > window.innerWidth || rect.top < 0 || rect.bottom > window.innerHeight)) {
        const previous = node.style.transition;
        node.style.transition = "none";
        node.style.transform = translate(next);
        node.getBoundingClientRect();
        node.style.transition = previous;
      }
    };
    measure();
    const resize = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    if (!resize) fallbackMeasure.current = measure;
    resize?.observe(node);
    window.addEventListener("resize", measure);
    return () => {
      resize?.disconnect();
      fallbackMeasure.current = undefined;
      window.removeEventListener("resize", measure);
    };
  }, [side, sizePx, hasRightCutout]);

  useLayoutEffect(() => {
    fallbackMeasure.current?.();
  }, [displayBubble]);

  useEffect(() => {
    window.addEventListener("ytavern-reset-pet", resetPosition);
    return () => {
      window.removeEventListener("ytavern-reset-pet", resetPosition);
      if (bubbleTimerRef.current !== null) window.clearTimeout(bubbleTimerRef.current);
    };
  }, []);

  // Codex 风格桌宠自由小步漫步（悬停、拖拽、忙碌或窄屏自动停步）
  useEffect(() => {
    if (!strollEnabled || isDragging || isHovered || isBusy || isSpeaking || isNarrow) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
    const timer = window.setInterval(() => {
      setWalkShiftX((prev) => {
        const step = (Math.random() > 0.5 ? 1 : -1) * (16 + Math.round(Math.random() * 24));
        const maxRange = hasRightCutout && side === "right" ? 44 : 74;
        let next = prev + step;
        if (next > maxRange) next = maxRange - 14;
        if (next < -maxRange) next = -maxRange + 14;
        const base = latestOffsetRef.current;
        next = clampOffset(base.x + next, base.y).x - base.x;
        setFacing(next >= prev ? -1 : 1);
        return next;
      });
    }, 3900);
    return () => window.clearInterval(timer);
  }, [strollEnabled, isDragging, isHovered, isBusy, isSpeaking, isNarrow, hasRightCutout, side]);

  function triggerReaction() {
    const now = performance.now();
    if (now - lastTap.current < 3500) return;
    const state = singing ? "singing" : isSpeaking ? "speaking"
      : now - lastSong.current.ended < 15000 ? "after_singing" : "idle";
    const themes = themesSignal.peek();
    const shared = !themes?.pack_id || themes.pack_id === pack?.id ? themes?.shared : null;
    const lines = [...petLines(pack, state), ...petLines(shared, state)];
    for (const [line, time] of recent.current) if (now - time >= 12000) recent.current.delete(line);
    const line = (lines.length ? lines : reactions[state]).find(item => !recent.current.has(item));
    if (!line) return;
    recent.current.set(line, now);
    lastTap.current = now;
    setBubbleText(line);
    if (!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      setBouncing(false);
      window.requestAnimationFrame(() => setBouncing(true));
    }
    if (bubbleTimerRef.current !== null) window.clearTimeout(bubbleTimerRef.current);
    bubbleTimerRef.current = window.setTimeout(() => setBubbleText(""), 3200);
    if (!singing && !isSpeaking) onTapSfx?.();
  }

  const position = isNarrow ? { x: 0, y: 0 }
    : dragRef.current?.offset ?? { x: posOffset.x + walkShiftX, y: posOffset.y };

  return (
    <div
      class={`corner-mascot side-${side} ${hasRightCutout ? "avoid-cutout" : ""} ${isDragging ? "is-dragging" : ""} ${
        bouncing ? "is-bouncing" : ""
      }`}
      ref={pet}
      style={{ transform: translate(position), ...(isNarrow ? { cursor: "pointer", touchAction: "manipulation", transition: "none" } : {}) }}
      title={isNarrow ? `点击与${characterNickname.value}互动` : `拖动可移动${characterNickname.value}，点击可互动（双击复位）`}
      onClick={isNarrow ? triggerReaction : undefined}
      onPointerEnter={() => setIsHovered(true)}
      onPointerLeave={() => setIsHovered(false)}
      onDblClick={(e) => {
        if (isNarrow || (e.target as HTMLElement).closest(".pet-micro-toolbar")) return;
        e.stopPropagation();
        resetPosition();
        triggerReaction();
      }}
      onPointerDown={(e) => {
        if (isNarrow || dragRef.current || e.button !== 0 || (e.target as HTMLElement).closest(".pet-micro-toolbar")) return;
        const matrix = new DOMMatrixReadOnly(getComputedStyle(e.currentTarget).transform);
        const origin = clampOffset(matrix.m41, matrix.m42);
        e.currentTarget.setPointerCapture(e.pointerId);
        dragRef.current = {
          pointerId: e.pointerId,
          startX: e.clientX,
          startY: e.clientY,
          origin, offset: origin, moved: false,
        };
        setIsDragging(true);
      }}
      onPointerMove={(e) => {
        const drag = dragRef.current;
        if (!drag || drag.pointerId !== e.pointerId) return;
        const dx = e.clientX - drag.startX;
        const dy = e.clientY - drag.startY;
        drag.moved ||= Math.hypot(dx, dy) >= 6;
        drag.offset = clampOffset(drag.origin.x + dx, drag.origin.y + dy);
        e.currentTarget.style.transform = translate(drag.offset);
      }}
      onPointerUp={(e) => {
        const drag = dragRef.current;
        if (!drag || drag.pointerId !== e.pointerId) return;
        if (!drag.moved) {
          cancelDrag();
          triggerReaction();
          return;
        }
        dragRef.current = null;
        latestOffsetRef.current = drag.offset;
        setPosOffset(drag.offset);
        setWalkShiftX(0);
        setIsDragging(false);
        persistOffset(drag.offset);
        e.currentTarget.releasePointerCapture(e.pointerId);
      }}
      onPointerCancel={e => { if (dragRef.current?.pointerId === e.pointerId) cancelDrag(); }}
      onLostPointerCapture={e => { if (dragRef.current?.pointerId === e.pointerId) cancelDrag(); }}
    >
      {displayBubble && (
        <div class="pet-speech-bubble" role="status">
          {displayBubble}
        </div>
      )}

      <div class="pet-micro-toolbar" aria-label="桌宠快捷控制">
        {onToggleStroll && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onToggleStroll();
            }}
          >
            {strollEnabled ? "休息" : "巡游"}
          </button>
        )}
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            triggerReaction();
          }}
        >
          互动
        </button>
        {onHide && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onHide();
            }}
          >
            隐藏
          </button>
        )}
      </div>

      <div class="pet-sprite-flip" style={`transform: scaleX(${facing});`}>
        <img
          ref={imgRef}
          src={mascotUrl}
          onLoad={() => fallbackMeasure.current?.()}
          alt={`${characterNickname.value}桌宠`}
          draggable={false}
          decoding="async"
          style={`width: var(--mascot-size, ${sizePx}px);`}
        />
      </div>
    </div>
  );
}
