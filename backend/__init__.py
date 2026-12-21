"""YTavern backend. Resolve legacy public overrides once, before paths are cached."""

import os


# Older launchers supply explicit CLI overrides in the former namespace.
# Consume each such value exactly once so children inherit any *new* overrides
# (especially --safe-mode, --engine and an isolated test profile).
# Never copy arbitrary variables, shutdown tokens or worker markers.
for _setting in (
    "ROOT", "USER_DATA", "NO_DESKTOP", "SAFE_MODE", "DISABLE_REMOTE",
    "STAGE_PLAYER", "SKIP_TTS", "TTS_ENGINE", "GSV_ROOT",
    "COSYVOICE_RUNTIME", "COSYVOICE_PRECISION", "COSYVOICE_LORA_DIR",
    "DATASET_DIR", "PMX_ROOT", "PMX_TEST_FIXTURES", "BENCHMARK_REPORT",
):
    _previous = os.environ.pop(f"YOUSATAVERN_{_setting}", None)
    if _previous is not None:
        os.environ[f"YTAVERN_{_setting}"] = _previous
