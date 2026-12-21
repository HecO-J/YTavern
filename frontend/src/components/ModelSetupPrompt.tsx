import { useState } from "preact/hooks";

const dismissedKey = "tavern_model_setup_dismissed";

export function ModelSetupPrompt({ sessionId, onOpen }: {sessionId: string; onOpen: () => void}) {
  const [dismissed, setDismissed] = useState(() => {
    try { return localStorage.getItem(dismissedKey) === sessionId; }
    catch { return false; }
  });
  function dismiss() {
    setDismissed(true);
    try { localStorage.setItem(dismissedKey, sessionId); } catch { /* Keep this visit dismissed. */ }
  }
  if (dismissed) return null;
  return (
    <aside class="top-banner-warn model-setup-prompt" aria-label="首次接入对话模型">
      <span>接入模型后就能聊天。<span>也可稍后打开「设置 → 对话模型」。</span></span>
      <div>
        <button type="button" onClick={dismiss}>跳过</button>
        <button type="button" class="primary-btn" onClick={onOpen}>接入模型</button>
      </div>
    </aside>
  );
}
