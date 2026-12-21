import { useEffect, useRef } from "preact/hooks";

/** Uploading adds an image to the library. Only the latest selection may also apply it. */
export function useImageSelection() {
  const revision = useRef(0);
  useEffect(() => () => { revision.current++; }, []);
  return revision;
}
