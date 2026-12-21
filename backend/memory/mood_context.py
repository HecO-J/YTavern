"""Select the user's own current statement before comparing it with the mood anchors."""
import re


_CONTINUATION = re.compile(r"(?:我)?(?:还是|仍然|依然|一直)(?:这样|那样|一样|老样子)|和刚才一样")
_QUOTING = re.compile(r"台词|小说|引文|原文|引用|转述|翻译|译成|这句话|这段话|怎么理解")
_QUOTED = re.compile(r"“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|\"[^\"]*\"")
_OTHER = re.compile(r"(?:(?:今天|昨天|前天|刚才|之前|上周|最近)\s*)?"
                    r"(?:(?:我(?:的|那位|有个|有位)?)?(?:朋友|同事|同学|室友|家人)|[他她](?!和我))")
_SELF = re.compile(r"(?:可是|但是|不过|其实|而|但|可)?我")
_SELF_AFTER_OTHER = re.compile(r"(?:后|但是|可是|不过|而|但)(我(?:也|自己|最近|今天|一直|真的|感觉|很|好))")
_RECOVERED = re.compile(r"(?:我)?(?:现在|目前|已经|早就|一点也|一点都|完全)*"
                        r"(?:没事了|缓过来了|好多了|不(?:再)?(?:难受|焦虑|伤心|紧张)(?:了)?)"
                        r"(?=[，。！？；,.!?;\s]|$)")


def mood_observation(utterances):
    """Utterances are newest first. A short continuation inherits the previous user's subject."""
    for spoken in utterances:
        text = spoken.strip()[:260]
        if _CONTINUATION.fullmatch(text.rstrip("。，！.! 　")):
            continue
        if _QUOTING.search(text):
            text = _QUOTED.sub("", text)
        kept = []
        other_speaker = False
        for part in re.split(r"(?<=[，。！？；,.!?;])", text):
            clause = part.strip()
            if _OTHER.match(clause):
                other_speaker = True
            elif _SELF.match(clause):
                other_speaker = False
            if other_speaker and (pivot := _SELF_AFTER_OTHER.search(clause)):
                other_speaker = False
                part = clause = clause[pivot.start(1):]
            if not other_speaker:
                if _RECOVERED.match(clause):
                    kept.clear()
                else:
                    kept.append(part)
        return "".join(kept).strip()
    return ""
