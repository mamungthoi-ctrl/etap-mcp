#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ETAP MCP Server  -  connect an AI (Claude Desktop or any MCP client) to ETAP 21.x

* Zero third-party dependencies, Python 3.8+.
  Designed to run on ETAP's bundled interpreter
  (C:\\ETAP 2102\\ThirdParty\\Python\\Python384\\python.exe), which also ships
  the etapPy client package `etap.api`.
* Speaks MCP (JSON-RPC 2.0) over stdio.

Three layers
  1. etapAPI : etapPy client introspection + raw REST to ETAP DataHub
               (project data, run studies, create elements if your ETAP build exposes it)
  2. GUI     : screenshot / click / drag / type on the ETAP window -> draw one-line diagrams
  3. Files   : read ETAP templates / exported XML, write new OLV templates

Run `python etap_mcp_server.py --selftest` to check the environment.
"""
from __future__ import print_function

import base64
import ctypes
import fnmatch
import glob
import inspect
import ipaddress
import json
import locale
import os
import re
import ssl
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import zlib
from urllib.parse import urlparse

SERVER_NAME = "etap-mcp"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
IS_WIN = sys.platform == "win32"

# Keep the real stdout for JSON-RPC only; anything else printed (e.g. by etapPy) goes to stderr.
_OUT = sys.stdout.buffer
sys.stdout = sys.stderr


def log(*a):
    try:
        print("[etap-mcp]", *a, file=sys.stderr)
        sys.stderr.flush()
    except Exception:
        pass


class ToolError(Exception):
    """Error shown to the model as a tool result with isError=true."""


# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
def _env(name):
    v = os.environ.get(name, "").strip()
    if not v or v.startswith("${"):  # unset / unsubstituted placeholder from a manifest
        return None
    return v


def _detect_etap_dir():
    v = _env("ETAP_DIR")
    if v and os.path.isdir(v):
        return os.path.abspath(v)
    m = re.match(r"^(.*?[\\/]ETAP[^\\/]*)[\\/]ThirdParty[\\/]", os.path.abspath(sys.executable), re.I)
    if m and os.path.isdir(m.group(1)):
        return m.group(1)
    if IS_WIN:
        cands = sorted([d for d in glob.glob("C:\\ETAP*") if os.path.isdir(d)], reverse=True)
        if cands:
            return cands[0]  # "ETAP 2102" sorts above "ETAP 1901"
    return None


def _detect_workspace():
    v = _env("ETAP_MCP_WORKSPACE")
    if not v:
        home = os.path.expanduser("~")
        docs = os.path.join(home, "Documents")
        v = os.path.join(docs if os.path.isdir(docs) else home, "ETAP-MCP")
    try:
        os.makedirs(v, exist_ok=True)
    except Exception as e:
        log("cannot create workspace", v, e)
    return os.path.abspath(v)


ETAP_DIR = _detect_etap_dir()
WORKSPACE = _detect_workspace()
TEMPLATE_DIR = _env("ETAP_TEMPLATE_DIR") or (os.path.join(ETAP_DIR, "Templates") if ETAP_DIR else None)
CAL_FILE = os.path.join(WORKSPACE, "calibration.json")
MAX_TEXT = 40000

_STATE = {"etap": None, "url": _env("ETAP_API_URL"), "capture": None}


# ----------------------------------------------------------------------------
# Generic helpers
# ----------------------------------------------------------------------------
def _ts():
    return time.strftime("%Y%m%d-%H%M%S")


def _jsonable(o):
    if isinstance(o, (bytes, bytearray)):
        try:
            return o.decode("utf-8")
        except Exception:
            return "<%d bytes>" % len(o)
    if hasattr(o, "__dict__"):
        return {k: v for k, v in vars(o).items() if not k.startswith("_")}
    return str(o)


def _to_text(res):
    if isinstance(res, (bytes, bytearray)):
        res = _jsonable(res)
    if isinstance(res, str):
        s = res.strip()
        if s[:1] in "[{":
            try:
                return json.dumps(json.loads(s), ensure_ascii=False, indent=1)
            except Exception:
                pass
        return res
    try:
        return json.dumps(res, ensure_ascii=False, indent=1, default=_jsonable)
    except Exception:
        return repr(res)


def _deliver_text(text, label, save_as=None, limit=MAX_TEXT):
    """Return text; spill to a workspace file when large or when save_as is given."""
    path = None
    if save_as or len(text) > limit:
        name = os.path.basename(save_as) if save_as else "%s-%s.txt" % (label, _ts())
        path = os.path.join(WORKSPACE, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    if len(text) > limit:
        return "%s\n\n... [truncated: %d chars total, full output saved to %s]" % (text[:limit], len(text), path)
    if path:
        return text + "\n\n[saved to %s]" % path
    return text


def _run_with_timeout(fn, timeout):
    box = {}

    def target():
        try:
            box["ok"] = fn()
        except BaseException as e:  # noqa
            box["err"] = e
            box["tb"] = traceback.format_exc()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise ToolError("Timed out after %ss (the call may still be running inside ETAP)." % timeout)
    if "err" in box:
        tb = box["tb"].strip().splitlines()
        raise ToolError("%s: %s\n%s" % (type(box["err"]).__name__, box["err"], "\n".join(tb[-6:])))
    return box.get("ok")


def _run_cmd(cmd, timeout=20):
    flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, creationflags=flags)
    enc = locale.getpreferredencoding(False) or "utf-8"
    return p.stdout.decode(enc, errors="replace")


# ----------------------------------------------------------------------------
# Layer 1 - etapAPI (etapPy + raw REST)
# ----------------------------------------------------------------------------
def _import_etap_api():
    err = None
    try:
        import etap.api as ea  # noqa
        return ea, None
    except Exception as e:
        err = e
    if ETAP_DIR and sys.version_info[:2] == (3, 8):
        sp = os.path.join(ETAP_DIR, "ThirdParty", "Python", "Python384", "Lib", "site-packages")
        if os.path.isdir(sp) and sp not in sys.path:
            sys.path.append(sp)
            try:
                import etap.api as ea  # noqa
                return ea, None
            except Exception as e:
                err = e
    return None, "%s: %s" % (type(err).__name__, err)


def _sig(f):
    try:
        return str(inspect.signature(f))
    except Exception:
        return "(...)"


def _members(obj, doc_len=240):
    methods, sections, values = [], [], {}
    for name in sorted(dir(obj)):
        if name.startswith("_"):
            continue
        try:
            v = getattr(obj, name)
        except Exception:
            continue
        if inspect.isclass(v):
            continue
        if inspect.ismodule(v):
            sections.append(name)
        elif callable(v):
            doc = (inspect.getdoc(v) or "").strip()
            methods.append({"name": name, "signature": _sig(v), "doc": doc[:doc_len]})
        elif isinstance(v, (str, int, float, bool, type(None))):
            values[name] = v
        else:
            sections.append(name)
    return methods, sections, values


def _resolve_target(section):
    root = _STATE["etap"]
    if root is None:
        ea, err = _import_etap_api()
        if ea is None:
            raise ToolError("etapPy not importable (%s). Run this server with ETAP's Python or use etap_rest." % err)
        root = ea  # allow calling module-level functions before connecting
    obj = root
    for part in [p for p in (section or "").split(".") if p]:
        if not hasattr(obj, part):
            m, s, _ = _members(obj)
            raise ToolError("No section '%s'. Available sections: %s; methods: %s"
                            % (part, s, [x["name"] for x in m]))
        obj = getattr(obj, part)
    return obj


def _outline(obj, depth=0, max_depth=2):
    lines = []
    m, s, v = _members(obj)
    pad = "  " * depth
    for x in m:
        lines.append("%s- %s%s" % (pad, x["name"], x["signature"]))
    for name in s:
        lines.append("%s+ %s" % (pad, name))
        if depth + 1 < max_depth:
            try:
                lines.extend(_outline(getattr(obj, name), depth + 1, max_depth))
            except Exception as e:
                lines.append("%s  (error: %s)" % (pad, e))
    return lines


def _is_private_host(host):
    if host in ("localhost",):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _http(method, url, body=None, headers=None, timeout=20):
    data, h = None, {"Accept": "application/json, text/plain, */*"}
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        else:
            data = str(body).encode("utf-8")
            h["Content-Type"] = "application/json" if str(body).strip()[:1] in "[{" else "text/plain"
    h.update(headers or {})
    handlers = [urllib.request.ProxyHandler({})]  # ETAP is local/LAN: never via a proxy
    host = urlparse(url).hostname or ""
    if url.lower().startswith("https") and _is_private_host(host):
        ctx = ssl.create_default_context()  # DataHub uses a self-signed cert on localhost/LAN
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=h)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", e.read()


def _listening_ports_of(pattern):
    """[(process, pid, port)] for TCP listeners owned by processes matching pattern."""
    procs = {}
    for line in _run_cmd(["tasklist", "/fo", "csv", "/nh"]).splitlines():
        cols = [c.strip('"') for c in line.split('","')]
        if len(cols) >= 2 and cols[1].strip('"').isdigit():
            name, pid = cols[0].strip('"'), int(cols[1].strip('"'))
            if re.search(pattern, name, re.I):
                procs[pid] = name
    out = []
    for line in _run_cmd(["netstat", "-ano", "-p", "TCP"]).splitlines():
        parts = line.split()
        # TCP  0.0.0.0:60000  0.0.0.0:0  LISTENING  1234   (state word may be localized)
        if len(parts) >= 4 and parts[0].upper() == "TCP" and parts[-1].isdigit():
            pid = int(parts[-1])
            if pid in procs and parts[2].endswith(":0"):  # foreign address *:0 = listening
                port = parts[1].rsplit(":", 1)[-1]
                if port.isdigit():
                    out.append((procs[pid], pid, int(port)))
    return sorted(set(out), key=lambda x: x[2]), procs


# ----------------------------------------------------------------------------
# Layer 2 - GUI automation on Windows (pure ctypes)
# ----------------------------------------------------------------------------
if IS_WIN:
    from ctypes import wintypes as W

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ULONG_PTR = ctypes.c_size_t
    WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD),
                    ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD), ("dwFlags", W.DWORD),
                    ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", W.DWORD), ("wParamL", W.WORD), ("wParamH", W.WORD)]

    class _INPUTU(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", W.DWORD), ("u", _INPUTU)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG), ("biPlanes", W.WORD),
                    ("biBitCount", W.WORD), ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                    ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG), ("biClrUsed", W.DWORD),
                    ("biClrImportant", W.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", W.DWORD * 3)]

    def _proto(dll, name, res, *args):
        f = getattr(dll, name)
        f.restype, f.argtypes = res, list(args)
        return f

    _proto(user32, "EnumWindows", W.BOOL, WNDENUMPROC, W.LPARAM)
    _proto(user32, "IsWindowVisible", W.BOOL, W.HWND)
    _proto(user32, "IsIconic", W.BOOL, W.HWND)
    _proto(user32, "GetWindowTextLengthW", ctypes.c_int, W.HWND)
    _proto(user32, "GetWindowTextW", ctypes.c_int, W.HWND, W.LPWSTR, ctypes.c_int)
    _proto(user32, "GetWindowThreadProcessId", W.DWORD, W.HWND, ctypes.POINTER(W.DWORD))
    _proto(user32, "GetWindowRect", W.BOOL, W.HWND, ctypes.POINTER(W.RECT))
    _proto(user32, "ShowWindow", W.BOOL, W.HWND, ctypes.c_int)
    _proto(user32, "SetForegroundWindow", W.BOOL, W.HWND)
    _proto(user32, "GetForegroundWindow", W.HWND)
    _proto(user32, "BringWindowToTop", W.BOOL, W.HWND)
    _proto(user32, "AttachThreadInput", W.BOOL, W.DWORD, W.DWORD, W.BOOL)
    _proto(user32, "SetCursorPos", W.BOOL, ctypes.c_int, ctypes.c_int)
    _proto(user32, "mouse_event", None, W.DWORD, W.DWORD, W.DWORD, W.DWORD, ULONG_PTR)
    _proto(user32, "keybd_event", None, W.BYTE, W.BYTE, W.DWORD, ULONG_PTR)
    _proto(user32, "SendInput", W.UINT, W.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    _proto(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
    _proto(user32, "GetDC", W.HDC, W.HWND)
    _proto(user32, "ReleaseDC", ctypes.c_int, W.HWND, W.HDC)
    _proto(gdi32, "CreateCompatibleDC", W.HDC, W.HDC)
    _proto(gdi32, "CreateCompatibleBitmap", W.HBITMAP, W.HDC, ctypes.c_int, ctypes.c_int)
    _proto(gdi32, "SelectObject", W.HGDIOBJ, W.HDC, W.HGDIOBJ)
    _proto(gdi32, "SetStretchBltMode", ctypes.c_int, W.HDC, ctypes.c_int)
    _proto(gdi32, "SetBrushOrgEx", W.BOOL, W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
    _proto(gdi32, "StretchBlt", W.BOOL, W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
           W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.DWORD)
    _proto(gdi32, "GetDIBits", ctypes.c_int, W.HDC, W.HBITMAP, W.UINT, W.UINT, ctypes.c_void_p,
           ctypes.POINTER(BITMAPINFO), W.UINT)
    _proto(gdi32, "DeleteObject", W.BOOL, W.HGDIOBJ)
    _proto(gdi32, "DeleteDC", W.BOOL, W.HDC)
    _proto(kernel32, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    _proto(kernel32, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD))
    _proto(kernel32, "CloseHandle", W.BOOL, W.HANDLE)
    _proto(kernel32, "GetCurrentThreadId", W.DWORD)

    _DPI_DONE = [False]

    def _dpi_aware():
        if _DPI_DONE[0]:
            return
        _DPI_DONE[0] = True
        try:
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
            return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return
        except Exception:
            pass
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _need_win():
    if not IS_WIN:
        raise ToolError("GUI tools only work on Windows (where ETAP runs).")
    _dpi_aware()


def _exe_of(hwnd):
    pid = W.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return "", pid.value
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = W.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value, pid.value
        return "", pid.value
    finally:
        kernel32.CloseHandle(h)


def _rect(hwnd):
    r = W.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        raise ToolError("ETAP window is gone. Call etap_screenshot again.")
    return r.left, r.top, r.right, r.bottom


def _list_windows():
    wins = []

    def cb(hwnd, lp):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            exe, pid = _exe_of(hwnd)
            l, t, r, b = _rect(hwnd)
            wins.append({"hwnd": hwnd, "title": buf.value, "exe": exe, "pid": pid,
                         "rect": [l, t, r, b], "area": max(0, r - l) * max(0, b - t)})
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return wins


def _find_etap_windows():
    _need_win()
    wins = _list_windows()
    etap = [w for w in wins if re.search(r"etap", os.path.basename(w["exe"] or ""), re.I)]
    if not etap:
        bad = r"chrome|msedge|firefox|claude|code|explorer|notepad|opera|brave|electron"
        etap = [w for w in wins if re.search(r"\bETAP\b", w["title"], re.I)
                and not re.search(bad, os.path.basename(w["exe"] or ""), re.I)]
    etap.sort(key=lambda w: (not w["title"].upper().startswith("ETAP"), -w["area"]))
    return etap


def _main_window():
    w = _find_etap_windows()
    if not w:
        raise ToolError("No ETAP window found. Open ETAP and a project first (etap_open_project can open a .OTI).")
    return w[0]


def _activate(hwnd):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.3)
    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return
    # A dialog of ETAP (property editor) may be in front; that is fine.
    exe_fg, pid_fg = _exe_of(fg) if fg else ("", 0)
    exe_me, pid_me = _exe_of(hwnd)
    if pid_fg and pid_fg == pid_me:
        return
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    me_tid = kernel32.GetCurrentThreadId()
    if fg_tid:
        user32.AttachThreadInput(me_tid, fg_tid, True)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    if fg_tid:
        user32.AttachThreadInput(me_tid, fg_tid, False)
    time.sleep(0.25)
    if user32.GetForegroundWindow() != hwnd:
        user32.keybd_event(0x12, 0, 0, 0)  # Alt tap lets SetForegroundWindow through
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.25)


def _virtual_screen():
    x, y = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    w, h = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
    return x, y, w, h


def _png(w, h, rgb):
    stride = w * 3
    raw = b"".join(b"\x00" + bytes(rgb[y * stride:(y + 1) * stride]) for y in range(h))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _bgra_to_rgb(bgra, w, h):
    rgb = bytearray(w * h * 3)
    rgb[0::3] = bgra[2::4]
    rgb[1::3] = bgra[1::4]
    rgb[2::3] = bgra[0::4]
    return rgb


def _grab(left, top, w, h, max_side, max_scale=1.0):
    if w <= 0 or h <= 0:
        raise ToolError("Capture area is empty (window off-screen or minimized?).")
    scale = min(max_scale, float(max_side) / max(w, h))
    ow, oh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    sdc = user32.GetDC(None)
    mdc = gdi32.CreateCompatibleDC(sdc)
    bmp = gdi32.CreateCompatibleBitmap(sdc, ow, oh)
    old = gdi32.SelectObject(mdc, bmp)
    try:
        gdi32.SetStretchBltMode(mdc, 4)  # HALFTONE = good downscale quality
        gdi32.SetBrushOrgEx(mdc, 0, 0, None)
        gdi32.StretchBlt(mdc, 0, 0, ow, oh, sdc, left, top, w, h, 0x00CC0020 | 0x40000000)
        gdi32.SelectObject(mdc, old)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth, bmi.bmiHeader.biHeight = ow, -oh  # top-down
        bmi.bmiHeader.biPlanes, bmi.bmiHeader.biBitCount = 1, 32
        buf = ctypes.create_string_buffer(ow * oh * 4)
        if not gdi32.GetDIBits(sdc, bmp, 0, oh, buf, ctypes.byref(bmi), 0):
            raise ToolError("Screen capture failed (GetDIBits).")
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(None, sdc)
    return _png(ow, oh, _bgra_to_rgb(buf.raw, ow, oh)), scale, ow, oh


def _window_frame(hwnd):
    """Visible part of a window: (win_left, win_top, cap_left, cap_top, cap_w, cap_h)."""
    vx, vy, vw, vh = _virtual_screen()
    l, t, r, b = _rect(hwnd)
    cl, ct, cr, cb = max(l, vx), max(t, vy), min(r, vx + vw), min(b, vy + vh)
    return l, t, cl, ct, cr - cl, cb - ct


def _origin(cap):
    """Screen coordinates of the top-left of the frame the model sees."""
    if cap["mode"] == "screen":
        x, y, _, _ = _virtual_screen()
        return x, y
    if cap["mode"] == "region":
        return cap["sx"], cap["sy"]
    try:
        l, t, _, _ = _rect(cap["hwnd"])
    except ToolError:  # ETAP restarted: follow the new main window
        cap["hwnd"] = _main_window()["hwnd"]
        l, t, _, _ = _rect(cap["hwnd"])
    return l + cap["off"][0], t + cap["off"][1]


def _window_cap(hwnd, max_side=1400):
    l, t, cl, ct, cw, ch = _window_frame(hwnd)
    return {"mode": "window", "hwnd": hwnd, "off": (cl - l, ct - t),
            "scale": min(1.0, float(max_side) / max(cw, ch, 1))}


def _cap():
    if _STATE["capture"] is None:  # default frame = ETAP main window at the default scale
        _STATE["capture"] = _window_cap(_main_window()["hwnd"])
    return _STATE["capture"]


def _to_screen(x, y):
    cap = _cap()
    ox, oy = _origin(cap)
    return ox + int(round(float(x) / cap["scale"])), oy + int(round(float(y) / cap["scale"]))


def _from_screen(sx, sy):
    cap = _cap()
    ox, oy = _origin(cap)
    return int(round((sx - ox) * cap["scale"])), int(round((sy - oy) * cap["scale"]))


_MOUSE = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}


def _mouse_click(sx, sy, button="left", double=False):
    user32.SetCursorPos(sx, sy)
    time.sleep(0.06)
    if button == "none":  # hover only
        time.sleep(0.8)
        return
    down, up = _MOUSE.get(button, _MOUSE["left"])
    for i in range(2 if double else 1):
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.07 if double else 0.02)


def _mouse_drag(x1, y1, x2, y2, steps=18):
    user32.SetCursorPos(x1, y1)
    time.sleep(0.12)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.12)
    for i in range(1, steps + 1):
        user32.SetCursorPos(int(x1 + (x2 - x1) * i / steps), int(y1 + (y2 - y1) * i / steps))
        time.sleep(0.02)
    time.sleep(0.15)
    user32.mouse_event(0x0004, 0, 0, 0, 0)


_VK = {"enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
       "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
       "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
       "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
       "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE}
_VK.update({"f%d" % i: 0x6F + i for i in range(1, 13)})
_EXT = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}


def _vk(name):
    n = name.strip().lower()
    if n in _VK:
        return _VK[n]
    if len(n) == 1 and (n.isalpha() or n.isdigit()):
        return ord(n.upper())
    raise ToolError("Unknown key '%s'. Use names like ctrl, shift, alt, enter, esc, tab, delete, f2, a, 1." % name)


def _press_combo(combo):
    keys = [_vk(k) for k in combo.replace(" ", "").split("+") if k]
    for k in keys:
        user32.keybd_event(k, 0, 1 if k in _EXT else 0, 0)
        time.sleep(0.02)
    for k in reversed(keys):
        user32.keybd_event(k, 0, (1 if k in _EXT else 0) | 2, 0)
        time.sleep(0.02)


def _type_text(text):
    for ch in text:
        if ch == "\n":
            _press_combo("enter")
            continue
        if ch == "\t":
            _press_combo("tab")
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = units[i] | (units[i + 1] << 8)
            arr = (INPUT * 2)()
            for j, flags in enumerate((0x0004, 0x0004 | 0x0002)):  # UNICODE, UNICODE|KEYUP
                arr[j].type = 1
                arr[j].u.ki = KEYBDINPUT(0, code, flags, 0, 0)
            user32.SendInput(2, arr, ctypes.sizeof(INPUT))
        time.sleep(0.008)


# ---- toolbar calibration ---------------------------------------------------
def _norm(name):
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _cal_load():
    try:
        with open(CAL_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"buttons": {}}


def _cal_save(d):
    with open(CAL_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def _cal_set(name, x, y):
    """Store a toolbar button as an offset from the nearest window edge (survives resizing)."""
    w = _main_window()
    l, t, r, b = _rect(w["hwnd"])
    sx, sy = _to_screen(x, y)
    ax, dx = ("L", sx - l) if (sx - l) <= (r - sx) else ("R", r - sx)
    ay, dy = ("T", sy - t) if (sy - t) <= (b - sy) else ("B", b - sy)
    d = _cal_load()
    d["buttons"][_norm(name)] = {"ax": ax, "dx": dx, "ay": ay, "dy": dy}
    _cal_save(d)
    return _norm(name)


def _cal_point(name):
    d = _cal_load()["buttons"]
    k = _norm(name)
    if k not in d:
        raise ToolError("Toolbar button '%s' is not calibrated. Calibrated: %s. Take a screenshot, find the "
                        "button and call etap_calibrate." % (k, sorted(d)))
    c = d[k]
    l, t, r, b = _rect(_main_window()["hwnd"])
    return (l + c["dx"] if c["ax"] == "L" else r - c["dx"]), (t + c["dy"] if c["ay"] == "T" else b - c["dy"])


def _place(element, x, y):
    _activate(_main_window()["hwnd"])
    bx, by = _cal_point(element)
    _mouse_click(bx, by)
    time.sleep(0.3)
    sx, sy = _to_screen(x, y)
    _mouse_click(sx, sy)
    time.sleep(0.35)


# ----------------------------------------------------------------------------
# Layer 3 - files (templates, exported XML, workspace)
# ----------------------------------------------------------------------------
def _norm_path(p):
    return os.path.normcase(os.path.realpath(p))


def _inside(path, root):
    if not root:
        return False
    try:
        return os.path.commonpath([_norm_path(path), _norm_path(root)]) == _norm_path(root)
    except ValueError:
        return False


def _resolve_path(path, write=False):
    aliases = {"workspace": WORKSPACE, "templates": TEMPLATE_DIR, "etap": ETAP_DIR}
    m = re.match(r"^(workspace|templates|etap):[\\/]?(.*)$", path or "", re.I)
    if m:
        base = aliases[m.group(1).lower()]
        if not base:
            raise ToolError("Folder alias '%s' is not available on this machine." % m.group(1))
        p = os.path.join(base, m.group(2))
    elif (path or "").lower() in aliases:
        p = aliases[path.lower()]
        if not p:
            raise ToolError("Folder alias '%s' is not available on this machine." % path)
    elif os.path.isabs(path or ""):
        p = path
    else:
        p = os.path.join(WORKSPACE, path or "")
    p = os.path.abspath(p)
    ok = [WORKSPACE, TEMPLATE_DIR] if write else [WORKSPACE, ETAP_DIR, TEMPLATE_DIR]
    if not any(_inside(p, r) for r in ok if r):
        raise ToolError("Path not allowed: %s. %s allowed under: %s"
                        % (p, "Writing" if write else "Reading", [r for r in ok if r]))
    return p


def _read_text_file(p):
    with open(p, "rb") as f:
        raw = f.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace")
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _xml_outline(p, max_depth=8, max_paths=300):
    import xml.etree.ElementTree as ET
    counts, attrs, samples, order = {}, {}, {}, []
    stack = []
    for ev, el in ET.iterparse(p, events=("start", "end")):
        if ev == "start":
            stack.append(re.sub(r"^\{.*?\}", "", el.tag))
            path = "/".join(stack[:max_depth])
            if path not in counts:
                order.append(path)
                counts[path] = 0
                attrs[path] = set()
            counts[path] += 1
            attrs[path].update(el.attrib.keys())
            if path not in samples and el.attrib:
                samples[path] = dict(list(el.attrib.items())[:25])
        else:
            if el.text and el.text.strip() and len(stack) and "/".join(stack[:max_depth]) not in samples:
                samples["/".join(stack[:max_depth])] = {"#text": el.text.strip()[:120]}
            stack.pop()
            el.clear()
    lines = []
    for path in order[:max_paths]:
        depth = path.count("/")
        a = sorted(attrs[path])
        lines.append("%s%s  x%d%s" % ("  " * depth, path.rsplit("/", 1)[-1], counts[path],
                                       ("  attrs=" + ",".join(a[:40]) + ("..." if len(a) > 40 else "")) if a else ""))
        if path in samples:
            s = json.dumps(samples[path], ensure_ascii=False)
            lines.append("%s  e.g. %s" % ("  " * depth, s[:600]))
    if len(order) > max_paths:
        lines.append("... %d more element paths" % (len(order) - max_paths))
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Tool implementations
# ----------------------------------------------------------------------------
def _text(s):
    return [{"type": "text", "text": s}]


def _image(png):
    return {"type": "image", "data": base64.b64encode(png).decode("ascii"), "mimeType": "image/png"}


def t_status(a):
    ea, err = _import_etap_api()
    info = {
        "python": sys.executable, "python_version": sys.version.split()[0],
        "etap_dir": ETAP_DIR, "templates_dir": TEMPLATE_DIR, "workspace": WORKSPACE,
        "etapPy_client": "importable" if ea else "NOT importable (%s)" % err,
        "api_connected": _STATE["url"] if _STATE["etap"] is not None else None,
        "api_url_configured": _STATE["url"],
        "calibrated_buttons": sorted(_cal_load()["buttons"]),
    }
    if IS_WIN:
        try:
            info["etap_windows"] = [{"title": w["title"], "exe": os.path.basename(w["exe"]), "rect": w["rect"]}
                                    for w in _find_etap_windows()]
        except Exception as e:
            info["etap_windows"] = "error: %s" % e
    else:
        info["etap_windows"] = "n/a (not Windows)"
    return _text(json.dumps(info, ensure_ascii=False, indent=1))


def t_discover_api(a):
    if not IS_WIN:
        raise ToolError("Discovery uses tasklist/netstat and only works on Windows.")
    pat = a.get("process_pattern") or r"etap|datahub|^oti"
    ports, procs = _listening_ports_of(pat)
    lines = ["ETAP-related processes: %s" % (", ".join("%s(pid %d)" % (n, p) for p, n in sorted(procs.items())) or "none")]
    if not ports:
        lines.append("No listening TCP ports owned by those processes. Open ETAP (and a project); the etapAPI "
                     "is hosted by DataHub only when ETAP runs and the API/DataHub feature is licensed/enabled.")
        return _text("\n".join(lines))
    paths = ["/", "/swagger/index.html", "/swagger/v1/swagger.json", "/swagger", "/api", "/help"]
    deadline = time.time() + float(a.get("time_budget_s", 25))
    for proc, pid, port in ports[:15]:
        for scheme in ("https", "http"):
            if time.time() > deadline:
                break
            hits = []
            for pth in paths:
                try:
                    st, ct, body = _http("GET", "%s://127.0.0.1:%d%s" % (scheme, port, pth), timeout=2)
                    hits.append("%s -> %s %s" % (pth, st, ct.split(";")[0]))
                    if pth == "/" and st >= 500:
                        break
                except Exception as e:
                    hits.append("%s -> %s" % (pth, type(e).__name__))
                    break  # scheme not spoken on this port
            lines.append("%s pid %d  %s://127.0.0.1:%d\n    %s" % (proc, pid, scheme, port, "\n    ".join(hits)))
    lines.append("\nNext: etap_connect with the base URL that answers (try both http and https), or open "
                 "the swagger URL with etap_rest to list endpoints.")
    return _text("\n".join(lines))


def t_connect(a):
    url = (a.get("url") or _STATE["url"] or "").strip()
    if not url:
        raise ToolError("Give url (e.g. from etap_discover_api) or set ETAP_API_URL in the extension settings.")
    ea, err = _import_etap_api()
    if ea is None:
        raise ToolError("etapPy client not importable: %s. Use etap_rest for raw HTTP calls instead." % err)
    if not hasattr(ea, "connect"):
        m, s, _ = _members(ea)
        raise ToolError("etap.api has no connect(). Members: %s / %s" % ([x["name"] for x in m], s))
    e = _run_with_timeout(lambda: ea.connect(url), float(a.get("timeout_s", 30)))
    _STATE["etap"], _STATE["url"] = e, url
    out = ["Connected object: %r  (url %s)" % (type(e).__name__, url)]
    for probe in ("ping", "getprojectname", "getprojectinfo"):
        app = getattr(e, "application", None)
        if app is not None and hasattr(app, probe):
            try:
                out.append("application.%s() -> %s" % (probe, _to_text(_run_with_timeout(getattr(app, probe), 15))[:500]))
            except Exception as ex:
                out.append("application.%s() failed: %s" % (probe, ex))
    out.append("\nAPI outline (section + methods):")
    out.extend(_outline(e))
    return _text(_deliver_text("\n".join(out), "api-outline"))


def t_api_describe(a):
    obj = _resolve_target(a.get("section", ""))
    m, s, v = _members(obj, doc_len=int(a.get("doc_chars", 600)))
    flt = (a.get("filter") or "").lower()
    if flt:
        m = [x for x in m if flt in x["name"].lower() or flt in x["doc"].lower()]
    out = {"target": a.get("section") or ("<connection>" if _STATE["etap"] is not None else "etap.api module"),
           "sections": s, "values": v, "methods": m}
    return _text(_deliver_text(json.dumps(out, ensure_ascii=False, indent=1), "api-describe"))


def t_api_call(a):
    obj = _resolve_target(a.get("section", ""))
    name = a.get("method") or ""
    fn = getattr(obj, name, None)
    if fn is None or not callable(fn):
        m, _, _ = _members(obj)
        raise ToolError("No method '%s'. Methods here: %s" % (name, [x["name"] for x in m]))
    args, kwargs = a.get("args") or [], a.get("kwargs") or {}
    res = _run_with_timeout(lambda: fn(*args, **kwargs), float(a.get("timeout_s", 120)))
    return _text(_deliver_text(_to_text(res), "api-%s" % _norm(name), a.get("save_as")))


def t_rest(a):
    target = a.get("path") or "/"
    base = (a.get("base_url") or _STATE["url"] or "").rstrip("/")
    if re.match(r"^https?://", target, re.I):
        url = target
    elif base:
        url = base + ("" if target.startswith("/") else "/") + target
    else:
        raise ToolError("Give a full URL in path, or base_url, or connect first.")
    host = urlparse(url).hostname or ""
    if not _is_private_host(host):
        raise ToolError("Only localhost / LAN ETAP hosts are allowed (got %s)." % host)
    st, ct, body = _http(a.get("method", "GET"), url, a.get("body"), a.get("headers"), float(a.get("timeout_s", 60)))
    text = body.decode("utf-8", errors="replace")
    head = "HTTP %s  %s  (%d bytes)  %s\n\n" % (st, ct, len(body), url)
    return _text(_deliver_text(head + _to_text(text), "rest", a.get("save_as")))


def t_screenshot(a):
    _need_win()
    max_side = int(a.get("max_side", 1400))
    region = a.get("region")
    if region:  # zoom into part of the CURRENT image, e.g. a toolbar
        x, y, w, h = [float(v) for v in region[:4]]
        sx1, sy1 = _to_screen(x, y)
        sx2, sy2 = _to_screen(x + w, y + h)
        png, scale, ow, oh = _grab(sx1, sy1, sx2 - sx1, sy2 - sy1, max_side, max_scale=4.0)
        _STATE["capture"] = {"mode": "region", "sx": sx1, "sy": sy1, "scale": scale}
        title = "zoomed region %s" % [int(v) for v in region[:4]]
    elif a.get("full_screen"):
        x, y, w, h = _virtual_screen()
        png, scale, ow, oh = _grab(x, y, w, h, max_side)
        _STATE["capture"] = {"mode": "screen", "scale": scale}
        title = "full screen"
    else:
        win = _main_window()
        if a.get("activate", True):
            _activate(win["hwnd"])
        l, t, cl, ct, cw, ch = _window_frame(win["hwnd"])
        png, scale, ow, oh = _grab(cl, ct, cw, ch, max_side)
        _STATE["capture"] = {"mode": "window", "hwnd": win["hwnd"], "off": (cl - l, ct - t), "scale": scale}
        title = win["title"]
    if a.get("save"):
        with open(os.path.join(WORKSPACE, "screenshot-%s.png" % _ts()), "wb") as f:
            f.write(png)
    note = ("%s - image %dx%d (scale %.3f). All x,y for etap_click/etap_drag/etap_place_element/etap_run_plan "
            "are pixel coordinates in THIS image until the next screenshot." % (title, ow, oh, scale))
    return [{"type": "text", "text": note}, _image(png)]


def _activate_for_frame():
    if _cap()["mode"] != "screen":
        _activate(_main_window()["hwnd"])


def t_click(a):
    _need_win()
    _activate_for_frame()
    sx, sy = _to_screen(a["x"], a["y"])
    _mouse_click(sx, sy, a.get("button", "left"), bool(a.get("double")))
    return _text("clicked %s%s at image (%s,%s) = screen (%d,%d)"
                 % ("double " if a.get("double") else "", a.get("button", "left"), a["x"], a["y"], sx, sy))


def t_drag(a):
    _need_win()
    _activate_for_frame()
    x1, y1 = _to_screen(a["x1"], a["y1"])
    x2, y2 = _to_screen(a["x2"], a["y2"])
    _mouse_drag(x1, y1, x2, y2)
    return _text("dragged (%s,%s) -> (%s,%s)" % (a["x1"], a["y1"], a["x2"], a["y2"]))


def t_type(a):
    _need_win()
    _type_text(a.get("text", ""))
    return _text("typed %d chars" % len(a.get("text", "")))


def t_keys(a):
    _need_win()
    keys = a.get("keys")
    for k in (keys if isinstance(keys, list) else [keys]):
        _press_combo(str(k))
        time.sleep(0.08)
    return _text("pressed %s" % keys)


def t_calibrate(a):
    _need_win()
    action = a.get("action", "set")
    if action == "list":
        d = _cal_load()["buttons"]
        pts = {}
        for k in sorted(d):
            try:
                pts[k] = list(_from_screen(*_cal_point(k)))
            except Exception as e:
                pts[k] = str(e)
        return _text("Calibrated buttons (image coords in current frame): %s" % json.dumps(pts))
    if action == "clear":
        d = _cal_load()
        names = [_norm(n) for n in (a.get("names") or list(d["buttons"]))]
        for n in names:
            d["buttons"].pop(n, None)
        _cal_save(d)
        return _text("removed: %s" % names)
    items = a.get("buttons") or ([{"name": a["name"], "x": a["x"], "y": a["y"]}] if a.get("name") else [])
    if not items:
        raise ToolError("Give name,x,y or buttons=[{name,x,y},...].")
    saved = [_cal_set(i["name"], i["x"], i["y"]) for i in items]
    return _text("saved to %s: %s" % (CAL_FILE, saved))


def t_place(a):
    _need_win()
    _place(a["element"], a["x"], a["y"])
    return _text("placed %s at (%s,%s). Verify with etap_screenshot." % (a["element"], a["x"], a["y"]))


def t_run_plan(a):
    _need_win()
    ox, oy = (a.get("origin") or [0, 0])[:2]
    done, log_lines = 0, []
    _activate(_main_window()["hwnd"])
    for i, s in enumerate(a.get("steps") or []):
        op = (s.get("op") or "").lower()
        try:
            if op == "place":
                _place(s["element"], ox + s["x"], oy + s["y"])
            elif op in ("connect", "drag"):
                f, t = s.get("from") or [s["x1"], s["y1"]], s.get("to") or [s["x2"], s["y2"]]
                x1, y1 = _to_screen(ox + f[0], oy + f[1])
                x2, y2 = _to_screen(ox + t[0], oy + t[1])
                _mouse_drag(x1, y1, x2, y2)
            elif op in ("click", "double_click"):
                sx, sy = _to_screen(ox + s["x"], oy + s["y"])
                _mouse_click(sx, sy, s.get("button", "left"), op == "double_click" or bool(s.get("double")))
            elif op == "type":
                _type_text(s.get("text", ""))
            elif op == "keys":
                ks = s.get("keys")
                for k in (ks if isinstance(ks, list) else [ks]):
                    _press_combo(str(k))
                    time.sleep(0.08)
            elif op == "wait":
                time.sleep(float(s.get("ms", 300)) / 1000.0)
            else:
                raise ToolError("unknown op '%s'" % op)
            time.sleep(float(a.get("step_delay_ms", 150)) / 1000.0)
            done += 1
            log_lines.append("%d %s ok%s" % (i, op, (" (%s)" % s["label"]) if s.get("label") else ""))
        except Exception as e:
            log_lines.append("%d %s FAILED: %s" % (i, op, e))
            break
    content = _text("plan: %d/%d steps done\n%s" % (done, len(a.get("steps") or []), "\n".join(log_lines)))
    if a.get("screenshot_after", True):
        time.sleep(0.3)
        content += t_screenshot({"activate": False, "full_screen": _cap()["mode"] == "screen"})
    return content


def t_open_project(a):
    p = os.path.abspath(a.get("path", ""))
    if not os.path.isfile(p) or not p.lower().endswith(".oti"):
        raise ToolError("Give the full path of an existing ETAP project file (*.OTI).")
    if not IS_WIN:
        raise ToolError("Only on Windows.")
    os.startfile(p)  # noqa  (Windows only)
    return _text("Opening %s in ETAP. Wait ~20-60 s, then call etap_screenshot (ETAP may show a login/"
                 "access-level dialog the user must confirm)." % p)


def t_list_files(a):
    p = _resolve_path(a.get("dir") or "workspace")
    if not os.path.isdir(p):
        raise ToolError("Not a folder: %s" % p)
    pat = a.get("pattern") or "*"
    rows = []
    if a.get("recursive"):
        for root, dirs, files in os.walk(p):
            for fn in files:
                if fnmatch.fnmatch(fn.lower(), pat.lower()):
                    rows.append(os.path.join(root, fn))
            if len(rows) > 2000:
                break
    else:
        rows = [os.path.join(p, n) for n in sorted(os.listdir(p)) if fnmatch.fnmatch(n.lower(), pat.lower())
                or os.path.isdir(os.path.join(p, n))]
    out = []
    for f in rows[:500]:
        try:
            st = os.stat(f)
            out.append("%s%s  %s  %s" % (os.path.relpath(f, p), "/" if os.path.isdir(f) else "",
                                         "" if os.path.isdir(f) else "%d B" % st.st_size,
                                         time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))))
        except OSError:
            pass
    more = "" if len(rows) <= 500 else "\n... %d more" % (len(rows) - 500)
    return _text("%s\n%s%s" % (p, "\n".join(out) or "(empty)", more))


def t_read_file(a):
    p = _resolve_path(a.get("path", ""))
    if not os.path.isfile(p):
        raise ToolError("File not found: %s" % p)
    txt = _read_text_file(p)
    off, n = int(a.get("offset", 0)), int(a.get("max_chars", 20000))
    chunk = txt[off:off + n]
    tail = "" if off + n >= len(txt) else "\n\n... [%d of %d chars shown; next offset %d]" % (len(chunk), len(txt), off + n)
    return _text("%s (%d chars)\n\n%s%s" % (p, len(txt), chunk, tail))


def t_write_file(a):
    p = _resolve_path(a.get("path", ""), write=True)
    content = a.get("content", "")
    if os.path.exists(p):
        if not a.get("overwrite"):
            raise ToolError("%s exists. Pass overwrite=true (a .bak copy is kept)." % p)
        bak = "%s.bak-%s" % (p, _ts())
        with open(p, "rb") as src, open(bak, "wb") as dst:
            dst.write(src.read())
    os.makedirs(os.path.dirname(p), exist_ok=True)
    enc = (a.get("encoding") or "utf-8").lower()
    with open(p, "w", encoding="utf-16" if enc == "utf-16" else "utf-8", newline="") as f:
        f.write(content)
    if p.lower().endswith(".xml"):
        try:
            import xml.etree.ElementTree as ET
            ET.parse(p)
        except Exception as e:
            return _text("written %s, but it is NOT well-formed XML: %s" % (p, e))
    return _text("written %s (%d chars)" % (p, len(content)))


def t_xml_outline(a):
    p = _resolve_path(a.get("path", ""))
    if not os.path.isfile(p):
        raise ToolError("File not found: %s" % p)
    return _text(_deliver_text("%s\n%s" % (p, _xml_outline(p, int(a.get("max_depth", 8)))), "xml-outline"))


# ----------------------------------------------------------------------------
# Tool catalogue
# ----------------------------------------------------------------------------
def _schema(props, required=()):
    return {"type": "object", "properties": props, "required": list(required)}


XY = {"x": {"type": "number"}, "y": {"type": "number"}}

TOOLS = [
    ("etap_status", "Environment check: Python used, ETAP folder, workspace, whether the etapPy client is "
     "importable, open ETAP windows, API connection and calibrated toolbar buttons. Call this first.",
     _schema({}), t_status),
    ("etap_discover_api", "Find the etapAPI (REST, hosted by ETAP DataHub) on this PC: lists ports opened by "
     "ETAP processes and probes http/https + swagger paths. Windows only.",
     _schema({"process_pattern": {"type": "string", "description": "regex for process names (default etap|datahub|^oti)"},
              "time_budget_s": {"type": "number"}}), t_discover_api),
    ("etap_connect", "Connect with the etapPy client: etap.api.connect(url). Returns ping/project name and an "
     "outline of every API section and method available in THIS ETAP build.",
     _schema({"url": {"type": "string", "description": "base URL of the etapAPI, e.g. from etap_discover_api"},
              "timeout_s": {"type": "number"}}), t_connect),
    ("etap_api_describe", "Introspect the etapPy API: list sections, method signatures and docstrings. "
     "section is a dotted path from the connection, e.g. 'projectdata' or 'studies'. Empty = top level.",
     _schema({"section": {"type": "string"}, "filter": {"type": "string", "description": "substring filter"},
              "doc_chars": {"type": "integer"}}), t_api_describe),
    ("etap_api_call", "Call any etapPy method, e.g. section='projectdata', method='getxml' or a load-flow run. "
     "Large results are saved to the workspace and truncated.",
     _schema({"section": {"type": "string"}, "method": {"type": "string"},
              "args": {"type": "array", "items": {}}, "kwargs": {"type": "object"},
              "timeout_s": {"type": "number"}, "save_as": {"type": "string", "description": "file name in workspace"}},
             ["method"]), t_api_call),
    ("etap_rest", "Raw HTTP request to the ETAP DataHub/etapAPI (localhost or LAN only; self-signed https ok). "
     "Use to read the swagger JSON or call endpoints the etapPy client lacks.",
     _schema({"method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
              "path": {"type": "string", "description": "full URL or path relative to base_url/connected url"},
              "base_url": {"type": "string"}, "body": {}, "headers": {"type": "object"},
              "timeout_s": {"type": "number"}, "save_as": {"type": "string"}}, ["path"]), t_rest),
    ("etap_screenshot", "Bring ETAP to front and capture its window (or the full screen, or a zoomed region). "
     "Returns a PNG. Coordinates of later GUI tools refer to pixels of the latest screenshot.",
     _schema({"full_screen": {"type": "boolean"}, "max_side": {"type": "integer", "description": "default 1400"},
              "region": {"type": "array", "items": {"type": "number"},
                         "description": "[x,y,w,h] in the latest image: zoom in (up to 4x), e.g. on a toolbar"},
              "activate": {"type": "boolean"}, "save": {"type": "boolean"}}), t_screenshot),
    ("etap_click", "Click at image coordinates of the latest screenshot (left/right, optional double-click; "
     "double-click an element to open its property editor). button='none' only hovers (shows tooltips).",
     _schema(dict(XY, button={"type": "string", "enum": ["left", "right", "middle", "none"]}, double={"type": "boolean"}),
             ["x", "y"]), t_click),
    ("etap_drag", "Drag with the left mouse button (connect element pins, move or resize, rubber-band select).",
     _schema({"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"}},
             ["x1", "y1", "x2", "y2"]), t_drag),
    ("etap_type_text", "Type text (Unicode) into the focused ETAP field. \\n = Enter, \\t = Tab.",
     _schema({"text": {"type": "string"}}, ["text"]), t_type),
    ("etap_press_keys", "Press key combos, e.g. 'esc', 'enter', 'ctrl+s', 'delete', 'ctrl+z', or a list.",
     _schema({"keys": {"description": "string or array of strings"}}, ["keys"]), t_keys),
    ("etap_calibrate", "Remember where ETAP toolbar buttons are (e.g. bus, power_grid, lv_cb, cable, "
     "transformer_2w, inverter, pv_array, lumped_load, battery, dc_bus). Give image coords from the latest "
     "screenshot. Stored relative to the nearest window edge so it survives resizing. action=list|clear|set.",
     _schema({"action": {"type": "string", "enum": ["set", "list", "clear"]}, "name": {"type": "string"},
              "x": {"type": "number"}, "y": {"type": "number"},
              "buttons": {"type": "array", "items": {"type": "object", "properties": dict(XY, name={"type": "string"})}},
              "names": {"type": "array", "items": {"type": "string"}}}), t_calibrate),
    ("etap_place_element", "Place one element on the one-line view: clicks its calibrated toolbar button, "
     "then clicks the canvas at (x,y). ETAP must be in Edit mode.",
     _schema(dict(XY, element={"type": "string"}), ["element", "x", "y"]), t_place),
    ("etap_run_plan", "Run many GUI steps in one call, then return a screenshot. steps: "
     "{op:'place',element,x,y} | {op:'connect',from:[x,y],to:[x,y]} | {op:'click'|'double_click',x,y} | "
     "{op:'type',text} | {op:'keys',keys} | {op:'wait',ms}; optional label. Coordinates are added to origin.",
     _schema({"steps": {"type": "array", "items": {"type": "object"}}, "origin": {"type": "array", "items": {"type": "number"}},
              "step_delay_ms": {"type": "number"}, "screenshot_after": {"type": "boolean"}}, ["steps"]), t_run_plan),
    ("etap_open_project", "Open an ETAP project file (*.OTI) with ETAP.",
     _schema({"path": {"type": "string"}}, ["path"]), t_open_project),
    ("etap_list_files", "List files. dir may be 'workspace', 'templates', 'etap' (ETAP install folder, "
     "read-only) or a path inside them; prefixes like 'etap:Example-IEC' work too.",
     _schema({"dir": {"type": "string"}, "pattern": {"type": "string"}, "recursive": {"type": "boolean"}}), t_list_files),
    ("etap_read_file", "Read a text/XML file from the workspace, templates or ETAP folder (UTF-8/UTF-16 auto).",
     _schema({"path": {"type": "string"}, "offset": {"type": "integer"}, "max_chars": {"type": "integer"}}, ["path"]),
     t_read_file),
    ("etap_write_file", "Write a text/XML file into the workspace or the ETAP Templates folder (e.g. a new OLV "
     "template). Never overwrites unless overwrite=true; keeps a .bak copy. XML is checked for well-formedness.",
     _schema({"path": {"type": "string"}, "content": {"type": "string"}, "overwrite": {"type": "boolean"},
              "encoding": {"type": "string", "enum": ["utf-8", "utf-16"]}}, ["path", "content"]), t_write_file),
    ("etap_xml_outline", "Summarize a (large) XML file: element paths, counts, attribute names and one sample "
     "each. Use it to learn the ETAP one-line/template XML schema before generating XML.",
     _schema({"path": {"type": "string"}, "max_depth": {"type": "integer"}}, ["path"]), t_xml_outline),
]
HANDLERS = {n: f for n, _, _, f in TOOLS}

INSTRUCTIONS = """ETAP MCP server (ETAP 21.x on Windows).
Draw a one-line diagram (GUI layer, works on every ETAP build):
1. etap_status, then etap_screenshot. The user must have a project open, the one-line view (OLV) active and ETAP in Edit mode.
2. If the needed toolbar buttons are not calibrated: find them on the screenshot (AC/DC Edit toolbars, usually on the right), then etap_calibrate buttons=[{name,x,y},...]. Toolbar icons are small: zoom with etap_screenshot region=[x,y,w,h], read the icons (etap_click button='none' hovers; a screenshot then shows the tooltip), calibrate from the zoomed image, then take a normal screenshot again. Use names like power_grid, bus, lv_cb, hv_cb, cable, transformer_2w, inverter, pv_array, lumped_load, battery, dc_bus.
3. Place and connect with etap_run_plan (place = toolbar button + canvas click; connect = drag from a pin of one element to a pin/bus of another; a whole bus is a connection target). Leave ~120-180 px between elements.
4. Screenshot after every batch and fix mistakes (ctrl+z = undo). Double-click an element to open its editor, type ratings, Enter/OK.
5. Remind the user to save (ctrl+s) and keep a backup copy of the project before large edits.
API layer: etap_discover_api -> etap_connect(url) -> etap_api_describe -> etap_api_call (project data, one-line XML, run studies). If the API offers element creation in this build, prefer it to the GUI. etap_rest reads the swagger JSON.
Template layer: ETAP OLV templates are XML. Learn the schema from an existing template or exported XML with etap_xml_outline/etap_read_file before writing a new one with etap_write_file into 'templates:'."""

PROMPTS = {
    "ve_so_do_pv_mai_nha": {
        "description": "Vẽ sơ đồ một sợi hệ điện mặt trời mái nhà (bám tải, tựa lưới, không phát ngược) trong ETAP",
        "arguments": [{"name": "ghi_chu", "description": "Số liệu/yêu cầu thêm (công suất, điện áp...)", "required": False}],
    }
}


def _prompt_text(name, args):
    ex = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples", "rooftop_pv_20kwp.json")
    topo = ""
    try:
        with open(ex, "r", encoding="utf-8") as f:
            topo = f.read()
    except Exception:
        pass
    return ("Hãy vẽ trong ETAP sơ đồ một sợi hệ điện mặt trời mái nhà theo topology dưới đây, dùng các tool etap_*. "
            "Làm theo quy trình: etap_status -> etap_screenshot -> hiệu chuẩn nút toolbar còn thiếu -> etap_run_plan "
            "đặt phần tử theo bố cục -> nối dây -> chụp lại kiểm tra -> nhập thông số qua hộp thoại (double-click). "
            "Báo tôi trước khi lưu dự án.\n\nYêu cầu thêm: %s\n\nTopology (JSON):\n%s"
            % (args.get("ghi_chu") or "(không có)", topo or "(không tìm thấy examples/rooftop_pv_20kwp.json)"))


# ----------------------------------------------------------------------------
# MCP / JSON-RPC plumbing
# ----------------------------------------------------------------------------
def _send(obj):
    _OUT.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _OUT.flush()


def _err(id_, code, msg):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": msg}}


def handle(msg):
    if not isinstance(msg, dict):
        return _err(None, -32600, "Invalid Request")
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method is None:  # a response from the client; we never send requests
        return None
    if mid is None:  # notification
        return None
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            result = {"protocolVersion": want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                      "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in TOOLS]}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in HANDLERS:
                return _err(mid, -32602, "Unknown tool: %s" % name)
            try:
                result = {"content": HANDLERS[name](args), "isError": False}
            except ToolError as e:
                result = {"content": _text(str(e)), "isError": True}
            except KeyError as e:
                result = {"content": _text("Missing argument: %s" % e), "isError": True}
            except Exception as e:
                tb = traceback.format_exc().strip().splitlines()
                result = {"content": _text("%s: %s\n%s" % (type(e).__name__, e, "\n".join(tb[-5:]))), "isError": True}
        elif method == "prompts/list":
            result = {"prompts": [dict(name=k, **v) for k, v in PROMPTS.items()]}
        elif method == "prompts/get":
            name = params.get("name")
            if name not in PROMPTS:
                return _err(mid, -32602, "Unknown prompt: %s" % name)
            result = {"description": PROMPTS[name]["description"],
                      "messages": [{"role": "user", "content": {"type": "text",
                                                                "text": _prompt_text(name, params.get("arguments") or {})}}]}
        else:
            return _err(mid, -32601, "Method not found: %s" % method)
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as e:
        return _err(mid, -32603, "Internal error: %s" % e)


def serve():
    log("started; python %s; etap_dir=%s; workspace=%s" % (sys.version.split()[0], ETAP_DIR, WORKSPACE))
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8-sig"))
        except Exception:
            _send(_err(None, -32700, "Parse error"))
            continue
        if isinstance(msg, list):
            out = [r for r in (handle(m) for m in msg) if r is not None]
            if out:
                _send(out)
        else:
            r = handle(msg)
            if r is not None:
                _send(r)


def selftest():
    print(t_status({})[0]["text"])
    if IS_WIN:
        try:
            print(t_discover_api({"time_budget_s": 15})[0]["text"])
        except Exception as e:
            print("discover failed:", e)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.stdout = sys.__stdout__
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass
        selftest()
    else:
        serve()
