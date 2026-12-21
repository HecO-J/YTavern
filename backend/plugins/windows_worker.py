"""Start the worker in a capability-free Windows AppContainer inside the host's Job Object."""
import ctypes
from contextlib import ExitStack
import os
from ctypes import wintypes as W
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile

P = ctypes.c_void_p
K = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None


def check(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def container_sid(name):
    sid = P()
    hr = ctypes.windll.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid))
    if hr:
        raise OSError(hr, "无法创建后台隔离标识")
    return sid


def access(path, sid_text, rights):
    if rights is None and (not path.exists() or path.resolve() != path):
        return
    flags = ["/grant", f"*{sid_text}:(OI)(CI){rights}"] if rights else ["/remove:g", "*" + sid_text]
    subprocess.run([Path(os.environ["SystemRoot"]) / "System32/icacls.exe", path, *flags],
                   check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


class WorkerSandbox:
    """Grant a unique SID access only to a private interpreter, plugin and writable storage."""
    def __init__(self, plugin, data, temp_root, writable):
        self.name = "Tavern.Worker." + uuid.uuid4().hex
        sid = P()
        hr = ctypes.windll.userenv.CreateAppContainerProfile(self.name, self.name, "Local plugin worker",
                                                              None, 0, ctypes.byref(sid))
        if hr:
            raise OSError(hr, "无法创建 Windows 隔离配置")
        self._cleanup = ExitStack()
        self._cleanup.callback(ctypes.windll.userenv.DeleteAppContainerProfile, self.name)
        try:
            result = W.LPWSTR()
            try:
                check(ctypes.windll.advapi32.ConvertSidToStringSidW(sid, ctypes.byref(result)))
                self.sid = result.value
            finally:
                K.LocalFree(result)
                ctypes.windll.advapi32.FreeSid(sid)
            temp_root.mkdir(parents=True, exist_ok=True)
            self.root = Path(self._cleanup.enter_context(tempfile.TemporaryDirectory(dir=temp_root)))
            base = Path(sys.base_prefix)
            self.python = self.root / "python.exe"
            shutil.copyfile(sys._base_executable, self.python)
            for lib in base.glob("*.dll"):
                shutil.copyfile(lib, self.root / lib.name)
            shutil.copytree(base / "DLLs", self.root / "DLLs", ignore=shutil.ignore_patterns("__pycache__"))
            archive = f"python{sys.version_info.major}{sys.version_info.minor}.zip"
            lib = base / "Lib"
            with zipfile.ZipFile(self.root / archive, "w") as z:
                for directory, folders, files in os.walk(lib):
                    folders[:] = [f for f in folders if f not in {"site-packages", "__pycache__", "test"}]
                    for filename in files:
                        if filename.endswith(".py"):
                            path = Path(directory) / filename
                            z.write(path, path.relative_to(lib))
            (self.root / "python._pth").write_text(f"{archive}\nDLLs\n.\n", encoding="utf-8")
            shutil.copyfile(Path(__file__).with_name("sdk_runtime.py"), self.root / "sdk_runtime.py")
            for path, rights in ((self.root, "RX"), (plugin, "RX"), (data, "M" if writable else "RX")):
                access(path, self.sid, rights)
                self._cleanup.callback(access, path, self.sid, None)
        except BaseException:
            self.close()
            raise

    def close(self):
        self._cleanup.close()


class Startup(ctypes.Structure):
    _fields_ = [("cb", W.DWORD), ("reserved", P), ("desktop", P), ("title", P),
                ("x", W.DWORD), ("y", W.DWORD), ("cx", W.DWORD), ("cy", W.DWORD),
                ("cols", W.DWORD), ("rows", W.DWORD), ("fill", W.DWORD), ("flags", W.DWORD),
                ("show", W.WORD), ("reserved_size", W.WORD), ("reserved_data", P),
                ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE), ("attributes", P)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


class Capabilities(ctypes.Structure):
    _fields_ = [("sid", P), ("capabilities", P), ("count", W.DWORD), ("reserved", W.DWORD)]


def launch(name, python, entry):
    import msvcrt
    sid = container_sid(name)
    caps = Capabilities(sid, None, 0, 0)
    size = ctypes.c_size_t()
    K.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    check(K.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)))
    info = ProcessInfo()
    try:
        start = Startup()
        start.cb, start.flags = ctypes.sizeof(start), 0x100
        handles = (W.HANDLE * 3)(*(msvcrt.get_osfhandle(i) for i in range(3)))
        start.stdin, start.stdout, start.stderr = handles
        for handle in handles:
            check(K.SetHandleInformation(W.HANDLE(handle), 1, 1))
        start.attributes = ctypes.addressof(attributes)
        for key, value in ((0x20009, caps), (0x20002, handles)):
            check(K.UpdateProcThreadAttribute(attributes, 0, key, ctypes.byref(value), ctypes.sizeof(value), None, None))
        bootstrap = ("import sys,runpy,os; root=os.environ['PLUGIN_ROOT']; "
                     "[os.environ.pop(k) for k in tuple(os.environ) if k not in "
                     "('PLUGIN_ROOT','PLUGIN_ID','PLUGIN_DATA_DIR','PYTHONUTF8')]; "
                     "sys.path.extend([root,os.path.join(root,'vendor')]); "
                     "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')")
        args = subprocess.list2cmdline([python, "-I", "-B", "-u", "-X", "utf8", "-c", bootstrap, entry])
        env = "\0".join(f"{k}={os.environ[k]}" for k in sorted(os.environ))
        block = ctypes.create_unicode_buffer(env + "\0\0")
        check(K.CreateProcessW(python, ctypes.create_unicode_buffer(args), None, None, True,
                               0x80000 | 0x400 | subprocess.CREATE_NO_WINDOW, block, os.environ["PLUGIN_DATA_DIR"], ctypes.byref(start),
                               ctypes.byref(info)))
        K.CloseHandle(W.HANDLE(info.thread))
        K.WaitForSingleObject(W.HANDLE(info.process), -1)
        code = W.DWORD()
        check(K.GetExitCodeProcess(W.HANDLE(info.process), ctypes.byref(code)))
        return code.value
    finally:
        if info.process:
            K.CloseHandle(W.HANDLE(info.process))
        K.DeleteProcThreadAttributeList(attributes)
        ctypes.windll.advapi32.FreeSid(sid)


if __name__ == "__main__":
    raise SystemExit(launch(*sys.argv[1:]))
