import {apiSongs, type SongEntry} from "./apiSongs";

export const songFileTypes = ".mp3,.wav,.flac,.ogg,.lrc,.txt";

export async function importSongFiles(
  character: string, files: File[], kind: SongEntry["kind"], current: () => boolean, requireAudio = false,
) {
  // Import audio before sidecars so that matching also works across batches.
  const audio = files.filter(file => /\.(mp3|wav|flac|ogg)$/i.test(file.name));
  const lyrics = files.filter(file => /\.(lrc|txt)$/i.test(file.name));
  const ordered = [...audio, ...lyrics];
  if (!ordered.length || (requireAudio && !audio.length)) {
    return {notice: "", error: "请选择 MP3、WAV、FLAC 或 OGG 音频文件。"};
  }
  let imported = 0, matched = 0, skipped = 0;
  const errors: string[] = [];
  for (let i = 0; i < ordered.length && current(); i += 40) {
    const result = await apiSongs.batchUpload(character, ordered.slice(i, i + 40), kind);
    imported += result.imported.length;
    matched += result.matched_lrc;
    skipped += result.skipped.length;
    errors.push(...result.errors);
  }
  const parts = [];
  if (imported) parts.push(`导入 ${imported} 首`);
  if (matched) parts.push(imported ? `配对歌词 ${matched} 份` : `已更新歌词 ${matched} 份`);
  if (skipped) parts.push(!audio.length
    ? `未匹配到同名曲目 ${skipped} 份（可展开对应歌曲直接点“导入歌词”）`
    : `跳过重复/未匹配 ${skipped} 个`);
  return {notice: parts.join("，"), error: errors.slice(0, 4).join("；")};
}
