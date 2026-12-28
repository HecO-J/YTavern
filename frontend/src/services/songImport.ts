import {useRef, useState} from "preact/hooks";
import {captureCharacterContext} from "../state/appStore";
import {apiSongs, type SongEntry} from "./apiSongs";
import {refreshSongbook} from "./singingControls";

export const songFileTypes = ".mp3,.wav,.flac,.ogg,.lrc,.txt";
export interface ImportProgress {
  processed: number;
  total: number;
  succeeded: number;
  failed: File[];
  notice: string;
  error: string;
}

export async function importSongFiles(
  character: string, files: File[], kind: SongEntry["kind"], current: () => boolean, requireAudio = false,
  progress?: (report: ImportProgress) => void, overwriteLrc?: boolean,
): Promise<ImportProgress> {
  const audio = files.filter(file => /\.(mp3|wav|flac|ogg)$/i.test(file.name));
  const lyrics = files.filter(file => /\.(lrc|txt)$/i.test(file.name));
  const ordered = [...audio, ...lyrics];
  const total = ordered.length;
  if (!total || (requireAudio && !audio.length)) {
    return {processed: 0, total, succeeded: 0, failed: [], notice: "", error: "请选择 MP3、WAV、FLAC 或 OGG 音频文件。"};
  }
  let imported = 0, matched = 0, skipped = 0, processed = 0;
  const errors: string[] = [];
  const failed: File[] = [];
  const missing = new Set<string>();
  function fail(file: File) {
    failed.push(file);
    if (/\.(mp3|wav|flac|ogg)$/i.test(file.name)) missing.add(stem(file.name));
  }
  // Even a lyrics-only retry of a mixed import must preserve its overwrite policy.
  const overwrite = overwriteLrc ?? audio.length === 0;
  function report() {
    const parts = [];
    if (imported) parts.push(`导入 ${imported} 首`);
    if (matched) parts.push(imported ? `配对歌词 ${matched} 份` : `已更新歌词 ${matched} 份`);
    if (skipped) parts.push(!audio.length
      ? `未匹配到同名曲目 ${skipped} 份（可展开对应歌曲直接点“导入歌词”）`
      : `跳过重复/未匹配 ${skipped} 个`);
    return {processed, total, succeeded: imported + matched, failed: [...failed],
      notice: parts.join("，"), error: errors.slice(0, 4).join("；")};
  }
  progress?.(report());
  for (let i = 0; i < total && current();) {
    const start = i;
    // Failures identify a file by basename only, even for folder uploads.
    const names = new Set<string>();
    // Leave room for multipart headers under the server's 2 GiB request limit.
    let bytes = 0;
    while (i < total && i - start < 40) {
      const name = ordered[i].name.toLowerCase();
      if (names.has(name)) break;
      if (i > start && bytes + ordered[i].size > 2047 * 1024 * 1024) break;
      names.add(name);
      bytes += ordered[i++].size;
    }
    const batch = ordered.slice(start, i);
    try {
      const result = await apiSongs.batchUpload(character, batch, kind, overwrite);
      imported += result.imported.length;
      matched += result.matched_lrc;
      skipped += result.skipped.length;
      errors.push(...result.errors);
      // The server reports individual failures as "filename: reason".
      const remaining = [...batch];
      for (const message of result.errors) {
        const index = remaining.findIndex(file => message.startsWith(file.name + ":") || message.startsWith(file.name + "："));
        if (index >= 0) fail(remaining.splice(index, 1)[0]);
      }
      // A sidecar skipped because its audio failed needs the same retry.
      for (const file of remaining) {
        if (result.skipped.includes(file.name) && /\.(lrc|txt)$/i.test(file.name) && missing.has(stem(file.name))) {
          failed.push(file);
          skipped--;
        }
      }
    } catch (e) {
      batch.forEach(fail);
      errors.push(e instanceof Error ? e.message : "导入失败，请检查文件后重试。");
    }
    processed = i;
    if (current()) progress?.(report());
  }
  return report();
}

function stem(name: string) { return name.replace(/\.[^.]+$/, "").toLowerCase(); }

export function useSongImport(character: string, requireAudio = false) {
  const [report, setReport] = useState<ImportProgress>();
  const [importing, setImporting] = useState(false);
  const attempt = useRef<{kind: SongEntry["kind"]; overwrite: boolean}>();
  async function upload(files: File[], kind: SongEntry["kind"], retry = false) {
    if (!character || !files.length || importing) return;
    const current = captureCharacterContext();
    if (!current()) return;
    const overwrite = retry ? attempt.current?.overwrite : !files.some(file => /\.(mp3|wav|flac|ogg)$/i.test(file.name));
    attempt.current = {kind, overwrite: !!overwrite};
    setImporting(true);
    try {
      const result = await importSongFiles(character, files, kind, current, requireAudio && !retry, setReport, overwrite);
      if (current()) setReport(result);
    } finally {
      if (current()) {
        setImporting(false);
        await refreshSongbook();
      }
    }
  }
  return {upload, importing, report, retry: () => {
    if (report && attempt.current) void upload(report.failed, attempt.current.kind, true);
  }};
}
