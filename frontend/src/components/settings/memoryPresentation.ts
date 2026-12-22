import type {MemoryAction,MemoryEntry,MemoryKey,MemoryKind,MemoryScope,MemorySource,MemoryState} from "../../types/memoryLibrary";
export const kinds:Record<MemoryKind,string>={
  live:"日常记忆",slot:"核心档案",seed:"角色自带",summary:"最近小结",glow:"情绪余韵",promise:"约定与提醒",suggestion:"待确认的建议",
};
export const scopes:Record<MemoryScope,string>={user:"关于我",self:"关于角色",shared:"共同经历",third_party:"其他人",unknown:"未分类"};
export const sources:Record<MemorySource,string>={manual:"我写的",auto:"来自聊天",seed:"角色自带",unknown:"来源不详"};
export const states:Record<MemoryState,string>={current:"当前",all:"全部状态",pending:"待确认",disabled:"已停用",history:"旧记录",dormant:"已休眠",favorite:"已收藏"};
export const labels:Record<MemoryAction,string>={
  create:"新建",edit:"修改",correct:"纠错",evolve:"记为后来的变化",disable:"停用这条",enable:"恢复使用",
  lock:"保护这条",unlock:"解除保护",favorite:"收藏",unfavorite:"取消收藏",restore:"恢复此版本",reset:"恢复原版",
  delete:"删除记录",complete:"标为已完成",accept:"接受修改",reject:"保留现状",confirm:"确认使用",promote:"加入核心档案",
};
export const slotNames:Record<string,string>={hard_fact:"明确事实",long_term_trait:"长期偏好",taboo:"禁忌",reflection:"反思"};
export const changes:Record<string,string>={
  create:"新记下",auto_create:"自动记下",auto_edit:"自动更新",correct:"已纠错",edit:"已修改",evolve:"情况变化",
  enable:"已恢复",disable:"已停用",restore:"已恢复旧版本",lock:"已保护",unlock:"已解除保护",
  favorite:"已收藏",unfavorite:"已取消收藏",complete:"已完成",confirm:"已确认",reject:"已保留原内容",
};
export const keyOf=({kind,id}:MemoryKey)=>kind+":"+id;
export const entryKey=({kind,id}:MemoryKey)=>({kind,id});
export const editable=(m:MemoryEntry)=>m.actions.includes("correct")||m.actions.includes("edit");
export const editLabel=(m:MemoryEntry)=>m.kind==="promise"?"改时间":m.kind==="seed"&&!m.original?"改成我的版本":"修改";
export const labelOf=(m:MemoryEntry,action:MemoryAction)=>{
  if(action==="disable" && m.kind==="seed") return "停用原版";
  if(action==="disable" && m.kind==="promise") return "取消提醒";
  return labels[action];
};
export function entryName(m:MemoryEntry){
  if (m.kind==="summary" && m.id==="settled_summary") return "已整理的底稿";
  if (m.kind==="summary" && m.id==="extracted_summary") return "提取中的底稿";
  return kinds[m.kind];
}
export function usage(m:MemoryEntry,canNotify:boolean){
  if(m.missing) return "角色包未找到原版";
  if(m.conflict) return "角色包有变化，需重新核对";
  if(m.kind==="promise"&&m.on_primary===false) return "不在当前主线";
  if(m.kind==="promise"&&m.state==="history") return m.status==="resolved"?"已完成":"已过期";
  if(m.state!=="current") return states[m.state]||"请检查状态";
  if(m.kind==="slot") return "已列入核心档案";
  if(m.kind==="summary"||m.kind==="glow")return m.kind==="glow"?"在有效期内衔接对话":"用于衔接对话";
  if(m.kind==="promise") return m.status==="notified"?"已通知":canNotify?"待提醒":"仅记下，主动提醒已关闭";
  if(m.kind==="seed"&&m.original) return "主线使用我的版本";
  return "聊到相关话题时可能使用";
}
export function dateHeading(m:MemoryEntry,timeline:boolean) {
  if(timeline) {
    const stamp=m.event_date?.slice(0,10);
    if(stamp) return stamp;
    return m.event_year ? m.event_year+" 年" : "日期不详";
  }
  const d=new Date(m.updated_at);
  if(!Number.isFinite(d.getTime()))return "日期不详";
  const now=new Date();
  if(d.toDateString()===now.toDateString())return "今天";
  now.setDate(now.getDate()-1);
  return d.toDateString()===now.toDateString()?"昨天":d.toLocaleDateString("zh-CN",{year:"numeric",month:"long",day:"numeric"});
}
export function errorText(reason:unknown,fallback:string){
  const e=reason as {detail?:unknown; status?:number};
  if(e?.status===403||e?.status===401) return "设备权限已变化，请重新打开记忆。";
  if(typeof e?.detail==="string")return e.detail;
  if(e?.status===409)return "记录已变化，请重新读取。";
  return fallback;
}
