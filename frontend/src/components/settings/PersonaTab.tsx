import { useRef, useState } from "preact/hooks";
import { uiError } from "../../utils/uiError";
import type { PersonaItem, SessionInfo } from "../../types";
import { api } from "../../services/api";
import { captureCharacterContext, characterNickname } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";
import { ConfirmDeleteButton } from "./SettingsShared";

interface PersonaTabProps {
  session: SessionInfo | null;
  personas: PersonaItem[];
  editingPersona: PersonaItem | null;
  setPersonas: (next: PersonaItem[] | ((prev: PersonaItem[]) => PersonaItem[])) => void;
  setEditingPersona: (next: PersonaItem) => void;
  selectPersona: (id: string) => void;
  clearPersonaDraft: (id: string, submitted?: PersonaItem) => void;
  onSessionReload: () => void;
  onSelectSession: (id: string) => Promise<boolean | undefined>;
  onSessionsChanged: () => void;
  onClose: () => void;
  flashStatus: (msg: string) => void;
}

export function PersonaTab(props: PersonaTabProps) {
  const { session, personas, editingPersona, setPersonas, setEditingPersona, onSessionReload, flashStatus } = props;
  const current = captureCharacterContext(session?.id ?? null);
  const [creating, setCreating] = useState(false);
  const pending = useRef(false);
  const saved = personas.find(persona => persona.id === editingPersona?.id);
  const hasEdits = !saved || !editingPersona || saved.name !== editingPersona.name || saved.description !== editingPersona.description;

  async function startWithPersona() {
    if (!saved || hasEdits || !session || pending.current || !current()) return;
    pending.current = true;
    setCreating(true);
    try {
      const result = await api.createSession({
        persona_id: saved.id, character_id: session.character_id,
        preset_id: session.preset_id, profile_id: session.profile_id,
      });
      props.onSessionsChanged();
      if (!current()) return;
      const opened = await props.onSelectSession(result.session.id);
      if (opened) props.onClose();
      else if (opened === false && current()) flashStatus("对话已创建，请从对话列表打开。");
    } catch (err) {
      if (current()) flashStatus(uiError("未能打开新对话，请先检查对话列表。", err));
    } finally {
      pending.current = false;
      setCreating(false);
    }
  }

  return (
    <section class="settings-group">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h3 class="section-heading">用户人设</h3>
        <button
          type="button"
          onClick={async () => {
            try {
              const res = await api.createPersona({ name: "新朋友", description: "" });
              if (!current()) return;
              setPersonas((prev) => [...prev, res.persona]);
              props.selectPersona(res.persona.id);
              flashStatus("已新建身份");
            } catch (err) {
              if (current()) flashStatus(uiError("新建身份失败，请重试。", err));
            }
          }}
        >
          + 新建身份
        </button>
      </div>

      <label class="field-label">
        <span>当前会话使用的身份</span>
        <AppleSelect
          ariaLabel="选择用户人设"
          value={session?.persona_id || "default_user"}
          options={personas.map((p) => ({ value: p.id, label: p.name }))}
          onChange={async (pid) => {
            const found = personas.find((x) => x.id === pid);
            try {
              if (session) {
                await api.patchSession(session.id, { persona_id: pid });
                if (!current()) return;
                onSessionReload();
              }
              if (found) props.selectPersona(found.id);
              flashStatus("已切换用户人设");
            } catch (err) {
              if (current()) flashStatus(uiError("切换用户人设失败，请重试。", err));
            }
          }}
        />
      </label>

      {editingPersona && (
        <>
          <p class="panel-note">正在编辑「{saved?.name ?? editingPersona.name}」{editingPersona.id !== (session?.persona_id || "default_user") && "（尚未用于当前会话）"}</p>
          <label class="field-label">
            <span>{characterNickname.value}如何称呼你</span>
            <input
              type="text"
              value={editingPersona.name}
              onInput={(e) => setEditingPersona({ ...editingPersona, name: e.currentTarget.value })}
            />
          </label>
          <label class="field-label">
            <span>关于你的背景介绍</span>
            <textarea
              rows={4}
              value={editingPersona.description}
              onInput={(e) => setEditingPersona({ ...editingPersona, description: e.currentTarget.value })}
            />
          </label>
          <div style="display:flex;justify-content:space-between;">
            {editingPersona.id !== "default_user" ? (
              <ConfirmDeleteButton
                targetId={editingPersona.id} label="删除身份"
                onConfirm={async () => {
                  if (!current()) return;
                  const targetId = editingPersona.id;
                  try {
                    await api.deletePersona(targetId);
                    if (!current()) return;
                    setPersonas(prev => prev.filter(x => x.id !== targetId));
                    props.clearPersonaDraft(targetId);
                    props.selectPersona(session?.persona_id && session.persona_id !== targetId ? session.persona_id : "default_user");
                    onSessionReload();
                    flashStatus("身份已删除");
                  } catch (err) {
                    if (current()) flashStatus(uiError("删除身份失败，请重试。", err));
                  }
                }}
              />
            ) : (
              <span />
            )}
            <button
              type="button"
              class="primary-btn"
              onClick={async () => {
                try {
                  if (!current()) return;
                  const res = await api.updatePersona(editingPersona.id, editingPersona);
                  if (!current()) return;
                  setPersonas((prev) => prev.map((x) => (x.id === res.persona.id ? res.persona : x)));
                  props.clearPersonaDraft(editingPersona.id, editingPersona);
                  flashStatus("用户人设已保存");
                } catch (err) {
                  if (current()) flashStatus(uiError("保存用户人设失败，请重试。", err));
                }
              }}
            >
              保存身份
            </button>
          </div>
          {session && <>
            <p class="field-hint">
              切换身份会影响后续对话，原开场和历史会保留。如果开场里用到了你的名字，新建对话可按已保存的身份重新称呼你。
              {hasEdits && "请先保存修改。"}
            </p>
            <button type="button" disabled={creating || hasEdits} onClick={startWithPersona}>
              {creating ? "创建中…" : "用已保存的身份新建对话"}
            </button>
          </>}
        </>
      )}
    </section>
  );
}
