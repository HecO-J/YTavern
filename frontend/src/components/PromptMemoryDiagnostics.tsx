import type { CacheLint, PromptInspectResponse, RetrievalInspection } from "../types";

export const retrievalReasons: Record<string, string> = {
  flow_filtered: "被召回工作流筛除",
  cooldown: "冷却中", low_mood: "情绪保护", low_confidence: "证据不足", dormant: "已休眠",
  superseded: "已标旧", joke_daily_limit: "今天已用过这条玩笑", below_threshold: "低于门槛",
  insufficient_evidence: "线索不足", topic_limit: "同主题已入选", source_limit: "同来源已满",
  missing_requested_detail: "缺少所问细节", memory_budget: "超过字数预算",
  retry_association_root: "保留上轮联想依据", outside_retry_selection: "排除重试时新增的候选",
  no_user_query: "缺少可用的用户发言", off: "已关闭召回", character_unavailable: "角色包不可用",
  preset: "当前预设关闭了近期对话、长期记忆或相关记忆",
  continuation: "续写", proactive: "主动消息", autopoke: "主动消息", heartbeat: "心跳",
};

export function CacheCheck({lint}: {lint: CacheLint}) {
  return <div>
    <strong>Cache-Lint · {lint.passed ? "通过" : "未通过"}</strong>
    {lint.issues.length > 0 && <ul>{lint.issues.map((issue, i) =>
      <li key={i}><code>{issue.block}</code> · {issue.message}</li>)}</ul>}
  </div>;
}

function Candidates({retrieval}: {retrieval: RetrievalInspection}) {
  const key = (entry: {source_type: string; id: string}) => entry.source_type + ":" + entry.id;
  const selected = new Map(retrieval.selected.map(row => [key(row), row]));
  const blocked = new Map(retrieval.blocked.map(row => [key(row), retrievalReasons[row.reason] || row.reason]));
  return <details class="inspector-candidates">
    <summary>候选明细（{retrieval.candidates.length}）</summary>
    <ul>{retrieval.candidates.map(row => {
      const id = key(row);
      const used = selected.get(id);
      const state = used ? used.via === "association" ? "联想入选" : "已入选" : blocked.get(id) || "未入选";
      return <li key={id}>
        <strong>{row.text_preview || used?.text_full || row.id}</strong>
        <div>{row.topic_cluster} · {row.source_type === "seed" ? "出厂" : "活记忆"} · {state}</div>
        <div class="mono">综合 {row.final_score.toFixed(2)} / 门槛 {row.threshold.toFixed(2)} · 语义 {row.sem_norm.toFixed(2)} · 关键词 {row.fts_norm.toFixed(2)}</div>
        {row.recency_factor !== undefined && row.importance_norm !== undefined && row.source_bias !== undefined &&
          <div class="mono">时间 {row.recency_factor.toFixed(2)} · 重要度 {row.importance_norm.toFixed(2)} · 来源加权 {row.source_bias.toFixed(2)}</div>}
      </li>;
    })}</ul>
  </details>;
}

export function PromptMemoryDiagnostics({data}: {data: PromptInspectResponse}) {
  const lookup = data.retrieval;
  const match = data.static_prefix_matches_previous;
  return <section class="settings-group inspector-memory">
    <h3 class="section-heading">静态前缀与记忆召回</h3>
    {data.static_prefix_sha256 && <div>
      <strong>前缀{match == null ? "尚无上轮可比" : match ? "与上轮一致" : "与上轮不同"}</strong>
      <span class="field-hint"> SHA-256 比较发送内容的字节。实际缓存命中由模型服务商记录。</span>
      <code class="inspector-prefix">{data.static_prefix_sha256}</code>
    </div>}
    {data.cache_lint && <CacheCheck lint={data.cache_lint} />}
    {lookup && <div>
      <strong>本轮召回</strong> · {lookup.elapsed_ms} ms · 入选 {lookup.selected.length} 条
      {lookup.low_mood_guard && <span> · 情绪保护已开启</span>}
      {lookup.skip_reason ? <p>已跳过 · {retrievalReasons[lookup.skip_reason] || lookup.skip_reason}</p>
        : <p>{lookup.mode === "hybrid" ? "语义与关键词检索" : "关键词检索"}{lookup.query && <> · {lookup.query}</>}</p>}
      {lookup.selected.length > 0 && <div><strong>进入 L4 的记忆</strong>
        <ul aria-label="进入 L4 的记忆">{lookup.selected.map(row =>
          <li key={row.source_type + row.id}>{row.text_full}</li>)}</ul></div>}
      {lookup.candidates.length > 0 && <Candidates retrieval={lookup}/>}
    </div>}
  </section>;
}
