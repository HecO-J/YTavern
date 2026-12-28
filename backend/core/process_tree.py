"""Own a gated subprocess and its descendants until shutdown."""
import ctypes
import logging
import os
import signal
import subprocess
import sys

_LOG = logging.getLogger('ytavern.process_tree')


# Wait until the parent owns the process tree before running pip or the model downloader.
START_GATE_SCRIPT = """import os, runpy, sys
if os.read(0, 1) == b'1':
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name='__main__')
"""


def own_windows_tree(process):
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("active_process_limit", ctypes.c_int32),
                    ("affinity", ctypes.c_size_t), ("priority_class", ctypes.c_uint32),
                    ("scheduling_class", ctypes.c_uint32)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    handle = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            or not kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(int(process._handle)))):
        error = ctypes.WinError(ctypes.get_last_error())
        _close_job(handle, process.pid)
        raise error
    return handle


def _close_job(handle, pid):
    if not ctypes.windll.kernel32.CloseHandle(handle):
        error = ctypes.WinError()
        # Kill-on-close did not fire. Stop descendants even if the caller
        # cannot retry immediately, but retain ownership for a later close.
        terminated = ctypes.windll.kernel32.TerminateJobObject(handle, 1)
        _LOG.error("job close failed pid=%s terminated=%s", pid, bool(terminated))
        raise error


def kill_process_tree(process, job_handle) -> None:
    """Stop an owned Job/group, then bound even the direct-child fallback."""
    if job_handle:
        _close_job(job_handle, process.pid)
        _reap(process)
        return
    try:
        if os.name == "nt":
            if process.poll() is None:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                               check=True, timeout=2)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # POSIX group already gone
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.warning("process tree termination failed pid=%s error=%s", process.pid, type(exc).__name__)
    _reap(process)


def _reap(process):
    try:
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _LOG.warning("escalating process termination pid=%s", process.pid)
            process.kill()
            process.wait(timeout=2)
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.error("process reap failed pid=%s error=%s", process.pid, type(exc).__name__)
        raise


class GatedProcess:
    """One installer generation. The caller serializes start, poll and close."""

    def __init__(self, process):
        self.process = process
        self._job = None
        self._reader = None
        self._reaped = False
        self._closed = False

    @classmethod
    def start(cls, script, args, *, cwd, env, log_path):
        from backend.core.process_log import start_log_reader

        python = sys._base_executable if os.name == "nt" else sys.executable
        log_path.write_bytes(b"")
        process = subprocess.Popen(
            [python, "-I", "-B", "-u", "-c", START_GATE_SCRIPT, script, *args],
            env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt",
        )
        child = cls(process)
        try:
            with process.stdin as gate:
                child._job = own_windows_tree(process)
                child._reader = start_log_reader(process.stdout, log_path)
                gate.write(b"1")
        except BaseException:
            child.close()
            raise
        return child

    def poll(self):
        code = self.process.poll()
        if code is not None:
            # Even a successful parent may leave descendants holding the log pipe.
            self.close()
        return code

    def close(self):
        if self._closed:
            return
        try:
            if not self._reaped:
                if self._job is not None:
                    _close_job(self._job, self.process.pid)
                    self._job = None
                    _reap(self.process)
                elif os.name == "nt":
                    # Gate never opened, or the Job was already released.
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait(timeout=2)
                else:
                    kill_process_tree(self.process, None)
                self._reaped = True
        finally:
            if self._reader is None:
                self.process.stdout.close()
            else:
                self._reader.join(timeout=2)
                if self._reader.is_alive():
                    _LOG.warning("installer log drain timed out pid=%s", self.process.pid)
                    # BufferedReader.close can wait on the blocked reader's lock.
                    pipe = self.process.stdout
                    getattr(pipe, "raw", pipe).close()
                    self._reader.join(timeout=2)
                    if self._reader.is_alive():
                        _LOG.error("installer log reader still running pid=%s", self.process.pid)
                        raise TimeoutError("installer log reader did not stop")
        self._closed = True
