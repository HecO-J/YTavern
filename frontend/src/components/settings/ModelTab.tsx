import type { RefObject } from "preact";
import type { ProtocolSpec, ProviderItem, ProviderTemplate, SessionInfo } from "../../types";
import type { SettingsTabContextProps } from "./SettingsShared";
import { ModelCatalog } from "./model/ModelCatalog";
import { ProviderEditor } from "./model/ProviderEditor";
import { useProviderEditor } from "./model/useProviderEditor";
import { useProviderProbe } from "./model/useProviderProbe";

export type ModelEditState = "clean" | "dirty" | "saving";
export interface ModelEditor {
  save: () => Promise<boolean>;
  discard: () => void;
}

export interface ModelTabProps extends SettingsTabContextProps {
  session: SessionInfo | null;
  providers: ProviderItem[];
  templates: ProviderTemplate[];
  protocols: ProtocolSpec[];
  setProviders: (next: ProviderItem[]) => void;
  onSessionReload: () => void;
  editor: RefObject<ModelEditor>;
  setEditState: (state: ModelEditState) => void;
  beforeChange: (proceed: () => void) => void;
}

function safeUuid(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") {
    return c.randomUUID();
  }
  if (c && typeof c.getRandomValues === "function") {
    const buf = new Uint8Array(16);
    c.getRandomValues(buf);
    return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

export function ModelTab(props: ModelTabProps) {
  const editor = useProviderEditor(props, safeUuid);
  const probe = useProviderProbe(editor);
  return <div class="provider-editor">
    <ProviderEditor settings={props} editor={editor} probe={probe} />
    {editor.provider && <ModelCatalog key={editor.provider.id} settings={props} editor={editor} probe={probe} />}
  </div>;
}
