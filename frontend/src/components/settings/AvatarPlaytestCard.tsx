import type { AvatarMotionClip } from "../../types/avatar";
import { UiIcon } from "../UiIcon";
import type { AvatarStageStatus } from "../../avatar/AvatarAdapter";

interface AvatarPlaytestCardProps {
  isMmdActive: boolean;
  motions: AvatarMotionClip[];
  stageStatus: AvatarStageStatus;
  onPlayMotion: (m: AvatarMotionClip) => void;
  onStopMotion: () => void;
  onResetPose: () => void;
  onTriggerCue: (cueKey: string) => void;
  flashStatus: (msg: string) => void;
}

const CUE_TESTS: Array<{ key: string; label: string }> = [
  { key: "pat_head", label: "摸头脸红" },
  { key: "star_eyes", label: "星目" },
  { key: "heart_eyes", label: "爱心眼" },
  { key: "deadpan", label: "死鱼眼" },
  { key: "shock", label: "震惊" },
  { key: "teary", label: "泪目" },
  { key: "dark_aura", label: "黑化光无" },
];

export function AvatarPlaytestCard(props: AvatarPlaytestCardProps) {
  const { isMmdActive, motions, stageStatus, onPlayMotion, onStopMotion, onResetPose, onTriggerCue, flashStatus } = props;

  return (
    <section class="settings-group">
      <div class="setting-row-between">
        <h3 class="section-heading">表情与舞蹈动作彩蛋实测台</h3>
        <button
          type="button"
          disabled={!isMmdActive}
          onClick={() => {
            onResetPose();
            flashStatus("已清空动作与面部表情并恢复直播待机");
          }}
        >
          重置动作与表情
        </button>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        {CUE_TESTS.map((c) => (
          <button
            key={c.key}
            type="button"
            disabled={!isMmdActive}
            onClick={() => {
              onTriggerCue(c.key);
              flashStatus(`已触发彩蛋「${c.label}」`);
            }}
          >
            试看「{c.label}」
          </button>
        ))}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:6px;">
        {motions.map((m) => (
          <button
            key={m.id}
            type="button"
            class={stageStatus.motionName === m.name ? "primary-btn" : ""}
            disabled={!isMmdActive || stageStatus.loading}
            onClick={() => onPlayMotion(m)}
          >
            <UiIcon name="play" />{m.name}
          </button>
        ))}
        {stageStatus.motionName && (
          <button type="button" class="danger-btn" onClick={onStopMotion}>
            ■ 停止当前动作（{stageStatus.motionName}）
          </button>
        )}
      </div>
    </section>
  );
}
