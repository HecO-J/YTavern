"""Render level-matched listening candidates with the same production CosyVoice 3 engine."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.plugins.paths import safe_path
from tools.character_lab.project import create_directory, document, identifier, require, rows, string, write
from tools.character_lab.voice import audio_digest


def _read_set(dataset, name, subfolder):
    result = {}
    for item in document(safe_path(dataset, name)):
        key = identifier(item["id"])
        path = safe_path(dataset, item["path"])
        require(key not in result and path.parent == dataset / subfolder, f"{key} 编号重复或所在分组无效")
        require(audio_digest(path) == item["sha256"], f"{key} 的 WAV 已变化，请重新核听")
        result[key] = (path, string(item, "text", key, 500))
    require(result, f"{name} 为空")
    return result


def _plan(args):
    dataset = args.dataset.absolute()
    references = _read_set(dataset, "references.json", "refs")
    require(len(set(args.ref)) == len(args.ref) and all(key in references for key in args.ref),
            "请填 references.json 中互不重复的参考音 ID")
    selected = {key: references[key] for key in args.ref}
    if args.prompts:
        prompts = {k: (None, string(v, "text", k, 500)) for k, v in rows(args.prompts).items()}
        require(prompts, "自拟题目为空")
    else:
        prompts = _read_set(dataset, "holdout.json", "holdout")
    variants = {"base": (0., 0.)}
    if args.lora_dir:
        for component in ("llm", "flow"):
            ckpt = safe_path(args.lora_dir, component + "_lora_best.pt")
            require(ckpt.is_file(), f"缺少 {ckpt.name}")
        variants.update(full=(1., 1.), softer=(.75, 1.))
    count = len(variants) * len(selected) + int(not args.prompts)
    require(2 <= count <= 8, "每题需 2–8 个方案。自拟文本且没有 LoRA 时请选至少两条参考音")
    return selected, prompts, variants


def render(args, engine, selected, prompts, variants):
    with create_directory(args.out) as dest:
        for number, (case, (truth, text)) in enumerate(prompts.items(), 1):
            folder = safe_path(dest, case)
            folder.mkdir()
            (folder / "text.txt").write_text(text, encoding="utf-8")
            if truth:
                shutil.copyfile(truth, folder / "original.wav")
            for key, (wav, transcript) in selected.items():
                engine.set_reference(wav, transcript)
                for scheme, scales in variants.items():
                    if args.lora_dir:
                        actual = engine.set_lora_scales(*scales)
                        require(actual == scales, "LoRA 未按要求切换，终止对照")
                    chunks = []
                    engine.synthesize(text, lambda chunk: chunks.append(chunk.samples.copy()),
                                      seed=args.seed, stream=args.stream)
                    require(chunks, f"{case} 没有生成音频")
                    audio = np.concatenate(chunks)
                    require(np.isfinite(audio).all() and np.max(np.abs(audio)) > 1e-5, f"{case} 静音或数据异常")
                    sf.write(folder / f"{key}_{scheme}.wav", audio, engine.sample_rate, subtype="FLOAT")
            print(f"[render] {number}/{len(prompts)}", flush=True)
        write(dest / "render.json", dict(seed=args.seed, stream=args.stream, variants=variants, refs=list(selected),
                                        cases=list(prompts), original=not args.prompts))


def main():
    parser = argparse.ArgumentParser(description="本地生成可交给 character_lab blind 的同题语音。仅使用可信权重。")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--ref", nargs="+", required=True, help="references.json 中的 ID")
    parser.add_argument("--prompts", type=Path, help="自拟 JSONL 题目，默认用留出集的逐字稿和原声")
    parser.add_argument("--lora-dir", type=Path, help="同时含默认文件名的两份已核对权重")
    parser.add_argument("--runtime-dir", type=Path, default=ROOT / (os.getenv("YTAVERN_COSYVOICE_RUNTIME") or ".runtime/voice"))
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--fp32", action="store_true", help="仅在有足够资源时作对照")
    parser.add_argument("--plan", action="store_true", help="只检查材料，不加载模型")
    args = parser.parse_args()
    selected, prompts, variants = _plan(args)
    require(not os.path.lexists(args.out), "输出已存在，请换新目录")
    print(f"题数 {len(prompts)}，参考音 {len(selected)}，每条参考音方案 {len(variants)}", flush=True)
    if args.plan:
        return
    from backend.voice.cosyvoice3 import LocalCosyVoice3, configure_offline_caches
    runtime = args.runtime_dir.resolve()
    configure_offline_caches(runtime)
    model = args.model_dir or runtime / "models/Fun-CosyVoice3-0.5B-2512"
    engine = LocalCosyVoice3(runtime / "upstream", model, fp16=not args.fp32,
                             lora_dir=args.lora_dir, lora_enabled=False)
    render(args, engine, selected, prompts, variants)


if __name__ == "__main__":
    main()
