import { reportClientError } from "./clientLogReporter";

export function uiError(message: string, error: unknown, module = "frontend"): string {
  reportClientError(module, message, error);
  if (module === "voice" && error instanceof DOMException) {
    if (error.name === "NotAllowedError") return "请在系统设置里允许使用麦克风。";
    if (error.name === "NotFoundError") return "没有找到麦克风，请检查连接。";
  }
  const status = (error as {status?: number} | null)?.status;
  const hint = (error as {detail?: unknown} | null)?.detail;
  if (status === 422 && hint === "这是世界设定文件，请到「世界设定」页导入。") return hint;
  if (status === 409 && hint === "角色档案已在其他页面更新，请先复制草稿，再重新载入档案。") return hint;
  if (status === 409 && hint === "消息版本或内容已变化，请先复制草稿，再重新打开编辑。") return hint;
  if (status === 409) {
    const detail = (error as {detail?: unknown}).detail;
    if (typeof detail === "string" && detail.startsWith("主线仅允许更改最新一轮")) {
      return "主线只能更改最新且尚未整理的一轮。旧回复已锁定，可在试聊中自由切换版本。";
    }
    if (typeof detail === "string" && detail.startsWith("检查点为只读")) {
      return "检查点只供查看，请从这里新建分支后再编辑。";
    }
  }
  if (status === 401 || status === 403) return "请求被拒绝，请检查访问权限或密钥。";
  if (status === 429) return "请求太频繁，请稍后再试。";
  return message;
}
export function openDiagnostics() {
  window.dispatchEvent(new Event("tavern:diagnostics"));
}
