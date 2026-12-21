import { useEffect, useState } from "preact/hooks";
import { packAssetUrl } from "../services/apiAssets";
import { activeCharacterSignal } from "../state/appStore";

interface OutfitThumbProps {
  name: string;
  thumbUrl?: string;
  className?: string;
}

/** Render an outfit PNG thumbnail with clean initial-badge fallback when absent or 404. */
export function OutfitThumb({ name, thumbUrl: resource, className = "" }: OutfitThumbProps) {
  const thumbUrl = packAssetUrl(resource, activeCharacterSignal.value?.id);
  const [failedUrl, setFailedUrl] = useState("");

  useEffect(() => {
    setFailedUrl("");
  }, [thumbUrl]);

  const showImg = Boolean(thumbUrl) && failedUrl !== thumbUrl;
  const initial = (name || "装").trim().slice(0, 1) || "装";

  return (
    <span class={`avatar-outfit-thumb ${className}`.trim()} aria-hidden="true">
      {showImg ? (
        <img
          src={thumbUrl}
          alt=""
          loading="lazy"
          decoding="async"
          onError={() => setFailedUrl(thumbUrl || "")}
        />
      ) : (
        <span class="avatar-outfit-monogram">{initial}</span>
      )}
    </span>
  );
}
