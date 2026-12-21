import { useEffect, useRef, useState } from "preact/hooks";
import { uiError } from "../utils/uiError";
import { isCharacterKey } from "../utils/profileStorage";
import type { AvatarAdapter } from "../avatar/AvatarAdapter";
import { UNITY_STAGE_ADAPTER, UnityStageAdapter } from "../avatar/UnityStageAdapter";
import { pickUnityEngineTuning, type AvatarTuningSettings } from "../types/avatar";
import type { ActiveCharacterMeta } from "../services/apiAssets";
import type { AvatarManifestItem, UserConfig } from "../types";

async function fetchJsonOrNull<T>(url: string, signal: AbortSignal): Promise<T | null> {
  try {
    const res = await fetch(url, { signal });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

export function CharacterOutput() {
  const container = useRef<HTMLDivElement>(null);
  const [message, setMessage] = useState("正在连接 3D 舞台。");
  const [characterVersion, setCharacterVersion] = useState(0);

  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (isCharacterKey(event.key)) setCharacterVersion((version) => version + 1);
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  useEffect(() => {
    let disposed = false;
    let stage: AvatarAdapter | null = null;
    const controller = new AbortController();

    const mountStage = (
      manifestId?: string,
      avatarSettings?: Partial<AvatarTuningSettings>,
      appearanceMode?: "light" | "dark",
      characterName?: string,
      defaultEmotion?: string,
      stageQualityPreset?: UserConfig["theme_settings"]["stage_quality_preset"],
    ) => {
      if (disposed || !container.current) return;
      const connectingText = "正在连接 Unity 舞台。";
      setMessage(connectingText);
      stage = new UnityStageAdapter("avatar");
      const filteredSettings = avatarSettings ? pickUnityEngineTuning(avatarSettings) : undefined;
      stage.mount(container.current, {
        portraitUrl: "",
        characterName,
        defaultEmotion,
        manifestId,
        stageQualityPreset,
        avatarSettings: filteredSettings && Object.keys(filteredSettings).length > 0 ? filteredSettings : undefined,
        appearanceMode: appearanceMode,
        onStatusChange: (status) =>
          setMessage(status.error ? uiError("舞台连接失败，正在重试。", status.error, "stage") : (status.loading ? connectingText : "")),
      });
    };

    const forced = new URLSearchParams(window.location.search).get("adapter");
    void (async () => {
      const [cfg, stageStatus, meta, avatars] = await Promise.all([
        fetchJsonOrNull<UserConfig>("/api/config", controller.signal),
        forced === UNITY_STAGE_ADAPTER ? null : fetchJsonOrNull<{ available?: boolean; active_outfit_id?: string }>("/api/stage/status", controller.signal),
        fetchJsonOrNull<ActiveCharacterMeta>("/api/characters/active", controller.signal),
        fetchJsonOrNull<{ manifests?: AvatarManifestItem[] }>("/api/avatars", controller.signal),
      ]);
      if (disposed || controller.signal.aborted) return;
      if (forced !== UNITY_STAGE_ADAPTER && !stageStatus?.available) { setMessage("Unity 舞台不可用。"); return; }
      const settings = cfg?.theme_settings;
      const outfits = avatars?.manifests?.filter((outfit) => outfit.adapter_id === UNITY_STAGE_ADAPTER && outfit.available);
      const savedId = settings?.avatar_adapter_id === UNITY_STAGE_ADAPTER ? settings.avatar_manifest_id
        : outfits?.find(outfit => outfit.id === settings?.unity_manifest_id)?.id;
      const manifestId = savedId || stageStatus?.active_outfit_id || meta?.default_stage_outfit_id
        || outfits?.find((outfit) => outfit.recommended)?.id || outfits?.[0]?.id;
      const appearance = settings?.appearance;
      mountStage(manifestId, settings?.avatar_settings,
        appearance === "light" || appearance === "dark" ? appearance : undefined, meta?.display_name, meta?.default_emotion, settings?.stage_quality_preset);
    })();

    return () => {
      disposed = true;
      controller.abort();
      stage?.dispose();
      stage = null;
    };
  }, [characterVersion]);

  return (
    <>
      <div class="character-output" ref={container} />
      {message && <p class="character-output-status" role="status">{message}</p>}
    </>
  );
}
