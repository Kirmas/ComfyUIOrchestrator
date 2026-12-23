"""Pictures of this PC's screen or of one window, with nothing but the Windows
API (ctypes). PrintWindow asks the window's own composed picture, so a covered
window works too; a minimised one has none."""
import ctypes
import struct
import zlib
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # real pixels on a scaled screen
except (AttributeError, OSError):
    user32.SetProcessDPIAware()

HANDLE = ctypes.c_void_p
for lib, name, res, args in (
    (user32, "GetDC", HANDLE, [HANDLE]),
    (user32, "GetWindowDC", HANDLE, [HANDLE]),
    (user32, "ReleaseDC", ctypes.c_int, [HANDLE, HANDLE]),
    (user32, "PrintWindow", wintypes.BOOL, [HANDLE, HANDLE, wintypes.UINT]),
    (user32, "GetWindowRect", wintypes.BOOL, [HANDLE, ctypes.POINTER(wintypes.RECT)]),
    (user32, "GetWindowTextLengthW", ctypes.c_int, [HANDLE]),
    (user32, "GetWindowTextW", ctypes.c_int, [HANDLE, wintypes.LPWSTR, ctypes.c_int]),
    (user32, "IsWindowVisible", wintypes.BOOL, [HANDLE]),
    (user32, "IsIconic", wintypes.BOOL, [HANDLE]),
    (gdi32, "CreateCompatibleDC", HANDLE, [HANDLE]),
    (gdi32, "CreateCompatibleBitmap", HANDLE, [HANDLE, ctypes.c_int, ctypes.c_int]),
    (gdi32, "SelectObject", HANDLE, [HANDLE, HANDLE]),
    (gdi32, "DeleteObject", wintypes.BOOL, [HANDLE]),
    (gdi32, "DeleteDC", wintypes.BOOL, [HANDLE]),
    (gdi32, "SetStretchBltMode", ctypes.c_int, [HANDLE, ctypes.c_int]),
    (gdi32, "StretchBlt", wintypes.BOOL, [HANDLE] + [ctypes.c_int] * 4 + [HANDLE] + [ctypes.c_int] * 4 + [wintypes.DWORD]),
    (gdi32, "GetDIBits", ctypes.c_int, [HANDLE, HANDLE, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]),
    (dwmapi, "DwmGetWindowAttribute", ctypes.c_long, [HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]),
):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = res, args

SRCCOPY, HALFTONE, RENDER_FULL_CONTENT, CLOAKED = 0x00CC0020, 4, 2, 14


def windows() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            hidden = wintypes.DWORD()  # Store apps keep invisible windows around
            dwmapi.DwmGetWindowAttribute(hwnd, CLOAKED, ctypes.byref(hidden), 4)
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            if not hidden.value and r.right - r.left > 100 and r.bottom - r.top > 100:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(each, 0)
    return [w for w in found if w[1] != "Program Manager"]


def window_titles() -> list[str]:
    return [title for _, title in windows()]


def capture(title: str | None = None, max_side: int = 2560) -> bytes:
    """PNG of the window whose title is (or contains) `title`, or of all screens."""
    hwnd = None
    if title:
        known = windows()
        hwnd = next((h for h, t in known if t == title), None) or next((h for h, t in known if title.lower() in t.lower()), None)
        if hwnd is None:
            raise ValueError(f"No open window called {title!r} (a minimised one cannot be seen)")
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        x, y, w, h = 0, 0, r.right - r.left, r.bottom - r.top
    else:
        x, y, w, h = (user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))  # all monitors together
    scale = min(1.0, max_side / max(w, h))
    tw, th = max(1, int(w * scale)), max(1, int(h * scale))
    screen = user32.GetDC(None)
    full, small = gdi32.CreateCompatibleDC(screen), gdi32.CreateCompatibleDC(screen)
    full_bmp, small_bmp = gdi32.CreateCompatibleBitmap(screen, w, h), gdi32.CreateCompatibleBitmap(screen, tw, th)
    old_full, old_small = gdi32.SelectObject(full, full_bmp), gdi32.SelectObject(small, small_bmp)
    try:
        if hwnd:
            ok = user32.PrintWindow(hwnd, full, RENDER_FULL_CONTENT)
        else:
            ok = gdi32.StretchBlt(full, 0, 0, w, h, screen, x, y, w, h, SRCCOPY)
        if not ok:
            raise OSError("Windows refused the picture (is the PC locked?)")
        gdi32.SetStretchBltMode(small, HALFTONE)
        gdi32.StretchBlt(small, 0, 0, tw, th, full, 0, 0, w, h, SRCCOPY)
        gdi32.SelectObject(small, old_small)  # GetDIBits wants the bitmap free
        header = struct.pack("<IiiHHIIiiII", 40, tw, -th, 1, 32, 0, 0, 0, 0, 0, 0)
        pixels = ctypes.create_string_buffer(tw * th * 4)
        if not gdi32.GetDIBits(screen, small_bmp, 0, th, pixels, ctypes.create_string_buffer(header, 64), 0):
            raise OSError("Windows did not give the picture's pixels")
    finally:
        gdi32.SelectObject(full, old_full)
        for obj in (full_bmp, small_bmp):
            gdi32.DeleteObject(obj)
        for dc in (full, small):
            gdi32.DeleteDC(dc)
        user32.ReleaseDC(None, screen)
    return png(tw, th, pixels.raw)


def png(w: int, h: int, bgrx: bytes) -> bytes:
    rgb = bytearray(w * h * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgrx[2::4], bgrx[1::4], bgrx[0::4]
    row = w * 3
    lines = b"".join(b"\0" + rgb[i * row:(i + 1) * row] for i in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(lines, 3)) + chunk(b"IEND", b"")
