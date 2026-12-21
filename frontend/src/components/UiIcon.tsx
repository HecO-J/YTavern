import type { JSX } from "preact";

const paths = {
  edit: <path d="m16 4 4 4M4 20l4.5-1L21 6.5a1.4 1.4 0 0 0 0-2l-1.5-1.5a1.4 1.4 0 0 0-2 0L5 15.5Z" />,
  pin: <path d="m15 3 6 6-3 1-4 5v4l-9-9h4l5-4ZM4 20l5.5-5.5" />,
  window: <><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M12 12h6v5h-6z" /></>,
  branch: <><path d="M6 3v13m0 0c0-7 12-2 12-9" /><circle cx="6" cy="18" r="2.5" /><circle cx="18" cy="5" r="2.5" /></>,
  bookmark: <path d="M6 4.5A1.5 1.5 0 0 1 7.5 3h9A1.5 1.5 0 0 1 18 4.5V21l-6-4-6 4Z" />,
  timeline: <><path d="M12 3v5m0 8v5" /><circle cx="12" cy="12" r="4" /></>,
  mic: <><rect x="9" y="2" width="6" height="13" rx="3" /><path d="M5 10v2a7 7 0 0 0 14 0v-2m-7 9v3m-4 0h8" /></>,
  screen: <><rect x="2" y="3" width="20" height="14" rx="2" /><path d="M12 17v4m-5 0h10" /></>,
  camera: <><rect x="2" y="5" width="14" height="14" rx="2" /><path d="m16 10 6-4v12l-6-4" /></>,
  music: <><path d="M9 17V6l11-2v11M9 9l11-2" /><ellipse cx="6" cy="17" rx="3" ry="2.5" /><ellipse cx="17" cy="15" rx="3" ry="2.5" /></>,
  play: <path d="m8 5 11 7-11 7Z" />,
  pause: <path strokeWidth="3" d="M8 5v14m8-14v14" />,
  previous: <path d="M5 5v14m13 0L7 12l11-7Z" />,
  next: <path d="M19 5v14M6 19l11-7L6 5Z" />,
  plus: <path d="M12 5v14M5 12h14" />,
  sun: <><circle cx="12" cy="12" r="4" /><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M19 5l-1.5 1.5m-11 11L5 19" /></>,
  moon: <path d="M20 14.2A8.3 8.3 0 019.8 4a8.6 8.6 0 1010.2 10.2Z" />,
  settings: <><path d="M4 6h9m5 0h2M4 12h2m5 0h9M4 18h7m5 0h4" /><circle cx="15.5" cy="6" r="2.5" /><circle cx="8.5" cy="12" r="2.5" /><circle cx="13.5" cy="18" r="2.5" /></>,
  check: <path d="m5 12 4.5 4.5L19 7" />,
  close: <path d="m6 6 12 12M18 6 6 18" />,
  more: <g fill="currentColor" stroke="none"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></g>,
  upload: <><path d="M12 15V3m-4 4 4-4 4 4M4 14v5a1 1 0 001 1h14a1 1 0 001-1v-5" /></>,
  chevron: <path d="m8 10 4 4 4-4" />,
  theater: <><rect x="3" y="4" width="18" height="16" rx="2.5" /><path d="M7 14.5h10M7 17.5h6" /></>,
  history: <><path d="M3 12a9 9 0 1 0 3-6.7L3 8" /><path d="M3 3v5h5M12 7v5l3 2" /></>,
} satisfies Record<string, JSX.Element>;

export function UiIcon({ name }: { name: keyof typeof paths }) {
  return <svg class="ui-icon" width="18" height="18" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {paths[name]}
  </svg>;
}
