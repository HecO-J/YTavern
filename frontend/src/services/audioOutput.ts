// Opening another device can block the UI thread. Keep one lazily opened
// output per window. Each player still owns its graph, clocks and volume.
const outputs = new WeakMap<Window, { context: AudioContext; users: number }>();

export function acquireAudioOutput(): AudioContext {
  let output = outputs.get(window);
  if (!output || output.context.state === "closed") {
    const Audio = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    output = { context: new Audio(), users: 0 };
    outputs.set(window, output);
  }
  output.users++;
  return output.context;
}

export function releaseAudioOutput(context: AudioContext): void {
  const output = outputs.get(window);
  if (!output || output.context !== context || --output.users > 0) return;
  outputs.delete(window);
  if (context.state !== "closed") void context.close().catch(() => {});
}
