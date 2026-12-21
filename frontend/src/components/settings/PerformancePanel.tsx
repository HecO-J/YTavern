import { Fragment } from "preact";
import { useEffect, useState } from "preact/hooks";
import { api, type Capacity, type PerformanceSample } from "../../services/api";

import { pollWhileVisible } from "../../utils/pollWhileVisible";

const usage = (v: Capacity | null) => v && v.total_bytes > 0 ? v.used_bytes / v.total_bytes * 100 : null;
const gib = (bytes: number) => (bytes / 2 ** 30).toLocaleString("zh-CN", { maximumFractionDigits: 1 });
const capacityLabel = (v: Capacity | null) => v ? `${gib(v.used_bytes)} / ${gib(v.total_bytes)} GiB` : "暂无读数";

function Reading({ label, value, note, history, storage }: {
  label: string; value: number | null; note: string; history?: (number | null)[]; storage?: boolean;
}) {
  const points = history?.filter((v): v is number => v !== null) ?? [];
  return <div class={storage ? "performance-reading is-storage" : "performance-reading"}>
    <dt>{label}</dt>
    <dd><strong>{value == null ? "—" : Math.round(value)}{value != null && <small>%</small>}</strong>
      {points.length > 1 && <svg class="performance-trend" viewBox="0 0 100 32" preserveAspectRatio="none" aria-hidden="true">
        <polyline points={points.map((n, i) => `${100 * i / (points.length - 1)},${30 - n * .28}`).join(" ")} />
      </svg>}
    </dd>
    <dd class="performance-track" aria-hidden="true"><i style={{ width: (value ?? 0) + "%" }} /></dd>
    <dd class="performance-note">{note}</dd>
  </div>;
}

export function PerformancePanel() {
  const [samples, setSamples] = useState<PerformanceSample[]>([]);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let last: AbortSignal | undefined;
    return pollWhileVisible(async signal => {
      if (signal !== last) {
        last = signal;
        setSamples([]);
        setFailed(false);
      }
      try {
        const sample = await api.performance(signal);
        if (signal.aborted) return;
        if (!Array.isArray(sample.gpus) || !Number.isFinite(sample.sampled_at)) throw new Error();
        setSamples(history => [...history.filter(s => s.sampled_at > sample.sampled_at - 60 && s.sampled_at < sample.sampled_at), sample]);
        setFailed(false);
      } catch {
        if (signal.aborted) return;
        setFailed(true);
        setSamples([]);
      }
    });
  }, []);
  const latest = samples.at(-1);
  return <section class="settings-group performance-monitor" aria-label="计算机性能">
    <header class="panel-heading"><h3 class="section-heading">计算机性能</h3>
      {latest && <span class="sample-cadence" title="此页打开时每 4 秒刷新一次">每 4 秒更新</span>}
    </header>
    {!latest ? <p class="panel-note" role="status">{failed ? "暂时读不到性能数据，稍后会自动重试。" : "正在读取本机数据…"}</p>
      : <dl class="performance-grid">
        <Reading label="CPU" value={latest.cpu_percent} history={samples.map(s => s.cpu_percent)}
          note={latest.cpu_percent != null ? "全部逻辑处理器" : latest.cpu_available ? "等待下一次采样" : "暂无读数"} />
        <Reading label="内存" value={usage(latest.memory)} note={capacityLabel(latest.memory)} />
        {latest.gpus.map((gpu, index) => <Fragment key={index}>
          <Reading label={latest.gpus.length > 1 ? `GPU ${index + 1}` : "GPU"} value={gpu.percent}
            history={samples.map(s => s.gpus[index]?.percent ?? null)} note={gpu.name} />
          <Reading label="显存" value={usage(gpu.memory)} note={capacityLabel(gpu.memory)} />
        </Fragment>)}
        <Reading storage label="资料盘" value={usage(latest.disk)}
          note={latest.disk ? `剩余 ${gib(latest.disk.total_bytes - latest.disk.used_bytes)} GiB` : "暂无读数"} />
      </dl>}
    {latest && !latest.gpus.length && <p class="panel-note">未读取到 NVIDIA 显卡数据。</p>}
  </section>;
}
