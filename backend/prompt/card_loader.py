# -*- coding: utf-8 -*-
"""SillyTavern Character Card V2/V3 (JSON & PNG tEXt/zTXt Base64 Latin-1 双写) 读写器，严格保留未知 extensions。"""
from __future__ import annotations

import base64
import json
import struct
import zlib
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def ytavern_options(data: dict) -> dict:
    """Read either generation of CC extensions without modifying an imported card."""
    extensions = data.get("extensions")
    if not isinstance(extensions, dict):
        return {}
    options = extensions.get("ytavern", extensions.get("yousatavern"))
    return options if isinstance(options, dict) else {}


def normalize_card_to_ccv3(raw: Dict[str, Any], *, validate: bool = False) -> Dict[str, Any]:
    """将 V1 扁平卡、CCv2 或 CCv3 统一规范为保留完整扩展字段的 CCv3 结构。"""
    if validate:
        fields = raw.get("data", raw) if isinstance(raw, dict) else None
        text_fields = ("name", "nickname", "description", "personality", "scenario",
                       "first_mes", "mes_example", "system_prompt", "post_history_instructions")
        if not isinstance(fields, dict) or not any(
                field in fields for field in (*text_fields, "alternate_greetings", "character_book")):
            raise ValueError("没有找到角色卡内容。")
        if any(fields.get(key) is not None and not isinstance(fields[key], str) for key in text_fields):
            raise ValueError("角色名称、描述和开场白等字段应当是文字。")
        if "data" not in raw and ("entries" in raw or "prompts" in raw):
            raise ValueError("这份文件看起来是世界书或预设，请选用角色卡。")
        greetings = fields.get("alternate_greetings")
        if greetings is not None and (not isinstance(greetings, list) or
                                      any(not isinstance(line, str) for line in greetings)):
            raise ValueError("备选开场白应为文字列表。")
    if "spec" in raw and isinstance(raw.get("data"), dict):
        card = deepcopy(raw)
        card["spec"] = "chara_card_v3"
        card["spec_version"] = "3.0"
    else:
        data = deepcopy(raw.get("data", raw))
        card = {"spec": "chara_card_v3", "spec_version": "3.0", "data": data}

    d = card["data"]
    d.setdefault("name", "角色")
    d.setdefault("nickname", d["name"])
    d.setdefault("description", "")
    d.setdefault("personality", "")
    d.setdefault("scenario", "")
    d.setdefault("first_mes", "")
    d.setdefault("alternate_greetings", [])
    d.setdefault("mes_example", "")
    d.setdefault("system_prompt", "")
    d.setdefault("post_history_instructions", "")
    d.setdefault("creator_notes", "")
    d.setdefault("tags", [])
    d.setdefault("creator", "")
    d.setdefault("character_version", "1.0")
    d.setdefault("extensions", {})
    return card


def ccv3_to_ccv2_downgrade(ccv3: Dict[str, Any]) -> Dict[str, Any]:
    """生成用于写入 PNG `chara` chunk 的 V2 降级兼容副本。"""
    d = deepcopy(ccv3.get("data", {}))
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": d,
    }


def _iter_png_chunks(png_bytes: bytes):
    if not png_bytes.startswith(PNG_SIG):
        raise ValueError("不是有效的 PNG 文件")
    pos = 8
    n = len(png_bytes)
    while pos + 8 <= n:
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > n:
            raise ValueError("PNG chunk 长度越界")
        yield ctype, png_bytes[data_start:data_end]
        pos = crc_end


def _make_png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


_MAX_PNG_METADATA_BYTES = 8 * 1024 * 1024


def _decompress_bounded(data: bytes) -> bytes:
    decomp = zlib.decompressobj()
    try:
        out = decomp.decompress(data, _MAX_PNG_METADATA_BYTES + 1)
    except zlib.error:
        raise ValueError("PNG 角色卡中的压缩数据无法读取") from None
    if len(out) > _MAX_PNG_METADATA_BYTES or decomp.unconsumed_tail:
        raise ValueError("PNG 角色卡元数据解压后体积超出安全限制")
    if not decomp.eof:
        raise ValueError("PNG 角色卡中的压缩数据不完整")
    tail = decomp.flush(_MAX_PNG_METADATA_BYTES + 1 - len(out))
    if len(out) + len(tail) > _MAX_PNG_METADATA_BYTES:
        raise ValueError("PNG 角色卡元数据解压后体积超出安全限制")
    return out + tail


def _parse_itxt_exact(data: bytes) -> Optional[Tuple[str, str]]:
    nul1 = data.find(b"\x00")
    if nul1 <= 0 or nul1 + 3 > len(data):
        return None
    key = data[:nul1].decode("latin-1", errors="ignore").strip().lower()
    if key not in ("ccv3", "chara"):
        return None
    comp_flag = data[nul1 + 1]
    pos = nul1 + 3  # skip compression_flag + compression_method
    nul_lang = data.find(b"\x00", pos)
    if nul_lang == -1:
        return None
    nul_trans = data.find(b"\x00", nul_lang + 1)
    if nul_trans == -1:
        return None
    text_bytes = data[nul_trans + 1 :]
    if comp_flag == 1:
        text_bytes = _decompress_bounded(text_bytes)
    return key, text_bytes.decode("utf-8", errors="ignore").strip()


def read_card_from_png(png_bytes: bytes, *, validate: bool = False) -> Dict[str, Any]:
    """从 PNG 读取角色卡：优先读 ccv3，其次 chara；支持 tEXt、zTXt 与 iTXt。"""
    # Keep only the last chunk of each kind. Decompressing overwritten copies
    # can make a small image consume a great deal of CPU.
    chunks = {}
    for ctype, data in _iter_png_chunks(png_bytes):
        if ctype not in (b"tEXt", b"zTXt", b"iTXt"):
            continue
        nul = data.find(b"\x00")
        if nul > 0 and (key := data[:nul].strip().lower()) in (b"ccv3", b"chara"):
            chunks[key] = ctype, data
    found: Dict[str, str] = {}
    for ctype, data in chunks.values():
        if ctype == b"tEXt" and b"\x00" in data:
            k_b, v_b = data.split(b"\x00", 1)
            key = k_b.decode("latin-1", errors="ignore").strip().lower()
            if key in ("ccv3", "chara"):
                found[key] = v_b.decode("latin-1", errors="ignore").strip()
        elif ctype == b"zTXt" and b"\x00" in data:
            k_b, rest = data.split(b"\x00", 1)
            key = k_b.decode("latin-1", errors="ignore").strip().lower()
            if key in ("ccv3", "chara") and len(rest) >= 2 and rest[0] == 0:
                val = _decompress_bounded(rest[1:]).decode("latin-1", errors="ignore").strip()
                found[key] = val
        elif ctype == b"iTXt":
            parsed = _parse_itxt_exact(data)
            if parsed:
                found[parsed[0]] = parsed[1]

    b64_payload = found.get("ccv3") or found.get("chara")
    if not b64_payload:
        raise ValueError("PNG 中未找到 ccv3 或 chara 元数据块")
    raw_txt = b64_payload.strip()
    if raw_txt.startswith("{"):
        return normalize_card_to_ccv3(json.loads(raw_txt), validate=validate)
    raw_json = base64.b64decode(raw_txt.encode("ascii")).decode("utf-8")
    return normalize_card_to_ccv3(json.loads(raw_json), validate=validate)


def write_card_to_png(base_png_bytes: bytes, ccv3_card: Dict[str, Any]) -> bytes:
    """将角色卡以 Base64 ASCII 双向写入 PNG tEXt（ccv3 + 降级 chara），剥离旧同名块防止重复。"""
    norm = normalize_card_to_ccv3(ccv3_card)
    v3_b64 = base64.b64encode(json.dumps(norm, ensure_ascii=False).encode("utf-8")).decode("ascii").encode("latin-1")
    v2_obj = ccv3_to_ccv2_downgrade(norm)
    v2_b64 = base64.b64encode(json.dumps(v2_obj, ensure_ascii=False).encode("utf-8")).decode("ascii").encode("latin-1")

    chunks = []
    for ctype, data in _iter_png_chunks(base_png_bytes):
        if ctype in (b"tEXt", b"zTXt", b"iTXt") and b"\x00" in data:
            key = data.split(b"\x00", 1)[0].decode("latin-1", errors="ignore").strip().lower()
            if key in ("ccv3", "chara"):
                continue
        if ctype == b"IEND":
            chunks.append(_make_png_chunk(b"tEXt", b"chara\x00" + v2_b64))
            chunks.append(_make_png_chunk(b"tEXt", b"ccv3\x00" + v3_b64))
        chunks.append(_make_png_chunk(ctype, data))
    return PNG_SIG + b"".join(chunks)


def load_character_card(path: Path) -> Dict[str, Any]:
    raw_bytes = path.read_bytes()
    if raw_bytes.startswith(PNG_SIG):
        return read_card_from_png(raw_bytes)
    return normalize_card_to_ccv3(json.loads(raw_bytes.decode("utf-8-sig")))
