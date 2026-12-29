import type {ContextDraft, ContextPreview, Link} from "../../types/context";
import type {CanvasNode} from "./ContextCanvas";
import {cost, describe, fmt, modelCapacity, title, tokens} from "./contextFlow";

export const views = {
  overview:"全局总览", identity:"角色与世界书", bridge:"衔接摘要", history:"近期原话",
  recall:"记忆召回", assemble:"组装输入", budget:"预算检查", input:"本轮输入", graph:"记忆图谱", sleep:"回复后整理",
};
export type View = keyof typeof views;
export interface Diagram {nodes: CanvasNode[]; edges: Link[]}
const source = (id:string,title:string,hint:string,result:string):CanvasNode => ({id,title,hint,result,tone:"source"});
const step = (id:string,title:string,hint:string,result:string):CanvasNode => ({id,title,hint,result,tone:"step"});
const output = (id:string,title:string,hint:string,result:string):CanvasNode => ({id,title,hint,result,tone:"output"});
function chain(...nodes: CanvasNode[]): Diagram {
  return {nodes,edges:nodes.slice(1).map((node,i)=>[nodes[i].id,node.id])};
}
export function diagram(view: View, d: ContextDraft, p?: ContextPreview): Diagram {
  const wb = p?.workbench, b = p?.context_budget, t = p?.token_breakdown, r = p?.retrieval;
  const count = (n:number|undefined,unit:string) => n == null ? "待试算" : fmt(n)+" "+unit;
  const result = output("input","本轮预估输入","含本次提问",tokens(cost(p)));
  const budget = step("budget","有效输入上限","已考虑回复预留与余量",tokens(b?.input_limit));
  const bridge = source("bridge","衔接摘要","L2 · 已整理的往事",tokens(t?.l2));
  const history = source("history","近期原话","L3 · 含本次提问",tokens(t?.l3));
  const assemble = step("assemble","组装输入","合并各层与附加内容",t ? "另加 "+tokens((t.song_context||0)+(t.plugin_context||0)+(t.author_and_director||0)) : "待试算");
  switch (view) {
    case "overview": {
      const nodes = [
        source("identity","角色与世界书","L1 · 固定设定",tokens(t?.l1)),bridge,history,
        source("recall","动态提示","L4 · 记忆与场景",tokens(t?.l4)),assemble,budget,result,
      ];
      return {nodes,edges:[...nodes.slice(0,4).map((n):Link=>[n.id,"assemble"]),["assemble","budget"],["budget","input"]]};
    }
    case "identity": return {
      nodes:[source("character","角色与档案","人设、规则、核心档案","按预设载入"),
        source("world","常驻世界书","固定设定",count(wb?.world_constant_count,"条命中")),
        output("prefix","固定设定","合并计入 L1",tokens(t?.l1))],
      edges:[["character","prefix"],["world","prefix"]],
    };
    case "bridge": return chain(source("archive","历史整理","主陪伴对话","回复后检查"),bridge,
      output("prefix","稳定前缀","角色设定与摘要",tokens(p?.static_prefix_tokens)));
    case "history": return chain(source("read","读取原话","未整理的完整轮次", (wb?.history_truncated?"至少 ":"")+count(wb?.completed_turns,"轮")),
      step("window","原话窗口",fmt(d.max_window_turns)+" 轮或 "+fmt(d.max_window_tokens)+" token",wb && !wb.window_enabled ? "当前不启用" : "移出 "+count(b?.removed_for_window,"轮")),
      output("remain","保留提问","仅已存的用户发言",count(wb?.retained_history_turns,"条")));
    case "sleep": return chain(source("after","回复完成","主陪伴对话",wb ? wb.consolidation_enabled?"自动整理已启用":"当前未启用":"待试算"),
      step("trigger","检查阈值",fmt(d.max_window_turns)+" 轮或 "+fmt(d.max_window_tokens)+" token",b?.summary_pending?"整理中":wb ? wb.window_due?"已达阈值":"未触发":"待试算"),
      output("future","整理旧问答","原始记录保留","供后续对话使用"));
    case "recall": return {
      nodes:d.recall_flow.nodes.map(n=>{
        const trace = r?.flow?.steps.find(x=>x.id===n.id);
        const total = n.type==="source" ? r?.flow?.items.length ?? r?.selected.length : r?.selected.length;
        const amount = wb?.redacted ? (n.type==="source" ? count(wb.candidate_count,"条候选")
          : n.type==="sink" ? count(wb.selected_count,"条入选") : "仅显示总数")
          : trace && n.type!=="source" && n.type!=="sink" ? trace.input.length+" 条 → "+trace.output.length+" 条"
          : count(trace?.output.length ?? (n.type==="source"||n.type==="sink"?total:p?0:undefined),"条");
        return {id:n.id,title:title(n),hint:describe(n),result:amount,disabled:!!n.disabled,locked:["source","sink"].includes(n.type),
          tone:n.type==="source"?"source":n.type==="sink"?"output":"step"};
      }), edges:d.recall_flow.edges,
    };
    case "assemble": return {
      nodes:[source("notes","便签与导演","附加指令",tokens(t?.author_and_director)),
        source("music","歌单","按需提供",tokens(t?.song_context)),
        source("plugins","插件","离线试算",wb?.plugins_skipped?"已跳过":tokens(t?.plugin_context)),assemble],
      edges:[["notes","assemble"],["music","assemble"],["plugins","assemble"]],
    };
    case "budget": {
      const capacity = modelCapacity(b);
      return {
        nodes:[source("model","模型标称容量",capacity.source+(capacity.inputOnly?" · 仅输入":""),capacity.value?tokens(capacity.value):p?"未知":"待试算"),
          source("target","聊天预算目标","全角色共用",tokens(d.max_context_tokens)),budget,result],
        edges:[["model","budget"],["target","budget"],["budget","input"]],
      };
    }
    default: return chain(result);
  }
}

export const initialNode: Record<View,string> = {
  overview:"recall",identity:"world",bridge:"bridge",history:"window",sleep:"trigger",
  budget:"target",assemble:"assemble",recall:"in",input:"input",graph:"item",
};
