"""Compile the active core profile within its character limit."""
from __future__ import annotations

import re


class ProfileCapacityError(ValueError):
    pass


_SLOT_ORDER = {"taboo": 0, "hard_fact": 1, "long_term_trait": 2, "reflection": 3}


def _claim(text: str) -> str:
    text = re.sub(r"[^\w]", "", text.casefold())
    return re.sub(r"^(?:我知道|我记得|我发现|我想起)?(?:用户|对方|你|我)?", "", text)


def _subject(claim: str) -> str:
    for subject, pattern in (("称呼", r"^(?:名字(?:是|叫)|叫做|叫|名叫|希望被称为)"),
                             ("住址", r"^(?:现在|目前)?(?:住在|居住在|家住)"),
                             ("职业", r"^(?:职业是|工作是|从事)")):
        if re.search(pattern, claim):
            return subject
    return re.sub(r"^(?:很|不太|不再|不|很不)?(?:喜欢|喜爱|讨厌|爱好)", "喜好", claim)


def render_core_profile(persona: dict, slots: list[dict]) -> str:
    name = str(persona.get("name") or "").strip()
    desc = str(persona.get("description") or "").strip()
    known = {_subject(_claim(s)) for s in re.split(r"[。！？；，\n]", desc) if s.strip()}
    if name:
        known.add("称呼")
    rows = sorted((r for r in slots if r.get("status") == "active"),
                  key=lambda r: (r.get("updated_at", ""), str(r.get("id", ""))), reverse=True)
    rows.sort(key=lambda r: (not r.get("user_locked"), _SLOT_ORDER.get(r.get("slot_type"), 4),
                             -int(r.get("evidence_count", 1))))
    required, optional = [], []
    protected_claims = set()
    for row in rows:
        content = str(row["content"]).strip()
        claim = _claim(content)
        subject = _subject(claim)
        protected = row.get("user_locked") or row.get("slot_type") == "taboo"
        if not content or claim in protected_claims or (not protected and subject in known):
            continue
        known.add(subject)
        if protected:
            protected_claims.add(claim)
            required.append(content)
        else:
            optional.append(content)
    room = 400 - sum(map(len, required))
    if room < 0:
        raise ProfileCapacityError("锁定档案和禁忌合计超过 400 字，请精简后重试")
    for index, sentence in enumerate(required):
        if room and not sentence.endswith(("。", "！", "？", ".", "!", "?")):
            required[index] += "。"
            room -= 1
    reserved = "".join(required)
    lead = f"我知道你叫{name}。" if name else ""
    if protected_claims:
        desc = "".join(s for s in re.findall(r"[^。！？；\n]+[。！？；\n]*", desc)
                       if _claim(s) not in protected_claims)
    if desc:
        lead += f"我记得你说过，{desc.rstrip('。')}。"
    if not lead and (required or optional):
        lead = "我一直记得，"
    text = lead[:400 - len(reserved)] + reserved
    for sentence in optional:
        if not sentence.endswith(("。", "！", "？", ".", "!", "?")):
            sentence += "。"
        if len(text) + len(sentence) <= 400:
            text += sentence
    return text
