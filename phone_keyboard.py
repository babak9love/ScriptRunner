import ctypes, hashlib, json, os, socket, subprocess, tempfile, threading, time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

PORT = 8765
user32 = ctypes.windll.user32
KEYUP, UNICODE = 0x2, 0x4


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def send(vk=0, scan=0, flags=0):
    i = INPUT(type=1)
    i.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))


def press(vk):
    send(vk)
    send(vk, 0, KEYUP)


kernel32 = ctypes.windll.kernel32
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]


user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
OWN_SEQ = 0  # clipboard sequence number after our own writes (avoids echo)


IMG_BUSY = threading.Event()   # set while an image is being put on the clipboard


def get_clipboard():
    """Returns text, "" if clipboard has no text, None if it couldn't be opened."""
    if IMG_BUSY.is_set():
        return None
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return None
    try:
        h = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not h:
            return ""
        ptr = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def set_clipboard(s):
    s = s.replace("\r\n", "\n").replace("\n", "\r\n")
    data = (s + "\0").encode("utf-16-le")
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        ptr = kernel32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h)
        user32.SetClipboardData(13, h)  # CF_UNICODETEXT
    finally:
        user32.CloseClipboard()
    global OWN_SEQ
    OWN_SEQ = user32.GetClipboardSequenceNumber()
    return True


HISTORY = []          # copies seen while this script runs, newest first
HLOCK = threading.Lock()


def remember(text):
    if not text or not text.strip():
        return
    HIDDEN.discard(text)
    with HLOCK:
        if text in HISTORY:
            HISTORY.remove(text)
        HISTORY.insert(0, text)
        del HISTORY[200:]


def watcher():
    last = -1
    while True:
        try:
            seq = user32.GetClipboardSequenceNumber()
            if seq != last:
                txt = get_clipboard()
                if txt is not None:
                    last = seq
                    remember(txt)
                    if txt == "" and seq != OWN_SEQ and clipboard_has_image():
                        png = clipboard_image_png()
                        if png:
                            add_image(png)
        except Exception:
            pass
        time.sleep(0.5)


def win_history():
    """Windows clipboard history (Win+V). Returns a list, or None if unavailable."""
    try:
        import asyncio
        from winrt.windows.applicationmodel.datatransfer import (
            Clipboard, StandardDataFormats, ClipboardHistoryItemsResultStatus)
    except Exception:
        return None

    async def run():
        res = await Clipboard.get_history_items_async()
        if res.status != ClipboardHistoryItemsResultStatus.SUCCESS:
            return None
        out = []
        for it in res.items:
            c = it.content
            if c.contains(StandardDataFormats.text):
                out.append(await c.get_text_async())
        return out

    try:
        return asyncio.run(run())
    except Exception:
        return None


HIDDEN = set()        # texts removed from the phone's list even if Windows refused to delete them


def _clip_empty():
    global OWN_SEQ
    for _ in range(10):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
            finally:
                user32.CloseClipboard()
            OWN_SEQ = user32.GetClipboardSequenceNumber()
            return True
        time.sleep(0.02)
    return False


def delete_text(text):
    """Removes a text entry from this script's list, from the Windows clipboard
    history (Win+V) and, if it is what's on the clipboard right now, empties it.
    Returns (windows_ok, error_text)."""
    import traceback
    with HLOCK:
        while text in HISTORY:
            HISTORY.remove(text)
    win_ok, err = False, ""
    try:
        import asyncio
        from winrt.windows.applicationmodel.datatransfer import (
            Clipboard, StandardDataFormats, ClipboardHistoryItemsResultStatus)

        async def run():
            res = await Clipboard.get_history_items_async()
            if res.status != ClipboardHistoryItemsResultStatus.SUCCESS:
                return "history status: %s" % res.status
            found = False
            for it in list(res.items):
                c = it.content
                if c.contains(StandardDataFormats.text) and await c.get_text_async() == text:
                    found = True
                    if not Clipboard.delete_item_from_history(it):
                        return "Windows refused to delete the item"
            return "" if found else "item not found in Windows history"

        err = asyncio.run(run())
        win_ok = not err
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, e)
        traceback.print_exc()
    if not win_ok:
        print("delete_text: %s" % err)
    try:
        if get_clipboard() == text:
            _clip_empty()
    except Exception:
        pass
    if not win_ok:
        HIDDEN.add(text)      # at least hide it from the phone's list
    return win_ok, err


def delete_all():
    """Clears the PC clipboard, its Windows history (unpinned items) and this script's lists.
    Returns (windows_ok, error_text)."""
    import traceback
    global IMG_VER
    win_items = win_history() or []
    with HLOCK:
        HISTORY.clear()
    win_ok, err = False, ""
    try:
        import asyncio
        from winrt.windows.applicationmodel.datatransfer import (
            Clipboard, ClipboardHistoryItemsResultStatus)

        async def run():
            # First try the official clear method (clears all unpinned items)
            try:
                if Clipboard.clear_history():
                    return ""   # success
            except Exception:
                pass

            # Fallback: delete remaining items one by one
            res = await Clipboard.get_history_items_async()
            if res.status != ClipboardHistoryItemsResultStatus.SUCCESS:
                return "history status: %s" % res.status

            failed = 0
            for it in list(res.items):
                try:
                    if not Clipboard.delete_item_from_history(it):
                        failed += 1
                except Exception:
                    failed += 1

            if failed:
                return "%d item(s) could not be deleted (probably pinned)" % failed
            return ""

        err = asyncio.run(run())
        win_ok = not err
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, e)
        traceback.print_exc()

    if not win_ok:
        print("delete_all: %s" % err)
        HIDDEN.update(x for x in win_items if x)

    _clip_empty()
    with ILOCK:
        names = list(IMAGES)
        del IMAGES[:]
        IMG_VER += 1
    for n in names:
        try:
            os.remove(os.path.join(IMG_DIR, n))
        except OSError:
            pass
    return win_ok, err


def delete_image(name):
    global IMG_VER
    with ILOCK:
        if name not in IMAGES:
            return
        IMAGES.remove(name)
        IMG_VER += 1
    try:
        os.remove(os.path.join(IMG_DIR, name))
    except OSError:
        pass


# ---------------------------------------------------------------- images <-> clipboard
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
IMG_CACHE = (0, b"")   # (clipboard sequence number, PNG bytes)

PS_SET = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
function New-Files {
  $f = New-Object System.Collections.Specialized.StringCollection
  [void]$f.Add($env:IMGPATH)
  return ,$f
}
$d = New-Object System.Windows.Forms.DataObject
$bmp = $null
$ms = $null
$mode = 'file'
try {
  $img = [System.Drawing.Image]::FromFile($env:IMGPATH)
  try {
    # a 50 MP photo becomes a ~200 MB bitmap, which can freeze the Windows clipboard:
    # above ~24 MP only the original file goes on the clipboard
    if ([long]$img.Width * [long]$img.Height -le 24000000) {
      if ($img.PropertyIdList -contains 0x0112) {
        switch ($img.GetPropertyItem(0x0112).Value[0]) {
          3 { $img.RotateFlip('Rotate180FlipNone') }
          6 { $img.RotateFlip('Rotate90FlipNone') }
          8 { $img.RotateFlip('Rotate270FlipNone') }
        }
      }
      $bmp = New-Object System.Drawing.Bitmap($img)
    }
  } finally { $img.Dispose() }
  if ($bmp) {
    $d.SetImage($bmp)
    $mode = 'image'
  }
} catch { if ($bmp) { $bmp.Dispose() }; $bmp = $null; $mode = 'file' }
# only when the picture can't be put on the clipboard as a picture: the original file instead
if ($mode -eq 'file') { $d.SetFileDropList((New-Files)) }
try {
  try { [System.Windows.Forms.Clipboard]::SetDataObject($d, $true, 10, 300) }
  catch {
    if ($mode -ne 'image') { throw }
    # too big to render as a picture: keep the original file on the clipboard
    $d2 = New-Object System.Windows.Forms.DataObject
    $d2.SetFileDropList((New-Files))
    [System.Windows.Forms.Clipboard]::SetDataObject($d2, $true, 10, 300)
    $mode = 'file'
  }
} finally { if ($bmp) { $bmp.Dispose() }; if ($ms) { $ms.Dispose() } }
Write-Output $mode
"""

PS_GET = r"""
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$i = [System.Windows.Forms.Clipboard]::GetImage()
if ($i -eq $null) { exit 3 }
$i.Save($env:OUTPATH, [System.Drawing.Imaging.ImageFormat]::Png)
$i.Dispose()
"""


def mark_own():
    global OWN_SEQ
    OWN_SEQ = user32.GetClipboardSequenceNumber()


def run_ps(script, env_extra, timeout=40):
    fd, ps = tempfile.mkstemp(suffix=".ps1")
    os.write(fd, script.encode("utf-8-sig"))
    os.close(fd)
    try:
        return subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass", "-File", ps],
            env=dict(os.environ, **env_extra), capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout, creationflags=0x08000000)  # CREATE_NO_WINDOW
    finally:
        try:
            os.remove(ps)
        except OSError:
            pass


SENT_DIR = os.path.join(tempfile.gettempdir(), "PhoneKeyboard", "sent")
IMG_DIR = os.path.join(tempfile.gettempdir(), "PhoneKeyboard", "pc")
def desktop_dir():
    """The real Desktop folder (also when Windows redirects it, e.g. to OneDrive)."""
    try:
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and buf.value:  # CSIDL_DESKTOPDIRECTORY
            return buf.value
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


FILE_DIR = os.path.join(desktop_dir(), "PhoneKeyboard")
os.makedirs(FILE_DIR, exist_ok=True)
MAX_TRANSFER = 8 * 1024 * 1024 * 1024  # 8 GiB per file; streamed in chunks
os.makedirs(SENT_DIR, exist_ok=True)
os.makedirs(IMG_DIR, exist_ok=True)
IMAGES = []            # PNGs copied on the PC, newest first (file names in IMG_DIR)
IMG_VER = 0
ILOCK = threading.Lock()
LAST_HASH = ""


def image_ext(b):
    if b[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if b[:4] == b"GIF8":
        return ".gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return ".webp"
    if b[4:8] == b"ftyp":
        return ".heic"
    return ".img"


def add_image(png):
    """Remember an image copied on the PC so the phone can list it."""
    global IMG_VER, LAST_HASH
    h = hashlib.md5(png).hexdigest()
    if h == LAST_HASH:
        return
    LAST_HASH = h
    name = "img_%d.png" % int(time.time() * 1000)
    with open(os.path.join(IMG_DIR, name), "wb") as f:
        f.write(png)
    with ILOCK:
        IMAGES.insert(0, name)
        old = IMAGES[12:]
        del IMAGES[12:]
        IMG_VER += 1
    for o in old:
        try:
            os.remove(os.path.join(IMG_DIR, o))
        except OSError:
            pass


def image_to_clipboard(data):
    """Puts the image on the Windows clipboard without re-compressing it.
    The original file is kept too, so apps that paste files get the exact original.
    Returns (ok, "image" | "file" | error message)."""
    path = os.path.join(SENT_DIR, "photo_%d%s" % (int(time.time() * 1000), image_ext(data)))
    with open(path, "wb") as f:
        f.write(data)
    IMG_BUSY.set()
    t0 = time.time()
    print("Image received: %d KB" % (len(data) // 1024))
    try:
        r = run_ps(PS_SET, {"IMGPATH": path}, timeout=90)
        mark_own()
        if r.returncode != 0:
            msg = (r.stderr or r.stdout or "PowerShell failed").strip()
            print("Image error:", msg[:500])
            return False, msg[:300]
        lines = (r.stdout or "").strip().splitlines()
        mode = lines[-1].strip() if lines else "image"
        print("Clipboard ready (%s) in %.1f s" % (mode, time.time() - t0))
        return True, mode
    except subprocess.TimeoutExpired:
        print("Image error: Windows took more than 90 s to accept the image")
        return False, "Windows took too long to accept the image"
    except Exception as e:
        print("Image error:", e)
        return False, str(e)[:300]
    finally:
        IMG_BUSY.clear()
        try:
            keep = sorted(os.listdir(SENT_DIR))[-5:]
            for n in os.listdir(SENT_DIR):
                if n not in keep:
                    os.remove(os.path.join(SENT_DIR, n))
        except OSError:
            pass


def clipboard_has_image():
    return bool(user32.IsClipboardFormatAvailable(8) or user32.IsClipboardFormatAvailable(17))


def clipboard_image_png():
    """The image currently on the clipboard as a lossless PNG, or None."""
    global IMG_CACHE
    seq = user32.GetClipboardSequenceNumber()
    if IMG_CACHE[0] == seq and IMG_CACHE[1]:
        return IMG_CACHE[1]
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        r = run_ps(PS_GET, {"OUTPATH": path})
        if r.returncode != 0:
            return None
        with open(path, "rb") as f:
            png = f.read()
        IMG_CACHE = (seq, png)
        return png
    except Exception:
        return None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def ctrl_v():
    send(0x11)
    press(0x56)
    send(0x11, 0, KEYUP)


EXT_KEYS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5D, 0x6F, 0x90}


def key_action(d):
    """Press one key (virtual-key code) while holding the given modifier keys.
    Without "vk" the modifiers are just tapped (e.g. Win alone opens the Start menu)."""
    mods = [int(m) for m in d.get("mods", [])]
    vk = d.get("vk")
    act = d.get("action")
    if act in ("down", "up") and vk is not None:      # hold / release a key (real-keyboard style)
        vk = int(vk)
        fl = 0x1 if vk in EXT_KEYS else 0
        send(vk, 0, fl | (KEYUP if act == "up" else 0))
        return
    for m in mods:
        send(m, 0, 0x1 if m in EXT_KEYS else 0)
    if mods:
        time.sleep(0.02)
    if vk is not None:
        vk = int(vk)
        fl = 0x1 if vk in EXT_KEYS else 0
        send(vk, 0, fl)
        send(vk, 0, fl | KEYUP)
    if mods:
        time.sleep(0.02)
    for m in reversed(mods):
        send(m, 0, (0x1 if m in EXT_KEYS else 0) | KEYUP)


user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
user32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_int, wintypes.UINT, ctypes.c_void_p]
LEGEND_VKS = (list(range(0x30, 0x3A)) + list(range(0x41, 0x5B)) +
              [0xC0, 0xBD, 0xBB, 0xDB, 0xDD, 0xDC, 0xBA, 0xDE, 0xBC, 0xBE, 0xBF])


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
                ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
                ("rcCaret", wintypes.RECT)]


def _fg_layout():
    """Keyboard layout of the window that really has the keyboard focus on the PC."""
    hwnd = user32.GetForegroundWindow()
    try:
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetGUIThreadInfo(0, ctypes.byref(info)):
            hwnd = info.hwndFocus or info.hwndActive or hwnd
    except Exception:
        pass
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    return user32.GetKeyboardLayout(tid)


def pc_layout_is_persian():
    """True when the focused window on the PC currently uses the Persian keyboard layout."""
    try:
        return ((_fg_layout() or 0) & 0xFFFF) == 0x0429
    except Exception:
        return False


def _legends_for(hkl):
    buf = ctypes.create_unicode_buffer(8)
    out = {}
    for vk in LEGEND_VKS:
        sc = user32.MapVirtualKeyExW(vk, 0, hkl)
        pair = []
        for shift in (False, True):
            state = (ctypes.c_ubyte * 256)()
            if shift:
                state[0x10] = 0x80
            n = user32.ToUnicodeEx(vk, sc, state, buf, 8, 0x4, hkl)  # 0x4: keep keyboard state
            ch = "" if n == 0 else (buf.value[:n] if n > 0 else buf.value[:1])
            pair.append(ch if ch.isprintable() else "")
        out[str(vk)] = pair
    return out


_LEGEND_MAPS = None


def pc_layout_maps():
    """What every key types on the English and on the Persian layout (fixed, so the phone can
    show the right legends even when the PC's current language can't be read reliably)."""
    global _LEGEND_MAPS
    if _LEGEND_MAPS is None:
        try:
            user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
            user32.LoadKeyboardLayoutW.argtypes = [ctypes.c_wchar_p, wintypes.UINT]
            maps = {}
            for name, klid in (("en", "00000409"), ("fa", "00000429")):
                hkl = user32.LoadKeyboardLayoutW(klid, 0x80)   # 0x80: KLF_NOTELLSHELL
                maps[name] = _legends_for(hkl)
            _LEGEND_MAPS = maps
        except Exception:
            return None
    return _LEGEND_MAPS


def select_all_delete():
    send(0x11)
    press(0x41)  # A
    send(0x11, 0, KEYUP)
    time.sleep(0.05)
    press(0x2E)  # Delete


user32.mouse_event.argtypes = [wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_size_t]


def mouse(flags, dx=0, dy=0, data=0):
    user32.mouse_event(flags, dx, dy, data, 0)


def mouse_action(d):
    dx, dy = int(d.get("dx", 0)), int(d.get("dy", 0))
    if dx or dy:
        mouse(0x0001, dx, dy)          # MOVE (relative)
    s = int(d.get("scroll", 0))
    if s:
        mouse(0x0800, 0, 0, s)         # WHEEL
    h = int(d.get("hscroll", 0))
    if h:
        mouse(0x1000, 0, 0, h)         # HWHEEL (positive = right)
    c = d.get("click")
    if c == "left":
        mouse(0x0002); mouse(0x0004)
    elif c == "right":
        mouse(0x0008); mouse(0x0010)
    elif c == "double":
        for _ in range(2):
            mouse(0x0002); mouse(0x0004); time.sleep(0.05)
    elif c in ("end", "home"):
        vk = 0x23 if c == "end" else 0x24      # VK_END / VK_HOME (extended keys)
        send(0x11)
        send(vk, 0, 0x1)
        send(vk, 0, 0x1 | KEYUP)
        send(0x11, 0, KEYUP)
    elif c == "back":
        mouse(0x0080, 0, 0, 1); mouse(0x0100, 0, 0, 1)      # XBUTTON1
    elif c == "forward":
        mouse(0x0080, 0, 0, 2); mouse(0x0100, 0, 0, 2)      # XBUTTON2
    elif c == "down":
        mouse(0x0002)
    elif c == "up":
        mouse(0x0004)


# Seconds to wait after every typed character. Notepad (and other apps) mix up Unicode key
# events that arrive too close together: letters get replaced by the last letter of the word.
# If text still comes out wrong, raise this (0.02, 0.03); to type faster, lower it.
TYPE_DELAY = 0.014


def type_text(s):
    for ch in s:
        if ch == "\n":
            press(0x0D)
            time.sleep(TYPE_DELAY)
            continue
        data = ch.encode("utf-16-le")
        for k in range(0, len(data), 2):
            unit = int.from_bytes(data[k:k + 2], "little")
            send(0, unit, UNICODE)
            time.sleep(0.003)
            send(0, unit, UNICODE | KEYUP)
        time.sleep(TYPE_DELAY)


PAGE = """<!doctype html><html dir="ltr"><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta charset="utf-8"><title>Phone Keyboard</title>
<style>
*{box-sizing:border-box}
body{margin:0;padding:20px;background:#0e1116;color:#e8eaed;
font-family:system-ui,"Segoe UI",Roboto,sans-serif}
button{font:inherit;cursor:pointer;border:0;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
.top h1{font-size:20px;font-weight:600;margin:0}
#st{font-size:13px;color:#3ddc97;background:#123325;padding:6px 12px;border-radius:99px}
.tabs{display:flex;background:#171b22;border-radius:14px;padding:4px;margin-bottom:16px}
.tabs button{flex:1;height:44px;border-radius:11px;background:transparent;color:#8b93a1;font-size:15px}
.tabs button.on{background:#3ddc97;color:#06281a;font-weight:600}
.card{background:#171b22;border-radius:18px;padding:16px;margin-bottom:16px}
.lbl{font-size:12px;color:#8b93a1;margin-bottom:10px}
#settings{display:none;position:fixed;inset:0;z-index:60;background:rgba(0,0,0,.6);align-items:center;justify-content:center;padding:20px}
#settings .dlg{width:100%;max-width:440px;max-height:85vh;overflow-y:auto;margin:0;box-shadow:0 10px 40px rgba(0,0,0,.6)}
.dlghead{display:flex;justify-content:space-between;align-items:center;font-size:18px;font-weight:600;margin-bottom:14px}
.dlgx{width:36px;height:36px;border-radius:50%;background:#222833;color:#e8eaed;font-size:16px}
.lbl.sec{font-size:14px;font-weight:600;color:#3ddc97;padding-bottom:6px;border-bottom:1px solid #2c3340}
textarea{width:100%;height:32vh;font-size:19px;line-height:1.8;background:transparent;
color:#e8eaed;border:0;outline:0;resize:none;padding:0;font-family:inherit}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
#pcov{display:none;position:fixed;inset:0;z-index:55;background:#0e1116;overflow:hidden}
#pcrot{position:absolute;inset:0;display:flex;flex-direction:column;padding:6px 10px 8px;box-sizing:border-box}
.pcbar{display:flex;justify-content:space-between;align-items:center;height:34px;font-size:14px;font-weight:600;color:#8b93a1;flex:0 0 auto;margin-bottom:6px}
#pwrdlg{display:none;position:absolute;inset:0;z-index:5;background:rgba(0,0,0,.7);align-items:center;justify-content:center}
#pwrbox{background:#171b22;border-radius:14px;padding:16px;min-width:230px;display:flex;flex-direction:column;gap:9px;box-shadow:0 10px 40px rgba(0,0,0,.6)}
.pwt{font-size:16px;font-weight:600;color:#e8eaed;text-align:center;margin-bottom:4px}
.pbtn{height:44px;border-radius:10px;background:#232a36;color:#e8eaed;font-size:15px;padding:0 18px}
.pbtn.danger{background:#5a2328;color:#ffb4ab}
.pcclose{height:30px;padding:0 14px;border-radius:15px;background:#222833;color:#e8eaed;font-size:13px}
.kbp{flex:1;min-height:0;display:flex;flex-direction:column;gap:5px;user-select:none;-webkit-user-select:none;touch-action:manipulation}
.kbr{flex:1;min-height:0;display:grid;grid-template-columns:repeat(30,1fr);gap:5px}
.kbp button{height:100%;min-width:0;padding:0;border-radius:8px;font-size:15px;font-weight:500;background:#232a36;color:#e8eaed;box-shadow:0 2px 0 #11151c;display:flex;align-items:center;justify-content:center}
.kbp button.toggle-on{background:#3ddc97;color:#06281a}
.kbp button svg{display:block;flex:0 0 auto}
.kbp button:active{background:#344055;transform:translateY(1px);box-shadow:none}
.kbp button.mod{background:#2c3544;font-size:13px}
.kbp button.on{background:#3ddc97;color:#06281a}
.kbp button{position:relative}
.kbp button .m{font-size:18px}
.kbp button .s{position:absolute;top:2px;right:4px;font-size:10px;line-height:1;opacity:.65;font-weight:400}
.kbp button .s.w{font-size:7px}
.kbp button.lock{box-shadow:inset 0 0 0 2px #06281a,0 0 0 2px #3ddc97}
.btn{height:52px;border-radius:14px;background:#222833;color:#e8eaed;font-weight:500;font-size:15px}
.pri{background:#3ddc97;color:#06281a;font-weight:600}
.dng{color:#ff8a80}
#padwrap{height:58vh;background:#171b22;border:2px dashed #2c3340;border-radius:18px;
overflow:hidden;display:flex;flex-direction:column}
.nav{display:flex;gap:10px;padding:10px;border-bottom:1px dashed #2c3340}
.nb{flex:1;height:44px;border-radius:12px;background:#222833;color:#e8eaed;font-size:15px;font-weight:500;
touch-action:none;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
#pad{flex:1;touch-action:none;display:flex;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
#pad .half{flex:1;display:flex;align-items:center;justify-content:center;padding:16px;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;
color:#5d6572;font-size:14px;pointer-events:none}
#pad .half+.half{border-left:1px dashed #2c3340}
.hint{margin-top:10px;font-size:13px;line-height:1.6;color:#8b93a1;text-align:center}
#pastebox{min-height:84px;border-radius:12px;background:#0e1116;padding:12px;outline:0;
font-size:15px;color:#e8eaed;word-break:break-word}
#pastebox:empty:before{content:attr(data-ph);color:#5d6572}
#pastebox img{max-width:100%;border-radius:8px}
.chk{display:flex;align-items:center;gap:10px;margin:0 0 16px;color:#8b93a1;font-size:14px}
.chk input{width:20px;height:20px;accent-color:#3ddc97}
.item{background:#171b22;border-radius:14px;padding:10px 12px 12px;margin-bottom:10px}
.item .bar{display:flex;justify-content:flex-end;gap:8px;margin-bottom:6px}
.imgarea{height:8.5em;display:flex;align-items:center;justify-content:center;
background:#0e1116;border-radius:10px;overflow:hidden}
.imgarea img{max-width:100%;max-height:100%;object-fit:contain}
.item .cp{height:34px;padding:0 14px;border-radius:10px;background:#222833;
color:#3ddc97;font-size:13px;font-weight:500}
.item .del{width:34px;height:34px;padding:0;border-radius:10px;background:#222833;color:#ff6b6b;
display:flex;align-items:center;justify-content:center}
.item .txt{max-height:8.5em;overflow-y:auto;padding:4px 8px;font-size:16px;
line-height:1.8;white-space:pre-wrap;word-break:break-word;-webkit-overflow-scrolling:touch}
.range{display:flex;align-items:center;gap:12px;margin-top:16px;color:#8b93a1;font-size:14px}
.range input{flex:1;accent-color:#3ddc97}
#hinfo{margin-top:4px;font-size:13px;color:#8b93a1}
#cs{display:none;position:fixed;left:16px;right:16px;bottom:16px;z-index:50;
background:#2a3140;color:#e8eaed;border-radius:14px;padding:14px 16px;font-size:15px;
line-height:1.5;box-shadow:0 6px 24px rgba(0,0,0,.5)}
</style></head><body>
<div class="top"><h1>Phone Keyboard</h1><div style="display:flex;align-items:center;gap:10px"><div id="st">&#9679; Ready</div>
<button id="gear" aria-label="Settings" onclick="toggleSettings()" style="width:38px;height:38px;border-radius:50%;background:#222833;color:#e8eaed;display:flex;align-items:center;justify-content:center"><svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M19.14 12.94c.04-.31.06-.63.06-.94s-.02-.63-.07-.94l2.03-1.58a.5.5 0 0 0 .12-.64l-1.92-3.32a.5.5 0 0 0-.61-.22l-2.39.96a7.03 7.03 0 0 0-1.62-.94l-.36-2.54A.48.48 0 0 0 13.9 2h-3.84a.48.48 0 0 0-.48.41l-.36 2.54c-.59.24-1.13.56-1.62.94l-2.39-.96a.48.48 0 0 0-.59.22L2.7 8.47a.48.48 0 0 0 .12.61l2.03 1.58c-.05.31-.07.63-.07.94s.02.63.07.94l-2.03 1.58a.48.48 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.48.48 0 0 0-.12-.61l-2.01-1.58zM12 15.6A3.6 3.6 0 1 1 12 8.4a3.6 3.6 0 0 1 0 7.2z"/></svg></button></div></div>
<div id="settings" onclick="if(event.target===this)toggleSettings()">
<div class="card dlg">
<div class="dlghead"><span>Settings</span><button class="dlgx" aria-label="Close" onclick="toggleSettings()">&#10005;</button></div>
<div class="lbl sec">Keyboard</div>
<label class="chk"><input type="checkbox" id="livetype"> Live typing on the PC (sends while you type; off = only with the Send button)</label>
<label class="chk"><input type="checkbox" id="syncmid" checked> Apply edits in the middle of the text on the PC (it selects all there and pastes the text again)</label>
<div class="lbl sec" style="margin-top:18px">Touchpad</div>
<div class="range" style="margin-top:0">Pointer speed <input id="spd" type="range" min="0.5" max="6" step="0.1" value="4"></div>
<div class="range">Scroll speed <input id="scrollSpd" type="range" min="0.5" max="6" step="0.1" value="3"></div>
<div class="lbl sec" style="margin-top:18px">Clipboard</div>
<label class="chk" style="margin:0"><input type="checkbox" id="autopaste"> Press Ctrl+V on the PC after sending an image</label>
</div>
</div>
<div id="pcov"><div id="pcrot">
<div class="pcbar"><span>PC keyboard</span><div style="display:flex;gap:8px"><button class="pcclose" id="pcpower" aria-label="Power" style="display:none" onclick="openPower()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:middle"><path d="M12 3v9M6.4 6.4a8 8 0 1 0 11.2 0"/></svg></button><button class="pcclose" id="pcback" style="display:none" onclick="showPage2(false)">Keys</button><button class="pcclose" onclick="closeKb()">&#10005; Close</button></div></div>
<div id="pckb" class="kbp"></div>
<div id="pckb2" class="kbp" style="display:none;flex-direction:row;gap:8px"></div>
<div id="pwrdlg"><div id="pwrbox"></div></div>
</div></div>
<div class="tabs">
<button id="b_kb" class="on" onclick="tab('kb')">Keyboard</button>
<button id="b_tp" onclick="tab('tp')">Touchpad</button>
<button id="b_cb" onclick="tab('cb')">Clipboard</button>
<button id="b_ft" onclick="tab('ft')">Files</button>
</div>
<div id="kb">
<div class="card" style="position:relative"><div class="lbl">Typed on the computer</div>
<textarea id="t" dir="auto" autofocus style="padding-bottom:64px;box-sizing:border-box"></textarea>
<div style="position:absolute;left:12px;bottom:12px;display:flex;gap:8px;align-items:center">
<button class="btn dng" style="width:auto;height:34px;padding:0 14px;font-size:13px;border-radius:17px;white-space:nowrap" onclick="clearPC()">Delete all on PC</button>
<button class="btn" id="kbclear" aria-label="Clear" style="width:34px;height:34px;padding:0;border-radius:50%;display:flex;align-items:center;justify-content:center;background:#2a1d20;color:#ff6b6b" onclick="clearAll()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M5 5l14 14M19 5L5 19"/></svg></button>
</div>
<button class="btn" id="kbopen" aria-label="PC keyboard" style="position:absolute;right:66px;bottom:12px;width:44px;height:44px;padding:0;border-radius:50%;display:flex;align-items:center;justify-content:center" onclick="openKb()"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M7 13h.01M17 13h.01M9 15.5h6"/></svg></button>
<button class="btn pri" id="kbsend" aria-label="Send" style="position:absolute;right:12px;bottom:12px;width:44px;height:44px;padding:0;border-radius:50%;display:flex;align-items:center;justify-content:center" onclick="sendHeld()"><svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M2.01 21 23 12 2.01 3 2 10l15 2-15 2z"/></svg></button></div>
</div>
<div id="tp" style="display:none">
<div id="padwrap">
<div class="nav"><button class="nb" onclick="sendMouse('back')">&#8592; Back</button><button class="nb" onclick="sendMouse('forward')">Forward &#8594;</button></div>
<div id="pad"><div class="half">Left click</div><div class="half">Right click</div></div>
<div class="nav" style="border-top:1px dashed #2c3340;border-bottom:0">
<button class="nb" id="scUp">&#8593; Scroll up</button><button class="nb" id="scDn">Scroll down &#8595;</button>
</div>
</div>
<div class="nav" style="padding:10px 12px 0;border:0">
<button class="nb" id="scL">&#8592; Scroll left</button><button class="nb" id="scR">Scroll right &#8594;</button>
</div>
<div class="hint">Slide: move &middot; Tap a side: click &middot; Hold: drag &middot; Two fingers: swipe up = end, down = start</div>
</div>
<div id="cb" style="display:none">
<div class="card" style="position:relative"><div class="lbl">Send to PC clipboard (paste or type here)</div>
<textarea id="clip" dir="auto" style="height:12vh;padding-bottom:48px;box-sizing:border-box"></textarea>
<button class="btn pri" id="clipsend" aria-label="Send" style="position:absolute;right:12px;bottom:12px;width:44px;height:44px;padding:0;border-radius:50%;display:flex;align-items:center;justify-content:center" onclick="sendClip()"><svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M2.01 21 23 12 2.01 3 2 10l15 2-15 2z"/></svg></button></div>
<div class="card" id="pastecard"><div class="lbl">Paste an image here (long-press &rarr; Paste, or tap the image in the keyboard's clipboard bar)</div>
<div id="pastebox" contenteditable="true" data-ph="Tap here, then paste the image"></div></div>
<button class="btn pri" id="appimg" style="display:none;width:100%;margin:0 0 16px" onclick="appPaste()">Send image from phone clipboard</button>
<button class="btn" style="width:100%;margin:-4px 0 16px" onclick="pickImg()">Choose image from gallery</button>
<input type="file" id="img" accept="image/*" style="display:none">
<div class="top" style="margin:4px 0 12px"><div class="lbl" style="margin:0">PC clipboard</div>
<div style="display:flex;gap:8px"><button class="btn" id="clrall" style="height:40px;padding:0 14px;color:#ff6b6b" onclick="clearClipboardHistory()">Clear all</button>
<button class="btn" style="height:40px;padding:0 14px" onclick="loadHistory();loadImages()">Refresh</button></div></div>
<div id="imgbox"></div>
<div id="hist"></div>
<div id="hinfo"></div>
</div>
<div id="ft" style="display:none">
<div class="card"><div class="lbl">Send files from phone to PC</div>
<input type="file" id="filesIn" multiple style="width:100%;margin:8px 0 12px;color:#e8eaed">
<div id="upStatus" class="hint" style="text-align:left;margin:0"></div></div>
<div class="card"><div class="top"><div class="lbl" style="margin:0">Files on PC (Desktop/PhoneKeyboard)</div>
<button class="btn" onclick="loadFiles()">Refresh</button></div><div id="pcFiles"></div></div>
<div class="hint">All file types are supported. Files are saved in the PhoneKeyboard folder on the Windows Desktop.</div>
</div>
<div id="cs"></div>
<script>
let prev='', chain=Promise.resolve();
const t=document.getElementById('t'), st=document.getElementById('st');
function setSt(ok,msg){
  st.textContent='\u25CF '+msg;
  st.style.color=ok?'#3ddc97':'#ff8a80';
  st.style.background=ok?'#123325':'#3a1a1a';
}
function post(url,body){
  chain=chain.then(()=>fetch(url,{method:'POST',body})
    .then(r=>setSt(r.ok,r.ok?'Connected':'Error '+r.status))
    .catch(()=>setSt(false,'Connection error')));
}
// `prev` is the text that is already typed on the PC. Voice typing rewrites its sentence many
// times per second, so while an IME is composing we wait until it settles, then send one diff.
const syncMid=document.getElementById('syncmid');
try{if(localStorage.getItem('syncmid')==='0')syncMid.checked=false;}catch(e){}
syncMid.addEventListener('change',()=>{try{localStorage.setItem('syncmid',syncMid.checked?'1':'0');}catch(e){}});
let flushT=null, composing=false;
const BURST=4;   // larger bursts use one clipboard paste instead of many Unicode key events
const TYPE_BATCH_MS=35; // collect rapid keystrokes before sending them to the PC
// mode: 'paste' = send the new text through the PC clipboard in one go,
//       'auto'  = same, but only when a whole chunk arrived at once (keyboard clipboard, suggestions),
//       otherwise typed character by character
function flush(mode){
  clearTimeout(flushT);
  const cur=t.value;
  let i=0;
  while(i<prev.length&&i<cur.length&&prev[i]===cur[i])i++;
  const back=[...prev.slice(i)].length;
  const add=cur.slice(i);
  const removedEverything=prev.length>0&&cur.length===0;
  const middleEdit=i<prev.length && i<cur.length;
  prev=cur;
  if(syncMid.checked){
    if(removedEverything){post('/clearall','{}');return;}
    // When an edit occurs before the end (including deleting a selection),
    // don't guess the Windows caret position. Replace the whole field instead.
    if(middleEdit){post('/kbsync',JSON.stringify({text:cur}));return;}
  }else if(middleEdit){
    return;   // switch is off: never select-all on the PC, leave it as it is
  }
  if(back)post('/type',JSON.stringify({back:back,text:''}));
  if(add){
    const viaPaste=mode==='paste'||(mode==='auto'&&[...add].length>=BURST);
    if(viaPaste)post('/kbpaste',JSON.stringify({text:add}));   // pasted, then removed from the PC clipboard
    else post('/type',JSON.stringify({back:0,text:add}));
  }
}
// Nothing is sent while typing or dictating: the text stays in the box and goes to the PC
// in one piece when the Send button is pressed (so voice typing can't scramble words).
function sendHeld(){
  clearTimeout(flushT);
  flush('paste');          // one single paste of everything that differs from the PC
  t.focus();
}
// Optional live mode (off by default): sends while typing, like before.
const liveChk=document.getElementById('livetype');
try{if(localStorage.getItem('livetype')==='1')liveChk.checked=true;}catch(e){}
liveChk.addEventListener('change',()=>{
  try{localStorage.setItem('livetype',liveChk.checked?'1':'0');}catch(e){}
  if(liveChk.checked)sendHeld();      // catch the PC up with what is already in the box
});
t.addEventListener('compositionstart',()=>{composing=true;});
t.addEventListener('compositionend',()=>{composing=false;if(liveChk.checked)flush();});
t.addEventListener('input',(e)=>{
  if(!liveChk.checked)return;
  if(e.inputType==='insertFromPaste'||e.inputType==='insertFromDrop'){
    flush('paste');return;
  }
  clearTimeout(flushT);
  if(e.isComposing||composing)flushT=setTimeout(()=>flush(),600);
  else flushT=setTimeout(()=>flush('auto'),TYPE_BATCH_MS);
});
// "Paste on PC": pastes the text that is on the PHONE's clipboard onto the PC.
// A web page cannot read the clipboard over plain http, so the ScriptRunner app does it.
function pasteText(){
  if(window.ScriptRunnerApp&&typeof ScriptRunnerApp.pasteText==='function'){
    cs.textContent='Pasting...';
    ScriptRunnerApp.pasteText(location.origin);
    return;
  }
  if(navigator.clipboard&&navigator.clipboard.readText){
    navigator.clipboard.readText().then(s=>{
      if(!s){cs.textContent='There is no text in the phone clipboard.';return;}
      post('/paste',JSON.stringify({text:s}));
      cs.textContent='Pasted on the PC';
    }).catch(()=>{cs.textContent='Could not read the phone clipboard. Long-press the box above and choose Paste.';});
    return;
  }
  cs.textContent='Long-press the box above and choose Paste. The ScriptRunner app can paste directly.';
  t.focus();
}
const clip=document.getElementById('clip'), cs=document.getElementById('cs');
let cseq=0, ct=null;
function sendClip(){
  const v=clip.value;
  if(!v.trim()){cs.textContent='Nothing to send.';return;}
  post('/setclip',JSON.stringify({text:v}));
  cs.textContent='Sent to PC clipboard';
  clip.value='';
}
function copyText(s){
  const x=document.createElement('textarea');
  x.value=s;x.style.cssText='position:fixed;left:0;top:0;opacity:0';
  document.body.appendChild(x);x.focus();x.select();
  let ok=false;try{ok=document.execCommand('copy')}catch(e){}
  document.body.removeChild(x);
  cs.textContent=ok?'Copied to phone clipboard':'Copy failed - long-press the text and choose Copy';
}
const hist=document.getElementById('hist');
async function loadHistory(){
  try{
    const d=await (await fetch('/history')).json();
    hist.textContent='';
    for(const s of d.items){
      const c=document.createElement('div');c.className='item';
      const bar=document.createElement('div');bar.className='bar';
      const cp=document.createElement('button');cp.className='cp';cp.textContent='Copy';
      cp.onclick=()=>{copyText(s);cp.textContent='Copied';setTimeout(()=>{cp.textContent='Copy'},1500)};
      bar.appendChild(cp);
      bar.appendChild(mkDel(async()=>{
        let r={ok:false,err:'no answer from the PC'};
        try{r=await (await fetch('/delhist',{method:'POST',body:JSON.stringify({text:s})})).json();}catch(e){}
        c.remove();
        cs.textContent=r.ok?'Deleted from the PC clipboard':'Hidden from the list, but Windows history kept it: '+r.err;
        loadHistory();
      }));
      const tx=document.createElement('div');tx.className='txt';tx.dir='auto';tx.textContent=s;
      c.appendChild(bar);c.appendChild(tx);hist.appendChild(c);
    }
    document.getElementById('hinfo').textContent=(d.items.length?d.items.length+' items - press Copy to copy one to the phone':'Nothing copied yet')
      +' ('+(d.source==='windows'?'Windows clipboard history':'copies since the script started')+')';
  }catch(e){document.getElementById('hinfo').textContent='Could not load the list';}
}
const imgIn=document.getElementById('img'), imgbox=document.getElementById('imgbox');
let imgPaste=false;
function pickImg(){imgIn.click();}
function sendImage(f,paste){
  return new Promise(resolve=>{
    const kb=Math.round(f.size/1024);
    cs.textContent='Uploading image ('+kb+' KB)...';
    const x=new XMLHttpRequest();
    x.open('POST','/image?paste='+(paste?1:0));
    x.setRequestHeader('Content-Type',f.type||'application/octet-stream');
    x.upload.onprogress=e=>{
      if(e.lengthComputable)cs.textContent='Uploading image ('+kb+' KB): '+Math.round(e.loaded*100/e.total)+'%';
    };
    x.upload.onload=()=>{cs.textContent='Uploaded. Waiting for the PC to put it on the clipboard...';};
    x.onload=()=>{
      if(x.status>=200&&x.status<300){
        const mode=(x.responseText||'').trim();
        cs.textContent=mode==='file'
          ?'Sent as a file (too large to paste as a picture). Paste it in a chat app or Explorer, not Paint.'
          :(paste?'Image pasted on the PC':'Image is in the PC clipboard');
      }else cs.textContent='Could not send the image: '+(x.responseText||x.status).toString().slice(0,200);
      resolve();
    };
    x.onerror=()=>{cs.textContent='Could not send the image (connection lost)';resolve();};
    x.ontimeout=()=>{cs.textContent='Could not send the image (timed out)';resolve();};
    x.timeout=180000;
    x.send(f);
  });
}
imgIn.addEventListener('change',async()=>{
  const f=imgIn.files[0];
  if(f)await sendImage(f,autopaste.checked);
  imgIn.value='';
});
const pastebox=document.getElementById('pastebox'), autopaste=document.getElementById('autopaste');
function imageFrom(dt){
  if(!dt)return null;
  for(const f of (dt.files||[]))if(f.type.startsWith('image/'))return f;
  for(const it of (dt.items||[]))if(it.kind==='file'&&it.type.startsWith('image/'))return it.getAsFile();
  return null;
}
pastebox.addEventListener('paste',e=>{
  const f=imageFrom(e.clipboardData);
  if(f){e.preventDefault();sendImage(f,autopaste.checked);}
});
pastebox.addEventListener('drop',e=>{
  const f=imageFrom(e.dataTransfer);
  if(f){e.preventDefault();sendImage(f,autopaste.checked);}
});
// inside the ScriptRunner app the page can ask the app for the phone clipboard's image
if(window.ScriptRunnerApp){
  document.getElementById('pastecard').style.display='none';
  document.getElementById('appimg').style.display='block';
}
function appPaste(){
  cs.textContent='Reading the phone clipboard...';
  try{ScriptRunnerApp.pasteImage(location.origin,autopaste.checked);}
  catch(e){cs.textContent='The app bridge failed: '+e;}
}
window.onAppImage=(ok,msg)=>{cs.textContent=msg;};
// some keyboards insert the image straight into the field as an <img>
new MutationObserver(()=>{
  pastebox.querySelectorAll('img').forEach(async im=>{
    if(im.dataset.sent)return;
    im.dataset.sent='1';
    try{
      const blob=await (await fetch(im.src)).blob();
      await sendImage(blob,autopaste.checked);
    }catch(e){cs.textContent='Could not read the pasted image';}
    im.remove();
  });
}).observe(pastebox,{childList:true,subtree:true});
let csTimer=null;
new MutationObserver(()=>{
  cs.style.display=cs.textContent?'block':'none';
  clearTimeout(csTimer);
  const bad=/^(could not|there is no|the phone|the app|bad address|error|long-press)/i.test(cs.textContent);
  csTimer=setTimeout(()=>{cs.style.display='none';},bad?3500:2500);
}).observe(cs,{childList:true,characterData:true,subtree:true});
let iv=-1;
function mkBtn(label,fn){
  const b=document.createElement('button');
  b.className='cp';b.textContent=label;b.onclick=fn;return b;
}
function saveImg(path,id){
  if(window.ScriptRunnerApp){
    cs.textContent='Saving...';
    ScriptRunnerApp.saveImage(location.origin+path,id);
    return;
  }
  fetch(path).then(r=>r.blob()).then(b=>{
    const a=document.createElement('a');
    a.href=URL.createObjectURL(b);a.download=id;
    document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(a.href),10000);
    cs.textContent='Saved';
  }).catch(()=>{cs.textContent='Could not save the image';});
}
let clrT=null;
async function clearClipboardHistory(){
  const b=document.getElementById('clrall');
  if(!clrT){
    b.textContent='Tap again to confirm';
    clrT=setTimeout(()=>{clrT=null;b.textContent='Clear all'},3000);
    return;
  }
  clearTimeout(clrT);clrT=null;b.textContent='Clear all';
  let r={ok:false,err:'no answer from the PC'};
  try{r=await (await fetch('/delall',{method:'POST',body:'{}'})).json();}catch(e){}
  cs.textContent=r.ok?'PC clipboard cleared':'Removed from the list, but Windows history was not cleared: '+r.err;
  loadHistory();loadImages();
}
function mkDel(fn){
  const b=document.createElement('button');
  b.className='del';b.setAttribute('aria-label','Delete');
  b.innerHTML='<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>';b.onclick=fn;return b;
}
function imageCard(path,id){
  const c=document.createElement('div');c.className='item';
  const bar=document.createElement('div');bar.className='bar';
  if(window.ScriptRunnerApp){
    bar.appendChild(mkBtn('Copy',()=>{cs.textContent='Copying...';ScriptRunnerApp.copyImage(location.origin+path);}));
  }
  bar.appendChild(mkBtn('Save',()=>saveImg(path,id)));
  bar.appendChild(mkDel(async()=>{
    try{await fetch('/delimg',{method:'POST',body:JSON.stringify({id:id})});}catch(e){}
    c.remove();cs.textContent='Deleted';
  }));
  const area=document.createElement('div');area.className='imgarea';
  const im=document.createElement('img');im.src=path;im.loading='lazy';
  area.appendChild(im);c.appendChild(bar);c.appendChild(area);
  return c;
}
async function loadImages(){
  try{
    const d=await (await fetch('/images')).json();
    iv=d.ver;
    imgbox.textContent='';
    for(const id of d.ids)imgbox.appendChild(imageCard('/img/'+id,id));
  }catch(e){}
}
let down=false;
async function poll(){
  try{
    const r=await fetch('/clip?seq='+cseq);
    const d=await r.json();
    cseq=d.seq;
    if(down){down=false;loadHistory();loadImages();}
    if(d.text!==null)loadHistory();
    if(d.iv!==iv)loadImages();
  }catch(e){down=true;}
  setTimeout(poll,1000);
}
loadHistory();
loadImages();
poll();
// ---- Full PC keyboard: behaves like a real one. Shift/Ctrl/Alt/Win are held down while your
// finger is on them (so a quick tap on Win alone opens Start). A long press LOCKS the key
// (stays green) until the next normal key is pressed, which makes 3-key shortcuts such as
// Win+Shift+S easy. Tap a locked key to release it. ----
(function(){
  const root=document.getElementById('pckb');
  const MODV={Shift:0x10,Ctrl:0x11,Alt:0x12,Win:0x5B};
  const REP=new Set([0x08,0x25,0x26,0x27,0x28,0x2E]);   // keys that repeat while held
  const held=new Set(), unlockFns=new Set();
  const toggleBtns={};
  let lockPollI=null;
  function pollLockStates(){
    fetch('/locks').then(r=>r.json()).then(v=>{
      if(toggleBtns.Caps)toggleBtns.Caps.classList.toggle('toggle-on',!!v.caps);
      if(toggleBtns.Num)toggleBtns.Num.classList.toggle('toggle-on',!!v.num);
    }).catch(()=>{});
  }
  const ic=d=>'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="'+d+'"/></svg>';
  const ICONS={
    Win:'<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M3 5.5l7.5-1.1v7.1H3zM11.5 4.3L21 3v8.5h-9.5zM3 12.5h7.5v7.1L3 18.5zM11.5 12.5H21V21l-9.5-1.3z"/></svg>',
    Backspace:'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H9l-5-6 5-6z"/><path d="M12 10l4 4m0-4l-4 4"/></svg>',
    Enter:'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6v6a3 3 0 0 1-3 3H5"/><path d="M9 11l-4 4 4 4"/></svg>',
    PrtSc:'<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><circle cx="12" cy="12" r="3"/></svg>'};
  ICONS.Left=ic('M19 12H5M11 6l-6 6 6 6');
  ICONS.Right=ic('M5 12h14M13 6l6 6-6 6');
  ICONS.Up=ic('M12 19V5M6 11l6-6 6 6');
  ICONS.Down=ic('M12 5v14M6 13l6 6 6-6');
  ICONS.Space='<svg width="44" height="20" viewBox="0 0 44 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6v6h38V6"/></svg>';
  ICONS.Num='<span style="display:flex;flex-direction:column;align-items:center;gap:3px"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 11V8a5 5 0 0 1 10 0v3M5 11h14v9H5z"/></svg><span style="font-size:11px">Num</span></span>';
  ICONS.ZWNJ='<svg width="30" height="24" viewBox="0 0 30 24"><path d="M2 12l8-7v14zM28 12l-8-7v14z" fill="#ff5a5a"/><path d="M15 4v16" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-dasharray="3 3.5" fill="none"/></svg>';
  ICONS.Mute=ic('M11 5L6 9H2v6h4l5 4zM16 9l5 6M21 9l-5 6');
  ICONS.VolDown=ic('M11 5L6 9H2v6h4l5 4zM16 12h5');
  ICONS.VolUp=ic('M11 5L6 9H2v6h4l5 4zM15 12h6M18 9v6');
  ICONS.PlayPause=ic('M4 5l9 7-9 7zM17 5v14M21 5v14');
  ICONS.Prev=ic('M19 5l-9 7 9 7zM6 5v14');
  ICONS.Next=ic('M5 5l9 7-9 7zM18 5v14');
  ICONS.Stop=ic('M7 7h10v10H7z');
  ICONS.Calculator=ic('M6 2h12a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2zM8 6h8M8 11h.01M12 11h.01M16 11h.01M8 15h.01M12 15h.01M16 15h.01M8 19h.01M12 19h.01M16 19h.01');
  const LEGSET=new Set([0xC0,0xBD,0xBB,0xDB,0xDD,0xDC,0xBA,0xDE,0xBC,0xBE,0xBF]);
  let zwBtn=null, spaceBtn=null;
  const legends=[]; let langBtn=null, legMap=null, legKey='', pollI=null;
  let maps=null, curFa=false, lastDet=null;
  const esc=t=>t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  const isWide=ch=>{const c=ch.charCodeAt(0);return (c>=0xFB50&&c<=0xFDFF)||(c>=0xFE70&&c<=0xFEFF);};   // big Arabic ligature glyphs, e.g. the rial sign
  const isMark=ch=>{const c=ch.charCodeAt(0);return (c>=0x300&&c<=0x36F)||(c>=0x64B&&c<=0x65F)||c===0x670;};
  // Key legends come from the PC's real current layout (any language): main = normal character,
  // small corner = the Shift character. While Shift is held/locked the two swap.
  function renderLegends(){
    const shift=held.has(0x10);
    legends.forEach(x=>{
      const b=x[0], m=legMap&&legMap[x[1]];
      if(!m||!m[0]){b.textContent=x[2];return;}
      let n=m[0], s=m[1];
      if(s&&n!==s&&n.toUpperCase()===s){n=s;s='';}               // Latin letters: show capitals
      if(s&&isMark(s))s='\u25cc'+s;                                  // lone diacritic: show on a dotted circle
      const main=(shift&&s)?s:n, corner=(shift&&s)?n:s;
      b.innerHTML='<span class="m">'+esc(main)+'</span>'+(corner?'<span class="s'+(isWide(corner)?' w':'')+'">'+esc(corner)+'</span>':'');
    });
  }
  // The half-space key only makes sense for Persian: hide it otherwise and give its room to Space.
  function showZw(fa){
    if(zwBtn)zwBtn.style.display=fa?'':'none';
    if(spaceBtn)spaceBtn.style.gridColumn='span '+(fa?6:9);
  }
  // curFa = language shown on the keys. It follows the PC when the PC's language can be read,
  // and is also flipped immediately when you press the EN/FA key (so the keys always change).
  function applyLang(){
    if(langBtn)langBtn.textContent=curFa?'FA':'EN';
    showZw(curFa);
    const k=(curFa?'fa':'en')+(maps?'1':'0');
    if(k!==legKey){legKey=k;legMap=maps?maps[curFa?'fa':'en']:null;renderLegends();}
  }
  function pollLang(){
    fetch(maps?'/lang':'/lang?m=1').then(r=>r.json()).then(j=>{
      if(j.maps)maps=j.maps;
      const det=!!j.fa;
      if(lastDet===null||det!==lastDet)curFa=det;       // the PC's language really changed
      lastDet=det;
      applyLang();
    }).catch(()=>{});
  }
  window.pcKbStart=function(){
    pollLang();clearInterval(pollI);pollI=setInterval(pollLang,900);
    pollLockStates();clearInterval(lockPollI);lockPollI=setInterval(pollLockStates,400);
  };
  window.pcKbStop=function(){clearInterval(pollI);clearInterval(lockPollI);};
  function keyPost(o){post('/key',JSON.stringify(o));}
  function releaseLocked(){[...unlockFns].forEach(f=>f());}
  function releaseAll(){
    releaseLocked();
    held.forEach(vk=>keyPost({vk:vk,action:'up'}));held.clear();renderLegends();
    root.querySelectorAll('.mod').forEach(b=>b.classList.remove('on','lock'));}
  window.pcKbReleaseAll=releaseAll;
  document.addEventListener('visibilitychange',()=>{if(document.hidden)releaseAll();});
  window.addEventListener('blur',releaseAll);
  function add(parent,label,span,vk,opt){
    opt=opt||{};
    const b=document.createElement('button');
    b.textContent=label;b.setAttribute('aria-label',opt.aria||label);
    if(label==='Caps'||label==='Num')toggleBtns[label]=b;
    if(span)b.style.gridColumn='span '+span;
    if(ICONS[label])b.innerHTML=ICONS[label];
    if(label==='Space')spaceBtn=b;
    if(opt.rows)b.style.gridRow='span '+opt.rows;
    if(opt.more){                                   // opens the second page (numpad, media, shortcuts)
      b.className='mod';
      b.addEventListener('click',()=>window.showPage2(true));
      parent.appendChild(b);return;
    }
    if(opt.text){                                   // types a character (e.g. the half-space)
      zwBtn=b;b.className='mod';
      b.addEventListener('pointerdown',e=>{
        e.preventDefault();
        post('/type',JSON.stringify({back:0,text:opt.text}));releaseLocked();
      });
      parent.appendChild(b);return;
    }
    if(opt.combo){                                  // one-tap shortcut, shown by its name (the keys in small print)
      b.style.fontSize='13px';
      if(opt.title){
        b.setAttribute('aria-label',opt.title+' ('+label+')');
        b.innerHTML='<span style="display:flex;flex-direction:column;align-items:center;gap:4px"><span style="font-size:15px">'+opt.title+'</span><span style="font-size:10px;opacity:.55;font-weight:400">'+label+'</span></span>';
      }
      b.addEventListener('click',()=>keyPost({mods:opt.combo[0],vk:opt.combo[1]}));
      parent.appendChild(b);return;
    }
    if(span)b.style.gridColumn='span '+span;
    if(opt.lang){                                   // language key: Alt+Shift on the PC
      langBtn=b;b.className='mod';b.textContent='EN';
      b.addEventListener('click',()=>{
        curFa=!curFa;applyLang();
        keyPost({mods:[0x12],vk:0x10});setTimeout(pollLang,500);setTimeout(pollLang,1300);
      });
      parent.appendChild(b);return;
    }
    if(vk&&(LEGSET.has(vk)||(vk>=0x30&&vk<=0x39)||(vk>=0x41&&vk<=0x5A)))legends.push([b,vk,label]);
    const isMod=label in MODV;
    if(isMod){b.className='mod';vk=MODV[label];}
    let repT=null,repI=null;
    function stop(){clearTimeout(repT);clearInterval(repI);}
    if(opt.click){
      b.addEventListener('click',()=>{keyPost({vk:vk});releaseLocked();});
    }else if(isMod){
      let locked=false, lockT=null;
      function release(){
        clearTimeout(lockT);
        if(!held.has(vk))return;
        held.delete(vk);locked=false;unlockFns.delete(release);
        b.classList.remove('on','lock');keyPost({vk:vk,action:'up'});
        renderLegends();
      }
      b.addEventListener('pointerdown',e=>{
        e.preventDefault();b.setPointerCapture(e.pointerId);
        if(locked){release();return;}              // tap on a locked key releases it
        if(held.has(vk))return;
        held.add(vk);b.classList.add('on');keyPost({vk:vk,action:'down'});
        renderLegends();
        lockT=setTimeout(()=>{                      // long press: lock until the next normal key
          locked=true;unlockFns.add(release);b.classList.add('lock');
          if(navigator.vibrate)navigator.vibrate(25);
        },450);
      });
      const up=()=>{clearTimeout(lockT);if(!locked)release();};
      b.addEventListener('pointerup',up);
      b.addEventListener('pointercancel',up);
      b.addEventListener('lostpointercapture',up);
    }else{
      b.addEventListener('pointerdown',e=>{
        e.preventDefault();
        keyPost({vk:vk});
        releaseLocked();
        if(REP.has(vk))repT=setTimeout(()=>{repI=setInterval(()=>keyPost({vk:vk}),70);},400);
      });
      b.addEventListener('pointerup',stop);
      b.addEventListener('pointercancel',stop);
      b.addEventListener('pointerleave',stop);
    }
    parent.appendChild(b);
  }
  function row(items,cols){
    const d=document.createElement('div');d.className='kbr';
    if(cols)d.style.gridTemplateColumns='repeat('+cols+',1fr)';
    items.forEach(it=>add(d,it[0],it[1],it[2],it[3]));
    root.appendChild(d);
  }
  const L=s=>s.split('').map(c=>[c,2,c.charCodeAt(0)]);
  const K=(c,v)=>[c,2,v===undefined?c.charCodeAt(0):v];
  const F=[['Esc',2,0x1B]];
  for(let i=1;i<=12;i++)F.push(['F'+i,2,0x6F+i]);
  F.push(['PrtSc',2,0x2C]);
  row(F,28);
  row([['Del',4,0x2E],['Ins',4,0x2D],['Home',4,0x24],['End',4,0x23],['PgUp',4,0x21],['PgDn',4,0x22],['Menu',4,0x5D],['More',4,0,{more:true}]],32);
  row([K('`',0xC0)].concat(L('1234567890')).concat([K('-',0xBD),K('=',0xBB),['Backspace',4,0x08]]));
  row([['Tab',3,0x09]].concat(L('QWERTYUIOP')).concat([K('[',0xDB),K(']',0xDD),[String.fromCharCode(92),3,0xDC]]));
  row([['Caps',4,0x14]].concat(L('ASDFGHJKL')).concat([K(';',0xBA),K("'",0xDE),['Enter',4,0x0D]]));
  row([['Shift',5]].concat(L('ZXCVBNM')).concat([K(',',0xBC),K('.',0xBE),K('/',0xBF),['Shift',5]]));
  row([['Ctrl',3],['Win',3],['Alt',3],['EN',3,0,{lang:true}],
       ['ZWNJ',3,0,{text:'\u200c',aria:'\u0646\u06cc\u0645\u200c\u0641\u0627\u0635\u0644\u0647'}],
       ['Space',6,0x20],['Left',3,0x25],['Up',3,0x26],['Down',3,0x28],['Right',3,0x27]],33);
  showZw(false);

  // ---- second page: numpad | media + one-tap shortcuts ----
  const root2=document.getElementById('pckb2');
  function box(flex,cols,rows){
    const d=document.createElement('div');
    d.style.cssText='flex:'+flex+';min-height:0;display:grid;gap:5px;grid-template-columns:repeat('+cols+',1fr);grid-template-rows:repeat('+rows+',1fr)';
    root2.appendChild(d);return d;
  }
  const num=box(2,4,5), right=box(3,4,4);
  [['Num',1,0x90,{aria:'Num Lock'}],['/',1,0x6F],['*',1,0x6A],['-',1,0x6D],
   ['7',1,0x67],['8',1,0x68],['9',1,0x69],['+',1,0x6B,{rows:2}],
   ['4',1,0x64],['5',1,0x65],['6',1,0x66],
   ['1',1,0x61],['2',1,0x62],['3',1,0x63],['Enter',1,0x0D,{rows:2}],
   ['0',2,0x60],['.',1,0x6E]].forEach(k=>add(num,k[0],k[1],k[2],k[3]));
  [['Mute',0,0xAD],['VolDown',0,0xAE],['VolUp',0,0xAF],['PlayPause',0,0xB3],
   ['Prev',0,0xB1],['Next',0,0xB0],['Stop',0,0xB2],['Calculator',0,0xB7]].forEach(k=>add(right,k[0],k[1],k[2]));
  [['Alt+Tab',[0x12],0x09,'Switch Window'],['Win+Tab',[0x5B],0x09,'Task View'],
   ['Win+D',[0x5B],0x44,'Desktop'],['Win+E',[0x5B],0x45,'File Explorer'],
   ['Win+V',[0x5B],0x56,'Clipboard History'],['Win+Shift+S',[0x5B,0x10],0x53,'Screenshot'],
   ['Ctrl+Shift+Esc',[0x11,0x10],0x1B,'Task Manager'],['Alt+F4',[0x12],0x73,'Close Window']
  ].forEach(k=>add(right,k[0],0,0,{combo:[k[1],k[2]],title:k[3]}));
  window.showPage2=function(on){
    if(on)releaseAll();
    document.getElementById('pckb').style.display=on?'none':'flex';
    root2.style.display=on?'flex':'none';
    document.getElementById('pcback').style.display=on?'inline-block':'none';
    document.getElementById('pcpower').style.display=on?'inline-block':'none';
  };
})();
// The keyboard is always shown sideways. If the app stays in portrait, the overlay is rotated
// 90 degrees so you just turn the phone; if the phone/app is already landscape, it is used as is.
function layoutKb(){
  const rot=document.getElementById('pcrot'), W=window.innerWidth, H=window.innerHeight;
  rot.style.cssText='';
  if(W<H){
    rot.style.inset='auto';rot.style.left=W+'px';rot.style.top='0';
    rot.style.width=H+'px';rot.style.height=W+'px';
    rot.style.transformOrigin='0 0';rot.style.transform='rotate(90deg)';
  }
}
window.addEventListener('resize',layoutKb);
function openKb(){layoutKb();document.getElementById('pcov').style.display='block';if(window.pcKbStart)window.pcKbStart();}
function closeKb(){
  closePower();
  if(window.showPage2)window.showPage2(false);
  if(window.pcKbReleaseAll)window.pcKbReleaseAll();
  if(window.pcKbStop)window.pcKbStop();
  document.getElementById('pcov').style.display='none';
}
const PW={lock:'Lock',sleep:'Sleep',restart:'Restart',shutdown:'Shut down'};
function openPower(){pwrStep(null);document.getElementById('pwrdlg').style.display='flex';}
function closePower(){document.getElementById('pwrdlg').style.display='none';}
// Two steps on purpose: pick an action, then confirm it.
function pwrStep(act){
  const box=document.getElementById('pwrbox');box.innerHTML='';
  const t=document.createElement('div');t.className='pwt';box.appendChild(t);
  const mk=(txt,cls,fn)=>{const b=document.createElement('button');b.className='pbtn'+(cls?' '+cls:'');b.textContent=txt;b.addEventListener('click',fn);box.appendChild(b);};
  if(!act){
    t.textContent='Power';
    ['lock','sleep','restart','shutdown'].forEach(a=>mk(PW[a],'',()=>pwrStep(a)));
    mk('Cancel','',closePower);return;
  }
  t.textContent=PW[act]+' the PC?';
  mk('Cancel','',()=>pwrStep(null));
  mk('Yes, '+PW[act].toLowerCase(),'danger',()=>{post('/power',JSON.stringify({action:act,confirm:true}));closePower();});
}
function toggleSettings(){
  const p=document.getElementById('settings'), g=document.getElementById('gear');
  const open=getComputedStyle(p).display==='none';
  p.style.display=open?'flex':'none';
  g.style.background=open?'#3ddc97':'#222833';
  g.style.color=open?'#06281a':'#e8eaed';
}
const filesIn=document.getElementById('filesIn');
filesIn.addEventListener('change',async()=>{
  const files=[...filesIn.files];
  for(const f of files){
    const status=document.getElementById('upStatus');
    status.textContent='Uploading '+f.name+' ('+Math.round(f.size/1024/1024)+' MB): 0%';
    await new Promise(resolve=>{
      const x=new XMLHttpRequest();
      x.open('POST','/upload?name='+encodeURIComponent(f.name));
      x.setRequestHeader('Content-Type','application/octet-stream');
      x.upload.onprogress=e=>{if(e.lengthComputable)status.textContent='Uploading '+f.name+': '+Math.round(e.loaded*100/e.total)+'%';};
      x.onload=()=>{status.textContent=x.status===200?'Uploaded: '+f.name:(x.responseText||'Upload failed');resolve();};
      x.onerror=()=>{status.textContent='Connection lost while uploading '+f.name;resolve();};
      x.send(f);
    });
  }
  filesIn.value='';loadFiles();
});
async function loadFiles(){
  const box=document.getElementById('pcFiles');
  try{
    const d=await (await fetch('/files')).json();box.textContent='';
    if(!d.items.length){box.textContent='No files yet';return;}
    for(const f of d.items){
      const row=document.createElement('div');row.className='item';
      const bar=document.createElement('div');
      bar.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap';
      const a=document.createElement('a');
      a.href='/download/'+encodeURIComponent(f.name);
      a.download=f.name;
      a.rel='noopener';
      a.textContent='⬇ '+f.name;
      a.style.cssText='color:#3ddc97;word-break:break-all;flex:1;min-width:0';
      const save=document.createElement('button');
      save.className='cp';save.textContent='Save';
      save.style.cssText='height:40px;padding:0 18px;flex-shrink:0';
      save.onclick=()=>{
        save.disabled=true;save.textContent='Saving…';
        if(window.ScriptRunnerApp&&typeof ScriptRunnerApp.saveFile==='function'){
          // داخل اپ: دانلود توسط سیستم اندروید انجام می‌شود (پوشه Downloads)
          ScriptRunnerApp.saveFile(a.href,f.name);
        }else{
          // مرورگر معمولی: همان لینک دانلود با هدر attachment
          a.click();
        }
        save.textContent='Saved';
        setTimeout(()=>{save.disabled=false;save.textContent='Save';},1800);
      };
      bar.appendChild(a);bar.appendChild(save);
      const meta=document.createElement('div');meta.className='hint';meta.style.textAlign='left';meta.textContent=f.size+' · '+f.modified;
      row.appendChild(bar);row.appendChild(meta);box.appendChild(row);
    }
  }catch(e){box.textContent='Could not load PC files';}
}
function tab(n){
  if(n==='ft')loadFiles();
  for(const k of ['kb','tp','cb','ft']){
    document.getElementById(k).style.display=(k===n)?'block':'none';
    document.getElementById('b_'+k).className=(k===n)?'on':'';
  }
}
let mchain=Promise.resolve(), queued=false, mx=0, my=0, sc=0;
function sendScroll(amount){
  fetch('/mouse',{method:'POST',body:JSON.stringify({dx:0,dy:0,scroll:amount,click:null})}).catch(()=>{});
}
function holdScroll(btn,dir,axis){
  let timer=null, iv=null, t0=0, busy=false;
  const send=(f)=>{
    const k=parseFloat(document.getElementById('scrollSpd').value);
    const body={dx:0,dy:0,click:null};
    body[axis]=Math.round(dir*40*k*f);
    return fetch('/mouse',{method:'POST',body:JSON.stringify(body)}).catch(()=>{});
  };
  const tick=()=>{
    if(busy)return;
    busy=true;
    send((Date.now()-t0>1200)?2.5:1).finally(()=>{busy=false});
  };
  const stop=()=>{clearTimeout(timer);clearInterval(iv);timer=iv=null;};
  btn.addEventListener('pointerdown',e=>{
    e.preventDefault();
    stop();
    send(1);
    timer=setTimeout(()=>{t0=Date.now();iv=setInterval(tick,50);},350);
  });
  for(const ev of ['pointerup','pointercancel','pointerleave'])btn.addEventListener(ev,stop);
  btn.addEventListener('contextmenu',e=>e.preventDefault());
}
holdScroll(document.getElementById('scUp'),1,'scroll');
holdScroll(document.getElementById('scDn'),-1,'scroll');
holdScroll(document.getElementById('scL'),-1,'hscroll');
holdScroll(document.getElementById('scR'),1,'hscroll');
function sendMouse(extra){
  if(!extra&&queued)return;
  if(!extra)queued=true;
  mchain=mchain.then(()=>{
    queued=false;
    const dx=Math.round(mx), dy=Math.round(my), s=Math.round(sc);
    mx-=dx; my-=dy; sc-=s;
    if(!extra&&!dx&&!dy&&!s)return;
    return fetch('/mouse',{method:'POST',body:JSON.stringify({dx:dx,dy:dy,scroll:s,click:extra||null})}).catch(()=>{});
  });
}
const pad=document.getElementById('pad'), spd=document.getElementById('spd');
let lx=0, ly=0, t0=0, tmoved=0, maxF=0, side='left', holding=false, lp=null, gy=0, fired=false;
function center(e){
  let x=0,y=0;
  for(const q of e.touches){x+=q.clientX;y+=q.clientY}
  return [x/e.touches.length,y/e.touches.length];
}
function release(){
  clearTimeout(lp);
  if(holding){holding=false;sendMouse('up');}
}
pad.addEventListener('touchstart',e=>{
  e.preventDefault();
  if(e.touches.length===1){
    t0=Date.now();tmoved=0;maxF=1;gy=0;fired=false;
    const r=pad.getBoundingClientRect();
    side=(e.touches[0].clientX-r.left)<r.width/2?'left':'right';
    clearTimeout(lp);
    lp=setTimeout(()=>{
      if(maxF===1&&tmoved<10&&!holding){
        holding=true;sendMouse('down');
        if(navigator.vibrate)navigator.vibrate(30);
      }
    },450);
  }
  maxF=Math.max(maxF,e.touches.length);
  if(maxF>1)clearTimeout(lp);
  [lx,ly]=center(e);
},{passive:false});
pad.addEventListener('touchmove',e=>{
  e.preventDefault();
  const [x,y]=center(e), dx=x-lx, dy=y-ly;
  lx=x; ly=y; tmoved+=Math.abs(dx)+Math.abs(dy);
  if(tmoved>=10&&!holding)clearTimeout(lp);
  if(e.touches.length>=2){
    gy+=dy;
    if(!fired&&Math.abs(gy)>80){
      fired=true;
      sendMouse(gy<0?'end':'home');
      if(navigator.vibrate)navigator.vibrate(20);
    }
  }
  else{const k=parseFloat(spd.value);mx+=dx*k;my+=dy*k;}
  sendMouse();
},{passive:false});
pad.addEventListener('touchend',e=>{
  e.preventDefault();
  if(e.touches.length===0){
    const wasHolding=holding;
    release();
    if(!wasHolding&&Date.now()-t0<250&&tmoved<10)sendMouse(maxF>=2?'right':side);
    maxF=0;
  }else{[lx,ly]=center(e);}
},{passive:false});
pad.addEventListener('touchcancel',()=>{release();maxF=0;});
function clearPC(){
  if(!confirm('Select all and delete in the active window on the PC?'))return;
  post('/clearall','{}');
  t.value='';prev='';t.focus();
}
function clearAll(){
  clearTimeout(flushT);
  if(prev.length){
    if(syncMid.checked)post('/clearall','{}');
    else post('/type',JSON.stringify({back:[...prev].length,text:''}));   // only removes what was typed
  }
  t.value='';prev='';t.focus();
}
</script></body></html>"""


def cleanup_clip(text):
    """After a keyboard-tab paste: remove that text from the clipboard, Win+V history and the
    phone's list. set_clipboard() stores line breaks as \\r\\n, so the text must be compared in
    that same form, otherwise Windows' history item is never found."""
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")

    def run():
        time.sleep(0.8)
        for _ in range(4):               # Windows may add the history item a moment late
            try:
                ok, err = delete_text(text)
            except Exception:
                ok = False
            if ok:
                break
            time.sleep(1.0)
    threading.Thread(target=run, daemon=True).start()


POWER_CMDS = {
    "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
    "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],   # hibernates instead if Hibernate is on
    "restart": ["shutdown", "/r", "/t", "0"],
    "shutdown": ["shutdown", "/s", "/t", "0"],
}


def run_power(action):
    """Runs after a short delay so the phone still receives the reply before the PC goes down."""
    cmd = POWER_CMDS[action]
    threading.Timer(0.6, lambda: subprocess.Popen(cmd, creationflags=0x08000000)).start()


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/files":
            items = []
            for name in os.listdir(FILE_DIR):
                fp = os.path.join(FILE_DIR, name)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    items.append({"name": name, "size": "%0.2f MB" % (st.st_size / 1048576), "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
            items.sort(key=lambda x: x["modified"], reverse=True)
            b = json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path.startswith("/download/"):
            name = os.path.basename(unquote(u.path[len("/download/"):]))
            fp = os.path.join(FILE_DIR, name)
            if not name or not os.path.isfile(fp):
                self.send_error(404, "File not found")
                return
            size = os.path.getsize(fp)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + __import__("urllib.parse", fromlist=["quote"]).quote(name))
            self.end_headers()
            with open(fp, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk: break
                    self.wfile.write(chunk)
            return
        if u.path == "/locks":
            b = json.dumps({
                "caps": bool(user32.GetKeyState(0x14) & 1),
                "num": bool(user32.GetKeyState(0x90) & 1)
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == "/lang":
            b = json.dumps({"fa": pc_layout_is_persian(),
                            "maps": pc_layout_maps() if "m=1" in u.query else None}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == "/clip":
            global OWN_SEQ
            cseq = int(parse_qs(u.query).get("seq", ["0"])[0])
            seq = user32.GetClipboardSequenceNumber()
            text = None
            if seq != cseq:
                if seq == OWN_SEQ:
                    pass  # our own write, don't echo back
                else:
                    text = get_clipboard()
                    if text is None:
                        seq = cseq  # couldn't read, retry next poll
                    elif text == "":
                        text = None  # non-text clipboard
            b = json.dumps({"seq": seq, "text": text, "iv": IMG_VER}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == "/images":
            with ILOCK:
                body = {"ver": IMG_VER, "ids": list(IMAGES)}
            b = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path.startswith("/img/"):
            name = u.path[5:]
            with ILOCK:
                known = name in IMAGES
            fp = os.path.join(IMG_DIR, name)
            if not known or not os.path.isfile(fp):
                self.send_response(404)
                self.end_headers()
                return
            with open(fp, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/history":
            items = win_history()
            src = "windows" if items is not None else "script"
            with HLOCK:
                mine = list(HISTORY)
            merged, seen = [], set()
            for x in (items or []) + mine:
                if x and x.strip() and x not in seen and x not in HIDDEN:
                    seen.add(x)
                    merged.append(x)
            b = json.dumps({"items": merged, "source": src}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        b = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        u = urlparse(self.path)
        if u.path == "/upload":
            raw_name = parse_qs(u.query).get("name", ["file"])[0]
            name = os.path.basename(raw_name.replace("\\", "/")).strip().replace("\x00", "") or "file"
            if n < 0 or n > MAX_TRANSFER:
                self.send_error(413, "File exceeds the 8 GiB per-file limit")
                return
            stem, ext = os.path.splitext(name)
            target = os.path.join(FILE_DIR, name)
            index = 1
            while os.path.exists(target):
                target = os.path.join(FILE_DIR, "%s (%d)%s" % (stem, index, ext))
                index += 1
            remaining = n
            try:
                with open(target, "wb") as out:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk: raise ConnectionError("Upload ended unexpectedly")
                        out.write(chunk)
                        remaining -= len(chunk)
            except Exception:
                try: os.remove(target)
                except OSError: pass
                self.send_error(400, "Upload failed")
                return
            body = ("Saved: " + os.path.basename(target)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == "/image":
            ok, msg = image_to_clipboard(self.rfile.read(n))
            if ok and parse_qs(u.query).get("paste") == ["1"]:
                time.sleep(0.15)
                ctrl_v()
            if ok:
                body = msg.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = msg.encode("utf-8", "replace")
                self.send_response(500)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return
        d = json.loads(self.rfile.read(n))
        if self.path == "/paste":
            if set_clipboard(d.get("text", "")):
                time.sleep(0.05)
                ctrl_v()
        elif self.path == "/ctrlv":
            ctrl_v()
        elif self.path == "/key":
            key_action(d)
        elif self.path == "/power":
            act = d.get("action")
            if d.get("confirm") is True and act in POWER_CMDS:   # the phone only sends this after "Yes"
                run_power(act)
        elif self.path == "/mouse":
            mouse_action(d)
        elif self.path in ("/delhist", "/delall"):
            if self.path == "/delhist":
                ok, err = delete_text(d.get("text", ""))
            else:
                ok, err = delete_all()
            b = json.dumps({"ok": ok, "err": err}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        elif self.path == "/delimg":
            delete_image(os.path.basename(d.get("id", "")))
        elif self.path == "/setclip":
            set_clipboard(d.get("text", ""))
        elif self.path == "/clearall":
            select_all_delete()
        elif self.path == "/kbpaste":
            txt = d.get("text", "")
            if set_clipboard(txt):
                time.sleep(0.05)
                ctrl_v()
                cleanup_clip(txt)
        elif self.path == "/kbsync":
            select_all_delete()
            txt = d.get("text", "")
            if txt and set_clipboard(txt):
                time.sleep(0.05)
                ctrl_v()
                cleanup_clip(txt)
        elif self.path == "/sync":
            # Safely mirror the complete phone text: select all on the PC,
            # then paste the updated contents. This avoids caret/RTL offset errors.
            select_all_delete()
            text_to_sync = d.get("text", "")
            if text_to_sync and set_clipboard(text_to_sync):
                time.sleep(0.05)
                ctrl_v()
        else:
            for _ in range(d.get("back", 0)):
                press(0x08)
                time.sleep(TYPE_DELAY / 2)
            type_text(d.get("text", ""))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


def my_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "(network not ready yet)"   # e.g. started right as Wi-Fi comes up
    finally:
        s.close()


if __name__ == "__main__":
    threading.Thread(target=watcher, daemon=True).start()
    wh = win_history()
    if wh is None:
        print("Windows clipboard history: not available. The phone will show only "
              "copies made while this script runs.\n  To fix: turn on Win+V clipboard "
              "history and run:\n  pip install winrt-runtime "
              "winrt-Windows.ApplicationModel.DataTransfer winrt-Windows.Foundation "
              "winrt-Windows.Foundation.Collections")
    else:
        print(f"Windows clipboard history: OK ({len(wh)} items)")
    print(f"Open this address on your phone: http://{my_ip()}:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
