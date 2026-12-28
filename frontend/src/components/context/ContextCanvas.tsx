import type { JSX } from "preact";
import { useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { UiIcon } from "../UiIcon";
import { linkError } from "./contextFlow";

export interface CanvasNode {
  id: string;
  title: string;
  hint: string;
  result: string;
  tone?: "source" | "step" | "output" | "muted";
  disabled?: boolean;
  locked?: boolean;
}
interface Props {
  nodes: CanvasNode[];
  edges: [string, string][];
  selected: string;
  onSelect: (id: string) => void;
  onOpen?: (id: string) => void;
  onEdge?: (index: number) => void;
  onConnect?: (from: string, to: string | null) => void;
  professional?: boolean;
  layoutKey: string;
  full?: boolean;
}
type Point = {x: number; y: number};
type Box = Point & {width: number; height: number; bundle?: boolean; side?: boolean};
type Camera = Point & {zoom: number};
type Pointer = JSX.TargetedPointerEvent<HTMLDivElement>;
type Drag = {pointer: number; start: Point; camera: Camera; id?: string; from?: string;
  offset: Point; moved: boolean; distance?: number; origin: Point; pan?: Camera};
const origin = {x: 0, y: 0};
const translation = (p: Point) => "translate3d(" + p.x + "px," + p.y + "px,0)";
const clamp = (value: number, low: number, high: number) => Math.min(high, Math.max(low, value));
const shift = (p: Point, q: Point): Point => ({x: p.x + q.x, y: p.y + q.y});
const middle = (a: Point, b: Point): Point => ({x: (a.x + b.x) / 2, y: (a.y + b.y) / 2});
const center = (b: Box) => ({x: b.x + b.width / 2, y: b.y + b.height / 2});
const port = (b: Box, output: boolean, vertical: boolean) => vertical && !b.side
  ? {x: center(b).x, y: b.y + (output ? b.height : 0)}
  : {x: b.x + (output ? b.width : 0), y: center(b).y};

// Rank by data dependency, including non-topological node lists. Keep unconnected
// draft steps in the middle so both ports are accessible before the next edit.
function columns(nodes: CanvasNode[], edges: Props["edges"]) {
  const ranks = new Map<string, number>();
  const draft = nodes.some(n => n.id === "in") && nodes.some(n => n.id === "out");
  function visit(id: string): number {
    if (ranks.has(id)) return ranks.get(id)!;
    ranks.set(id, 0);
    const rank = Math.max(draft && id !== "in" ? 1 : 0,
      ...edges.filter(([, to]) => to === id).map(([from]) => visit(from) + 1));
    ranks.set(id, rank);
    return rank;
  }
  for (const n of nodes) visit(n.id);
  if (draft) ranks.set("out", Math.max(...nodes.filter(n => n.id !== "out").map(n => visit(n.id))) + 1);
  const groups: string[][] = [];
  for (const n of nodes) (groups[visit(n.id)] ??= []).push(n.id);
  return groups.filter(Boolean);
}

function layout(groups: string[][], width: number, heights: Map<string, number>, editable: boolean) {
  const count = groups.length;
  const gap = editable ? (width < count * 200 ? 60 : 70) : 40;
  const vertical = width < .92 * (28 + count * 126 + (count - 1) * gap);
  const boxes = new Map<string, Box>();
  const height = (id: string) => heights.get(id) || 90;
  if (vertical) {
    // Stack parallel filters between two side rails on a phone. For a read-only
    // overview, use two input columns and a shared central wire instead.
    const rails = editable && count === 3 && groups[1].length >= 3;
    let y = 0;
    for (const [rank, group] of groups.entries()) {
      const bundle = !editable && rank === 0 && group.length >= 3 && groups[1]?.length === 1;
      const across = rails ? 1 : bundle ? 2 : group.length;
      const w = rails ? clamp(width - 140, 120, 280) : clamp((width - 28 - 20 * (across - 1)) / across, 105, 346);
      for (let i = 0; i < group.length; i += across) {
        const row = group.slice(i, i + across), h = Math.max(...row.map(height));
        row.forEach((id, j) => boxes.set(id, {x: (j - (across - 1) / 2) * (w + 20) - w / 2,
          y: y + (h - height(id)) / 2, width: w, height: height(id), bundle, side: rails && rank === 1}));
        y += h + (i + across < group.length ? 12 : rails ? 42 : gap);
      }
    }
  } else {
    const w = clamp((width - 32 - (count - 1) * gap) / count, 126, 218);
    for (const [rank, group] of groups.entries()) {
      let y = -(group.reduce((sum, id) => sum + height(id), 0) + (group.length - 1) * 14) / 2;
      for (const id of group) {
        boxes.set(id, {x: rank * (w + gap), y, width: w, height: height(id)});
        y += height(id) + 14;
      }
    }
  }
  return {boxes, vertical};
}

function bend(a: Point, b: Point, vertical: boolean) {
  const span = clamp(Math.abs(vertical ? b.y - a.y : b.x - a.x) * .53, 14, 180);
  const dx = vertical ? 0 : span, dy = vertical ? span : 0;
  return `M${a.x} ${a.y} C${a.x + dx} ${a.y + dy} ${b.x - dx} ${b.y - dy} ${b.x} ${b.y}`;
}

function diagram(boxes: Map<string, Box>, vertical: boolean, groups: string[][], edges: Props["edges"]) {
  const cards = [...boxes.values()];
  const rail = cards.some(b => b.side) ? 54 : 0;
  const left = Math.min(...cards.map(b => b.x)) - rail, bottom = Math.max(...cards.map(b => b.y + b.height));
  const railRight = Math.max(...cards.map(b => b.x + b.width)) + rail;
  let right = railRight, top = Math.min(...cards.map(b => b.y));
  const wires = edges.flatMap(([from, to], index) => {
    const start = boxes.get(from), end = boxes.get(to);
    if (!start || !end) return [];
    const a = port(start, true, vertical), b = port(end, false, vertical);
    let path = bend(a, b, vertical), plus = middle(a, b);
    // Route a bypass around the intervening cards instead of covering them.
    const skips = groups.findIndex(g => g.includes(to)) - groups.findIndex(g => g.includes(from)) > 1;
    if (start.bundle) {
      const c = center(start);
      path = `M${c.x} ${c.y} H${b.x} V${b.y}`;
    } else if (end.side) {
      plus = {x: b.x - 33, y: b.y};
      path = `M${a.x} ${a.y} C${a.x} ${a.y+33} ${left} ${a.y} ${left} ${a.y+40} V${b.y-10} Q${left} ${b.y} ${left+10} ${b.y} H${b.x}`;
    } else if (start.side) {
      plus = {x: a.x + 33, y: a.y};
      path = `M${a.x} ${a.y} H${railRight-10} Q${railRight} ${a.y} ${railRight} ${a.y+10} V${b.y-40} C${railRight} ${b.y} ${b.x} ${b.y-33} ${b.x} ${b.y}`;
    } else if (skips && vertical) {
      right += 42;
      plus.x = right;
      path = `M${a.x} ${a.y} C${a.x} ${a.y + 50} ${right} ${a.y} ${right} ${a.y + 52} V${b.y - 52} C${right} ${b.y} ${b.x} ${b.y - 50} ${b.x} ${b.y}`;
    } else if (skips) {
      top -= 42;
      plus.y = top;
      path = `M${a.x} ${a.y} C${a.x + 50} ${a.y} ${a.x} ${top} ${a.x + 52} ${top} H${b.x - 52} C${b.x} ${top} ${b.x - 50} ${b.y} ${b.x} ${b.y}`;
    }
    return [{from, to, index, path, plus, end: b, down: vertical && !end.side}];
  });
  return {wires, width: right - left, height: bottom - top, x: (left + right) / 2, y: (top + bottom) / 2};
}

export function ContextCanvas({nodes, edges, selected, onSelect, onOpen, onEdge, onConnect,
  professional, layoutKey, full}: Props) {
  const stage = useRef<HTMLDivElement>(null);
  const panLayer = useRef<HTMLDivElement>(null);
  const drag = useRef<Drag>();
  const pointers = useRef(new Map<number, Point>());
  const suppressClick = useRef(false);
  const [size, setSize] = useState({width: 720, height: 260});
  const [heights, setHeights] = useState(new Map<string, number>());
  const [offsets, setOffsets] = useState(new Map<string, Point>());
  const [view, setView] = useState<Camera>();
  const [wire, setWire] = useState<{from: string; point?: Point}>();
  const [error, setError] = useState("");
  const ports = Boolean(professional && onConnect);
  const topology = useMemo(() => JSON.stringify([layoutKey, nodes.map(n => n.id), edges]), [layoutKey, nodes, edges]);
  const groups = useMemo(() => columns(nodes, edges), [topology]);
  const editable = !!onEdge;
  const base = useMemo(() => layout(groups, size.width, heights, editable), [groups, size.width, heights, editable]);
  const {vertical} = base;
  const initial = useMemo(() => diagram(base.boxes, vertical, groups, edges), [base, groups]);
  const {boxes, graph} = useMemo(() => {
    if (!offsets.size) return {boxes: base.boxes, graph: initial};
    const boxes = new Map(base.boxes);
    for (const [id, delta] of offsets) {
      const box = boxes.get(id);
      if (box) boxes.set(id, {...box, ...shift(box, delta)});
    }
    return {boxes, graph: diagram(boxes, vertical, groups, edges)};
  }, [initial, offsets]);
  const nodeById = useMemo(() => new Map(nodes.map(n => [n.id, n])), [nodes]);
  const frame = useRef<number>();
  function cancelMove() {
    if (frame.current !== undefined) cancelAnimationFrame(frame.current);
    frame.current = undefined;
  }
  useLayoutEffect(() => cancelMove, []);

  useLayoutEffect(() => {
    const el = stage.current;
    if (!el) return;
    function measure() {
      if (!el || !el.clientWidth || !el.clientHeight) return;
      const {clientWidth: width, clientHeight: height} = el;
      setSize(old => old.width === width && old.height === height ? old : {width, height});
      const next = new Map<string, number>();
      el.querySelectorAll<HTMLElement>("[data-canvas-id]").forEach(card => {
        next.set(card.dataset.canvasId!, card.offsetHeight);
      });
      setHeights(old => old.size === next.size && [...next].every(([id, h]) => old.get(id) === h) ? old : next);
    }
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    el.querySelectorAll("[data-canvas-id]").forEach(card => observer.observe(card));
    return () => observer.disconnect();
  }, [topology]);

  function reset() {
    cancelMove();
    setOffsets(new Map()); setView(undefined); setWire(undefined); setError("");
    pointers.current.clear(); drag.current = undefined;
  }
  useLayoutEffect(reset, [topology, vertical]);
  useLayoutEffect(() => {setView(undefined)}, [size.width, size.height, full]);
  useLayoutEffect(() => {setWire(undefined); setError("")}, [ports]);
  if (!nodes.length) return null;
  const zoom = clamp(Math.min((size.width - (onEdge ? 32 : 28)) / graph.width, (size.height - 34) / graph.height), .22, 1);
  const camera = view ?? {x: size.width / 2 - graph.x * zoom, y: size.height / 2 - graph.y * zoom, zoom};
  const screen = (p: Point) => ({x: p.x * camera.zoom, y: p.y * camera.zoom});
  const scene = (p: Point) => ({x: (p.x - camera.x) / camera.zoom, y: (p.y - camera.y) / camera.zoom});
  function local(event: MouseEvent) {
    const rect = stage.current!.getBoundingClientRect();
    return {x: event.clientX - rect.left, y: event.clientY - rect.top};
  }
  function zoomAt(factor: number, at = {x: size.width / 2, y: size.height / 2}, from = camera) {
    const z = clamp(from.zoom * factor, .22, 2.4);
    setView({zoom: z, x: at.x - (at.x - from.x) * z / from.zoom, y: at.y - (at.y - from.y) * z / from.zoom});
  }
  function moveCard(id: string, offset: Point) {
    setView(camera);
    setOffsets(old => new Map(old).set(id, offset));
  }
  function connect(from: string, to: string | null) {
    setWire(undefined);
    const reason = to ? linkError(edges, from, to) : "";
    setError(reason);
    if (!reason) onConnect?.(from, to);
  }
  function pinch() {
    const [a, b] = pointers.current.values();
    return {mid: middle(a, b), distance: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y))};
  }
  function begin(e: Pointer) {
    if (e.button !== 0) return;
    suppressClick.current = false;
    const button = (e.target as Element).closest("button");
    const id = button?.dataset.node, from = button?.dataset.output;
    if ((button && !id && !from) || (e.target as Element).closest("[data-wire]")) return;
    const start = local(e);
    pointers.current.set(e.pointerId, start);
    (button || e.currentTarget).setPointerCapture(e.pointerId);
    const item = {pointer: e.pointerId, start, camera: drag.current?.pan ?? camera, moved: false,
      origin: {x: e.clientX - start.x, y: e.clientY - start.y}, offset: offsets.get(id || "") ?? origin};
    drag.current = pointers.current.size === 1 ? {...item, id, from} : {...item, distance: pinch().distance};
    setError("");
  }
  function move(e: Pointer) {
    const d = drag.current;
    if (!d || !pointers.current.has(e.pointerId)) return;
    pointers.current.set(e.pointerId, {x: e.clientX - d.origin.x, y: e.clientY - d.origin.y});
    if (frame.current === undefined) frame.current = requestAnimationFrame(applyMove);
  }
  function applyMove() {
    frame.current = undefined;
    const d = drag.current;
    if (!d) return;
    const p = pointers.current.get(d.pointer);
    if (!p) return;
    if (d.distance) {
      const pair = pinch();
      d.moved = true; setWire(undefined);
      zoomAt(pair.distance / d.distance, pair.mid, d.camera);
      return;
    }
    const dx = p.x - d.start.x, dy = p.y - d.start.y;
    if (!d.moved && Math.hypot(dx, dy) < 4) return;
    d.moved = true;
    if (d.from) {setWire({from: d.from, point: scene(p)}); return}
    setWire(undefined);
    if (d.id) moveCard(d.id, {x: d.offset.x + dx / d.camera.zoom, y: d.offset.y + dy / d.camera.zoom});
    else if (panLayer.current && stage.current) {
      // Pan never changes topology, zoom or the positions relative to each
      // other. Move the entire layer once per frame and commit on release.
      d.pan = {...d.camera, x: d.camera.x + dx, y: d.camera.y + dy};
      panLayer.current.style.transform = translation(d.pan);
      stage.current.style.backgroundPosition = d.pan.x + "px " + d.pan.y + "px";
    }
  }
  function end(e: Pointer) {
    const d = drag.current;
    if (frame.current !== undefined && pointers.current.has(e.pointerId)) {
      cancelMove();
      applyMove();
    }
    if (!pointers.current.delete(e.pointerId) || !d) return;
    drag.current = undefined;
    pointers.current.clear();
    if (d.pan) setView(d.pan);
    suppressClick.current = d.moved;
    if (!d.moved || !d.from) return;
    setWire(undefined);
    const target = document.elementFromPoint(e.clientX, e.clientY);
    if (e.type !== "pointerup" || !e.currentTarget.contains(target)) return;
    if (target?.closest("[data-output]")) {setError("请连接到输入端"); return}
    connect(d.from, target?.closest<HTMLElement>("[data-canvas-id]")?.dataset.canvasId ?? null);
  }
  const beginWire = (from: string) => {setError(""); setWire(wire?.from === from ? undefined : {from})};
  const editing = ports && wire && boxes.has(wire.from) ? wire : null;
  return <div class="context-canvas" data-full={!!full} data-vertical={vertical}
    data-dense={groups.some(group => group.length > 2)}
    onKeyDown={event => {
      if (event.key === "Escape" && (wire || error)) {
        event.stopPropagation(); event.preventDefault();
        drag.current = undefined; pointers.current.clear(); setWire(undefined); setError("");
      }
    }}>
    <div class="cc-stage" ref={stage} role="group" aria-label="节点画布"
      style={{"--cc-height": (initial.height + 40) + "px", backgroundPosition: camera.x + "px " + camera.y + "px"}}
      onPointerDown={begin} onPointerMove={move} onPointerUp={end} onPointerCancel={end}
      onFocusCapture={e => {
        const target = e.target;
        if (!(target instanceof HTMLElement) || !target.matches(":focus-visible")) return;
        const card = target.getBoundingClientRect(), stageRect = e.currentTarget.getBoundingClientRect();
        if (card.left >= stageRect.left && card.right <= stageRect.right &&
            card.top >= stageRect.top && card.bottom <= stageRect.bottom) return;
        setView({...camera, x: camera.x + (stageRect.left + stageRect.right - card.left - card.right) / 2,
          y: camera.y + (stageRect.top + stageRect.bottom - card.top - card.bottom) / 2});
      }}
      onWheel={event => {
        if (!event.ctrlKey && !full && !event.currentTarget.matches(":focus-within")) return;
        event.preventDefault();
        zoomAt(Math.exp(-event.deltaY * .0013), local(event));
      }}
      onClickCapture={e => {
        if (suppressClick.current && e.detail) {e.stopPropagation(); e.preventDefault()}
        else if (!(e.target as Element).closest("button,[data-wire]")) setWire(undefined);
        suppressClick.current = false;
      }}>
      <div ref={panLayer} class="cc-pan" style={{position: "absolute", inset: 0, transform: translation(camera)}}>
      <div class="cc-world" style={{transform: `scale(${camera.zoom})`}}>
        <svg class="cc-wires" aria-hidden="true" width="1" height="1">
          {graph.wires.map(w => {
            const active = selected === w.from || selected === w.to;
            const margin = ports ? 10 : 2;
            return <g key={w.index} class={active ? "is-active" : ""}>
              <path d={w.path}/>
              <path transform={`translate(${w.end.x - (w.down ? 0 : margin)},${w.end.y - (w.down ? margin : 0)})`}
                d={w.down ? "M-4 -7 L0 0 L4 -7" : "M-7 -4 L0 0 L-7 4"}/>
              {onEdge && <path data-wire={w.index} class="cc-hit" d={w.path} onClick={() => onEdge(w.index)}/>}
            </g>;
          })}
          {editing?.point && <path class="cc-preview" d={bend(port(boxes.get(editing.from)!, true, vertical), editing.point, vertical)}/>}
        </svg>
        {groups.flat().map(id => {
          const n = nodeById.get(id)!;
          const box = boxes.get(n.id)!, selectedNode = n.id === selected;
          const available = editing && !linkError(edges, editing.from, n.id);
          return <div key={n.id} class="cc-node" data-canvas-id={n.id} data-tone={n.tone || "step"}
            data-compact={box.width < 155} data-inline={vertical && box.width > 236} data-side={!!box.side}
            data-disabled={!!n.disabled} data-available={!!available}
            style={{width: box.width, transform: `translate(${box.x}px,${box.y}px)`}}>
            <button type="button" class="cc-card" data-node={n.id} aria-pressed={selectedNode}
              onClick={() => editing ? connect(editing.from, n.id) : onSelect(n.id)}
              onDblClick={() => onOpen?.(n.id)}
              onKeyDown={event => {
                if (event.key === "Enter" && onOpen && !editing) {event.preventDefault(); onOpen(n.id); return}
                const amount = event.shiftKey ? 32 : 8;
                const delta = new Map([["ArrowRight", {x:amount, y:0}], ["ArrowLeft", {x:-amount, y:0}],
                  ["ArrowUp", {x:0, y:-amount}], ["ArrowDown", {x:0, y:amount}]]).get(event.key);
                if (delta) {event.preventDefault(); moveCard(n.id, shift(offsets.get(n.id) || origin, delta))}
              }}>
              <span class="cc-title"><UiIcon name={n.tone === "source" ? "bookmark" : n.tone === "output" ? "check" : n.locked ? "pin" : "settings"}/>{n.title}</span>
              <span class="cc-hint">{n.hint}</span>
              <span class="cc-result">{n.result}</span>
            </button>
            {ports && n.id !== "in" && <button type="button" class="cc-port cc-input" aria-label={n.title+"的输入端"}
              onClick={() => editing ? connect(editing.from, n.id) : setError("先点上一步的输出端")}/>}
            {ports && n.id !== "out" && <button type="button" class="cc-port cc-output" data-output={n.id}
              aria-pressed={editing?.from === n.id} aria-label={n.title+"的输出端"} onClick={() => beginWire(n.id)}/>}
          </div>;
        })}
      </div>
      {onEdge && graph.wires.map(w => {
        const at = screen(w.plus);
        return <button key={w.index} type="button" class="cc-plus" style={{left: at.x, top: at.y}}
          aria-label={`在${nodeById.get(w.from)?.title}和${nodeById.get(w.to)?.title}之间插入步骤`}
          onClick={() => onEdge(w.index)}><UiIcon name="plus"/></button>;
      })}
      </div>
    </div>
    <div class="cc-toolbar">
      <div class="cc-buttons">
        <button type="button" aria-label="缩小画布" onClick={() => zoomAt(.83)}>−</button>
        <button type="button" aria-label="适合画布" title="适合画布" onClick={() => setView(undefined)}>{Math.round(camera.zoom * 100)}%</button>
        <button type="button" aria-label="放大画布" onClick={() => zoomAt(1.2)}><UiIcon name="plus"/></button>
        <button type="button" aria-label="自动排列" title="自动排列" onClick={reset}>
          <svg width="16" height="16" viewBox="0 0 16 16" stroke="currentColor" fill="none" aria-hidden="true">
            <path d="M1 1h5v5H1z M10 1h5v5h-5z M1 10h5v5H1z M10 10h5v5h-5z"/>
          </svg>
        </button>
      </div>
      <span role="status" class={error ? "cc-error" : ""}>{error || (editing ? "点亮起的输入端接线，Esc 取消" :
        ports ? "拖动圆点接线，点 ＋ 编辑连线" : onEdge ? "点 ＋ 插入步骤" :
        onOpen ? "单击查看，双击或按回车进入" : "点节点查看详情")}</span>
    </div>
  </div>;
}
