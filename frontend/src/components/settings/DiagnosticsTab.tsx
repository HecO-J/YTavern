import { useEffect, useRef, useState } from "preact/hooks";
import { api, type Diagnostics, type LogEntry } from "../../services/api";
import { pollWhileVisible } from "../../utils/pollWhileVisible";
import { PerformancePanel } from "./PerformancePanel";
import { isDesktopApp, openLogsDir } from "../../utils/desktopBridge";
import { reportClientError } from "../../utils/clientLogReporter";
import { TermTip } from "../TermTip";

const statuses: Record<string, string> = {
  ready: "运行中", stopped: "未启动", starting: "启动中", loading: "加载中", error: "出错了",
};
const levels: Record<string, string> = {INFO: "信息", WARNING: "提醒", ERROR: "错误", CRITICAL: "严重错误"};

export function DiagnosticsTab() {
  const [summary, setSummary] = useState<Diagnostics | null>(null);
  const [entries, setEntries] = useState<LogEntry[]>([]);
  const [source, setSource] = useState("all");
  const [history, setHistory] = useState(false);
  const [errorsOnly, setErrorsOnly] = useState(false);
  const [query, setQuery] = useState("");
  const [listState, setListState] = useState("正在读取…");
  const [feedback, setFeedback] = useState("");
  const [refresh, setRefresh] = useState(0);
  const busy = useRef(false);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    setEntries([]);
    setListState("正在读取…");
    return pollWhileVisible(async signal => {
      try {
        const [info, result] = await Promise.all([
          api.logSources(signal, history), api.logEntries(source, errorsOnly ? "ERROR" : "INFO", query.trim(), signal, history),
        ]);
        if (signal.aborted) return;
        setSummary(info);
        setEntries(result.entries);
        setListState(result.entries.length ? "" : "没有符合条件的日志");
      } catch {
        if (signal.aborted) return;
        setSummary(null);
        setEntries([]);
        setListState("日志暂时读不到，请稍后刷新。");
      }
    }, query ? 180 : 0);
  }, [source, errorsOnly, query, refresh, history]);

  async function act(action: () => Promise<unknown>, done: string, failed: string) {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setFeedback("正在处理…");
    try {
      await action();
      setFeedback(done);
    } catch (err) {
      setFeedback(failed);
      reportClientError("diagnostics", failed, err);
    } finally {
      busy.current = false;
      setPending(false);
    }
  }
  const services = summary?.services;
  const health = [
    ["主服务", services?.backend], ["3D 舞台", services?.stage?.status], ["语音服务", services?.voice],
  ];
  const names = Object.fromEntries((summary?.sources || []).map(s => [s.id, s.name]));
  const included = summary?.sources.filter(s => s.exists !== false).map(s => s.name).join("、");
  return <div class="diagnostics-tab" aria-label="日志与诊断">
    <PerformancePanel />
    <section class="settings-group" aria-label="服务状态">
      <h3 class="section-heading">服务状态</h3>
      <dl class="diagnostic-health">{health.map(([name, status]) =>
        <div key={name}><dt>{name}</dt><dd data-status={status}>{statuses[status || ""] || "待确认"}
          {name === "3D 舞台" && services?.stage.fps != null && " " + services.stage.fps.toFixed(1) + " 帧/秒"}
        </dd></div>)}</dl>
      <div class="diagnostic-actions">
        <button disabled={pending} onClick={() => void act(async () => { await api.restartStage(); setRefresh(n => n + 1); },
          "舞台已重启", "舞台没能启动，请查看舞台日志。")}>重启 3D 舞台</button>
        <button disabled={pending || !isDesktopApp()} title={isDesktopApp() ? undefined : "在桌面窗口中可以打开日志文件夹"}
          onClick={() => void act(async () => { if (!(await openLogsDir()).ok) throw new Error(); },
            "已打开文件夹", "文件夹没能打开")}>打开日志文件夹</button>
        <button disabled={pending || !summary} onClick={() => void act(() => api.exportLogs(history), "排查包已生成", "导出失败，请重试。")}>导出排查包</button>
      </div>
      <label><input type="checkbox" checked={history} disabled={pending} onChange={e => {
        setSummary(null);setHistory(e.currentTarget.checked);
      }}/> 包含当前资料目录中的往次运行日志</label>
      {summary && <p class="panel-note"><TermTip id="diagnostics_bundle" />将包含环境摘要和
        {history ? "往次及本次" : "本次"}运行的最近日志
        {!history && summary.run_started_at && "（从 " + new Date(summary.run_started_at).toLocaleString() + " 起）"}。
        {included ? "当前来源为" + included + "。" : "当前没有日志。"}列表筛选不会缩小导出范围，分享前请检查内容。</p>}
      <p role="status" class="diagnostic-feedback">{feedback}</p>
    </section>
    <section class="settings-group" aria-label="运行日志">
      <h3 class="section-heading">运行日志</h3>
      <div class="diagnostic-filters">
        <label>日志来源<select value={source} onChange={e => setSource(e.currentTarget.value)}>
          <option value="all">全部来源</option>{summary?.sources.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select></label>
        <label>搜索日志<input type="search" maxLength={256} value={query} onInput={e => setQuery(e.currentTarget.value)} /></label>
        <label><input type="checkbox" checked={errorsOnly} onChange={e => setErrorsOnly(e.currentTarget.checked)} />仅看报错</label>
        <button onClick={() => setRefresh(n => n + 1)}>刷新</button>
      </div>
      {listState && <p role="status">{listState}</p>}
      <ol class="diagnostic-entries">{entries.map((entry, i) =>
        <li key={entry.timestamp + "-" + i}>
          <small>{new Date(entry.timestamp).toLocaleString()}　{names[entry.source]}　{levels[entry.level] || entry.level}</small>
          <button disabled={pending} onClick={() => void act(() => navigator.clipboard.writeText(entry.message),
            "已复制这条日志", "复制失败，请选中文字复制。")}>复制</button>
          <pre>{entry.message}</pre>
        </li>)}</ol>
    </section>
  </div>;
}
