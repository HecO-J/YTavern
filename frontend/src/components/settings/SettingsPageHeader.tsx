import { useEffect, useId, useState } from "preact/hooks";
import type { SettingsTabId } from "../SettingsDrawer";
import type { SettingsGuideItem } from "./settingsGuides";

export interface SettingsSubTab {
  id: SettingsTabId;
  label: string;
}

interface SettingsPageHeaderProps {
  categoryId: string;
  groupLabel?: string;
  title: string;
  guide: readonly SettingsGuideItem[];
  guideLabel?: string;
  subTabs?: readonly SettingsSubTab[];
  activeSubTab?: SettingsTabId;
  onSelectSubTab?: (id: SettingsTabId) => void;
}

export function SettingsPageHeader({
  categoryId,
  groupLabel,
  title,
  guide,
  guideLabel,
  subTabs,
  activeSubTab,
  onSelectSubTab,
}: SettingsPageHeaderProps) {
  const [guideOpen, setGuideOpen] = useState(false);
  const guideId = useId();

  useEffect(() => {
    setGuideOpen(false);
  }, [categoryId]);

  const showSubTabs = Boolean(subTabs && subTabs.length > 1 && onSelectSubTab);
  const regionLabel = `${guideLabel || title}使用说明`;

  return (
    <header class="settings-page-header">
      <div class="settings-page-header-row">
        <div class="settings-page-title-stack">
          {groupLabel && <span class="settings-group-eyebrow">{groupLabel}</span>}
          <h3 class="settings-page-title">{title}</h3>
        </div>
        {guide.length > 0 && (
          <button
            type="button"
            class={`settings-guide-toggle ${guideOpen ? "is-open" : ""}`}
            aria-expanded={guideOpen}
            aria-controls={guideId}
            onClick={() => setGuideOpen((prev) => !prev)}
          >
            <span class="settings-guide-icon" aria-hidden="true">?</span>
            <span>使用说明</span>
          </button>
        )}
      </div>

      {guideOpen && guide.length > 0 && (
        <div id={guideId} class="settings-guide-panel" role="region" aria-label={regionLabel}>
          <ul class="settings-guide-list">
            {guide.map((item, i) => (
              <li key={i}>
                <strong>{item.lead}</strong>：{item.body}
                {item.sub && item.sub.length > 0 && (
                  <ul class="settings-guide-sublist">
                    {item.sub.map((sub, j) => (
                      <li key={j}>
                        <strong>{sub.lead}</strong>：{sub.body}
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {showSubTabs && subTabs && onSelectSubTab && (
        <div class="settings-subtabs" role="tablist" aria-label={`${title}子分区`}
          onKeyDown={event => {
            if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
            const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button"));
            const index = items.indexOf(document.activeElement as HTMLButtonElement);
            if (index < 0) return;
            event.preventDefault();
            const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
              (index + (event.key === "ArrowRight" ? 1 : -1) + items.length) % items.length;
            items[next].focus();
            items[next].click();
          }}>
          {subTabs.map((sub) => (
            <button
              key={sub.id}
              id={`settings-subtab-${sub.id}`}
              type="button"
              role="tab"
              tabIndex={activeSubTab === sub.id ? 0 : -1}
              aria-controls="settings-panel"
              aria-selected={activeSubTab === sub.id}
              class={`settings-subtab-btn ${activeSubTab === sub.id ? "is-active" : ""}`}
              onClick={() => onSelectSubTab(sub.id)}
            >
              {sub.label}
            </button>
          ))}
        </div>
      )}
    </header>
  );
}
