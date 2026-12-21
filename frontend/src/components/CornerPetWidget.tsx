import { readProfileItem, writeProfileItem } from "../utils/profileStorage";
import { useEffect, useRef, useState } from "preact/hooks";
import type { RefObject } from "preact";
import { characterNickname } from "../state/appStore";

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

const PET_LINES = [
  "我一直在听呢。",
  "要聊点什么吗？",
  "休息一下喝口水吧，别太累啦。",
  "悄悄告诉你，语音情绪现在更顺滑咯~",
  "随时把图片或文档丢给我看看！",
  "嘿嘿，今天也要开心一点哦！",
];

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

  const [posOffset, setPosOffset] = useState<{ x: number; y: number }>(() => {
    try {
      const saved = readProfileItem(localStorage, "ytavern_pet_offset");
      if (saved) {
        const obj = JSON.parse(saved) as { x?: number; y?: number };
        if (typeof obj.x === "number" && typeof obj.y === "number") {
          return { x: obj.x, y: obj.y };
        }
      }
    } catch {
      // ignore
    }
    return { x: 0, y: 0 };
  });
  const latestOffsetRef = useRef(posOffset);
  latestOffsetRef.current = posOffset;

  const [walkShiftX, setWalkShiftX] = useState(0);
  const [facing, setFacing] = useState<1 | -1>(1);
  const [isDragging, setIsDragging] = useState(false);
  const [isHovered, setIsHovered] = useState(false);
  const [isNarrow, setIsNarrow] = useState(() => (typeof window !== "undefined" ? window.innerWidth <= 768 : false));
  const [bouncing, setBouncing] = useState(false);
  const [bubbleText, setBubbleText] = useState("");

  const dragRef = useRef<{
    active: boolean;
    pointerId: number;
    startX: number;
    startY: number;
    origX: number;
    origY: number;
    movedPx: number;
  }>({ active: false, pointerId: -1, startX: 0, startY: 0, origX: 0, origY: 0, movedPx: 0 });
  const lineIdxRef = useRef(0);
  const bubbleTimerRef = useRef<number | null>(null);

  useEffect(() => {
    const onResize = () => setIsNarrow(window.innerWidth <= 768);
    const onReset = () => {
      setPosOffset({ x: 0, y: 0 });
      latestOffsetRef.current = { x: 0, y: 0 };
      setWalkShiftX(0);
    };
    window.addEventListener("resize", onResize);
    window.addEventListener("ytavern-reset-pet", onReset);
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("ytavern-reset-pet", onReset);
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
        setFacing(next >= prev ? -1 : 1);
        return next;
      });
    }, 3900);
    return () => window.clearInterval(timer);
  }, [strollEnabled, isDragging, isHovered, isBusy, isSpeaking, isNarrow, hasRightCutout, side]);

  function triggerReaction() {
    lineIdxRef.current = (lineIdxRef.current + 1) % PET_LINES.length;
    setBubbleText(PET_LINES[lineIdxRef.current]);
    setBouncing(false);
    window.requestAnimationFrame(() => setBouncing(true));
    if (bubbleTimerRef.current !== null) window.clearTimeout(bubbleTimerRef.current);
    bubbleTimerRef.current = window.setTimeout(() => setBubbleText(""), 3200);
    onTapSfx?.();
  }

  function clampOffset(nx: number, ny: number): { x: number; y: number } {
    const maxX = Math.max(20, window.innerWidth - sizePx - 36);
    const maxY = Math.max(40, window.innerHeight - sizePx - 120);
    if (side === "right") {
      return { x: Math.max(-maxX, Math.min(18, nx)), y: Math.max(-maxY, Math.min(24, ny)) };
    }
    return { x: Math.max(-18, Math.min(maxX, nx)), y: Math.max(-maxY, Math.min(24, ny)) };
  }

  const displayBubble = stateHint || bubbleText;
  const tx = isNarrow ? 0 : posOffset.x + walkShiftX;
  const ty = isNarrow ? 0 : posOffset.y;

  return (
    <div
      class={`corner-mascot side-${side} ${hasRightCutout ? "avoid-cutout" : ""} ${isDragging ? "is-dragging" : ""} ${
        bouncing ? "is-bouncing" : ""
      }`}
      style={`transform: translate3d(${tx}px, ${ty}px, 0);`}
      title={`拖动可移动${characterNickname.value}，点击可互动（双击复位）`}
      onPointerEnter={() => setIsHovered(true)}
      onPointerLeave={() => setIsHovered(false)}
      onDblClick={(e) => {
        e.stopPropagation();
        const zero = { x: 0, y: 0 };
        setPosOffset(zero);
        latestOffsetRef.current = zero;
        setWalkShiftX(0);
        try {
          writeProfileItem(localStorage, "ytavern_pet_offset", null);
        } catch {
          // ignore
        }
        triggerReaction();
      }}
      onPointerDown={(e) => {
        if (e.button !== 0 || (e.target as HTMLElement)?.closest(".pet-micro-toolbar")) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        dragRef.current = {
          active: true,
          pointerId: e.pointerId,
          startX: e.clientX,
          startY: e.clientY,
          origX: posOffset.x,
          origY: posOffset.y,
          movedPx: 0,
        };
        setIsDragging(true);
      }}
      onPointerMove={(e) => {
        if (!dragRef.current.active || dragRef.current.pointerId !== e.pointerId) return;
        const dx = e.clientX - dragRef.current.startX;
        const dy = e.clientY - dragRef.current.startY;
        dragRef.current.movedPx = Math.hypot(dx, dy);
        const clamped = clampOffset(dragRef.current.origX + dx, dragRef.current.origY + dy);
        latestOffsetRef.current = clamped;
        setPosOffset(clamped);
      }}
      onPointerUp={(e) => {
        if (!dragRef.current.active || dragRef.current.pointerId !== e.pointerId) return;
        const moved = dragRef.current.movedPx;
        dragRef.current.active = false;
        setIsDragging(false);
        try {
          e.currentTarget.releasePointerCapture(e.pointerId);
        } catch {
          // ignore
        }
        if (moved < 6) {
          triggerReaction();
        } else {
          try {
            writeProfileItem(localStorage, "ytavern_pet_offset", JSON.stringify(latestOffsetRef.current));
          } catch {
            // ignore
          }
        }
      }}
      onPointerCancel={() => {
        dragRef.current.active = false;
        setIsDragging(false);
      }}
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
          alt={`${characterNickname.value}桌宠`}
          draggable={false}
          decoding="async"
          style={`width: var(--mascot-size, ${sizePx}px);`}
        />
      </div>
    </div>
  );
}
