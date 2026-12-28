interface PrefetchEntry {
  controller: AbortController;
  promise: Promise<AudioBuffer | null>;
}

export class AudioPrefetch {
  private cache = new Map<string, PrefetchEntry>();
  private context: () => AudioContext;
  private epoch = 0;

  constructor(context: () => AudioContext) {
    this.context = context;
  }

  clear() {
    this.epoch++;
    for (const entry of this.cache.values()) entry.controller.abort();
    this.cache.clear();
  }

  prefetch(url: string): void {
    if (!url || this.cache.has(url)) return;
    const myEpoch = this.epoch;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    // decodeAudioData does not accept an AbortSignal. Release the queue even
    // if a device change leaves the browser's decoder promise unresolved.
    const cancelled = new Promise<null>(resolve => {
      controller.signal.onabort = () => {
        window.clearTimeout(timeout);
        resolve(null);
      };
    });
    const decoded = (async () => {
      try {
        const ctx = this.context();
        const resp = await fetch(url, { signal: controller.signal });
        if (!resp.ok || controller.signal.aborted || myEpoch !== this.epoch) return null;
        const arr = await resp.arrayBuffer();
        if (controller.signal.aborted || myEpoch !== this.epoch) return null;
        const audio = await ctx.decodeAudioData(arr);
        return myEpoch === this.epoch && !controller.signal.aborted ? audio : null;
      } catch {
        return null;
      } finally {
        controller.signal.onabort = null;
        window.clearTimeout(timeout);
      }
    })();
    this.cache.set(url, { controller, promise: Promise.race([decoded, cancelled]) });
  }

  async load(url: string): Promise<AudioBuffer | null> {
    this.prefetch(url);
    const entry = this.cache.get(url);
    if (!entry) return null;
    try {
      return await entry.promise;
    } finally {
      // An interrupted replay can request the same URL again before this
      // fetch settles. Do not delete the new controller.
      if (this.cache.get(url) === entry) this.cache.delete(url);
    }
  }
}
