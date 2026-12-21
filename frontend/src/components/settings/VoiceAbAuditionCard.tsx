import type { VoiceAudition } from "../../hooks/useVoiceAudition";
import { UiIcon } from "../UiIcon";
import { useState } from "preact/hooks";
import { api } from "../../services/api";
import { activeCharacterSignal, captureCharacterContext } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";

interface AbTransitionResult {
  smoothing: number;
  first: { audio_url: string; duration_ms: number; emotion_id: string };
  second_raw: { audio_url: string; duration_ms: number; emotion_id: string };
  second_smoothed: { audio_url: string; duration_ms: number; emotion_id: string };
}

interface VoiceAbAuditionCardProps {
  audition: VoiceAudition;
  disabled: boolean;
  emoOpts: Array<{ value: string; label: string; hint?: string }>;
  smoothingMode: "auto" | "manual";
  manualSmoothing: number;
  flashStatus: (msg: string) => void;
  onPlayAuditionUrl: (url: string) => void;
  onPlayAuditionSequence?: (items: Array<{ url: string; emotion?: string; pause_after_ms?: number }>) => void;
}

export function VoiceAbAuditionCard(props: VoiceAbAuditionCardProps) {
  const { audition, emoOpts, smoothingMode, manualSmoothing, flashStatus, onPlayAuditionUrl, onPlayAuditionSequence } = props;
  const currentPack = captureCharacterContext();
  const [firstEmo, setFirstEmo] = useState(emoOpts[0]?.value || "");
  const [secondEmo, setSecondEmo] = useState(emoOpts[1]?.value || emoOpts[0]?.value || "");
  const [firstText, setFirstText] = useState(activeCharacterSignal.value?.audition_sample_text || "你好，很高兴见到你。");
  const [secondText, setSecondText] = useState("我们接下来聊些什么？");
  const [abResult, setAbResult] = useState<AbTransitionResult | null>(null);

  const playPair = (mode: "smoothed" | "raw", data: AbTransitionResult) => {
    if (!currentPack()) return;
    const b = mode === "smoothed" ? data.second_smoothed : data.second_raw;
    const seq = [
      { url: data.first.audio_url, emotion: data.first.emotion_id, pause_after_ms: 280 },
      { url: b.audio_url, emotion: b.emotion_id, pause_after_ms: 0 },
    ];
    if (onPlayAuditionSequence) onPlayAuditionSequence(seq);
    else onPlayAuditionUrl(b.audio_url);
  };

  const generate = () => audition.generate("transition", "正在合成两种过渡效果…", (id, signal) =>
    api.auditionTransition({
      first_emotion_id: firstEmo,
      second_emotion_id: secondEmo,
      first_text: firstText,
      second_text: secondText,
      ...(smoothingMode === "manual" ? { smoothing: manualSmoothing } : {}),
    }, id, signal), result => {
      setAbResult(result);
      playPair("smoothed", result);
      flashStatus(`正在播放平滑版 · 过渡强度 ${Math.round(result.smoothing * 100)}%`);
    });

  return (
    <section class="voice-comparison" aria-label="双句过渡对比">
      <div class="setting-row-between">
        <h3 class="section-heading">双句过渡对比</h3>
        <span class="panel-note">
          {smoothingMode === "auto" ? "自动 · 9×9 情绪矩阵" : `手动 · 过渡强度 ${Math.round(manualSmoothing * 100)}%`}
        </span>
      </div>
      <div class="form-grid">
        <div class="field-label">
          <span>前句</span>
          <AppleSelect ariaLabel="前句情绪" value={firstEmo} options={emoOpts} onChange={setFirstEmo} />
          <textarea aria-label="前句台词" rows={2} value={firstText} onInput={(e) => setFirstText(e.currentTarget.value)} />
        </div>
        <div class="field-label">
          <span>后句</span>
          <AppleSelect ariaLabel="后句情绪" value={secondEmo} options={emoOpts} onChange={setSecondEmo} />
          <textarea aria-label="后句台词" rows={2} value={secondText} onInput={(e) => setSecondText(e.currentTarget.value)} />
        </div>
      </div>
      <div class="voice-actions">
        <button type="button" class="primary-btn"
          disabled={props.disabled || (audition.key !== "transition" &&
            (!firstEmo || !secondEmo || !firstText.trim() || !secondText.trim()))}
          onClick={() => void generate()}>
          {audition.key !== "transition" && <UiIcon name="play" />}
          {audition.label("transition", "生成并播放平滑版")}
        </button>
        {abResult && (
          <>
            <button type="button" disabled={props.disabled} class="soft-btn"
              onClick={() => audition.play("smoothed", () => playPair("smoothed", abResult))}>
              {audition.label("smoothed", "重播平滑版")}
            </button>
            <button type="button" disabled={props.disabled}
              onClick={() => audition.play("raw", () => playPair("raw", abResult))}>
              {audition.label("raw", "对比原始直切")}
            </button>
          </>
        )}
      </div>
      {abResult && (
        <p class="panel-note">
          上次生成 · 过渡强度 {abResult.smoothing.toFixed(2)} · 前句 {(abResult.first.duration_ms / 1000).toFixed(2)} 秒 ·
          原始后句 {(abResult.second_raw.duration_ms / 1000).toFixed(2)} 秒 · 平滑后句 {(abResult.second_smoothed.duration_ms / 1000).toFixed(2)} 秒
        </p>
      )}
    </section>
  );
}
