import { useViewState } from "./SettingsShared";
import { useEffect, useRef, useState } from "preact/hooks";
import type { BranchItem, SessionInfo } from "../../types";
import { api } from "../../services/api";
import { livingMemoryApi } from "../../services/apiLivingMemory";
import { uiError } from "../../utils/uiError";
import { lastActivity } from "../../utils/sessionTime";
import { ConfirmDeleteButton } from "./SettingsShared";
import { SessionBranchTree } from "./SessionBranchTree";
import { DeferredRows } from "../DeferredRows";
import { activeCharacterSignal, captureCharacterContext, openingSessionSignal } from "../../state/appStore";
import { forgetConversationDraft } from "../../state/conversationDraft";
import { ConfirmAction } from "./MemoryMaintenance";
import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";

type Timeline = {state: "loading" | "error"} | {state: "ready"; branches: BranchItem[]; active: string};

interface SessionsTabProps {
  character: string;
  canManage: boolean;
  session: SessionInfo | null;
  sessions: SessionInfo[];
  branches: BranchItem[];
  onSelectSession: (id: string) => Promise<boolean | undefined>;
  onSessionReload: () => void;
  onSessionsChanged: () => void;
  flashStatus: (msg: string) => void;
}

export function SessionsTab(props: SessionsTabProps) {
  const { session, sessions, branches, onSelectSession, onSessionReload, onSessionsChanged, flashStatus } = props;
  const [search, setSearch] = useViewState("sessions.search", "");
  const {character, canManage} = props;
  const [filterMode, setFilterMode] = useViewState<"all" | "normal" | "test" | "archived" | "trash">("sessions.filter", "all");
  const [marked, setMarked] = useState<string[]>([]);
  const [trash, setTrash] = useState<SessionInfo[] | null>(null);
  const [trashError, setTrashError] = useState(false);
  const [revision, setRevision] = useState(0);
  const [saving, setSaving] = useState(false);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [expandedMap, setExpandedMap] = useViewState<Record<string, boolean>>("sessions.expanded", {});
  const [timelines, setTimelines] = useState<Record<string, Timeline>>({});
  const reads = useRef(new Map<string, AbortController>());
  const selection = useRef(0);
  const [creating, setCreating] = useState(false);
  const opening = openingSessionSignal.value;

  useEffect(() => () => {
    for (const read of reads.current.values()) read.abort();
    reads.current.clear();
  }, []);

  function beginSelection() {
    const request = ++selection.current;
    const current = captureCharacterContext(session?.id ?? null);
    return () => current() && request === selection.current;
  }

  async function openSession(id: string, success: string) {
    const opened = await onSelectSession(id);
    if (opened !== undefined) flashStatus(opened ? success : "切换对话失败，请重试。");
  }

  useEffect(() => {
    if (!canManage || filterMode !== "trash") return;
    const read = new AbortController();
    const current = captureCharacterContext();
    setTrashError(false);
    setTrash(null);
    void api.listRecycled(read.signal).then(data => {
      if (current() && !read.signal.aborted) setTrash(data.sessions.filter(s => s.character_id === character));
    }).catch(() => { if (current() && !read.signal.aborted) setTrashError(true); });
    return () => read.abort();
  }, [character, canManage, filterMode, revision]);

  async function manage(work: () => Promise<unknown>, success: string, refresh = false) {
    const current = captureCharacterContext();
    if (saving || !current() || !canManage) return;
    setSaving(true);
    try {
      await work();
      if (!current()) return;
      if (refresh) onSessionReload();
      flashStatus(success);
    } catch (error) {
      if (current()) flashStatus(uiError("对话状态已变化，请核对后重试。", error));
    } finally {
      if (current()) {
        setSaving(false);
        setMarked([]);
        setRevision(n => n + 1);
        onSessionsChanged();
      }
    }
  }

  const temporary = (s: SessionInfo) => !!s.is_test_session && !s.is_primary_companion && s.library_state !== "archived";
  const testCount = sessions.filter(temporary).length;
  const archiveCount = sessions.filter(s => s.library_state === "archived").length;
  const primaryId = sessions.find(item => item.is_primary_companion)?.id;
  const selected = sessions.filter(s => s.character_id === character && temporary(s) && marked.includes(s.id));
  const selectedIds = selected.map(s => s.id);
  const q = search.trim().toLowerCase();
  const filtered = (filterMode === "trash" ? trash || [] : sessions).filter((s) => {
    if (filterMode === "normal" && s.is_test_session) return false;
    if (filterMode === "test" && !temporary(s)) return false;
    if (filterMode === "archived" && s.library_state !== "archived") return false;
    return !q || s.title.toLowerCase().includes(q) || s.id.toLowerCase().includes(q);
  });

  const readTimeline = async (s: SessionInfo) => {
    const current = captureCharacterContext();
    reads.current.get(s.id)?.abort();
    const controller = new AbortController();
    reads.current.set(s.id, controller);
    const latest = () => current() && !controller.signal.aborted;
    setTimelines(prev => ({...prev, [s.id]: {state:"loading"}}));
    try {
      const res = await api.listBranches(s.id, controller.signal);
      if (!latest()) return;
      if (!Array.isArray(res.branches)) throw new Error("无效的时间线数据");
      setTimelines(prev => ({...prev, [s.id]: {state:"ready", active:res.active_branch_id, branches:res.branches}}));
    } catch {
      if (!latest()) return;
      setTimelines(prev => ({...prev, [s.id]: {state:"error"}}));
    } finally {
      if (reads.current.get(s.id) === controller) reads.current.delete(s.id);
    }
  };

  useEffect(() => {
    for (const item of sessions) {
      if (item.id !== session?.id && (expandedMap[item.id] ?? false) && !timelines[item.id] && !reads.current.has(item.id)) {
        void readTimeline(item);
      }
    }
  }, [expandedMap, sessions, session?.id]);
  useEffect(() => {
    if (!session) return;
    reads.current.get(session.id)?.abort();
    setTimelines(prev => {
      if (!prev[session.id]) return prev;
      const next = {...prev};
      delete next[session.id];
      return next;
    });
  }, [session?.id, session?.active_branch_id]);

  return (
    <section class="settings-group session-library">
      <div class="session-toolbar">
        <h3 class="section-heading">共 {sessions.length} 个对话</h3>
        <div class="session-search">
          <input
            type="search"
            aria-label="搜索对话标题"
            placeholder="搜索对话标题…"
            value={search}
            onInput={(e) => setSearch(e.currentTarget.value)}
          />
        </div>
        <button
          type="button"
          class="primary-btn"
          disabled={creating}
          onClick={async () => {
            if (creating) return;
            const selected = beginSelection();
            setCreating(true);
            try {
              const res = await api.createSession({ title: `新对话 ${new Date().toTimeString().slice(0, 5)}` });
              onSessionsChanged();
              if (!selected()) return;
              await openSession(res.session.id, "对话已创建");
            } catch (err) {
              if (selected()) flashStatus(uiError("新建对话失败，请重试。", err));
            } finally {
              setCreating(false);
            }
          }}
        >
          {creating ? "创建中…" : "+ 新建对话"}
        </button>
      </div>

      <div class="session-filters">
        {(
          [
            ["all", `全部 (${sessions.length})`],
            ["normal", `正式对话 (${sessions.length - testCount - archiveCount})`],
            ["test", `临时对话 (${testCount})`],
            ["archived", `已归档 (${archiveCount})`],
            ["trash", "回收站"],
          ] as const
        ).map(([k, lbl]) => k === "trash" && !canManage ? null : (
          <button
            key={k}
            type="button"
            aria-pressed={filterMode === k}
            class={filterMode === k ? "primary-btn" : "soft-btn"}
            onClick={() => { setFilterMode(k); setMarked([]); setSearch(""); }}
          >
            {lbl}
          </button>
        ))}
        <span>
          {!canManage ? "此设备仅可聊天和查看历史。修改或导出对话请在电脑端操作。" :
            filterMode === "trash" ? "恢复后回到临时对话。永久删除无法撤销。" :
            <>主陪伴积累长期记忆，<TermTip id="test_session" />单独保存。</>}
        </span>
      </div>
      {selected.length > 0 && canManage && <ConfirmAction
        key={JSON.stringify(selected.map(s => [s.id,s.title]))}
        label={`移入回收站 (${selected.length})`} confirmLabel="确认移入" cancelLabel="取消"
        detail={`将把${activeCharacterSignal.value?.display_name || character}的 ${selected.length} 条对话移入回收站，之后可以恢复。\n${selected.map(s => "「" + s.title + "」").join("、")}`}
        disabled={saving || selected.length >= sessions.length}
        onConfirm={() => manage(() => api.recycleSessions(character,selectedIds), `已将 ${selected.length} 条对话移入回收站`)} />}
      {filterMode === "trash" && !trash && (trashError ?
        <button type="button" onClick={() => setRevision(n => n + 1)}>重新读取回收站</button>
        : <span role="status">正在读取回收站…</span>)}

      <div class="session-records">
        <DeferredRows rows={filtered} render={(s) => {
          if (filterMode === "trash") return <div key={s.id} class="settings-record-row">
            <div class="settings-record-copy">{s.title} · {s.message_count ?? 0} 条消息</div>
            <div class="settings-record-actions">
              <button type="button" disabled={saving} onClick={() =>
                manage(() => api.changeLibraryItem("restore", character, s.id), "已恢复到临时对话")}>恢复</button>
              <ConfirmDeleteButton label="永久删除" disabled={saving} onConfirm={() =>
                manage(async () => {
                  await api.changeLibraryItem("purge", character, s.id);
                  forgetConversationDraft(character, s.id);
                }, "已永久删除")} />
            </div>
          </div>;
          const isCurrent = session?.id === s.id;
          const isRenaming = canManage && renamingId === s.id;
          const archived = s.library_state === "archived";
          const timeline = isCurrent ? null : timelines[s.id];
          const isExpanded = (expandedMap[s.id] ?? isCurrent) && (isCurrent || !!timeline);
          const cardBranches = isCurrent ? branches : timeline?.state === "ready" ? timeline.branches : [];
          const active = isCurrent ? session.active_branch_id : timeline?.state === "ready" ? timeline.active : s.active_branch_id;
          const interacted = s.last_interaction_at || s.updated_at;

          return (
            <div
              key={s.id}
              class={`session-record${isCurrent ? " is-current" : ""}`}
            >
              <div class="settings-record-row">
                {isRenaming ? (
                  <div class="settings-record-rename">
                    <input type="text" aria-label="对话名称" value={renameDraft} onInput={(e) => setRenameDraft(e.currentTarget.value)} />
                    <button
                      type="button"
                      class="primary-btn"
                      onClick={async () => {
                        const title = renameDraft.trim();
                        try {
                          if (title) {
                            await api.patchSession(s.id, { title });
                            onSessionsChanged();
                            if (isCurrent) onSessionReload();
                          }
                          setRenamingId(null);
                        } catch (err) {
                          flashStatus(uiError("重命名对话失败，请重试。", err));
                        }
                      }}
                    >
                      保存
                    </button>
                    <button type="button" onClick={() => setRenamingId(null)}>取消</button>
                  </div>
                ) : (
                  <div class="settings-record-copy">
                    <div class="record-title">
                      {s.title}
                      {isCurrent && <span class="pill-badge is-blue">当前</span>}
                      {s.is_primary_companion ? <span class="pill-badge">主陪伴</span> :
                        archived ? <span class="pill-badge">已归档</span> :
                        temporary(s) && <span class="pill-badge">临时</span>}
                    </div>
                    <div class="record-meta">
                      <span>{s.message_count ?? "-"} 条消息 · {s.branch_count ?? (isCurrent ? branches.length : 1)} 个分支</span>
                      {interacted && <time dateTime={interacted} class="mono" title="最近互动">{lastActivity(interacted)}</time>}
                    </div>
                  </div>
                )}

                {!isRenaming && (
                  <div class="settings-record-actions">
                    {!isCurrent && (
                      <button
                        type="button"
                        class="soft-btn"
                        aria-busy={opening === s.id}
                        disabled={opening === s.id}
                        onClick={() => {
                          selection.current++;
                          void openSession(s.id, `已切换至「${s.title}」`);
                        }}
                      >
                        {opening === s.id ? "打开中…" : "打开"}
                      </button>
                    )}
                    <button
                      type="button"
                      class="ghost-btn record-disclosure"
                      aria-expanded={isExpanded}
                      onClick={() => {
                        setExpandedMap(prev => ({...prev, [s.id]: !isExpanded}));
                        if (isExpanded) reads.current.get(s.id)?.abort();
                        else if (!isCurrent) void readTimeline(s);
                      }}
                    >
                      <UiIcon name="chevron" />
                      {isExpanded ? "收起时间线" : `时间线 (${s.branch_count ?? 1})`}
                    </button>
                    {canManage && s.character_id === character && !s.is_primary_companion && <>
                      <ConfirmAction label="设为主陪伴" confirmLabel="确认切换" cancelLabel="取消" disabled={saving}
                        key={primaryId}
                        detail={`「${s.title}」将积累长期记忆，原主线将归档保留。`}
                        onConfirm={() => manage(() => livingMemoryApi.setPrimary({character}, s.id), "主陪伴已切换", true)} />
                      {archived ? <button type="button" disabled={saving} onClick={() =>
                        manage(() => api.changeLibraryItem("unarchive", character, s.id), "已回到临时对话", isCurrent)}>解除归档</button>
                        : temporary(s) && <label class="field-hint"><input type="checkbox" aria-label={"选择临时对话 " + s.title}
                          disabled={saving || (!marked.includes(s.id) && marked.length >= 500)}
                          checked={marked.includes(s.id)} onChange={e => setMarked(e.currentTarget.checked
                            ? [...marked,s.id] : marked.filter(id => id !== s.id))} /> 选择清理</label>}
                    </>}
                    {canManage && <button
                      type="button"
                      onClick={() => {
                        setRenamingId(s.id);
                        setRenameDraft(s.title);
                      }}
                    >
                      重命名
                    </button>}
                    {!s.is_test_session && canManage && <ConfirmDeleteButton label="永久删除"
                      disabled={sessions.length <= 1}
                      onConfirm={async () => {
                        try {
                          await api.deleteSession(s.id);
                          forgetConversationDraft(s.character_id || character, s.id);
                          onSessionsChanged();
                          flashStatus(`已删除对话「${s.title}」`);
                        } catch (err) {
                          flashStatus(uiError("删除对话失败，请重试。", err));
                        }
                      }}
                    />}
                  </div>
                )}
              </div>

              {isExpanded && timeline?.state === "loading" && <div class="timeline-read" role="status">正在读取时间线…</div>}
              {isExpanded && timeline?.state === "error" && (
                <div role="alert" class="timeline-read">
                  未能读取对话分支。
                  <button type="button" onClick={() => void readTimeline(s)}>重新读取时间线</button>
                </div>
              )}
              {isExpanded && timeline?.state === "ready" && !cardBranches.length &&
                <div role="status" class="timeline-read">当前没有可用的分支。</div>}
              {isExpanded && cardBranches.length > 0 && (
                <SessionBranchTree
                  canManage={canManage}
                  sessionItem={{...s, active_branch_id: active || s.active_branch_id}}
                  beginSelection={beginSelection}
                  isCurrentSession={isCurrent}
                  branches={cardBranches}
                  onBranchesChange={(next, serverActive) => {
                    reads.current.get(s.id)?.abort();
                    setTimelines(prev => {
                      const cached = prev[s.id];
                      const branch = serverActive ?? (cached?.state === "ready" && !isCurrent ? cached.active : active);
                      return {...prev, [s.id]: {state:"ready", branches:next, active:branch}};
                    });
                    onSessionsChanged();
                  }}
                  onSelectSession={openSession}
                  onSessionReload={onSessionReload}
                  flashStatus={flashStatus}
                />
              )}
            </div>
          );
        }} />
        {filtered.length === 0 && (filterMode !== "trash" || trash) && <div class="field-hint">
          {filterMode === "trash" && !q ? "回收站为空。" : "没有匹配的对话。"}
        </div>}
      </div>
    </section>
  );
}
