import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { closePopoverMenu, usePopoverMenu } from "../hooks/usePopoverMenu";
import type { QuickReplyItem } from "../types";
import { UiIcon } from "./UiIcon";

interface QuickRepliesProps {
  items: QuickReplyItem[];
  disabled: boolean;
  onChoose: (reply: QuickReplyItem) => void;
}

export function QuickReplies({ items, disabled, onChoose }: QuickRepliesProps) {
  const strip = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const group = useRef<HTMLDivElement>(null);
  const [count, setCount] = useState(items.length);
  usePopoverMenu(trigger, menu, group);

  // Keep the full set measurable when the reading column, fonts or theme change.
  // Reserve space for the menu only if the last chip would actually be clipped.
  useLayoutEffect(() => {
    const row = strip.current!;
    const more = trigger.current!;
    const chips = Array.from(row.querySelectorAll<HTMLElement>(".quick-chip"));
    const measure = () => {
      if (!row.clientWidth) return;
      const style = getComputedStyle(row);
      const gap = parseFloat(style.columnGap);
      const width = row.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const limit = width - more.getBoundingClientRect().width - gap;
      let used = 0, fit = 0;
      for (const chip of chips) {
        used += (used ? gap : 0) + chip.getBoundingClientRect().width;
        if (used <= limit) fit++;
      }
      if (used <= width) {
        if (more.getAttribute("aria-expanded") === "true") closePopoverMenu(menu.current, null);
        setCount(chips.length);
      } else setCount(fit);
    };
    const observer = new ResizeObserver(measure);
    for (const node of [row, more, ...chips]) observer.observe(node);
    measure();
    return () => observer.disconnect();
  }, [items.map(item => item.id).join("\n")]);

  return <>
    <div class="quick-replies-strip" ref={strip} role="group" aria-label="快捷回复">
      {items.map((item, index) => (
        <button key={item.id} type="button" class="quick-chip" disabled={disabled}
          data-overflow={index >= count || undefined}
          title={(item.send_mode === "fill" ? "填入输入框" : item.label === item.text ? "直接发送" : "预览") + "「" + item.text + "」"}
          onClick={() => onChoose(item)}>
          {item.send_mode === "fill" && <UiIcon name="edit" />}
          {item.label}
        </button>
      ))}
      <button type="button" ref={trigger} class="quick-more" aria-label="更多快捷回复"
        data-overflow={count >= items.length || undefined} aria-haspopup="menu" aria-expanded="false"
        disabled={disabled} title="查看全部快捷回复"
        {...({commandfor: "quick-replies-menu", command: "toggle-popover"} as Record<string, unknown>)}>
        更多<UiIcon name="chevron" />
      </button>
    </div>
    <div id="quick-replies-menu" ref={menu} popover="auto" class="composer-popover-menu quick-replies-menu">
      <div ref={group} {...({focusgroup: "menu nomemory"} as Record<string, unknown>)} aria-label="全部快捷回复">
        {items.map(item => (
          <button key={item.id} type="button" disabled={disabled} title={item.text}
            onClick={event => {
              closePopoverMenu(menu.current, trigger.current, event.detail > 0);
              onChoose(item);
            }}>
            <span>{item.label}</span><span>{item.send_mode === "fill" ? "填入" : item.label === item.text ? "发送" : "预览"}</span>
          </button>
        ))}
      </div>
    </div>
  </>;
}
