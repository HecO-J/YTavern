import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";

export function useDebouncedCallback<Args extends unknown[]>(fn: (...args: Args) => void, delayMs = 280) {
  const pending = useRef<(() => void) | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const cancel = useCallback(() => {
    window.clearTimeout(timer.current);
    pending.current = null;
  }, []);
  const flush = useCallback(() => {
    const run = pending.current;
    cancel();
    run?.();
  }, [cancel]);
  useLayoutEffect(() => flush, [flush]);

  return Object.assign((...args: Args) => {
    window.clearTimeout(timer.current);
    // The callback belongs to the edit, including the character that was active then.
    pending.current = () => fn(...args);
    timer.current = window.setTimeout(flush, delayMs);
  }, {cancel, flush});
}

/** Keep local edits visible until their PATCH completes. Leaving the tab flushes its pending fields. */
export function useDebouncedSettings<T extends object>(
  saved: T,
  save: (patch: Partial<T>) => Promise<void>,
  delayMs: number,
) {
  const [draft, setDraft] = useState<Partial<T>>({});
  const pending = useRef<Partial<T>>({});
  const revision = useRef(0);
  const mounted = useRef(true);

  const submit = useDebouncedCallback(() => {
    const patch = pending.current;
    pending.current = {};
    const sent = revision.current;
    const finished = () => {
      if (mounted.current && sent === revision.current) setDraft({});
    };
    void save(patch).then(finished, finished);
  }, delayMs);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const update = (patch: Partial<T>, immediate = false) => {
    revision.current++;
    setDraft(previous => ({...previous, ...patch}));
    pending.current = {...pending.current, ...patch};
    submit();
    if (immediate) submit.flush();
  };
  return [{...saved, ...draft}, update, submit.flush] as const;
}
