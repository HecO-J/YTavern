import { uiError } from "../../utils/uiError";
import { TermTip } from "../TermTip";
import { useEffect, useRef, useState } from "preact/hooks";
import type { CapsuleItem, HealthInfo, MemoryStatusInfo, SessionInfo } from "../../types";
import { useDebouncedSettings } from "../../hooks/useDebouncedSave";
import { api } from "../../services/api";
import { captureCharacterContext } from "../../state/appStore";
import { LivingMemoryTab, type MemoryTabProps as LivingMemoryProps } from "./LivingMemoryTab";
import { AppleSelect } from "../AppleSelect";
import { GlobalImpressionsSection } from "./GlobalImpressionsSection";
import { useViewState, legacyKeywords, ConfirmDeleteButton, type SettingsTabContextProps } from "./SettingsShared";

interface MemoryTabProps extends SettingsTabContextProps, Pick<LivingMemoryProps,"onOpenSource"> {
  onSelectSession: (id: string) => Promise<boolean | undefined>;
  health: HealthInfo | null;
  session: SessionInfo | null;
  memStatus: MemoryStatusInfo | null;
  capsules: CapsuleItem[];
  setMemStatus: (next: MemoryStatusInfo) => void;
  setCapsules: (next: CapsuleItem[] | ((prev: CapsuleItem[]) => CapsuleItem[])) => void;
}

export function MemoryTab(props: MemoryTabProps & {
  character: string; sessions: SessionInfo[]; reloadSession: () => void; legacyReadOnly: boolean;
}) {
  if (props.config.memory_settings?.engine_version !== "legacy") {
    return props.character ? <LivingMemoryTab {...props} sessionId={props.session?.id ?? null}
      key={JSON.stringify([props.character,props.session?.id,props.session?.active_branch_id])}/> : <p>正在读取角色…</p>;
  }
  return <fieldset key={JSON.stringify([props.character, props.session?.id, props.session?.active_branch_id])}
    class="legacy-memory" disabled={props.legacyReadOnly}><LegacyMemoryTab {...props}/></fieldset>;
}

function LegacyMemoryTab(props: MemoryTabProps & {legacyReadOnly: boolean}) {
  const { config, session, memStatus, capsules, setMemStatus, setCapsules, updateCfg, flashStatus } = props;
  const current = captureCharacterContext(session?.id ?? null);
  const [ms, patchMs] = useDebouncedSettings(config.memory_settings, patch =>
    updateCfg({memory_settings: patch}).catch(err => {
      if (current()) flashStatus(uiError("记忆设置保存失败，请重试。", err));
    }), 300);
  const [compressing, setCompressing] = useState(false);
  const [sumPromptDraft, setSumPromptDraft] = useState(config.memory_settings.summarizer_prompt || "");
  const submitting = useRef(false);
  const [adding, setAdding] = useState(false);
  const [newCapText, setNewCapText] = useState("");
  const [newCapKeys, setNewCapKeys] = useState("");
  const [capSearch, setCapSearch] = useViewState("capsules." + session?.id + "." + session?.active_branch_id, "");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editText, setEditText] = useState("");
  const [editKeys, setEditKeys] = useState("");
  const [globalRefreshTick, setGlobalRefreshTick] = useState(0);

  useEffect(() => {
    setSumPromptDraft(config.memory_settings.summarizer_prompt || memStatus?.default_summarizer_prompt || "");
  }, [config.memory_settings.summarizer_prompt, memStatus?.default_summarizer_prompt]);

  const refreshMem = async () => {
    if (!session) return;
    const [caps, st] = await Promise.all([
      api.listCapsules(session.id, session.active_branch_id),
      api.getMemoryStatus(session.id, session.active_branch_id),
    ]);
    if (!current()) return;
    setCapsules(caps.capsules);
    setMemStatus(st);
  };

  const watermarkPct = memStatus
    ? Math.min(100, Math.round((memStatus.uncompressed_turns / Math.max(1, memStatus.max_keep_turns)) * 100))
    : 0;

  return (
    <>
      <GlobalImpressionsSection
        enabled={Boolean(ms.enable_global_impressions)}
        isCurrentSessionTest={Boolean(session?.is_test_session)}
        refreshSignal={globalRefreshTick}
        onToggleEnabled={(next) => {
          patchMs({ enable_global_impressions: next }, true);
          flashStatus(next ? "已开启跨对话全局核心印象" : "已关闭跨对话全局核心印象（恢复单对话独立）");
        }}
        flashStatus={flashStatus}
      />

      <section class="settings-group">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <h3 class="section-heading">对话记忆</h3>
          {session && memStatus && (
            <button
              type="button" class="primary-btn"
              disabled={compressing || (memStatus ? !memStatus.can_manual_compress : false)}
              onClick={async () => {
                setCompressing(true);
                try {
                  const res = await api.summarizeMemoryNow(session.id, session.active_branch_id);
                  if (res.created) { await refreshMem(); flashStatus("旧对话已整理成记忆"); }
                  else flashStatus(res.detail || "暂无可压缩对话");
                } catch (err) { flashStatus(uiError("总结失败，请重试。", err)); } finally { setCompressing(false); }
              }}
            >
              {compressing ? "归纳中…" : "整理旧对话"}
            </button>
          )}
        </div>

        <label class="live-switch">
          <span>自动<TermTip id="memory_archive" /></span>
          <input type="checkbox" checked={ms.auto_summarize} onChange={(e) => patchMs({ auto_summarize: e.currentTarget.checked }, true)} />
        </label>

        {memStatus && (
          <div style="display:flex;flex-direction:column;gap:6px;">
            <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;font-size:12px;" class="mono">
              <span>未归档：{memStatus.uncompressed_turns} / {memStatus.max_keep_turns} 轮</span>
              <span>已存记忆：{memStatus.total_capsules} 条（置顶 {memStatus.pinned_capsules}）</span>
            </div>
            <div class="token-stack-bar">
              <div class="memory-progress-fill" style={{transform: `scaleX(${watermarkPct / 100})`}} />
            </div>
          </div>
        )}
      </section>

      <details class="settings-group advanced-details">
        <summary class="advanced-summary">
          <span>高级记忆设置</span>
          <span class="panel-note">轮数、召回与提示词</span>
        </summary>
        <div class="advanced-body">
          <div class="setting-row-between">
            <span class="mono" style="font-size:12px;color:var(--text-muted);">
              整理模型：{config.summarizer_provider_id} / {config.summarizer_model_id}
            </span>
            {memStatus?.embedder_ready ? (
              <span class="pill-badge is-ok">
                语义查找已就绪 ({memStatus.embedded_capsules ?? 0}/{memStatus.total_capsules})
              </span>
            ) : (
              <span class="pill-badge is-blue">按关键词查找</span>
            )}
          </div>
          {props.health && (
            <p class="panel-note">
              语义记忆模型{props.health.embedding_ready ? "已就绪" : props.health.embedding_model_present ? "待加载" : "未下载"}
            </p>
          )}

          <div class="form-grid">
            <label class="field-label">
              <span><TermTip id="recall_mode" /></span>
              <AppleSelect
                ariaLabel="回忆方式"
                value={ms.recall_mode || "hybrid"}
                options={[
                  { value: "hybrid", label: "综合查找" },
                  { value: "keyword_fts", label: "按关键词" },
                  { value: "semantic", label: "按意思查找" },
                  { value: "pinned_only", label: "置顶和近期" },
                  { value: "off", label: "不带入旧记忆" },
                ]}
                onChange={(v) => patchMs({ recall_mode: v as typeof ms.recall_mode }, true)}
              />
            </label>
            <label class="field-label">
              <span>至少保留几轮</span>
              <input type="number" min="4" max="20" value={ms.min_keep_turns} onInput={(e) => patchMs({ min_keep_turns: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>几轮后归档</span>
              <input type="number" min="10" max="60" value={ms.max_keep_turns} onInput={(e) => patchMs({ max_keep_turns: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>带入近期记忆数</span>
              <input type="number" min="0" max="12" value={ms.recent_capsule_limit ?? 4} onInput={(e) => patchMs({ recent_capsule_limit: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>最多找回几条</span>
              <input type="number" min="0" max="8" value={ms.rag_top_k} onInput={(e) => patchMs({ rag_top_k: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span><TermTip id="rag_token_budget" /></span>
              <input type="number" min="200" max="4000" step="100" value={ms.rag_token_budget ?? 1200} onInput={(e) => patchMs({ rag_token_budget: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span><TermTip id="rag_min_score" /></span>
              <input type="number" step="0.02" min="0.05" max="0.9" value={ms.rag_min_score} onInput={(e) => patchMs({ rag_min_score: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>沿用回忆轮数</span>
              <input type="number" min="0" max="6" value={ms.sticky_turns ?? 2} onInput={(e) => patchMs({ sticky_turns: Number(e.currentTarget.value) })} />
            </label>
          </div>

          {!props.legacyReadOnly && <><label class="field-label">
            <span>记忆归纳提示词模板</span>
            <textarea rows={3} value={sumPromptDraft} onInput={(e) => setSumPromptDraft(e.currentTarget.value)} />
          </label>
          <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button
              type="button"
              onClick={() => {
                const defP = memStatus?.default_summarizer_prompt || "";
                if (!defP) return;
                setSumPromptDraft(defP);
                patchMs({ summarizer_prompt: defP }, true);
                flashStatus("已恢复默认总结提示词");
              }}
            >
              恢复默认提示词
            </button>
            <button
              type="button"
              class="primary-btn"
              onClick={() => {
                patchMs({ summarizer_prompt: sumPromptDraft }, true);
                flashStatus("已保存总结提示词");
              }}
            >
              保存提示词
            </button>
          </div></>}
        </div>
      </details>

      {memStatus && <section class="settings-group">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <h3 class="section-heading">已存记忆 ({capsules.length})</h3>
          <input type="search" style="max-width:220px;" placeholder="筛选记忆内容/关键词…" value={capSearch} onInput={(e) => setCapSearch(e.currentTarget.value)} />
        </div>

        {session && memStatus && (
          <div style="display:flex;gap:8px;align-items:end;flex-wrap:wrap;">
            <label class="field-label" style="flex:2;min-width:180px;">
              <span>手动添加置顶记忆</span>
              <input type="text" placeholder="例如：约定周末一起听新翻唱 Demo" value={newCapText} onInput={(e) => setNewCapText(e.currentTarget.value)} />
            </label>
            <label class="field-label" style="flex:1;min-width:120px;">
              <span>关键词</span>
              <input type="text" placeholder="翻唱, 约定" value={newCapKeys} onInput={(e) => setNewCapKeys(e.currentTarget.value)} />
            </label>
            <button
              type="button"
              class="primary-btn"
              disabled={adding || !newCapText.trim()}
              onClick={async () => {
                if (submitting.current || !newCapText.trim() || !current()) return;
                submitting.current = true;
                setAdding(true);
                try {
                  const kws = newCapKeys.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
                  const res = await api.createCapsule(session.id, session.active_branch_id, newCapText.trim(), kws, true);
                  if (!current()) return;
                  setCapsules((prev) => [res.capsule, ...prev]);
                  setNewCapText(value => value === newCapText ? "" : value);
                  setNewCapKeys(value => value === newCapKeys ? "" : value);
                  flashStatus("已添加置顶记忆");
                } catch (err) {
                  if (current()) flashStatus(uiError("添加记忆失败，请重试。", err));
                } finally { submitting.current = false; setAdding(false); }
              }}
            >
              添加
            </button>
          </div>
        )}

        <div style="display:flex;flex-direction:column;gap:6px;max-height:280px;overflow-y:auto;">
          {capsules
            .filter((c) => {
              const q = capSearch.trim().toLowerCase();
              return !q || c.summary_text.toLowerCase().includes(q) || legacyKeywords(c.keywords_json).join(" ").toLowerCase().includes(q);
            })
            .map((c) => {
              const kwArr = legacyKeywords(c.keywords_json);
              if (editingId === c.id) {
                return (
                  <div key={c.id} class="model-row" style="flex-direction:column;align-items:stretch;">
                    <textarea rows={2} value={editText} onInput={(e) => setEditText(e.currentTarget.value)} />
                    <input type="text" value={editKeys} placeholder="关键词（逗号分隔）" onInput={(e) => setEditKeys(e.currentTarget.value)} />
                    <div style="display:flex;gap:6px;justify-content:flex-end;">
                      <button type="button" onClick={() => setEditingId(null)}>取消</button>
                      <button
                        type="button"
                        class="primary-btn"
                        onClick={async () => {
                          if (!current()) return;
                          try {
                            const kws = editKeys.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
                            const res = await api.patchCapsule(c.id, { summary_text: editText.trim(), keywords: kws });
                            if (!current()) return;
                            setCapsules((prev) => prev.map((x) => (x.id === c.id ? res.capsule : x)));
                            setEditingId(null);
                            flashStatus("记忆已更新");
                          } catch (err) {
                            if (current()) flashStatus(uiError("保存记忆失败，请重试。", err));
                          }
                        }}
                      >
                        保存
                      </button>
                    </div>
                  </div>
                );
              }
              return (
                <div key={c.id} class="model-row settings-record-row">
                  <div class="settings-record-copy">
                    <div style="font-size:13px;">{c.summary_text}</div>
                    <div class="mono" style="font-size:11px;color:var(--text-muted);margin-top:2px;">
                      #{c.start_seq}~{c.end_seq} · {c.is_pinned ? "已置顶" : "按需回忆"}
                      {c.has_embedding ? " · 可按意思查找" : ""}
                      {kwArr.length > 0 ? ` · ${kwArr.join(" / ")}` : ""}
                    </div>
                  </div>
                  <div class="settings-record-actions">
                    <button
                      type="button"
                      onClick={() => {
                        setEditingId(c.id);
                        setEditText(c.summary_text);
                        setEditKeys(kwArr.join(", "));
                      }}
                    >
                      编辑
                    </button>
                    <button
                      type="button"
                      disabled={Boolean(session?.is_test_session)}
                      title={session?.is_test_session ? "测试对话不可写入全局核心印象" : "将此记忆升格为跨对话共享的全局核心印象"}
                      onClick={async () => {
                        if (!current()) return;
                        try {
                          await api.promoteCapsuleToGlobal(c.id);
                          setGlobalRefreshTick((v) => v + 1);
                          flashStatus("已存入共享记忆");
                        } catch (err) {
                          flashStatus(uiError("升格失败，请重试。", err));
                        }
                      }}
                    >
                      设为全局
                    </button>
                    <button
                      type="button"
                      onClick={async () => {
                        if (!current()) return;
                        try {
                          const res = await api.patchCapsule(c.id, { is_pinned: !c.is_pinned });
                          if (!current()) return;
                          setCapsules((prev) => prev.map((x) => (x.id === c.id ? res.capsule : x)));
                        } catch (err) {
                          if (current()) flashStatus(uiError("更新置顶状态失败，请重试。", err));
                        }
                      }}
                    >
                      {c.is_pinned ? "取消置顶" : "置顶"}
                    </button>
                    <ConfirmDeleteButton
                      label="删"
                      onConfirm={async () => {
                        if (!current()) return;
                        try {
                          await api.deleteCapsule(c.id);
                          if (!current()) return;
                          setCapsules((prev) => prev.filter((x) => x.id !== c.id));
                        } catch (err) {
                          if (current()) flashStatus(uiError("删除记忆失败，请重试。", err));
                        }
                      }}
                    />
                  </div>
                </div>
              );
            })}
          {capsules.length === 0 && (
            <div style="font-size:12.5px;color:var(--text-muted);">暂无记忆。</div>
          )}
        </div>
      </section>}
    </>
  );
}
