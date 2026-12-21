# -*- coding: utf-8 -*-
"""双轨导演标签白名单流式解析器与 TTS 安全切句器（先结算前句再切情绪、绑定句间停顿、防……劈裂与微句吞字）。"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from io import StringIO
from typing import Any, Dict, List, Optional, Tuple

from backend.avatar.base import DEFAULT_EMOTION_TO_AVATAR_MAP, PERFORMANCE_INTENTS
from backend.prompt.regex_pipeline import apply_regex_rules
from backend.voice.zh_text_norm import (
    PARALINGUISTIC_TAG_RE,
    normalize_zh_spoken_text,
    strip_paralinguistic_tags,
)

TAG_KEYS = frozenset(("emo", "spd", "pause", "sfx", "expr", "smooth", "intent", "style", "sing", "mode"))
# Some providers write the right emotion ID with a different label. Accept only
# complete built-in IDs. Never treat arbitrary [sound:...] text as an SFX request.
_EMOTION_ALIASES = {f"[{label}:{mood}]": mood for label in ("sound", "say")
                    for mood in DEFAULT_EMOTION_TO_AVATAR_MAP}
_EMOTION_ALIAS_RE = re.compile("|".join(map(re.escape, _EMOTION_ALIASES)))
_EMOTION_ALIAS_PREFIXES = frozenset(tag[:n] for tag in _EMOTION_ALIASES for n in range(1, len(tag)))
INLINE_PARALINGUISTIC_BRACKETS = frozenset(("laughter", "sigh", "breath", "quick_breath"))
_INLINE_BRACKET_EXACT_RE = re.compile(r"^\[(laughter|sigh|breath|quick_breath)\]$", re.I)
_STRONG_TAG_START_RE = re.compile(r"</?strong>", re.I)
_STRONG_TAG_TOKENS = ("<strong>", "</strong>")
SONG_HEAD = re.compile(r"^\[[ \t]*sing[ \t]*[:：]", re.I)
SONG_TAG = re.compile(
    r"^\[\s*sing\s*[:：]\s*([^|\[\]｜]{1,80}?)\s*(?:[|｜]\s*(?:mode\s*[:：]\s*)?(full|acapella|hum))?"
    r"(?:[|｜]\s*(after|aside)\s*[:：]\s*([^|\[\]｜<>\r\n]{1,64}))?\s*\]$",
    re.I,
)
SONG_MARKUP = re.compile(r"\[[ \t]*sing[ \t]*[:：][^\]]*(?:\]|$)", re.I)
TAG_HEAD_RE = re.compile(r"^\[[ \t]*([a-zA-Z]+)[ \t]*([:：]|$)")
KV_MULTI_TAG_RE = re.compile(r"^\[[ \t]*([a-zA-Z]+[ \t]*[:：][^\]|｜]*(?:[|｜][ \t]*[a-zA-Z]+[ \t]*[:：][^\]|｜]*)*)\]$")
_NEXT_MARKUP = re.compile(r"[\[<]")
_SKIP_SPACES = re.compile(" *")
_PENDING_TAG_LIMIT = 1024

STAGE_ACTION_INLINE_RE = re.compile(r"(\*[^*\n]{1,40}\*|（[^（）\n]{1,40}）)")
THOUGHT_LEAK_RE = re.compile(r"<(?:thought|think)>[\s\S]*?</(?:thought|think)>", re.IGNORECASE)
SENTENCE_END_CHARS = set("。！？!?；;\n…~～")
TRAILING_CLOSERS = set("”’」』）)】…~～")
_CLAUSE_BOUNDARY = re.compile("[" + re.escape("".join(sorted(SENTENCE_END_CHARS)) + "，,") + "]")
_AFTER_END = re.compile("[" + re.escape("".join(sorted(TRAILING_CLOSERS | SENTENCE_END_CHARS)) + " \t") + "]+")
SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

DEFAULT_HOTWORD_RULES: List[Tuple[re.Pattern[str], str]] = []


def has_speakable_chars(text: str) -> bool:
    return bool(SPEAKABLE_RE.search(text or ""))


def _possible_director_tag(buffer: str) -> bool:
    """Decide whether a leading bracket still needs another provider chunk to identify its tag."""
    if buffer.startswith("[s") and (buffer in _EMOTION_ALIAS_PREFIXES or _EMOTION_ALIAS_RE.match(buffer)):
        return True
    low = buffer.lower()
    if any(f"[{name}]".startswith(low) or low.startswith(f"[{name}]") for name in INLINE_PARALINGUISTIC_BRACKETS):
        return True
    head = TAG_HEAD_RE.match(buffer)
    if head is None:
        return not buffer[1:].strip(" \t")
    key, colon = head.groups()
    key = key.lower()
    return key in TAG_KEYS if colon else any(known.startswith(key) for known in TAG_KEYS)


def _possible_strong_prefix(buffer: str) -> bool:
    low = buffer.lower()
    return any(tok.startswith(low) for tok in _STRONG_TAG_TOKENS)


def _shield_paralinguistic(text: str) -> Tuple[str, List[str]]:
    saved: List[str] = []

    def _repl(m: re.Match[str]) -> str:
        idx = len(saved)
        saved.append(m.group(0).lower())
        return chr(0xE200 + idx)

    return PARALINGUISTIC_TAG_RE.sub(_repl, text), saved


def _restore_paralinguistic(text: str, saved: List[str]) -> str:
    for idx, tok in enumerate(saved):
        text = text.replace(chr(0xE200 + idx), tok)
    return text


def clean_for_tts(
    text: str,
    strip_stage_actions: bool = True,
    hotwords: List[Tuple[re.Pattern[str], str]] | None = None,
    *,
    preserve_paralinguistic: bool = False,
) -> str:
    """将展示文本转为纯净发音文本（剔除漏网思考标签、舞台动作、导演标记与不可发音颜文字）。"""
    out = THOUGHT_LEAK_RE.sub(" ", text or "")
    out = SONG_MARKUP.sub("", out)
    out = _EMOTION_ALIAS_RE.sub(" ", out)
    out = re.sub(r"</?(?:thought|think)>", " ", out, flags=re.IGNORECASE)
    saved_tags: List[str] = []
    if preserve_paralinguistic:
        out, saved_tags = _shield_paralinguistic(out)
    else:
        out = strip_paralinguistic_tags(out, unwrap_strong=True)
    if strip_stage_actions:
        out = STAGE_ACTION_INLINE_RE.sub(" ", out)
    out = re.sub(r"\[[ \t]*(?:emo|spd|pause|sfx|expr|smooth|intent|style)[ \t]*[:：][^\]]{0,1024}\]",
                 " ", out, flags=re.I)
    out = re.sub(r"[`*_#>]", "", out)
    out = re.sub(r"\([^()\u4e00-\u9fffA-Za-z0-9]{1,20}\)", " ", out)
    out = re.sub(r"\s+", " ", out).strip()
    for pat, repl in (hotwords if hotwords is not None else DEFAULT_HOTWORD_RULES):
        out = pat.sub(repl, out)
    if saved_tags:
        out = _restore_paralinguistic(out, saved_tags)
    return out.strip()


def prepare_spoken_text(
    text: str,
    preset_rules: list[dict[str, Any]],
    *,
    strip_stage_actions: bool,
    hotwords: list[tuple[re.Pattern[str], str]],
    preserve_paralinguistic: bool = False,
    normalize_zh_numbers: bool = False,
) -> str:
    """Pronounce pack-specific names before applying the preset's TTS substitutions."""
    spoken = clean_for_tts(
        text,
        strip_stage_actions,
        hotwords,
        preserve_paralinguistic=preserve_paralinguistic,
    )
    if preset_rules:
        if preserve_paralinguistic:
            shielded, saved = _shield_paralinguistic(spoken)
            shielded = apply_regex_rules(shielded, preset_rules, "tts")
            spoken = _restore_paralinguistic(shielded, saved)
        else:
            spoken = apply_regex_rules(spoken, preset_rules, "tts")
        spoken = clean_for_tts(
            spoken,
            strip_stage_actions,
            [],
            preserve_paralinguistic=preserve_paralinguistic,
        )
    if normalize_zh_numbers:
        spoken = normalize_zh_spoken_text(spoken)
    return spoken


@dataclass
class DirectorSegment:
    seg_idx: int
    display_text: str
    tts_text: str
    emotion: str = "default_warm"
    speed: float = 1.0
    pause_after_ms: int = 300
    sfx: str = ""
    expr: str = ""
    transition_smoothing: Optional[float] = None
    intent: str = ""
    explicit_pause: bool = False
    style: str = ""
    explicit_speed: bool = False


def _sanitize_style_tag(raw: str) -> str:
    cleaned = re.sub(r"[<>|\[\]{}()\"'`\r\n\t]+", " ", raw or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ，。！？!?、:：;；")
    if len(cleaned) < 2:
        return ""
    return cleaned[:20].strip()


class DirectorStreamParser:
    """
    流式导演标签解析状态机：
    1. 句末等待下一非符号字符或导演标签才落盘，天然吞并 `……` 与后引号 `”` 且让句间 `[pause:ms]` 准确挂到上一句末尾；
    2. 遇到新 `[emo:...]` 或 `[sfx:...]` 前，先用旧情绪强制结算已积攒句段，杜绝后句情绪覆盖前句；
    3. 严禁在顿号 `、` 切断，逗号软切设为 max_clause_chars (46) 以适应 CosyVoice 3 完整气口韵律，同情绪微句并流至 min_clause_chars (10)。
    """

    def __init__(
        self,
        strip_stage_actions: bool = True,
        min_clause_chars: int = 10,
        max_clause_chars: int = 46,
        first_clause_max_chars: Optional[int] = None,
        allow_paralinguistic: bool = False,
    ) -> None:
        self.strip_stage_actions = strip_stage_actions
        self.min_clause_chars = min_clause_chars
        self.max_clause_chars = max_clause_chars
        self.first_clause_max_chars = first_clause_max_chars
        self.allow_paralinguistic = bool(allow_paralinguistic)

        self._raw_buf = ""
        self._skip_song_tail = False
        self._strip_tag_spaces = False
        self._cur_display = StringIO()
        self._cur_tts_raw = StringIO()
        self._in_strong = False
        self._explicit_pause = False
        self._explicit_speed = False
        self._cur_meta: Dict[str, str] = {
            "emo": "default_warm",
            "spd": "1.0",
            "pause": "300",
            "sfx": "",
            "expr": "",
            "smooth": "",
            "style": "",
        }
        self._seg_seq = 0
        self.song_request: Optional[Tuple[str, str]] = None
        self.song_after = ""
        self.song_aside = ""
        self.unparsed_song_tags: List[str] = []
        self._pending_intent = ""
        self._intent_performed = False
        self._eos_pending = False
        self._last_emitted_seg: Optional[DirectorSegment] = None

    def _settle_eos_if_ready(self, ready: List[DirectorSegment]) -> None:
        if not self._eos_pending:
            return
        tts_cand = clean_for_tts(self._cur_display.getvalue(), strip_stage_actions=self.strip_stage_actions)
        if len(tts_cand) >= self.min_clause_chars:
            seg = self._emit_segment(force=True)
            if seg is not None:
                ready.append(seg)
        self._eos_pending = False

    def feed(self, text: str) -> Tuple[str, List[DirectorSegment]]:
        """返回：(本增量应推送给 UI 展示的清洗文本, 新就绪可入 TTS 队列的句子列表)。"""
        data, self._raw_buf = self._raw_buf + text, ""
        ui_emit_parts: List[str] = []
        ready_segments: List[DirectorSegment] = []

        def plain(chunk: str) -> None:
            ui_emit_parts.append(chunk)
            ready_segments.extend(self._push_plain_text(chunk))

        # Keep a cursor in the input. Copy only a possible unfinished tag
        # across reads, never the entire suffix after every bracket.
        pos = 0
        if self._skip_song_tail:
            end = data.find("]")
            if end < 0:
                return "", []
            self._skip_song_tail = False
            pos = end + 1

        while pos < len(data):
            if self._strip_tag_spaces:
                pos = _SKIP_SPACES.match(data, pos).end()
                if pos == len(data):
                    break
                self._strip_tag_spaces = False

            marker = _NEXT_MARKUP.search(data, pos)
            if marker is None:
                plain(data[pos:])
                break
            if marker.start() != pos:
                plain(data[pos:marker.start()])
                pos = marker.start()

            if data[pos] == "<":
                strong = _STRONG_TAG_START_RE.match(data, pos)
                if strong:
                    token = strong.group().lower()
                    pos = strong.end()
                    if token == "<strong>":
                        self._settle_eos_if_ready(ready_segments)
                    self._in_strong = token == "<strong>"
                    if self.allow_paralinguistic:
                        self._cur_tts_raw.write(token)
                elif len(data) - pos < len("</strong>") and _possible_strong_prefix(data[pos:]):
                    self._raw_buf = data[pos:]
                    break
                else:
                    plain("<")
                    pos += 1
                continue

            # A literal [ in a table, quote or link must never delay the rest.
            prefix = data[pos:pos + 96]
            if not _possible_director_tag(prefix):
                plain("[")
                pos += 1
                continue

            end = data.find("]", pos + 1)
            if end < 0:
                if len(data) - pos <= _PENDING_TAG_LIMIT:
                    self._raw_buf = data[pos:]
                elif SONG_HEAD.match(prefix):
                    # A song reference is at most 80 characters. Discard the
                    # malformed cue through its closer without buffering it.
                    self._skip_song_tail = True
                    self.unparsed_song_tags.append("[sing:…]")
                else:
                    plain(data[pos:])
                break

            candidate = data[pos:end + 1]
            pos = end + 1
            inline = _INLINE_BRACKET_EXACT_RE.fullmatch(candidate)
            if inline:
                self._settle_eos_if_ready(ready_segments)
                if self.allow_paralinguistic:
                    self._cur_tts_raw.write(candidate.lower())
                continue
            if SONG_HEAD.match(candidate):
                tag = SONG_TAG.fullmatch(candidate) if len(candidate) <= _PENDING_TAG_LIMIT else None
                if tag and tag[1].strip():
                    if self.song_request is None:
                        self.song_request = (tag[1].strip(), (tag[2] or "full").lower())
                        field, text = (tag[3] or "").lower(), (tag[4] or "").strip()
                        if field == "after":
                            self.song_after = text
                        elif field == "aside" and len(text) <= 18:
                            self.song_aside = text
                else:
                    self.unparsed_song_tags.append(candidate[:_PENDING_TAG_LIMIT])
                continue

            parsed = self._parse_tag_dict(candidate)
            if parsed is None:
                plain(candidate)
                continue
            if "sing" in parsed:
                s_ref = parsed.pop("sing").strip()
                s_mode = parsed.pop("mode", "full").strip().lower()
                if s_ref and s_mode in ("full", "acapella", "hum"):
                    if self.song_request is None:
                        self.song_request = (s_ref, s_mode)
                else:
                    self.unparsed_song_tags.append(candidate)
            self._strip_tag_spaces = True
            if parsed:
                self._apply_tag_with_settlement(parsed, ready_segments)

        return "".join(ui_emit_parts), ready_segments

    def flush(self) -> Tuple[str, List[DirectorSegment]]:
        ui_parts: List[str] = []
        ready: List[DirectorSegment] = []
        if self._raw_buf:
            is_partial_tag = (
                (self._raw_buf.startswith("[") and bool(self._raw_buf[1:].strip()) and _possible_director_tag(self._raw_buf))
                or (self._raw_buf.startswith("<") and _possible_strong_prefix(self._raw_buf))
            )
            if not is_partial_tag:
                ui_parts.append(self._raw_buf)
                ready.extend(self._push_plain_text(self._raw_buf))
        self._raw_buf = ""
        self._skip_song_tail = self._strip_tag_spaces = False
        last = self._emit_segment(force=True)
        if last is not None:
            ready.append(last)
        return "".join(ui_parts), ready

    def _parse_tag_dict(self, token: str) -> Optional[Dict[str, str]]:
        if token in _EMOTION_ALIASES:
            return {"emo": _EMOTION_ALIASES[token]}
        m = KV_MULTI_TAG_RE.match(token)
        if not m:
            return None
        parsed: Dict[str, str] = {}
        for it in re.split("[|｜]", m.group(1)):
            k, v = re.split("[:：]", it, maxsplit=1)
            k = k.strip().lower()
            if k not in TAG_KEYS or (not v.strip() and k != "intent"):
                return None
            parsed[k] = v.strip()
        return parsed or None

    def _apply_tag_with_settlement(self, parsed: Dict[str, str], ready: List[DirectorSegment]) -> None:
        has_buf_text = has_speakable_chars(self._cur_display.getvalue())
        changes_voice = any(k in parsed for k in ("emo", "sfx", "spd", "smooth", "style"))

        if "pause" in parsed:
            try:
                p_ms = max(0, min(2000, int(parsed["pause"])))
                if has_buf_text:
                    # 句间 [pause:ms] 优先绑定到刚说完的前句尾部
                    self._cur_meta["pause"] = str(p_ms)
                    self._explicit_pause = True
                    if self._eos_pending or changes_voice:
                        seg = self._emit_segment(force=True)
                        if seg is not None:
                            ready.append(seg)
                        has_buf_text = False
                elif self._last_emitted_seg is not None and "emo" not in parsed:
                    self._last_emitted_seg.pause_after_ms = p_ms
                    self._last_emitted_seg.explicit_pause = True
                else:
                    self._cur_meta["pause"] = str(p_ms)
                    self._explicit_pause = True
            except ValueError:
                pass

        intent = parsed.get("intent", "")
        next_beat = intent in PERFORMANCE_INTENTS and not self._intent_performed
        if has_buf_text and (
            "emo" in parsed or "sfx" in parsed or "smooth" in parsed or "spd" in parsed or "style" in parsed or next_beat
        ):
            # 切换情绪/语速/情景风格/平滑/音效前，先用旧状态结算缓冲文本
            seg = self._emit_segment(force=True)
            if seg is not None:
                ready.append(seg)

        if "emo" in parsed and "spd" not in parsed:
            self._cur_meta["spd"] = "1.0"
            self._explicit_speed = False
        if "emo" in parsed and "style" not in parsed:
            self._cur_meta["style"] = ""

        for k, v in parsed.items():
            if k == "pause":
                continue
            if k == "intent":
                if v in PERFORMANCE_INTENTS and not self._intent_performed:
                    self._pending_intent = v
            elif k == "spd":
                try:
                    spd = float(v)
                    if math.isfinite(spd):
                        self._cur_meta["spd"] = f"{max(0.75, min(1.30, spd)):.2f}"
                        self._explicit_speed = True
                except ValueError:
                    pass
            elif k == "smooth":
                try:
                    sm = float(v)
                    if math.isfinite(sm):
                        self._cur_meta["smooth"] = f"{max(0.0, min(0.85, sm)):.3f}"
                except ValueError:
                    pass
            elif k == "style":
                self._cur_meta["style"] = _sanitize_style_tag(v)
            else:
                self._cur_meta[k] = v

        # 纯音效 [sfx:...] 独立触发时立即生成一个纯彩蛋段落（无台词也允许出声）
        if parsed.get("sfx") and not parsed.get("emo") and not self._cur_display.getvalue().strip():
            sfx_seg = self._emit_sfx_only()
            if sfx_seg is not None:
                ready.append(sfx_seg)

    def _append_text(self, text: str) -> None:
        self._cur_display.write(text)
        self._cur_tts_raw.write(text)

    def _push_plain_text(self, chunk: str) -> List[DirectorSegment]:
        ready: List[DirectorSegment] = []
        pos = 0
        while pos < len(chunk):
            if self._eos_pending:
                trailing = _AFTER_END.match(chunk, pos)
                if trailing:
                    self._append_text(trailing.group())
                    pos = trailing.end()
                    if pos == len(chunk):
                        break
                self._settle_eos_if_ready(ready)

            boundary = _CLAUSE_BOUNDARY.search(chunk, pos)
            if boundary is None:
                self._append_text(chunk[pos:])
                break
            self._append_text(chunk[pos:boundary.end()])
            pos = boundary.end()
            if boundary.group() in SENTENCE_END_CHARS:
                self._eos_pending = True
            elif not self._in_strong:
                effective_max = (
                    max(self.min_clause_chars, int(self.first_clause_max_chars))
                    if self._seg_seq == 0 and self.first_clause_max_chars is not None
                    else self.max_clause_chars
                )
                candidate = clean_for_tts(self._cur_display.getvalue(), strip_stage_actions=self.strip_stage_actions)
                if len(candidate) >= effective_max:
                    seg = self._emit_segment(force=True)
                    if seg is not None:
                        ready.append(seg)
        return ready

    def _emit_sfx_only(self) -> Optional[DirectorSegment]:
        sfx_name = self._cur_meta.get("sfx", "").strip()
        if not sfx_name:
            return None
        self._seg_seq += 1
        seg = DirectorSegment(
            seg_idx=self._seg_seq,
            display_text="",
            tts_text="",
            emotion=self._cur_meta.get("emo", "default_warm"),
            speed=float(self._cur_meta.get("spd", "1.0")),
            pause_after_ms=int(self._cur_meta.get("pause", "300")),
            sfx=sfx_name,
            expr=self._cur_meta.get("expr", ""),
            explicit_pause=self._explicit_pause,
        )
        self._cur_meta["sfx"] = ""
        self._cur_meta["pause"] = "300"
        self._cur_meta["smooth"] = ""
        self._explicit_pause = False
        self._last_emitted_seg = seg
        return seg

    def _emit_segment(self, force: bool = False) -> Optional[DirectorSegment]:
        disp = self._cur_display.getvalue().strip()
        if not disp:
            if force and self._cur_meta.get("sfx"):
                return self._emit_sfx_only()
            return None
        if not force and len(clean_for_tts(disp, strip_stage_actions=self.strip_stage_actions)) < self.min_clause_chars:
            return None
        raw_tts = self._cur_tts_raw.getvalue().strip() or disp
        if self.allow_paralinguistic and self._in_strong:
            raw_tts += "</strong>"
        tts = clean_for_tts(
            raw_tts,
            strip_stage_actions=self.strip_stage_actions,
            preserve_paralinguistic=self.allow_paralinguistic,
        )
        self._cur_display = StringIO()
        self._cur_tts_raw = StringIO()
        self._in_strong = False
        self._eos_pending = False
        if not has_speakable_chars(strip_paralinguistic_tags(tts)):
            tts = ""
        self._seg_seq += 1
        sm_raw = self._cur_meta.get("smooth", "")
        sm_val = float(sm_raw) if sm_raw else None
        seg = DirectorSegment(
            seg_idx=self._seg_seq,
            display_text=disp,
            tts_text=tts,
            emotion=self._cur_meta.get("emo", "default_warm"),
            speed=float(self._cur_meta.get("spd", "1.0")),
            pause_after_ms=int(self._cur_meta.get("pause", "300")),
            sfx=self._cur_meta.get("sfx", ""),
            expr=self._cur_meta.get("expr", ""),
            transition_smoothing=sm_val,
            intent=self._pending_intent if tts else "",
            explicit_pause=self._explicit_pause,
            style=self._cur_meta.get("style", ""),
            explicit_speed=self._explicit_speed,
        )
        if seg.intent:
            self._intent_performed = True
            self._pending_intent = ""
        self._cur_meta["sfx"] = ""
        self._cur_meta["pause"] = "300"
        self._cur_meta["smooth"] = ""
        self._cur_meta["style"] = ""
        self._explicit_pause = False
        self._last_emitted_seg = seg
        return seg
