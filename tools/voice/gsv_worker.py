"""Serve GPT-SoVITS warmup and synthesis over JSON lines."""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import traceback
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gsv-root", type=Path, required=True)
    parser.add_argument("--gpt-weights", type=Path, required=True)
    parser.add_argument("--sovits-weights", type=Path, required=True)
    parser.add_argument("--anchor-id", default="default_warm")
    args = parser.parse_args()

    wire = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

    source_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(source_root))
    from backend.core.instance import user_data_path

    app_root = Path(os.environ.get("YTAVERN_ROOT") or source_root).resolve()
    marker = os.environ.pop("YTAVERN_GSV_PARENT_LOG", os.environ.pop("YOUSATAVERN_GSV_PARENT_LOG", ""))
    if marker:
        serve(args, app_root, wire, marker)
        return
    log_dir = user_data_path(app_root, os.environ.get("YTAVERN_USER_DATA", "")) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    from backend.core.process_log import redirected_output
    with redirected_output(log_dir / f"gsv-worker-{os.getpid()}.log"):
        serve(args, app_root, wire)


def serve(args, app_root, wire, marker=""):
    from backend.core.paths import configure_offline_and_loopback_env, resolve_engine_layout
    from backend.voice.cancel_signal import VoiceCancelSignal

    configure_offline_and_loopback_env(resolve_engine_layout(app_root, gsv_root=args.gsv_root))
    engine = None
    ready = False
    with wire:
        for line in sys.stdin.buffer:
            request_id = None
            try:
                request = json.loads(line)
                request_id = request.get("id")
                op = request["op"]
                if op == "warmup":
                    ready = False
                    if engine is None:
                        from backend.voice.base import EmotionRecipe
                        from backend.voice.gsv_v2pp_engine import GSVV2ProPlusEngine

                        engine = GSVV2ProPlusEngine(
                            app_root, gsv_root=args.gsv_root, gpt_weights=args.gpt_weights,
                            sovits_weights=args.sovits_weights,
                            recipe_wav_resolver=lambda recipe: Path(recipe.ref_wav_rel),
                        )
                    recipes = {}
                    for item in request["recipes"]:
                        recipe = EmotionRecipe(
                            id=item["id"], label=item["id"], ref_wav_rel=item["ref_wav_path"],
                            ref_text=item["ref_text"], anchor_alpha=item["anchor_alpha"],
                            default_speed=item["default_speed"], temperature=item["temperature"],
                            top_k=item["top_k"], top_p=item["top_p"], target_dbfs=item["target_dbfs"],
                        )
                        if not Path(recipe.ref_wav_rel).is_absolute():
                            raise ValueError(f"Expected an absolute reference WAV path for {recipe.id}")
                        recipes[recipe.id] = recipe
                    anchor = request.get("anchor_id", args.anchor_id)
                    if anchor not in recipes:
                        raise ValueError(f"Unknown GPT-SoVITS anchor recipe: {anchor}")
                    engine.warmup(recipes, anchor)
                    ready = True
                    response = {"sample_rate": engine.sampling_rate, "ready": True}
                    if marker:
                        print("\n" + marker, file=sys.stderr, flush=True)
                        response["log_marker"] = True
                elif op == "synthesize":
                    if not ready:
                        raise RuntimeError("Warm up GPT-SoVITS before synthesis")
                    with VoiceCancelSignal.receive(request) as cancel:
                        clip = engine.synthesize_sentence(
                            text=request["text"], emotion_id=request["emotion_id"], speed=request.get("speed"),
                            anchor_alpha=request.get("anchor_alpha"), seed=request.get("seed", 42),
                            prev_emotion_id=request.get("prev_emotion_id"), prev_speed=request.get("prev_speed"),
                            transition_smoothing=request.get("transition_smoothing", 0.0), cancel_event=cancel,
                        )
                        stopped = clip.cancelled or (cancel is not None and cancel.is_set())
                    response = {"cancelled": True} if stopped else {
                        "sample_rate": clip.sample_rate, "tries": clip.tries,
                        "duration_ms": clip.duration_ms, "emotion_id": clip.emotion_id,
                        "pcm": base64.b64encode(clip.audio.astype("<f4", copy=False).tobytes()).decode("ascii"),
                    }
                else:
                    raise ValueError(f"Unknown GPT-SoVITS operation: {op}")
            except Exception as exc:
                traceback.print_exc()
                response = {"error": str(exc)}
            wire.write(json.dumps({"id": request_id, **response}).encode("ascii") + b"\n")
            clip = line = request = response = None


if __name__ == "__main__":
    main()
