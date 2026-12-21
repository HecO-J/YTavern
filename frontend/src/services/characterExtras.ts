import {batch} from "@preact/signals";
import {api} from "./api";
import {
  avatarAdaptersSignal, avatarManifestsSignal, characterEmotionsSignal, characterSoundsSignal,
  charactersSignal, recipeErrorSignal, themesSignal,
} from "../state/appStore";

export interface ExtraFailure {label: string; retry: () => void}

// Start together with the session reads. Even a fast response must wait for
// the workspace and its character identity to be committed before updating UI.
export function prepareCharacterExtras() {
  const resources = [
    ["角色列表", async () => {
      const data = await api.listCharacters();
      return {apply() { charactersSignal.value = data.characters || []; }};
    }],
    ["主题", async () => {
      const data = await api.getThemes();
      return {pack: data.pack_id, apply() { themesSignal.value = data; }};
    }],
    ["形象", async () => {
      const data = await api.getAvatars();
      return {pack: data.pack_id, apply() {
        avatarAdaptersSignal.value = data.adapters || [];
        avatarManifestsSignal.value = data.manifests || [];
      }};
    }],
    ["表情", async () => {
      const data = await api.getEmotions();
      return {pack: data.pack_id, apply() {
        characterEmotionsSignal.value = data.presets || [];
        recipeErrorSignal.value = data.recipe_error;
      }};
    }],
    ["音效", async () => {
      const data = await api.getSoundboard();
      return {pack: data.pack_id, apply() { characterSoundsSignal.value = data.clips || {}; }};
    }],
  ] as const;

  const jobs = resources.map(([label, read]) => {
    const load = () => read().catch(() => null);
    const first = load();
    return (character: string, current: () => boolean, failed: (item: ExtraFailure) => void) => {
      function apply(result: {pack?: string; apply(): void} | null) {
        if (!current()) return;
        if (!result || (result.pack && result.pack !== character)) {
          failed({label, retry: () => { void load().then(apply); }});
        } else {
          batch(result.apply);
        }
      }
      void first.then(apply);
    };
  });
  return (character: string, current: () => boolean, failed: (item: ExtraFailure) => void) => {
    for (const start of jobs) start(character, current, failed);
  };
}
