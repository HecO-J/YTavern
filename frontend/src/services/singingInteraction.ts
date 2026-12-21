import type {LrcLine, SongCuePayload} from "./apiSongs";

/** A local remark must match the *whole* utterance. A request after “好听，但是…” is a real turn. */
export function classifySongRemark(text: string) {
  if (text.length > 56) return null;
  const raw = text.normalize("NFKC").trim().toLowerCase();
  if (/^(?:👏|👍|❤️?|💕|🥰|😍|🎉|✨|[\s!！])+$/u.test(raw) && /\p{Extended_Pictographic}/u.test(raw)) return "praise";
  const msg = raw.replace(/[\p{P}\p{Z}\s]/gu, "").replace(/^(?:请你?|麻烦你|先)/u, "")
    .replace(/(?:呀|吧|啊|啦|哦|嘛|哈|呗|呢|好吗|可以吗)$/u, "");
  if (/^(?:停|停止(?:演唱|唱歌|播放)?|停下(?:来)?|别唱了?|不用唱了|不要唱了|不听了|关掉音乐|取消(?:演唱|点歌)?|够了|stop)$/u.test(msg)) return "stop";
  if (/^(?:暂停(?:一下|播放|演唱)?|等一下|等会儿?|先等等|等等|停一停|停一下|pause)$/u.test(msg)) return "pause";
  if (/^(?:别停|不要停|接着唱|继续(?:唱歌?|播放|演唱)?|恢复(?:播放|演唱)?|往下唱|resume|play)$/u.test(msg)) return "resume";
  const volume = /^(?:请|把)?(?:再|稍微)?(?:声音|歌声|音量|唱得|唱的|唱)?(?:再|稍微)?(?:调)?(大声|小声|响|大|小|轻)(?:一?点儿?|些)声?$/u.exec(msg);
  if (volume) return ["小声", "小", "轻"].includes(volume[1]) ? "softer" : "louder";
  if (/^(?:(?:把)?(?:音量|声音)?调(?:大|高)|louder)$/u.test(msg)) return "louder";
  if (/^(?:(?:把)?(?:音量|声音)?调(?:小|低)|softer|quieter)$/u.test(msg)) return "softer";
  if (/^(?:(?:上|刚才那|前面那)一?句(?:再唱(?:一遍|一次)?|再来一遍|重唱|重来)?|(?:重唱|再唱|再来|回放|重复|倒回|回到)(?:上|刚才那)一?句|这句再来一遍|再唱一遍上一句)$/u.test(msg)) return "replay";
  if (/^(?:哇|哇塞|嗯嗯|嘿嘿|哈哈+|好耶|好棒|完美|真棒|加油|鼓掌|喜欢|爱了|好听|nice|bravo|wow|(?:你)?(?:唱得|唱的|声音|歌声)?(?:真|可|真是|太|超|超级|好|真的|特别|很|也太)?(?:好听|动听|好棒|好美|厉害|好|棒|温柔|喜欢)了?){1,3}(?:继续唱|别停)?$/u.test(msg)) return "praise";
  return null;
}

// This is a target gap since the last *audible* syllable, including time
// already spent waiting for the model to finish the turn.
export function songPreparationMs(cue: SongCuePayload, random = Math.random()) {
  const [min, spread] = cue.mode === "hum" ? [200, 300] :
    cue.mode === "acapella" ? (cue.spontaneous ? [300, 320] : [500, 600]) : [1200, 1000];
  const ms = min + Math.round(spread * random);
  return cue.intro_seg_indices.length ? ms : Math.min(ms, 550);
}

export function previousLyricStart(lines: LrcLine[], time: number, start: number) {
  // Prefer the previous complete line. A short pre-roll preserves consonants.
  let current: number | undefined, previous: number | undefined;
  for (const line of lines) {
    if (line.time_s > time) break;
    if (line.is_meta || !line.text.trim() || line.time_s < start || line.time_s === current) continue;
    previous = current;
    current = line.time_s;
  }
  const target = previous ?? current;
  return Math.max(start, target === undefined ? time - 5 : target - .12);
}
