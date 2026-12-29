import type { ContextBudgetSummary, UserConfig } from "../../types";
import type {ItemCategory} from "../../types/livingMemory";
import type { ContextDraft, ContextPreview, Link, NodeType, RecallFlow, RecallNode } from "../../types/context";

export const budgetFields = [
  {name:"max_context_tokens", label:"整轮输入上限", min:2048, max:131072, initial:32000},
  {name:"max_window_tokens", label:"原话长度", min:1, max:131072, initial:16000},
  {name:"max_window_turns", label:"原话轮数", min:12, max:512, initial:80},
] as const;
export type BudgetField = typeof budgetFields[number];
export type ChatBudget = Required<Pick<ContextDraft, BudgetField["name"] | "window_strategy">>;
export const budgetPresets = [
  {id:"economy_32k", label:"经济日常 32K", settings:{
    max_context_tokens:32000, max_window_tokens:16000, max_window_turns:80, window_strategy:"legacy_half"}},
  {id:"long_128k", label:"长记忆 128K", settings:{
    max_context_tokens:131072, max_window_tokens:65536, max_window_turns:320, window_strategy:"watermark"}},
  {id:"extended_256k", label:"超长陪伴 256K", settings:{
    max_context_tokens:262144, max_window_tokens:131072, max_window_turns:640, window_strategy:"watermark"}},
  {id:"full_1m", label:"满血 1M", settings:{
    max_context_tokens:1048576, max_window_tokens:524288, max_window_turns:2560, window_strategy:"watermark"}},
] as const satisfies readonly {id:string; label:string; settings:ChatBudget}[];

export function fieldsForStrategy(strategy: ContextDraft["window_strategy"]) {
  return budgetFields.map(field=>({...field, max:strategy==="watermark"
    ? field.name==="max_window_turns" ? 2560 : 1048576
    : field.max}));
}
export const strategyLabel = (strategy: ContextDraft["window_strategy"]) =>
  strategy==="watermark" ? "高低水位分段封窗" : "常规半窗";
export const longContextWarning = "超长上下文在冷缓存时首字等待更久、费用随实际输入增长，建议确认所用厂商支持前缀缓存。";

const sourceLabels = {user:"用户设置", remote:"服务商返回", catalog:"内置目录", fallback:"默认估算"};
export function modelCapacity(b?: ContextBudgetSummary | null) {
  const value = b?.model_context_window || b?.model_input_limit;
  const source = b?.capacity_source && sourceLabels[b.capacity_source];
  return {value, source:source || "来源未知", inputOnly:!b?.model_context_window && !!b?.model_input_limit};
}
export type Rule = Exclude<NodeType, "source" | "sink">;
export const categoryLabels: Record<ItemCategory,string> = {core_fact:"核心事实",milestone:"重要时刻",one_off_event:"一次性事件",
  background_fact:"背景事实",inside_joke:"共同玩笑"};
export const rules: Record<Rule, {label: string; description: string; value?: RecallNode["value"]}> = {
  limit: {label:"限制条数", description:"按原召回顺序保留前几条", value:2},
  score: {label:"最低相关度", description:"只保留综合分达到门槛的记忆", value:70},
  kind: {label:"筛选来源", description:"只保留活记忆或出厂记忆", value:"live"},
  category: {label:"筛选类别", description:"按重要时刻、核心事实等类别保留记忆",value:"milestone"},
};
export const ruleTypes = Object.keys(rules) as Rule[];
export const fmt = (value: number) => value.toLocaleString("zh-CN");
export const tokens = (value?: number) => value == null ? "待试算" : fmt(value) + " token";
export const cost = (p?: ContextPreview) => p?.context_budget?.estimated_input ?? p?.total_estimated_tokens;
export const directFlow = (): RecallFlow => ({
  nodes:[{id:"in",type:"source"}, {id:"out",type:"sink"}], edges:[["in","out"]],
});
export function readSettings(memory?: UserConfig["memory_settings"]): ContextDraft {
  return {
    window_strategy:memory?.window_strategy ?? "legacy_half",
    max_context_tokens:memory?.max_context_tokens ?? 32000,
    max_window_tokens:memory?.max_window_tokens ?? 16000,
    max_window_turns:memory?.max_window_turns ?? 80,
    recall_flow:memory?.recall_flow ?? directFlow(),
  };
}
export function title(n: RecallNode) {
  return n.type === "source" ? "内置召回" : n.type === "sink" ? "合并入选" : rules[n.type].label;
}
export function describe(n: RecallNode) {
  if (n.disabled) return "已停用 · 原样通过";
  switch (n.type) {
    case "score": return "综合分 ≥ " + Number(n.value)/100;
    case "limit": return "保留前 " + n.value + " 条";
    case "kind": return n.value === "live" ? "仅活记忆" : "仅出厂记忆";
    case "category": return "只留"+categoryLabels[n.value as ItemCategory];
    case "source": return "通过内置检查的记忆";
    case "sink": return "分支合并 · 自动去重";
  }
}
function reachable(edges: Link[], from: string, to: string, seen = new Set<string>()): boolean {
  if (from === to) return true;
  if (seen.has(from)) return false;
  seen.add(from);
  return edges.some(([a,b]) => a === from && reachable(edges,b,to,seen));
}
export function linkError(edges: Link[], from: string, to: string) {
  if (from === "out" || to === "in") return "请从输出端连到下一步的输入端。";
  if (reachable(edges,to,from)) return "这条线会形成循环，请连接后面的步骤。";
  if (edges.some(([a,b]) => a === from && b === to)) return "这两个节点已经连上了。";
  if (to !== "out" && edges.some(([,b]) => b === to)) return "此节点已有输入，请先断开原线。多个分支可以一起接到「合并入选」。";
  return "";
}
export function problems(flow: RecallFlow) {
  return flow.nodes.filter(n => !reachable(flow.edges,"in",n.id) || !reachable(flow.edges,n.id,"out"));
}
export const sameEdge = (a:Link,b?:Link)=> !!b && a[0]===b[0] && a[1]===b[1];
export function insert(flow: RecallFlow, type: Rule, edge?: Link, from?: string) {
  let k = 1;
  while (flow.nodes.some(n => n.id === "n"+k)) k++;
  const id = "n"+k, value = rules[type].value;
  const nodes = [...flow.nodes, {id,type,...(value === undefined ? {} : {value})}];
  const edges: Link[] = flow.edges.filter(e => !sameEdge(e,edge));
  if (edge) edges.push([edge[0],id],[id,edge[1]]);
  else if (from) edges.push([from,id]);
  return {flow:{nodes,edges},id};
}
export function removeStep(flow: RecallFlow, id: string) {
  if (id === "in" || id === "out") return flow;
  const prev = flow.edges.find(([,b]) => b === id)?.[0];
  const edges = flow.edges.filter(link => !link.includes(id));
  if (prev) for (const [a,b] of flow.edges) {
    if (a === id && !linkError(edges,prev,b)) edges.push([prev,b]);
  }
  return {nodes:flow.nodes.filter(n => n.id !== id),edges};
}
export function flowChanged(a: ContextDraft, b: ContextDraft) {
  return JSON.stringify(a.recall_flow) !== JSON.stringify(b.recall_flow);
}
export function changedSettings(a: ContextDraft,b: ContextDraft) {
  const patch: Partial<ContextDraft> = {};
  for (const {name} of budgetFields) if (a[name] !== b[name]) patch[name] = b[name];
  if (a.window_strategy !== b.window_strategy) patch.window_strategy = b.window_strategy ?? "legacy_half";
  if (flowChanged(a,b)) patch.recall_flow = b.recall_flow;
  return patch;
}
