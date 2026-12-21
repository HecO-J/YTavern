"""Windows shell tray with a native, owner-drawn popup menu."""
import ctypes as C
from ctypes import wintypes as W
import time

from pystray import Menu
from pystray._util import win32
from pystray._win32 import Icon


user = C.WinDLL("user32")
gdi = C.WinDLL("gdi32")
WM_DRAWITEM, WM_MEASUREITEM = 0x2B, 0x2C
ODS_SELECTED, ODS_DISABLED, ODS_GRAYED, ODS_CHECKED = 1, 4, 2, 8
DEFAULT = dict(surface="#fbfaf5", text="#17282e", muted="#435659", hover="#d2e9ed",
               accent="#1b5c71", line="#b4c0bd")


class MenuInfo(C.Structure):
    _fields_ = [("size", W.DWORD), ("mask", W.DWORD), ("style", W.DWORD), ("maxHeight", W.UINT),
                ("background", W.HBRUSH), ("helpId", W.DWORD), ("data", C.c_size_t)]


class AccessibleItem(C.Structure):
    # USER32 exposes this MSAAMENUINFO to accessibility clients for owner-drawn items.
    _fields_ = [("signature", W.DWORD), ("length", W.DWORD), ("text", W.LPWSTR)]


class MeasureItem(C.Structure):
    _fields_ = [(name, W.UINT) for name in ("type", "control", "id", "width", "height")] + [("data", C.c_size_t)]


class DrawItem(C.Structure):
    _fields_ = [(name, W.UINT) for name in ("type", "control", "id", "action", "state")] + [
        ("item", W.HWND), ("dc", W.HDC), ("rect", W.RECT), ("data", C.c_size_t)]


class LogFont(C.Structure):
    _fields_ = [(name, W.LONG) for name in ("height", "width", "esc", "orientation", "weight")] + [
        (name, C.c_ubyte) for name in ("italic", "underline", "strike", "charset", "out", "clip", "quality", "pitch")
    ] + [("face", W.WCHAR * 32)]


class Metrics(C.Structure):
    _fields_ = [("size", W.UINT), ("border", C.c_int), ("scrollW", C.c_int), ("scrollH", C.c_int),
                ("captionW", C.c_int), ("captionH", C.c_int), ("captionFont", LogFont),
                ("smallW", C.c_int), ("smallH", C.c_int), ("smallFont", LogFont),
                ("menuW", C.c_int), ("menuH", C.c_int), ("menuFont", LogFont), ("statusFont", LogFont),
                ("messageFont", LogFont), ("paddedBorder", C.c_int)]


class HighContrast(C.Structure):
    _fields_ = [("size", W.UINT), ("flags", W.DWORD), ("scheme", W.LPWSTR)]


def _function(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


set_menu = _function(user, "SetMenuInfo", W.BOOL, W.HMENU, C.POINTER(MenuInfo))
get_dc = _function(user, "GetDC", W.HDC, W.HWND)
release_dc = _function(user, "ReleaseDC", C.c_int, W.HWND, W.HDC)
fill = _function(user, "FillRect", C.c_int, W.HDC, C.POINTER(W.RECT), W.HBRUSH)
draw_text = _function(user, "DrawTextW", C.c_int, W.HDC, W.LPCWSTR, C.c_int, C.POINTER(W.RECT), W.UINT)
select = _function(gdi, "SelectObject", W.HANDLE, W.HDC, W.HANDLE)
delete = _function(gdi, "DeleteObject", W.BOOL, W.HANDLE)
create_brush = _function(gdi, "CreateSolidBrush", W.HBRUSH, W.DWORD)
create_font = _function(gdi, "CreateFontIndirectW", W.HFONT, C.POINTER(LogFont))
set_color = _function(gdi, "SetTextColor", W.DWORD, W.HDC, W.DWORD)
set_bk_mode = _function(gdi, "SetBkMode", C.c_int, W.HDC, C.c_int)
monitor_at = _function(user, "MonitorFromPoint", W.HANDLE, W.POINT, W.DWORD)
monitor_dpi = _function(C.WinDLL("shcore"), "GetDpiForMonitor", C.c_long, W.HANDLE, C.c_int,
                        C.POINTER(W.UINT), C.POINTER(W.UINT))
metrics_for_dpi = _function(user, "SystemParametersInfoForDpi", W.BOOL, W.UINT, W.UINT, W.LPVOID, W.UINT, W.UINT)


def colorref(value):
    return int.from_bytes(bytes.fromhex(value[1:]), "little")


def _high_contrast():
    settings = HighContrast(size=C.sizeof(HighContrast))
    user.SystemParametersInfoW(0x42, settings.size, C.byref(settings), 0)
    return bool(settings.flags & 1)


class Popup:
    def __init__(self, items, palette, point):
        self.rows = {}
        self.brushes = {}
        self.font = None
        self.menu = None
        self.colors = {name: colorref(value) for name, value in palette.items()}
        try:
            self.brushes = {name: create_brush(self.colors[name]) for name in ("surface", "hover", "line", "accent", "muted")}
            dx, dy = W.UINT(96), W.UINT(96)
            monitor_dpi(monitor_at(point, 2), 0, C.byref(dx), C.byref(dy))
            self.dpi = dx.value or 96
            metrics = Metrics(size=C.sizeof(Metrics))
            metrics_for_dpi(0x29, metrics.size, C.byref(metrics), 0, self.dpi)  # SPI_GETNONCLIENTMETRICS
            self.font = create_font(C.byref(metrics.menuFont))
            self.menu = win32.CreatePopupMenu()
            info = MenuInfo(size=C.sizeof(MenuInfo), mask=0x12, style=0x80000000, background=self.brushes["surface"])
            set_menu(self.menu, C.byref(info))  # MIM_BACKGROUND | MIM_STYLE, MNS_NOCHECK
            self.items = list(items)
            self.width, self.height = self.px(166), self.px(34)
            dc = get_dc(None)
            if not dc:
                raise OSError("GetDC returned null")
            original = select(dc, self.font)
            try:
                for i, item in enumerate(self.items, 1):
                    separator = item is Menu.SEPARATOR
                    label = "" if separator else item.text
                    data = AccessibleItem(0xAA0DF00D, len(label.encode("utf-16-le")) // 2, label)
                    self.rows[C.addressof(data)] = data
                    bounds = W.RECT()
                    draw_text(dc, label, -1, C.byref(bounds), 0xC20)  # DT_CALCRECT | SINGLELINE | NOPREFIX
                    self.width = max(self.width, bounds.right + self.px(52))
                    self.height = max(self.height, bounds.bottom + self.px(10))
                    state = 0
                    if not separator:
                        state |= win32.MFS_DEFAULT if item.default else 0
                        state |= win32.MFS_CHECKED if item.checked else 0
                        state |= win32.MFS_DISABLED if not item.enabled else 0
                    mi = win32.MENUITEMINFO(cbSize=C.sizeof(win32.MENUITEMINFO),
                        fMask=win32.MIIM_FTYPE | win32.MIIM_ID | win32.MIIM_DATA | win32.MIIM_STATE | win32.MIIM_STRING,
                        fType=win32.MFT_OWNERDRAW | (win32.MFT_SEPARATOR if separator else 0),
                        fState=state, wID=i, dwItemData=C.addressof(data), dwTypeData=label)
                    win32.InsertMenuItem(self.menu, i-1, True, C.byref(mi))
            finally:
                select(dc, original)
                release_dc(None, dc)
        except BaseException:
            self.close()
            raise

    def px(self, value):
        return max(1, round(value * self.dpi / 96))

    def measure(self, _wparam, lparam):
        row = MeasureItem.from_address(lparam)
        if row.data not in self.rows:
            return 0
        row.width = self.width
        row.height = self.height if self.rows[row.data].text else self.px(9)
        return 1

    def draw(self, _wparam, lparam):
        row = DrawItem.from_address(lparam)
        if row.data not in self.rows:
            return 0
        r, dc = row.rect, row.dc
        label = self.rows[row.data].text
        fill(dc, C.byref(r), self.brushes["surface"])
        if not label:
            y = (r.top + r.bottom)//2
            line = W.RECT(r.left + self.px(12), y, r.right - self.px(12), y + self.px(1))
            fill(dc, C.byref(line), self.brushes["line"])
            return 1
        disabled = row.state & (ODS_DISABLED | ODS_GRAYED)
        selected = row.state & ODS_SELECTED
        if selected:
            inset = W.RECT(r.left+self.px(3), r.top+self.px(1), r.right-self.px(3), r.bottom-self.px(1))
            fill(dc, C.byref(inset), self.brushes["hover"])
            mark = W.RECT(inset.left, inset.top+self.px(7), inset.left+self.px(3), inset.bottom-self.px(7))
            fill(dc, C.byref(mark), self.brushes["muted" if disabled else "accent"])
        old = select(dc, self.font)
        old_mode = set_bk_mode(dc, 1)  # TRANSPARENT
        old_color = set_color(dc, self.colors["muted" if disabled else "text"])
        text = W.RECT(r.left+self.px(32), r.top, r.right-self.px(10), r.bottom)
        draw_text(dc, label, -1, C.byref(text), 0x824)  # DT_NOPREFIX | SINGLELINE | VCENTER
        if row.state & ODS_CHECKED:
            tick = W.RECT(r.left+self.px(10), r.top, text.left, r.bottom)
            set_color(dc, self.colors["accent"])
            draw_text(dc, "✓", 1, C.byref(tick), 0x824)
        set_color(dc, old_color)
        set_bk_mode(dc, old_mode)
        select(dc, old)
        return 1

    def close(self):
        if self.menu:
            win32.DestroyMenu(self.menu)
            self.menu = None
        if self.font:
            delete(self.font)
            self.font = None
        for brush in list(self.brushes.values()):
            if brush:
                delete(brush)
        self.brushes.clear()


class ThemedTrayIcon(Icon):
    palette = DEFAULT
    _popup = None
    _last_click = 0

    def _on_notify(self, wparam, lparam):
        if lparam == win32.WM_LBUTTONUP:
            # Explorer sends two releases for a double-click. Toggle once.
            now = time.monotonic()
            if now - self._last_click <= user.GetDoubleClickTime()/1000:
                self._last_click = 0
                return
            self._last_click = now
        if lparam != win32.WM_RBUTTONUP:
            return super()._on_notify(wparam, lparam)
        if _high_contrast():
            self.update_menu()
            return super()._on_notify(wparam, lparam)
        point = W.POINT()
        win32.GetCursorPos(C.byref(point))
        self.show_popup(point)

    def show_popup(self, point):
        if self._popup is not None:
            return
        win32.SetForegroundWindow(self._hwnd)
        popup = self._popup = Popup(self.menu, self.palette, point)
        self._message_handlers[WM_MEASUREITEM] = popup.measure
        self._message_handlers[WM_DRAWITEM] = popup.draw
        try:
            choice = win32.TrackPopupMenuEx(popup.menu,
                win32.TPM_RIGHTALIGN | win32.TPM_BOTTOMALIGN | win32.TPM_RETURNCMD | win32.TPM_RIGHTBUTTON,
                point.x, point.y, self._hwnd, None)
        finally:
            self._message_handlers.pop(WM_MEASUREITEM, None)
            self._message_handlers.pop(WM_DRAWITEM, None)
            self._popup = None
            popup.close()
            win32.PostMessage(self._hwnd, 0, 0, 0)
        if choice and popup.items[choice-1].enabled:
            popup.items[choice-1](self)
