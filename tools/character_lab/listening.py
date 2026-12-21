"""Offline comparisons. Send only listen/ to a listener who may use these recordings."""
from collections import Counter, defaultdict
from html import escape
from pathlib import Path
from secrets import SystemRandom, token_hex
from statistics import fmean

import numpy as np
import soundfile as sf

from backend.plugins.paths import safe_path
from backend.voice.audio_post import measure_lufs, normalize_lufs
from .project import create_directory, document, require, write
from .voice import SAMPLE_RATE, resample, validated_wav


DIMENSIONS = ("identity", "natural", "delivery")


def _render(wav, target):
    info = validated_wav(wav)
    require(.4 <= info.duration <= 180, f"{wav.name} 需要 0.4–180 秒试听音频")
    wave, rate = sf.read(wav, dtype="float32")
    require(np.isfinite(wave).all() and np.max(np.abs(wave)) <= 1, f"{wav.name} 数据无效")
    audio = normalize_lufs(resample(wave, rate), SAMPLE_RATE, target_lufs=-23.)
    sf.write(target, audio, SAMPLE_RATE, subtype="PCM_16")
    check, rate = sf.read(target)
    lufs = measure_lufs(check, rate)
    require(abs(lufs + 23) <= .5, f"{wav.name} 静音或峰值限制，未能达到 -23 ± 0.5 LUFS，请检查源音")
    return round(lufs, 3)


def blind(root, out):
    root = root.absolute()
    require(root.is_dir() and root.resolve() == root and not out.resolve().is_relative_to(root),
            "输入应为普通目录，盲听包请放在输入之外")
    cases = [safe_path(root, p.name) for p in sorted(root.iterdir()) if p.is_dir()]
    require(cases, "请为每个题目创建子目录，放入各方案同一句话的 WAV")
    random = SystemRandom()
    random.shuffle(cases)
    key = {"round": token_hex(8), "cases": {}}
    methods = None
    body = []
    with create_directory(out) as dest:
        listen = dest / "listen"
        listen.mkdir()
        for i, folder in enumerate(cases, 1):
            waves = [safe_path(folder, p.name) for p in sorted(folder.iterdir()) if p.suffix.lower() == ".wav"]
            require(2 <= len(waves) <= 8, f"{folder.name} 需要 2–8 个方案")
            current = {p.stem for p in waves}
            require(len(current) == len(waves) and (methods is None or methods == current), "每题方案文件名需要一致")
            methods = current
            random.shuffle(waves)
            case = f"q{i:03}"
            options = {}
            key["cases"][case] = {"name": folder.name, "options": options}
            prompt = safe_path(folder, "text.txt")
            label = escape(prompt.read_text(encoding="utf-8-sig").strip()) if prompt.is_file() else ""
            body.append(f'<section id="{case}"><h2>第 {i} 题</h2><p>{label}</p>')
            for index, wav in enumerate(waves):
                letter = chr(65 + index)
                name = f"{case}-{letter}.wav"
                lufs = _render(wav, listen / name)
                options[letter] = {"scheme": wav.stem, "lufs": lufs}
                body.append(f'<article data-code="{letter}"><b>{letter}</b>'
                            f'<audio aria-label="第 {i} 题 {letter}" controls preload="none" src="{name}"></audio></article>')
            body.append('</section>')
        view = Path(__file__).with_name("listen.html").read_text(encoding="utf-8")
        page = view.replace("@@ROUND@@", key["round"]).replace("@@CASES@@", "\n".join(body))
        (listen / "index.html").write_text(page, encoding="utf-8")
        write(dest / "key.json", key)
    return {"cases": len(cases), "variants": len(methods), "listen": str(out / "listen/index.html")}


def score(key_path, ratings):
    key = document(key_path)
    cases = key["cases"]
    votes, faults, values = Counter(), Counter(), defaultdict(lambda: defaultdict(list))
    seen = set()
    require(cases and ratings, "缺少题目或评分")
    for path in ratings:
        form = document(path)
        require(form["round"] == key["round"] and set(form["cases"]) == set(cases), "评分轮次或题目不一致")
        number = form["submission"]
        require(number and number not in seen, "重复评分")
        seen.add(number)
        for case, question in cases.items():
            options = question["options"]
            response = form["cases"][case]
            choice = response["choice"]
            require(choice in options or choice == "tie", "每一题需要偏好或平手")
            if choice == "tie":
                votes[None] += 1
            else:
                votes[options[choice]["scheme"]] += 1
            require(set(response["ratings"]) == set(options), "未评价所有方案")
            for letter, record in response["ratings"].items():
                scheme = options[letter]["scheme"]
                for metric in DIMENSIONS:
                    value = record[metric]
                    require(type(value) is int and 1 <= value <= 5, "评分需为 1–5 的整数")
                    values[scheme][metric].append(value)
                require(type(record["fault"]) is bool, "需要标注是否出现错误")
                faults[scheme] += int(record["fault"])
    return {"forms": len(seen), "cases_per_form": len(cases), "ties": votes[None],
            "variants": {name: dict(preferred=votes[name], faults=faults[name],
                                    **{m: round(fmean(v), 2) for m, v in metrics.items()})
                         for name, metrics in sorted(values.items())}}
