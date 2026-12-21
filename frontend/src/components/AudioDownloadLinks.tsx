import type { AudioDownloads } from "../hooks/useAudioExport";

export function AudioDownloadLinks({ files }: { files: AudioDownloads }) {
  return (
    <span class="audio-downloads">
      <a href={files.wav_url} download>下载音频</a>
      <a href={files.srt_url} download>下载字幕</a>
    </span>
  );
}
