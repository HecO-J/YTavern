// A returning user may still have an older version open in another tab.
// Only move keys we own. In particular, never clear unrelated site storage.
export const characterKey = "ytavern_active_character";

const shortPrefixKeys = new Set(["ytavern_pet_offset", "ytavern_remote_layout_mode", "ytavern_appearance",
  "ytavern_accent", "ytavern_ui_style", "ytavern_top_bar_style"]);

export function legacyKey(key: string): string {
  if (shortPrefixKeys.has(key)) return key.replace(/^ytavern_/, "yousa_");
  return key.replace(/^ytavern(?=[._])/, "yousatavern");
}

export function isCharacterKey(key: string | null): boolean {
  return key === characterKey || key === legacyKey(characterKey);
}

export function readProfileItem(storage: Storage, key: string): string | null {
  const current = storage.getItem(key);
  if (current !== null) return current;
  const previous = legacyKey(key);
  if (previous === key) return null;
  const value = storage.getItem(previous);
  if (value !== null) {
    try {
      storage.setItem(key, value);
      if (storage.getItem(key) === value && storage.getItem(previous) === value) storage.removeItem(previous);
    } catch { /* Full or read-only storage. The old value is still usable. */ }
  }
  return value;
}

export function writeProfileItem(storage: Storage, key: string, value: string | null): void {
  const previous = legacyKey(key);
  if (value === null) {
    // Removing the fallback first prevents a cleared or sent draft from returning.
    if (previous !== key) storage.removeItem(previous);
    storage.removeItem(key);
  } else {
    storage.setItem(key, value);
    if (previous !== key) storage.removeItem(previous);
  }
}
