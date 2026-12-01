import io, sys, os, json, importlib.util
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
os.environ["ETAP_MCP_WORKSPACE"] = "/tmp/etap-ws-unit"
import etap_mcp_server as S
sys.stdout = sys.__stdout__

# 1) PNG encoder + BGRA->RGB, verified by Pillow (run under 3.13 which has PIL)
w, h = 7, 5
bgra = bytearray()
for y in range(h):
    for x in range(w):
        bgra += bytes([x * 30 % 256, y * 50 % 256, (x + y) * 20 % 256, 255])  # B,G,R,A
png = S._png(w, h, S._bgra_to_rgb(bytes(bgra), w, h))
from PIL import Image
im = Image.open(io.BytesIO(png)); im.load()
assert im.size == (w, h) and im.mode == "RGB"
assert im.getpixel((3, 2)) == ((3 + 2) * 20, 2 * 50, 3 * 30), im.getpixel((3, 2))
print("PNG ok", im.size)

# 2) tasklist / netstat parsing (English + localized state words)
TASK = '"System","4","Services","0","144 K"\n"ETAPS64.exe","5120","Console","1","812,332 K"\n"Etap.DataHub.exe","6000","Console","1","90,000 K"\n"chrome.exe","777","Console","1","1 K"\n'
NET = """
Active Connections
  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1100
  TCP    0.0.0.0:60000          0.0.0.0:0              ĐANG NGHE       6000
  TCP    127.0.0.1:50443        0.0.0.0:0              LISTENING       5120
  TCP    127.0.0.1:50443        127.0.0.1:50510        ESTABLISHED     5120
  TCP    [::]:60001             [::]:0                 LISTENING       6000
  TCP    192.168.1.5:50       8.8.8.8:10              ESTABLISHED     5120
"""
S._run_cmd = lambda cmd, timeout=20: TASK if cmd[0] == "tasklist" else NET
ports, procs = S._listening_ports_of(r"etap|datahub|^oti")
print("ports", ports)
assert [p[2] for p in ports] == [50443, 60000, 60001] and 777 not in procs

# 3) calibration math: offsets from nearest edge survive a resize
S.IS_WIN = True
S._need_win = lambda: None
win = {"hwnd": 1, "rect": [0, 0, 1600, 900], "title": "ETAP 21.0.2 - [OLV1]", "area": 1}
S._main_window = lambda: win
S._rect = lambda hwnd: tuple(win["rect"])
S._virtual_screen = lambda: (0, 0, 1920, 1080)
S._STATE["capture"] = S._window_cap(1, 1400)        # scale 1400/1600 = 0.875
sc = S._STATE["capture"]["scale"]; assert abs(sc - 0.875) < 1e-9
S._cal_set("Bus", 1550 * sc, 300 * sc)             # a right-docked toolbar button
S._cal_set("Power Grid", 40 * sc, 120 * sc)        # left/top toolbar button
assert S._cal_point("bus") == (1550, 300) and S._cal_point("power_grid") == (40, 120)
win["rect"] = [100, 50, 1300, 850]                 # user resized & moved the window
assert S._cal_point("bus") == (1300 - 50, 50 + 300), S._cal_point("bus")
assert S._cal_point("power_grid") == (140, 170)
print("calibration ok", S._cal_point("bus"), S._cal_point("power_grid"))

# 4) maximized window: rect has -8 px borders, capture is clamped -> coordinates must not drift
win["rect"] = [-8, -8, 1928, 1088]
S._STATE["capture"] = S._window_cap(1, 1400)
s = S._STATE["capture"]["scale"]
assert S._to_screen(0, 0) == (0, 0), S._to_screen(0, 0)
assert S._to_screen(700, 300) == (round(700 / s), round(300 / s))
assert S._from_screen(*S._to_screen(700, 300)) == (700, 300)
# region (zoom) frame
S._STATE["capture"] = {"mode": "region", "sx": 1700, "sy": 100, "scale": 4.0}
assert S._to_screen(40, 80) == (1710, 120)
print("coords ok")

# 5) key parsing
assert S._vk("ctrl") == 0x11 and S._vk("F2") == 0x71 and S._vk("s") == ord("S") and S._vk("Delete") == 0x2E
try:
    S._vk("hyper"); raise SystemExit("should fail")
except S.ToolError:
    pass
print("keys ok")

# 6) ctypes struct layouts (as on 64-bit Windows)
import ctypes
from ctypes import wintypes as W
# emulate Windows LLP64 sizes (on Linux DWORD/LONG are 8 bytes)
W.DWORD = ctypes.c_uint32; W.LONG = ctypes.c_int32; W.WORD = ctypes.c_uint16; W.UINT = ctypes.c_uint32
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "etap_mcp_server.py"), encoding="utf-8").read()
start = src.index("    ULONG_PTR = ctypes.c_size_t"); end = src.index("    def _proto(")
ns = {"ctypes": ctypes, "W": W}
exec("\n".join(l[4:] for l in src[start:end].splitlines() if not l.strip().startswith(("user32", "gdi32", "kernel32", "WNDENUMPROC"))), ns)
print("sizeof INPUT", ctypes.sizeof(ns["INPUT"]), "KEYBDINPUT", ctypes.sizeof(ns["KEYBDINPUT"]), "BITMAPINFOHEADER", ctypes.sizeof(ns["BITMAPINFOHEADER"]))
assert ctypes.sizeof(ns["INPUT"]) == 40 and ctypes.sizeof(ns["BITMAPINFOHEADER"]) == 40
print("ALL UNIT CHECKS PASSED")
