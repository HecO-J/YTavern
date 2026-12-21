"""Decode and transcribe individual recordings in the bundled Python 3.9+ runtime."""
import base64
import json
import os
from pathlib import Path
import sys


def _offline(event, args):
    if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
        raise PermissionError("语音识别仅使用本地模型")


def main():
    model_dir = Path(sys.argv[1]).resolve()
    sys.addaudithook(_offline)
    wire = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from backend.voice.audio_decode import decode_audio_to_16k_mono
    from backend.voice.funasr_inference import load_cpu_model, recognize

    model = None
    with wire:
        for line in sys.stdin.buffer:
            preparing = line.strip() == b"@prepare"
            try:
                if not preparing:
                    pcm, duration = decode_audio_to_16k_mono(base64.b64decode(line.strip(), validate=True))
            except ValueError as exc:
                result = {"invalid_audio": str(exc)}
            else:
                try:
                    if model is None:
                        model = load_cpu_model(model_dir)
                    result = {"prepared": True} if preparing else recognize(model, pcm, duration)
                except Exception as exc:
                    result = {"error": "本地语音识别失败：" + str(exc)}
            wire.write(json.dumps(result).encode("ascii") + b"\n")
            pcm = line = result = None


if __name__ == "__main__":
    main()
