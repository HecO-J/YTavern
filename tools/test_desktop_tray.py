"""Exercise a real Win32 popup on a private desktop, without global input or screen capture."""
import ctypes as C
from ctypes import wintypes as W
from dataclasses import replace
from importlib.util import find_spec
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid


def wait_for(fn):
    until = time.monotonic() + 8
    while time.monotonic() < until:
        result = fn()
        if result:
            return result
        time.sleep(.015)
    raise AssertionError("timed out waiting for the private test menu")


def accessible_labels(hwnd):
    """Ask the same MSAA interface that reads the native menu for accessibility tools."""
    iid = (C.c_byte * 16).from_buffer_copy(uuid.UUID("618736e0-3c3d-11cf-810c-00aa00389b71").bytes_le)
    obj = C.c_void_p()
    C.OleDLL("oleacc").AccessibleObjectFromWindow(W.HWND(hwnd),W.DWORD(0xfffffffc),C.byref(iid),C.byref(obj))
    methods = C.cast(obj,C.POINTER(C.POINTER(C.c_void_p))).contents
    class ChildVariant(C.Structure):
        _fields_ = [("type",W.WORD),("reserved",W.WORD*3),("number",C.c_int32),("extra",C.c_byte*(12 if C.sizeof(C.c_void_p)==8 else 4))]
    child_count = C.WINFUNCTYPE(C.c_long,C.c_void_p,C.POINTER(C.c_long))(methods[8])
    get_name = C.WINFUNCTYPE(C.c_long,C.c_void_p,ChildVariant,C.POINTER(C.c_void_p))(methods[10])
    count, labels = C.c_long(), []
    try:
        child_count(obj,C.byref(count))
        for index in range(1,count.value+1):
            name = C.c_void_p()
            get_name(obj,ChildVariant(type=3,number=index),C.byref(name))  # VT_I4 child id
            if name:
                labels.append(C.wstring_at(name))
                C.windll.oleaut32.SysFreeString(name)
    finally:
        C.WINFUNCTYPE(C.c_ulong,C.c_void_p)(methods[2])(obj)
    return labels


def exercise(palettes):
    from tools.desktop_app import DesktopAppController, DesktopBridgeApi, _make_tray
    from tools.desktop_tray import _function, colorref, get_dc, release_dc, select, delete, gdi, user, win32

    create_desktop = _function(user, "CreateDesktopW", W.HANDLE, W.LPCWSTR, W.LPCWSTR, W.LPVOID, W.DWORD, W.DWORD, W.LPVOID)
    get_desktop = _function(user, "GetThreadDesktop", W.HANDLE, W.DWORD)
    set_desktop = _function(user, "SetThreadDesktop", W.BOOL, W.HANDLE)
    close_desktop = _function(user, "CloseDesktop", W.BOOL, W.HANDLE)
    find_menu = _function(user, "FindWindowW", W.HWND, W.LPCWSTR, W.LPCWSTR)
    window_rect = _function(user, "GetWindowRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
    row_rect = _function(user, "GetMenuItemRect", W.BOOL, W.HWND, W.HMENU, W.UINT, C.POINTER(W.RECT))
    make_dc = _function(gdi, "CreateCompatibleDC", W.HDC, W.HDC)
    make_bitmap = _function(gdi, "CreateCompatibleBitmap", W.HBITMAP, W.HDC, C.c_int, C.c_int)
    print_window = _function(user, "PrintWindow", W.BOOL, W.HWND, W.HDC, W.UINT)
    pixel = _function(gdi, "GetPixel", W.DWORD, W.HDC, C.c_int, C.c_int)
    delete_dc = _function(gdi, "DeleteDC", W.BOOL, W.HDC)
    original = get_desktop(threading.get_native_id())
    desktop = create_desktop("tavern-test-"+uuid.uuid4().hex,None,None,0,0x1ff,None)
    assert desktop and set_desktop(desktop)
    try:
        with tempfile.TemporaryDirectory() as folder:
            ctrl = DesktopAppController(0,Path(folder),[(0,0,1024,768)])
            api = DesktopBridgeApi(ctrl)
            ctrl.state = replace(ctrl.state,mode="mini")
            ctrl.window = Mock()
            ctrl.hidden = True
            ctrl.companion_status = "语音监听中，视觉已开启"
            actions = []
            ctrl.show = lambda: actions.append("show")
            ctrl.handle_window_closing = lambda: actions.append("hide")
            api.toggle_mini_mode = lambda: actions.append("mini")
            api.open_logs_dir = lambda: actions.append("logs")
            api.restart_stage = lambda: actions.append("stage")
            api.quit_app = lambda: actions.append("quit")
            icon = ctrl.tray = _make_tray(ctrl,api)
            ready = threading.Event()
            def private_pointer(point):
                # A private desktop has no physical cursor. Supply only its
                # position when delivering Explorer's real right-click message.
                C.cast(point,C.POINTER(W.POINT))[0] = W.POINT(1,1)
                return True

            def run():
                assert set_desktop(desktop)
                icon.run(lambda _: ready.set())  # no Shell_NotifyIcon on the user's notification area

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            assert ready.wait(3)

            def open_menu():
                win32.PostMessage(icon._hwnd,win32.WM_NOTIFY,0,win32.WM_RBUTTONUP)
                hwnd = wait_for(lambda: icon._popup and find_menu("#32768", None))
                rect = W.RECT()
                wait_for(lambda: window_rect(hwnd,C.byref(rect)) and rect.right > rect.left)
                assert min(rect.top,rect.left) >= 0
                return hwnd, rect

            def key(code):
                win32.PostMessage(icon._hwnd,0x100,code,1)

            def row_bounds(i):
                bounds = W.RECT()
                # The native popup may be visible before the first WM_MEASUREITEM reply.
                wait_for(lambda: icon._popup and row_rect(None,icon._popup.menu,i,C.byref(bounds))
                         and bounds.right > bounds.left and bounds.bottom > bounds.top)
                assert row_rect(None,icon._popup.menu,i,C.byref(bounds))
                return bounds

            def verify_pixels(hwnd, palette, selected):
                rect = W.RECT()
                window_rect(hwnd,C.byref(rect))
                if rect.right-rect.left <= 1 or rect.bottom-rect.top <= 1:
                    return False
                dc = get_dc(hwnd)
                mem = make_dc(dc)
                bitmap = make_bitmap(dc,rect.right-rect.left,rect.bottom-rect.top)
                old = select(mem,bitmap)
                try:
                    if not print_window(hwnd,mem,0):
                        return False
                    b = W.RECT()
                    divider = W.RECT()
                    if not row_rect(None,icon._popup.menu,0,C.byref(b)) or not row_rect(None,icon._popup.menu,2,C.byref(divider)):
                        return False
                    center = (b.top+b.bottom)//2-rect.top
                    actual = pixel(mem,b.right-rect.left-16,center)
                    if actual != colorref(palette["hover" if selected else "surface"]):
                        return False
                    if selected and pixel(mem,b.left-rect.left+icon._popup.px(4),center)!=colorref(palette["accent"]):
                        return False
                    line = pixel(mem,b.left-rect.left+icon._popup.px(28),(divider.top+divider.bottom)//2-rect.top)
                    return line==colorref(palette["line"])
                finally:
                    select(mem,old)
                    delete(bitmap)
                    delete_dc(mem)
                    release_dc(hwnd,dc)

            cursor = patch.object(win32,"GetCursorPos",private_pointer)
            normal_contrast = patch("tools.desktop_tray._high_contrast",return_value=False)
            cursor.start()
            normal_contrast.start()
            try:
                for n,palette in enumerate(palettes):
                    assert api.set_tray_palette(palette)["ok"]
                    hwnd,rect = open_menu()
                    if n==0:
                        assert {"显示窗口","迷你置顶小窗","语音监听中，视觉已开启","一键关闭通话和视觉","彻底退出"} <= set(accessible_labels(hwnd))
                    wait_for(lambda: verify_pixels(hwnd,palette,False))
                    if n%2:
                        key(0x28)
                    else:
                        b = row_bounds(0)
                        window_rect(hwnd,C.byref(rect))
                        x, y = (b.left+b.right)//2-rect.left, (b.top+b.bottom)//2-rect.top
                        win32.PostMessage(hwnd,0x200,0,(y<<16)|x)  # WM_MOUSEMOVE, private window only
                    wait_for(lambda: verify_pixels(hwnd,palette,True))
                    key(0x1b)
                    wait_for(lambda: icon._popup is None)
                assert not actions
                # Ask Windows to realize its real menu font and paint larger
                # rows, even on a machine with just one physical monitor.
                def dpi_150(_monitor,_kind,dx,dy):
                    C.cast(dx,C.POINTER(W.UINT))[0] = 144
                    C.cast(dy,C.POINTER(W.UINT))[0] = 144
                    return 0
                with patch("tools.desktop_tray.monitor_dpi",dpi_150):
                    open_menu()
                    b = row_bounds(0)
                    assert b.bottom-b.top >= 51
                    key(0x1b)
                    wait_for(lambda: icon._popup is None)
                # Native navigation skips separators. Disabled rows remain focusable
                # for reading but cannot invoke their command.
                open_menu()
                for _ in range(3):
                    key(0x28)
                key(0x0d)
                assert not actions
                key(0x1b)
                wait_for(lambda: icon._popup is None)
                for count, expected in [(1,"show"),(2,"mini"),(4,"privacy"),(6,"logs"),(7,"quit")]:
                    open_menu()
                    for _ in range(count):
                        key(0x28)
                    key(0x0d)
                    if expected == "privacy":
                        wait_for(lambda: ctrl.window.evaluate_js.called)
                        assert "tavern:companion-stop" in ctrl.window.evaluate_js.call_args.args[0]
                    else:
                        wait_for(lambda: actions and actions[-1]==expected)
                    wait_for(lambda: icon._popup is None)
                ctrl.backend_ready = True
                open_menu()
                for _ in range(5):
                    key(0x28)
                key(0x0d)
                wait_for(lambda: actions[-1]=="stage")
                ctrl.hidden = False
                for _ in range(2):
                    win32.PostMessage(icon._hwnd, win32.WM_NOTIFY, 0, win32.WM_LBUTTONUP)
                wait_for(lambda: actions[-1]=="hide")
                time.sleep(.05)
                assert actions.count("hide")==1
                ctrl.window.native.WindowState = "Minimized"
                hwnd,_ = open_menu()
                assert "显示窗口" in accessible_labels(hwnd)
                key(0x28)
                key(0x0d)
                wait_for(lambda: actions[-1]=="show")
            finally:
                if icon._popup:
                    key(0x1b)
                    wait_for(lambda: icon._popup is None)
                icon.stop()
                thread.join(3)
                cursor.stop()
                normal_contrast.stop()
                assert not thread.is_alive()
    finally:
        set_desktop(original)
        close_desktop(desktop)


@unittest.skipUnless(os.name=="nt" and find_spec("pystray"),"optional Windows desktop runtime")
class NativeTrayTests(unittest.TestCase):
    def test_keyboard_actions_and_native_menu_pixels(self):
        from tools.desktop_tray import DEFAULT
        exercise([DEFAULT])


if __name__=="__main__":
    exercise(json.load(sys.stdin))
