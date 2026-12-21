const localTime = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

export function lastActivity(stamp: string) {
  const date = new Date(stamp);
  return Number.isNaN(date.getTime()) ? stamp : localTime.format(date);
}
