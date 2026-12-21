import { uiError } from "../../utils/uiError";
import type { AssetWrite } from "../../hooks/useAssetDraft";
import type { CharacterCard, WorldInfoEntry } from "../../types";
import { api } from "../../services/api";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { activeCharacterSignal, captureCharacterContext, characterDisplayName, charactersSignal, switchingCharacterSignal } from "../../state/appStore";
import { UnsavedChanges, type PendingChange } from "./UnsavedChanges";

interface CardTabProps {
  readOnly?: boolean;
  card: CharacterCard | null;
  savedCard: CharacterCard | null;
  voiceLoading?: boolean;
  setCard: (next: CharacterCard) => void;
  discardDraft: () => void;
  writeCard: AssetWrite<CharacterCard>;
  cardBusy: boolean;
  replacing: boolean;
  flashStatus: (msg: string) => void;
  onSwitchCharacter: (id: string) => Promise<void>;
  switchNotice?: string;
}

export function CardTab(props: CardTabProps) {
  const active = activeCharacterSignal.value;
  const busy = switchingCharacterSignal.value;
  const [switchError, setSwitchError] = useState("");
  const [pending, setPending] = useState<PendingChange | null>(null);
  function requestSwitch(id: string) {
    if (busy || props.cardBusy || !active || id === active.id) return;
    const card = props.card;
    const target = charactersSignal.peek().find(pack => pack.id === id);
    if (!target) return;
    setSwitchError("");
    const proceed = () => {
      void props.onSwitchCharacter(id).catch(error =>
        setSwitchError(uiError(`切换失败，当前仍为${active.display_name}。`, error)));
    };
    if (!props.readOnly && card && card !== props.savedCard && JSON.stringify(card.data) !== JSON.stringify(props.savedCard?.data)) {
      setPending({
        message: `即将切换到「${target.display_name}」。要保存对「${active.display_name}」角色档案的修改吗？`,
        saveLabel: "保存并切换",
        save: () => props.writeCard(() => api.saveCharacter(card, active.id), "角色档案已保存", "保存角色档案失败，请重试。"),
        discard: props.discardDraft,
        proceed,
      });
    } else proceed();
  }
  return (
    <>
      <section class="settings-group">
        <label class="field-label" for="active-character-pack">当前角色包</label>
        <div class="character-pack-row">
          <select id="active-character-pack" aria-label="当前角色包" aria-busy={busy} disabled={busy || props.cardBusy}
            value={active?.id || ""} onChange={(e) => {
              const select = e.currentTarget;
              const id = select.value;
              select.value = active?.id || "";
              requestSwitch(id);
            }}>
            {charactersSignal.value.map((pack) => <option key={pack.id} value={pack.id}>{pack.display_name}</option>)}
          </select>
          {active && <span class="pill-badge">{active.source === "user" ? "自建" : "内置"}</span>}
        </div>
        {(switchError || props.switchNotice) && <small role="alert">{switchError || props.switchNotice}</small>}
        {!busy && props.voiceLoading && <p role="status" class="panel-note">正在准备{active?.display_name}的语音，已可以用文字聊天。</p>}
      </section>
      {props.readOnly ? (
        <div class="remote-locked-notice" role="status">
          当前设备可切换角色。编辑、导入或导出角色档案请在电脑端操作。
        </div>
      ) : props.card?.data && <CardEditor {...props} />}
      {!props.readOnly && pending && <UnsavedChanges change={pending} close={() => setPending(null)} />}
    </>
  );
}

type Replacement = File | "reset" | "undo" | "reload";

function ReplaceDialog({action, dirty, close, replace, create}: {
  action: Replacement; dirty: boolean; close: () => void; replace: () => void; create: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  const title = action === "reload" ? "重新载入档案" : action === "reset" ? "还原默认档案" : action === "undo" ? "恢复上一版档案" : "导入角色档案";
  const confirm = action === "reload" ? "放弃并重读" : action === "reset" ? "确认还原默认" : action === "undo" ? "确认恢复上一版" : "确认替换";
  return <dialog ref={dialog} class="modal-dialog unsaved-changes" aria-labelledby="replace-title"
    onCancel={e => { e.preventDefault(); close(); }}>
    <h2 id="replace-title" class="dialog-title">{title}</h2>
    {typeof action !== "string" && <p>将「{action.name}」新建为独立角色，可从空白对话和记忆开始，使用模板外观。</p>}
    {action === "reload" ? <p>重新读取已保存的档案，本标签页的未保存修改将丢失。</p>
      : action === "undo" ? <p>恢复最近一次替换前的档案与封面。当前对话、记忆和世界设定不变。</p>
      : action === "reset" ? <p>将「{characterDisplayName.value}」还原为角色包自带的档案与封面。保留对话、记忆和世界设定，当前档案将成为可恢复的上一版。</p>
      : <p>替换「{characterDisplayName.value}」的档案会沿用当前角色包的对话、记忆和世界设定。仅保留最近一次替换前的版本。</p>}
    {dirty && action !== "reload" && <p role="alert">请先保存或放弃草稿，再替换当前档案。</p>}
    <div>
      <button type="button" autofocus onClick={close}>取消</button>
      <button type="button" disabled={dirty && action !== "reload"} onClick={replace}>{confirm}</button>
      {typeof action !== "string" && <button type="button" class="primary-btn" onClick={create}>新建独立角色</button>}
    </div>
  </dialog>;
}

function EmbeddedBook({book, change}: {book: NonNullable<CharacterCard["data"]["character_book"]>; change: (value: typeof book) => void}) {
  const entries = book.entries;
  if (!entries || typeof entries !== "object") return null;
  const rows = Object.entries(entries).filter(([, e]) => e && typeof e === "object") as [string, WorldInfoEntry][];
  if (!rows.length) return null;
  return <details>
    <summary>档案内的世界书（{rows.length}）</summary>
    <p class="panel-note">这些条目和「世界设定」页的内容分别匹配。可在提示词预览中核对本轮命中。</p>
    {rows.map(([key, entry], index) => {
      const update = (patch: Partial<WorldInfoEntry>) => {
        const next = {...entry, ...patch};
        change({...book, entries: Array.isArray(entries)
          ? entries.map((e, i) => String(i) === key ? next : e) : {...entries, [key]: next}});
      };
      return <div key={key} class="settings-group">
        <label><input type="checkbox" checked={entry.disable != null ? !entry.disable : entry.enabled !== false}
          onChange={e => update({enabled: e.currentTarget.checked, disable: !e.currentTarget.checked})} /> 启用条目 {index+1}</label>
        <small>触发词　{entry.constant ? "常驻" : String(entry.keys ?? entry.key ?? "未设置")}</small>
        <label class="field-label"><span>条目内容 {index+1}</span>
          <textarea rows={3} value={String(entry.content ?? "")} onInput={e => update({content: e.currentTarget.value})} />
        </label>
      </div>;
    })}
  </details>;
}

function CardEditor(props: CardTabProps) {
  const { card, setCard, writeCard, cardBusy, flashStatus } = props;
  const [checkingPng, setCheckingPng] = useState(false);
  const [replacement, setReplacement] = useState<Replacement | null>(null);
  const [created, setCreated] = useState("");
  const currentPack = captureCharacterContext();
  if (!card) return null;
  const active = activeCharacterSignal.value;
  const canExportPng = currentPack() && !checkingPng && active?.card_png_export_available === true;
  const exportPack = encodeURIComponent(active?.id || "");
  const refreshCover = async () => {
    if (!currentPack()) return;
    setCheckingPng(true);
    try {
      const meta = await api.getActiveCharacter();
      if (currentPack() && meta.id === active?.id) activeCharacterSignal.value = meta;
    } catch {
      if (currentPack() && active) {
        activeCharacterSignal.value = { ...active, card_png_export_available: false };
        flashStatus("角色档案已更新，暂时无法确认 PNG 原图。");
      }
    } finally {
      if (currentPack()) setCheckingPng(false);
    }
  };

  const altGreetings = card.data.alternate_greetings || [];
  const revision = card._meta?.revision;
  const dirty = card !== props.savedCard && JSON.stringify(card.data) !== JSON.stringify(props.savedCard?.data);
  async function replaceCurrent() {
    if (!replacement || (dirty && replacement !== "reload") || !currentPack()) return;
    setReplacement(null);
    const done = await writeCard(() => {
      if (replacement === "reload") return api.getCharacter(undefined, active?.id);
      if (replacement === "reset") return api.resetCharacterOverride(active?.id, revision);
      if (replacement === "undo") return api.undoCharacterReplacement(active?.id, revision);
      return api.importCharacterFile(replacement, active?.id, revision);
    }, "已载入角色档案。", "未能载入档案，请检查文件和可用空间。", true);
    if (done) await refreshCover();
  }
  async function createCharacter() {
    if (!replacement || typeof replacement === "string" || !currentPack()) return;
    setReplacement(null);
    setCheckingPng(true);
    try {
      const result = await api.importSeparateCharacter(replacement, active?.id);
      if (!currentPack()) return;
      setCreated("已新建「" + result.display_name + "」，请选择上方的角色包切换。");
      const list = await api.listCharacters();
      if (currentPack()) charactersSignal.value = list.characters;
    } catch (error) {
      if (currentPack()) flashStatus(uiError("新建或刷新角色列表失败，请检查文件并重新打开页面。", error));
    } finally { if (currentPack()) setCheckingPng(false); }
  }
  const updateData = (patch: Partial<CharacterCard["data"]>) => setCard({ ...card, data: { ...card.data, ...patch } });

  return (
    <section class="settings-group" inert={props.replacing}>
      {replacement && <ReplaceDialog action={replacement} dirty={dirty} close={() => setReplacement(null)}
        replace={replaceCurrent} create={createCharacter} />}
      {created && <p role="status" class="panel-note">{created}</p>}
      {dirty && <p role="status" class="panel-note">角色档案有未保存的修改，导出只包含已保存的内容。</p>}
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <h3 class="section-heading">{characterDisplayName.value}的角色档案</h3>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <label class="file-btn">
            导入 PNG / JSON
            <input
              type="file"
              disabled={cardBusy || checkingPng}
              accept=".png,.json"
              class="visually-hidden"
              onChange={(e) => {
                const input = e.currentTarget;
                const file = input.files?.[0];
                if (!file || !currentPack()) return;
                setReplacement(file);
                input.value = "";
              }}
            />
          </label>
          {canExportPng ? <a class="btn-like" href={`/api/character/export?format=png&pack=${exportPack}`} download={`${active?.id || "character"}_ccv3.png`}>
            导出 PNG
          </a> : <button type="button" disabled aria-describedby="png-export-reason">导出 PNG</button>}
          <a class="btn-like" href={`/api/character/export?format=json&pack=${exportPack}`} download={`${active?.id || "character"}_ccv3.json`}>
            导出 JSON
          </a>
        </div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <button
            key="reset"
            type="button"
            disabled={cardBusy || checkingPng}
            onClick={() => setReplacement("reset")}
          >
            还原默认档案
          </button>
          <button key="reload" type="button" disabled={cardBusy || checkingPng} onClick={() => setReplacement("reload")}>重新载入档案</button>
          {card._meta?.can_undo && <button key="undo" type="button" disabled={cardBusy || checkingPng}
            onClick={() => setReplacement("undo")}>恢复上一版档案</button>}
      </div>

      {!canExportPng && <small id="png-export-reason">{checkingPng || typeof active?.card_png_export_available !== "boolean" || switchingCharacterSignal.value
        ? "正在检查原图…" : "这份角色档案没有 PNG 原图，可以导出 JSON。"}</small>}

      <div class="form-grid">
        <label class="field-label">
          <span>昵称</span>
          <input type="text" value={card.data.nickname || ""} onInput={(e) => updateData({ nickname: e.currentTarget.value })} />
        </label>
        <label class="field-label">
          <span>性格</span>
          <input type="text" value={card.data.personality || ""} onInput={(e) => updateData({ personality: e.currentTarget.value })} />
        </label>
      </div>

      <label class="field-label">
        <span>角色设定与说话习惯</span>
        <textarea rows={6} value={card.data.description || ""} onInput={(e) => updateData({ description: e.currentTarget.value })} />
      </label>

      <label class="field-label">
        <span>对话场景</span>
        <textarea rows={2} value={card.data.scenario || ""} onInput={(e) => updateData({ scenario: e.currentTarget.value })} />
      </label>

      <label class="field-label">
        <span>附加提示词（可选）</span>
        <textarea rows={2} value={card.data.system_prompt || ""} onInput={(e) => updateData({ system_prompt: e.currentTarget.value })} />
      </label>

      <label class="field-label">
        <span>开场白</span>
        <textarea rows={3} value={card.data.first_mes || ""} onInput={(e) => updateData({ first_mes: e.currentTarget.value })} />
      </label>

      <div style="display:flex;flex-direction:column;gap:8px;">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span style="font-size:12.5px;font-weight:600;">备选开场白 ({altGreetings.length})</span>
          <button
            type="button"
            onClick={() => updateData({ alternate_greetings: [...altGreetings, ""] })}
          >
            + 新增开场白
          </button>
        </div>
        {altGreetings.map((g: string, idx: number) => (
          <div key={idx} style="display:flex;gap:8px;align-items:start;">
            <span class="mono" style="font-size:11.5px;color:var(--text-muted);padding-top:8px;">#{idx + 2}</span>
            <textarea
              rows={2}
              style="flex:1;"
              value={g}
              onInput={(e) => {
                const next = [...altGreetings];
                next[idx] = e.currentTarget.value;
                updateData({ alternate_greetings: next });
              }}
            />
            <button
              type="button"
              class="danger-btn"
              onClick={() => updateData({ alternate_greetings: altGreetings.filter((_: string, i: number) => i !== idx) })}
            >
              删
            </button>
          </div>
        ))}
      </div>

      <label class="field-label">
        <span>对话示例</span>
        <textarea rows={5} value={card.data.mes_example || ""} onInput={(e) => updateData({ mes_example: e.currentTarget.value })} />
      </label>
      <label class="field-label">
        <span>对话后的附加指令</span>
        <textarea rows={2} value={card.data.post_history_instructions || ""}
          onInput={e => updateData({post_history_instructions: e.currentTarget.value})} />
      </label>
      {card.data.character_book && <EmbeddedBook book={card.data.character_book}
        change={character_book => updateData({character_book})} />}

      <div style="display:flex;justify-content:flex-end;">
        <button
          type="button"
          class="primary-btn"
          disabled={cardBusy}
          onClick={() => void writeCard(() => api.saveCharacter(card, active?.id), "角色档案已保存", "保存角色档案失败，请重试。")}
        >
          保存角色档案
        </button>
      </div>
    </section>
  );
}
