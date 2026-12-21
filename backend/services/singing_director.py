"""Resolve director requests against the character's repertoire and record local performances."""
import json
import re
import time
import uuid
from contextlib import ExitStack
from datetime import datetime
from urllib.parse import quote, urlencode

from backend.services import song_phrases, song_store
from backend.services.singing_intent import (
    SongTurn, intent_label, interpret_request, is_singing_request,
    positive_request, stated_preferences, suitable_for_spontaneous,
)
from backend.storage.repositories.session_repo import require_active_writable_branch, require_writable_branch


DEFAULT_COOLDOWN_MIN = 120

_REPLY_REFUSE = re.compile(
    r"(?:唱不了|不能唱|不会唱|不想唱|先不唱|改天|下次再唱|嗓子.{0,4}(?:哑|疼|不行)|没有这首|歌单里没|找不到这首|不唱了)"
)
_REPLY_INTRO = re.compile(
    r"(?:来咯|来啦|开唱|请听|唱起来了)[！!。~～…\s]*$"
    r"|(?:这就|马上|现在就|我来|我给你|那我|给你)(?:给你)?(?:轻轻|先)?(?:清唱|唱|哼|放起)(?!过|了|的|得)"
    r"|(?:我(?:来)?找找|我找一下|等我找)(?:这首|这支|歌|一下|找|[！!。~～…\s]*$)"
)
_BRACKET_TAG_RE = re.compile(r"^[【\[（(][^】\]）)]{1,24}[】\]）)]\s*|\s*[【\[（(][^】\]）)]{1,24}[】\]）)]$")
_WRAP_PUNCT = "《》「」『』“”\"'!?？！。，,、~～ "


def _clean_song_title(title: str) -> str:
    """Strip common filename artist/tag decorations such as 'Song - Artist' or '【Tag】Song'."""
    text = (title or "").strip()
    if not text:
        return ""
    prev = None
    while text and text != prev:
        prev = text
        text = _BRACKET_TAG_RE.sub("", text).strip()
    for sep in (" - ", " – ", " — ", " —", "- "):
        if sep in text:
            head = text.split(sep, 1)[0].strip()
            if len(head) >= 2:
                text = head
                break
    return text.strip(_WRAP_PUNCT)


def song_match_names(song: dict) -> list[str]:
    """Return canonical + cleaned matchable names for a song (title, cleaned title, aliases)."""
    raw_names = [song.get("title") or "", *(song.get("aliases") or [])]
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_names:
        val = str(raw).strip()
        if not val:
            continue
        for cand in (val, _clean_song_title(val)):
            c = cand.strip()
            key = c.lower()
            if c and key not in seen:
                seen.add(key)
                out.append(c)
    return out


def resolve_song_by_ref(songs: list[dict], ref: str) -> dict | None:
    """Resolve a song reference from a [sing:...] tag by exact id, 1-based index, id prefix, or song name."""
    raw = str(ref or "").strip().strip(_WRAP_PUNCT)
    if not raw or not songs:
        return None
    for song in songs:
        if str(song.get("id") or "") == raw:
            return song
    idx_match = re.fullmatch(r"#?(\d{1,4})", raw)
    if idx_match:
        idx = int(idx_match.group(1))
        if 1 <= idx <= len(songs):
            return songs[idx - 1]
    if len(raw) >= 6 and re.fullmatch(r"[0-9a-fA-F-]+", raw):
        prefix_hits = [s for s in songs if str(s.get("id") or "").lower().startswith(raw.lower())]
        if len(prefix_hits) == 1:
            return prefix_hits[0]
    norm_ref = raw.lower()
    for song in songs:
        if any(name.lower() == norm_ref for name in song_match_names(song)):
            return song
    if len(norm_ref) >= 2:
        contains_hits = [s for s in songs if any(norm_ref in name.lower() for name in song_match_names(s))]
        if len(contains_hits) == 1:
            return contains_hits[0]
    return None


def requests_singing(text: str, song: dict) -> bool:
    return is_singing_request(text or "", song_match_names(song))


def infer_fallback_song_request(
    songs: list[dict],
    user_request: str,
    reply_text: str,
    thought_text: str = "",
    *,
    target_id: str = "",
) -> tuple[str, str] | None:
    """Safely recover an explicit chat song request when the LLM gave an intro line but omitted [sing:...]."""
    user_text = positive_request(user_request or "")
    reply = (reply_text or "").strip()
    if not songs or not user_text:
        return None
    # Acknowledgements and private reasoning are not audible commitments to sing.
    if (not reply or len(reply) > 120 or _REPLY_REFUSE.search(reply)
            or re.search(r"[?？]", reply) or not _REPLY_INTRO.search(reply)):
        return None

    low_user = user_text.lower()
    if target_id:
        matched_songs = [song for song in songs if song["id"] == target_id]
    else:
        matched_songs = [song for song in songs
                         if any(name.lower() in low_user for name in song_match_names(song) if len(name) >= 2)
                         and requests_singing(user_text, song)]
    if len(matched_songs) != 1:
        return None
    target = matched_songs[0]

    mode = "full"
    if "清唱" in user_text or "无伴奏" in user_text:
        mode = "acapella"
    elif "哼" in user_text:
        mode = "hum"
    elif re.search(r"清唱|唱两句|唱一小段", reply):
        mode = "acapella"
    elif target.get("kind") == "hum_clip":
        mode = "hum"
    return str(target["id"]), mode


def resolve_song_cue(songs: list[dict], song_id: str, requested_mode: str, *,
                     turn_source: str, spontaneous_enabled: bool, explicit: bool = True,
                     user_request: str = "", avoid_start: float | None = None):
    song = resolve_song_by_ref(songs, song_id)
    if not song or requested_mode not in ("full", "acapella", "hum") or turn_source == "sing_outro":
        return None
    spontaneous = turn_source != "chat" or not explicit
    if spontaneous and (not spontaneous_enabled or not song.get("allow_spontaneous", True)):
        return None
    mode = requested_mode
    if song["kind"] == "hum_clip":
        mode = "hum"
    elif mode == "hum" or (spontaneous and mode == "full"):
        mode = "acapella"
    vocal = bool(song.get("vocal_audio"))
    if mode == "acapella" and not vocal:
        return None
    track = "vocal" if mode == "acapella" else "full"
    key_track = "vocal" if vocal else "full"
    cid = song["character_id"]
    resolved_id = song["id"]
    start, end = (song_store.pick_song_segment(song, request=user_request, avoid_start=avoid_start)
                  if mode == "acapella" else (0, song["duration_s"]))
    extra = {}
    if mode == "full" and song.get("vocal_audio") and isinstance(song.get("vocal_phrases"), list):
        offset = song.get("vocal_offset_ms", 0) / 1000
        extra["vocal_phrases"] = [[max(0, a-offset), min(end, b-offset)] for a, b in song["vocal_phrases"]
                                  if 0 < b-offset and a-offset < end]
    return {**extra, "song_id": resolved_id, "title": song["title"], "mode": mode,
            "audio_url": f"/api/songs/{quote(resolved_id, safe='')}/audio/{track}?" + urlencode({"character_id": cid}),
            "vocal_clip_key": f"song:{cid}:{resolved_id}:{key_track}", "has_lrc": bool(song.get("lrc_file")),
            "start_s": start, "end_s": end, "spontaneous": spontaneous,
            "gain_db": song.get("vocal_gain_db", 0) if mode == "acapella" else 0}


def add_instrumental_aside(cue, text, request):
    """Leave a margin before and after a single invited comment in an analyzed rest."""
    phrases = cue.get("vocal_phrases")
    if (not text or not phrases or cue.get("spontaneous") or cue["mode"] != "full"
            or intent_label(request, False) != "chat"
            or not re.search(r"边唱边聊|(?:间奏|前奏).{0,6}(?:聊|说)", request)
            or re.search(r"别说|不要|不说|别打扰|别插话|只唱|专心唱", request)):
        return
    end = 0
    for start, finish in phrases:
        if start - end >= 9 and start < cue["end_s"] - 3:
            cue["aside"] = {"text": text, "start_s": end + 2.5, "end_s": start - 1.5}
            return
        end = finish


def spontaneous_available(conn, character_id, cooldown_min, now):
    """Check both local calendar quota and rolling cooldown, across the character's sessions."""
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    limit = now - max(1, cooldown_min) * 60
    count, recent = conn.execute(
        """SELECT COUNT(CASE WHEN issued_at >= ? THEN 1 END), MAX(issued_at)
           FROM song_performances WHERE character_id=? AND spontaneous=1 AND issued_at>=?""",
        (midnight, character_id, min(midnight, limit))).fetchone()
    return count < 2 and (recent is None or recent <= limit)


def _target_lyric(turn, songs):
    # Only scan local synchronized lyrics on an explicit quoted request.
    matches = []
    for song in songs:
        if turn.target_id and song["id"] != turn.target_id:
            continue
        lines = song_store.song_lines(song)
        index = song_phrases.match_lyric(lines, turn.lyric)
        if index is None:
            continue
        if song.get("highlight_manual") and not (
            song["highlight_start_s"] <= lines[index]["time_s"] < song["highlight_end_s"]
        ):
            continue
        matches.append(song["id"])
    if len(matches) == 1:
        turn.target_id = matches[0]
    elif matches:
        turn.reason = "有多首歌含这句，先确认对方想听哪首。"
    else:
        turn.reason = "暂时没找到能确认这句的清唱片段，坦白说明，不要随便换一段。"


def prepare_song_turn(db, songs, prefs, *, character_id, session_id, branch_id, cutoff, history,
                      request, turn_source, continuation=False):
    """Resolve once before prompting. Recheck the character-wide quota in the writer."""
    names = {song["id"]: song_match_names(song) for song in songs}
    turn = SongTurn(request=request)
    with db.connect() as conn:
        last = conn.execute("""SELECT song_id,title,mode,start_s,end_s,outcome,played_s,issued_at
            FROM song_performances WHERE character_id=? AND session_id=? AND branch_id=?
            AND outcome<>'' AND played_s>0 AND (? IS NULL OR seq<?)
            ORDER BY issued_at DESC LIMIT 1""",
            (character_id, session_id, branch_id, cutoff, cutoff)).fetchone()
        turn.previous = dict(last) if last else None
        if turn_source == "chat" and not continuation and request:
            interpret_request(turn, names)
        if not songs or continuation or turn_source not in ("chat", "proactive"):
            return turn
        turn.preferences = stated_preferences(history, names)
        if turn.lyric and not turn.reason:
            _target_lyric(turn, songs)
        if turn.explicit and not turn.reason:
            target = next((song for song in songs if song["id"] == turn.target_id), None)
            if target and turn.mode in ("acapella", "hum") and target["kind"] == "song" and not target.get("vocal_audio"):
                turn.reason = "这首没有可用的清唱音轨，先说明，别直接播放带伴奏版本。"
        elif (not turn.reason and cutoff is None and prefs.get("spontaneous_enabled", True)
              and suitable_for_spontaneous(history, turn_source)
              and any(song.get("allow_spontaneous", True) and (song.get("vocal_audio") or song["kind"] == "hum_clip")
                      and turn.preferences.get(song["id"], True) for song in songs)):
            now = time.time()
            turn.spontaneous = ((not last or last["issued_at"] <= now - 15 * 60)
                                and spontaneous_available(conn, character_id,
                                                          prefs.get("spontaneous_cooldown_min", DEFAULT_COOLDOWN_MIN), now))
    return turn


def resolve_turn_cue(turn, songs, song_req, reply, thought, source):
    """Do not let a stray, stale, or mismatched model tag override the listener."""
    if not turn or not turn.allowed or _REPLY_REFUSE.search(reply):
        return None
    if not song_req and turn.explicit:
        song_req = infer_fallback_song_request(songs, turn.request, reply, target_id=turn.target_id)
    if not song_req:
        return None
    ref, mode = song_req
    song = resolve_song_by_ref(songs, turn.target_id or ref)
    if not song or (not turn.target_id and not turn.preferences.get(song["id"], True)):
        return None
    previous = turn.previous
    same = previous and previous["song_id"] == song["id"] and previous["mode"] == "acapella"
    repeat = re.search(r"再[来唱听]一遍|刚才那|还是那|同一段|上次那", turn.request)
    cue = resolve_song_cue([song], song["id"], turn.mode or mode, turn_source=source,
                           spontaneous_enabled=turn.spontaneous, explicit=turn.explicit,
                           user_request=turn.request if turn.explicit else "两句",
                           avoid_start=previous["start_s"] if same and not repeat else None)
    if cue and same and repeat and not song.get("highlight_manual") and cue["mode"] == "acapella":
        start, end = previous["start_s"], previous["end_s"]
        if start is not None and end is not None and 0 <= start < end <= song["duration_s"]:
            cue.update(start_s=start, end_s=end)
    return cue


def unavailable_song_notice(turn, reply, tagged):
    if not turn or _REPLY_REFUSE.search(reply):
        return ""
    promise = re.search(r"(?:这就|马上|现在就|我来|我给你)(?:给你)?(?:清唱|唱|哼|放)|等我找(?:找|一下)|马上开唱", reply)
    if not promise and not (tagged and turn.explicit):
        return ""
    if turn.spontaneous:
        return "本次没有开始演唱，想听时可以直接点歌。"
    return "没有匹配的歌曲或片段，本次没有开始演唱。"


def songbook_prompt(songs, prefs, turn=None):
    turn = turn or SongTurn()
    if not songs:
        return "当前歌单为空，坦白说暂时没法唱，不要承诺播放或输出演唱标签。" if turn.explicit else ""
    index = [{"no": idx, "曲名": s["title"], "别名": s.get("aliases", []),
              "模式": (["hum"] if s["kind"] == "hum_clip" else ["full", "acapella"] if s.get("vocal_audio") else ["full"]),
              "允许自发": s.get("allow_spontaneous", True),
              **({"对方明确说过": "喜欢" if turn.preferences[s["id"]] else "不想听，未点名时避开"}
                 if s["id"] in turn.preferences else {})} for idx, s in enumerate(songs, 1)]
    guide = ["【本地歌单】别主动发起猜歌、接唱或合唱。别编造共同经历、对方的品味或听众反应。"]
    if not turn.allowed:
        guide.append(turn.reason or "这轮不演唱，照常聊。")
        guide.append("不要说马上唱、等我找找等让人等待的话，也不要输出演唱标签。")
    else:
        guide.append("只有对方要求演唱或点歌才可以选正式唱 full。清唱用 acapella，哼唱用 hum。"
                     "找不到指定歌、版本或歌词片段就直说，先确认，不替换、不承诺、不输出演唱标签。"
                     "演唱时顺着上句情绪简短接话，别固定报幕、别反复说找歌或朗读动作。"
                     "在正文最后写一个 [sing:编号|mode:模式]，编号取下方 no。")
        if turn.spontaneous:
            guide.append("只有非常合拍才可顺口哼一小段或轻唱两句，限允许自发的曲目，不用收尾。")
        else:
            if turn.target_id:
                no = next(i for i, song in enumerate(songs, 1) if song["id"] == turn.target_id)
                guide.append(f"本轮点的是编号 {no}。")
            if turn.mode:
                guide.append(f"对方指定模式 {turn.mode}。")
            if (intent_label(turn.request, False) == "chat" and re.search(r"边唱边聊|间奏|前奏", turn.request)
                    and any(s.get("vocal_phrases") for s in songs)):
                guide.append("正式唱通常保持安静。仅当对方想边唱边聊或邀请你在间奏说话时，"
                             "可用 [sing:编号|mode:full|aside:一句简短回应]，限18字。不要描述动作。")
            if intent_label(turn.request, False) == "chat" and turn.mode not in ("full", "hum"):
                guide.append("只有清唱后确实需要接话时，可写 [sing:编号|mode:acapella|after:收尾短句]。"
                             "收尾沿用聊天情绪，轻声口语一句，不加标签、不追问。哼唱、睡前或对方想安静时省略 after。")
    return "\n".join([*guide, json.dumps(index, ensure_ascii=False, separators=(",", ":"))])


def issue_song_cue(rt, cue, *, character_id, session_id, branch_id, playback_client, turn_id=None, epoch=None,
                   intro_seg_indices=(), spontaneous=False, cooldown_min=DEFAULT_COOLDOWN_MIN,
                   request_text="", after_line=""):
    cue_id = uuid.uuid4().hex
    label = intent_label(request_text, spontaneous)
    if label != "chat" or cue["mode"] != "acapella" or re.search(r"[?？]|好听吗|还要听吗|想听什么", after_line):
        after_line = ""
    with ExitStack() as release, rt.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        require_active_writable_branch(conn, session_id, branch_id)
        now = time.time()
        if spontaneous and not spontaneous_available(conn, character_id, cooldown_min, now):
            return None
        if turn_id is None:
            if rt.guard.is_generating(session_id):
                return None
            turn_id, epoch, _ = rt.guard.next_turn(session_id)
            release.callback(rt.guard.release_turn, turn_id)
        conn.execute("""INSERT INTO song_performances
            (id, runtime_id, character_id, session_id, branch_id, playback_client, turn_id, epoch,
             song_id, title, mode, spontaneous, issued_at, start_s, end_s, request_text, after_line, seq)
            SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,COALESCE(MAX(seq), -1) FROM messages WHERE branch_id=?""",
                     (cue_id, rt.song_runtime_id, character_id, session_id, branch_id, playback_client, turn_id, epoch,
                      cue["song_id"], cue["title"], cue["mode"], int(spontaneous), now,
                      cue["start_s"], cue["end_s"], label, after_line, branch_id))
    return dict(cue, cue_id=cue_id, character_id=character_id, session_id=session_id, branch_id=branch_id,
                playback_client=playback_client, turn_id=turn_id, intro_seg_indices=list(intro_seg_indices),
                spontaneous=spontaneous)


def acknowledge_song(db, runtime_id, *, cue_id, character_id, session_id, branch_id,
                     playback_client, song_id, mode, outcome, played_s):
    """Record the first scoped acknowledgement. A repeat has no outro to dispatch."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT turn_id, epoch, title, outcome, spontaneous, request_text, after_line,
                              start_s, end_s FROM song_performances
            WHERE id=? AND runtime_id=? AND character_id=? AND session_id=? AND branch_id=?
            AND playback_client=? AND song_id=? AND mode=?""",
                           (cue_id, runtime_id, character_id, session_id, branch_id,
                            playback_client, song_id, mode)).fetchone()
        if row is None:
            raise LookupError("没有找到本次演唱")
        if row["outcome"]:
            return None
        require_writable_branch(conn, session_id, branch_id)
        conn.execute("UPDATE song_performances SET outcome=?, played_s=? WHERE id=?",
                     (outcome, played_s, cue_id))
        return dict(row)


def latest_song_note(row):
    if not row:
        return ""
    state = {"completed": "自然结束", "stopped": "手动停止", "barge_in": "被用户说话打断"}[row["outcome"]]
    mode = {"full": "正式唱", "acapella": "清唱", "hum": "哼唱"}[row["mode"]]
    return f"上一次{mode}《{row['title']}》已{state}，播放了约 {int(row['played_s'])} 秒。仅作背景，别把中断当成不喜欢。"
