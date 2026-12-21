"""Bounded, redacted file output for detached services and supervised worker processes."""
from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from backend.core.security import redact_output_line

MAX_BYTES = 5 * 1024 * 1024
MAX_LINE = 64 * 1024


def _drain(reader, path, limit, barrier=None):
    stream = None
    after_transcript = False
    try:
        with reader:
            while raw := reader.readline(MAX_LINE):
                if barrier and raw.rstrip(b"\r\n") == barrier[0]:
                    barrier[1].set()
                    continue
                if len(raw) == MAX_LINE and not raw.endswith(b"\n"):
                    while raw and not raw.endswith(b"\n"):
                        raw = reader.readline(MAX_LINE)
                    raw = b"[oversized log entry omitted]\n"
                safe, after_transcript = redact_output_line(raw.decode("utf-8", errors="replace"), after_transcript)
                if not safe:
                    continue
                line = safe.rstrip("\r\n").encode("utf-8") + b"\n"
                if len(line) > limit:
                    line = b"[oversized log entry omitted]\n"
                try:
                    if stream is None:
                        stream = path.open("ab", buffering=0)
                    if stream.tell() + len(line) > limit:
                        stream.close()
                        stream = None
                        for index in (3, 2, 1):
                            source = path if index == 1 else Path(f"{path}.{index - 1}")
                            if source.exists():
                                source.replace(Path(f"{path}.{index}"))
                        stream = path.open("ab", buffering=0)
                    stream.write(line)
                except OSError:
                    # A full disk or a Windows reader may hold the file. Continue draining
                    # the pipe so native rendering and voice synthesis cannot block on logging.
                    if stream is not None:
                        stream.close()
                        stream = None
    finally:
        if stream is not None:
            stream.close()


def start_log_reader(reader, path, *, max_bytes=MAX_BYTES, barrier=None):
    """Drain in the supervisor so a crashing child cannot lose buffered lines."""
    worker = threading.Thread(target=_drain, args=(reader, Path(path), max_bytes, barrier),
                              name="process-log", daemon=True)
    worker.start()
    return worker


@contextmanager
def process_log_pipe(path, *, max_bytes=MAX_BYTES, wait=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb")
    with os.fdopen(write_fd, "wb", buffering=0) as writer:
        try:
            worker = start_log_reader(reader, path, max_bytes=max_bytes)
        except BaseException:
            reader.close()
            raise
        try:
            yield writer
        finally:
            writer.close()
            if wait:
                worker.join(timeout=3)


@contextmanager
def redirected_output(path, *, max_bytes=MAX_BYTES):
    # The detached backend owns its reader even after the original launcher exits.
    with process_log_pipe(path, max_bytes=max_bytes, wait=True) as writer:
        streams = (sys.stdout, sys.stderr)
        saved = []
        try:
            for stream in streams:
                stream.flush()
                fd = stream.fileno()
                saved.append((fd, os.dup(fd)))
                os.dup2(writer.fileno(), fd)
            yield
        finally:
            for stream in streams:
                stream.flush()
            for fd, original in saved:
                os.dup2(original, fd)
                os.close(original)


def main():
    import argparse
    import runpy
    import traceback
    from backend.core.paths import LOGS_DIR

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    with redirected_output(LOGS_DIR / f"server-{args.port}.log"):
        try:
            runpy.run_module("backend.main", run_name="__main__")
        except Exception:
            traceback.print_exc()
            raise SystemExit(1)


if __name__ == "__main__":
    main()
