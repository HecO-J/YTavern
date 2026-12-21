"""Decode PMX archive member names written before ZIP's UTF-8 flag became common."""
import zipfile


def decode_zip_name(info: zipfile.ZipInfo, encodings: tuple[str, ...] = ("gbk", "utf-8", "shift_jis")) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename
