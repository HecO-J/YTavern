import { useMemo, useState } from "preact/hooks";
import { filterModels, modelFilters, pageSize, type ModelFilter } from "./modelOptions";
import { ModelRow } from "./ModelRow";
import type { ModelPanelProps } from "./ProviderEditor";

export function ModelCatalog(props: ModelPanelProps) {
  const {settings: {config, session}, editor} = props;
  const {provider, target, saving, retry} = editor;
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<ModelFilter>("全部");
  const [page, setPage] = useState(0);
  const [newModelId, setNewModelId] = useState("");
  const matches = useMemo(() => filterModels(provider, query, filter), [provider, query, filter]);
  const pages = Math.ceil(matches.length / pageSize);
  const index = Math.max(0, Math.min(page, pages - 1));
  const id = newModelId.trim();
  const duplicate = provider.models.some(model => model.id === id);

  async function addModel() {
    if (!id || duplicate || saving) return;
    if (await editor.changeModel({id, name: id, enabled: true}, "已添加模型 " + id)) {
      setNewModelId("");
      setFilter("全部");
      setQuery(provider.models.length >= pageSize ? id : "");
      setPage(0);
    }
  }

  return <section class="settings-group model-library">
    <header class="model-list-heading">
      <h3 class="section-heading">已添加模型（{provider.models.length}）</h3>
      <span>默认模型 <b>{config.active_provider_id} / {config.active_model_id}</b></span>
      {session && <span>当前会话模型 <b>{target.provider?.id ?? session.profile_id?.split("::")[0]} / {target.modelId}</b></span>}
    </header>

    {retry && retry.sessionId === session?.id && retry.model === config.active_model_id &&
      retry.provider === config.active_provider_id && <div class="bgm-error" role="alert">
        默认模型已保存为 {retry.provider} / {retry.model}，当前会话切换失败。
        <button type="button" disabled={saving} onClick={() => void editor.retrySwitch()}>重试切换当前会话</button>
      </div>}

    {provider.models.length > 0 && <div class="model-search">
      <input type="search" aria-label="搜索模型" placeholder="搜索模型 ID 或名称" value={query}
        onInput={e => { setQuery(e.currentTarget.value); setPage(0); }} />
      <div class="model-filters" role="group" aria-label="模型能力筛选">
        {modelFilters.map(label => <button key={label} type="button" aria-pressed={filter === label}
          onClick={() => { setFilter(label); setPage(0); }}>{label}</button>)}
      </div>
    </div>}
    <form class="add-model" onSubmit={event => { event.preventDefault(); void addModel(); }}>
      <input type="text" placeholder="输入服务商提供的模型 ID" aria-label="模型 ID" disabled={saving}
        value={newModelId} onInput={e => setNewModelId(e.currentTarget.value)} />
      <button type="submit" disabled={saving || !id || duplicate}>添加模型</button>
    </form>
    {duplicate && <p class="panel-note">此模型已添加，可按 ID 搜索。</p>}

    {pages > 1 && <nav class="model-pages" aria-label="模型分页">
      <span>共 {matches.length} 个 · 第 {index + 1} / {pages} 页</span>
      <button type="button" disabled={!index} onClick={() => setPage(index - 1)}>上一页</button>
      <button type="button" disabled={index === pages - 1} onClick={() => setPage(index + 1)}>下一页</button>
    </nav>}
    {!matches.length && <p class="panel-note" role="status">{provider.models.length
      ? "没有匹配的模型，请更换关键词或筛选条件。" : "还没有模型，请获取模型或手动添加模型 ID。"}</p>}
    <div class="model-list">
      {matches.slice(index * pageSize, (index + 1) * pageSize).map(model =>
        <ModelRow key={model.id} {...props} model={model} />)}
    </div>
  </section>;
}
