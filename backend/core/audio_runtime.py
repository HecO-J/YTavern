"""Thread budgets for the desktop service, separate from the voice workers."""
import os
import sys
from importlib import import_module


def prepare_audio_math() -> None:
    """Bind the SciPy wheel's private BLAS pool before starting the server."""
    if sys.platform != "win32" or any(name in os.environ for name in (
        "OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS",
    )):
        return

    # NumPy handles vector retrieval. Leave its thread count and reduction order
    # alone. The Windows SciPy wheel has another BLAS runtime, while our signal
    # filters don't need a second machine-wide pool of matrix workspaces.
    import_module("numpy")
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    try:
        import_module("scipy.linalg.blas")
    finally:
        os.environ.pop("OPENBLAS_NUM_THREADS", None)
