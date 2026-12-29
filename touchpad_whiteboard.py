"""Touchpad whiteboard: write on your real touchpad, see it on a white screen.

Run it on Windows with Python 3.8 or newer. Nothing to install.
It reads finger positions from the touchpad, and serves the whiteboard page
to this computer only (127.0.0.1). Close this window to stop it.
"""
import ctypes, json, os, queue, subprocess, sys, threading, time, webbrowser
from ctypes import wintypes as wt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8765
URL = f"http://127.0.0.1:{PORT}/"


class Hub:
    """Passes touches from the touchpad reader to the open page."""
    def __init__(self):
        self.clients, self.lock = [], threading.Lock()
        self.info = {"ok": False, "aspect": 0, "error": ""}
        self.last = [0, 0, 0]

    def _send(self, kind, data):
        msg = (f"event: {kind}\n" if kind else "") + f"data: {json.dumps(data)}\n\n"
        with self.lock:
            for q in self.clients:
                q.put(msg.encode())

    def touch(self, fingers, x, y):
        now = [fingers, round(x, 5), round(y, 5)]
        if now != self.last:
            self.last = now
            self._send("", now)

    def set_info(self, **kw):
        self.info.update(kw)
        self._send("info", self.info)

    def join(self):
        q = queue.Queue()
        q.put(f"event: info\ndata: {json.dumps(self.info)}\n\n".encode())
        q.put(f"data: {json.dumps(self.last)}\n\n".encode())
        with self.lock:
            self.clients.append(q)
        return q

    def leave(self, q):
        with self.lock:
            self.clients.remove(q)


hub = Hub()


class Frames:
    """Turns touchpad reports into touches. One frame can span several reports."""
    def __init__(self, emit):
        self.emit, self.want, self.got, self.track, self.sure = emit, 0, [], None, False

    def report(self, count, contacts):
        """contacts: (id, touching, confident, x, y) with x and y from 0 to 1"""
        if count:
            self.want, self.got = count, []
        self.got += contacts[:max(0, self.want - len(self.got))]
        if not self.want or len(self.got) < self.want:
            return
        self.want = 0
        self.sure = self.sure or any(c[2] for c in self.got)
        down = {c[0]: c for c in self.got if c[1] and (c[2] or not self.sure)}
        if self.track not in down:
            self.track = min(down) if down else None
        if down:
            c = down[self.track]
            self.emit(len(down), min(1, max(0, c[3])), min(1, max(0, c[4])))
        else:
            self.emit(0, 0, 0)


# ---------------------------------------------------------------- Windows
class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("page", wt.USHORT), ("usage", wt.USHORT), ("flags", wt.DWORD), ("hwnd", wt.HWND)]


class RAWINPUTDEVICELIST(ctypes.Structure):
    _fields_ = [("handle", wt.HANDLE), ("type", wt.DWORD)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("size", wt.DWORD), ("device", wt.HANDLE), ("wparam", ctypes.c_size_t)]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [("usage", wt.USHORT), ("page", wt.USHORT), ("in_len", wt.USHORT), ("out_len", wt.USHORT),
                ("feat_len", wt.USHORT), ("reserved", wt.USHORT * 17), ("nodes", wt.USHORT),
                ("in_buttons", wt.USHORT), ("in_values", wt.USHORT), ("rest", wt.USHORT * 7)]


class HIDP_VALUE_CAPS(ctypes.Structure):
    _fields_ = [("page", wt.USHORT), ("report_id", ctypes.c_ubyte), ("alias", ctypes.c_ubyte),
                ("bits", wt.USHORT), ("link", wt.USHORT), ("link_usage", wt.USHORT), ("link_page", wt.USHORT),
                ("is_range", ctypes.c_ubyte), ("f1", ctypes.c_ubyte), ("f2", ctypes.c_ubyte),
                ("absolute", ctypes.c_ubyte), ("has_null", ctypes.c_ubyte), ("f3", ctypes.c_ubyte),
                ("bit_size", wt.USHORT), ("count", wt.USHORT), ("reserved", wt.USHORT * 5),
                ("unit_exp", ctypes.c_uint32), ("unit", ctypes.c_uint32),
                ("lmin", ctypes.c_int32), ("lmax", ctypes.c_int32),
                ("pmin", ctypes.c_int32), ("pmax", ctypes.c_int32),
                ("usage", wt.USHORT), ("tail", wt.USHORT * 7)]


assert ctypes.sizeof(HIDP_CAPS) == 64 and ctypes.sizeof(HIDP_VALUE_CAPS) == 72

RID_INPUT, RIDI_PREPARSED, RIDI_INFO = 0x10000003, 0x20000005, 0x2000000B
WM_INPUT, HID_OK = 0x00FF, 0x00110000
BAD = 0xFFFFFFFF


class Touchpad:
    def __init__(self, emit):
        self.frames, self.devices = Frames(emit), {}
        self.u = u = ctypes.WinDLL("user32", use_last_error=True)
        self.h = h = ctypes.WinDLL("hid")
        self.k = k = ctypes.WinDLL("kernel32", use_last_error=True)
        P, UINT, UL = ctypes.c_void_p, wt.UINT, ctypes.c_uint32
        self.WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, UINT, ctypes.c_size_t, ctypes.c_ssize_t)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", UINT), ("proc", self.WNDPROC), ("a", ctypes.c_int), ("b", ctypes.c_int),
                        ("inst", P), ("icon", P), ("cursor", P), ("brush", P),
                        ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]
        self.WNDCLASS = WNDCLASS
        u.DefWindowProcW.argtypes = [wt.HWND, UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        u.DefWindowProcW.restype = ctypes.c_ssize_t
        u.RegisterClassW.argtypes = [P]
        u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD] + [ctypes.c_int] * 4 + [wt.HWND, P, P, P]
        u.CreateWindowExW.restype = wt.HWND
        u.RegisterRawInputDevices.argtypes = [P, UINT, UINT]
        u.GetRawInputDeviceList.argtypes = [P, P, UINT]
        u.GetRawInputDeviceList.restype = UINT
        u.GetRawInputData.argtypes = [P, UINT, P, P, UINT]
        u.GetRawInputData.restype = UINT
        u.GetRawInputDeviceInfoW.argtypes = [P, UINT, P, P]
        u.GetRawInputDeviceInfoW.restype = UINT
        u.GetMessageW.argtypes = [P, wt.HWND, UINT, UINT]
        u.DispatchMessageW.argtypes = [P]
        k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        k.GetModuleHandleW.restype = P
        h.HidP_GetCaps.argtypes = [P, P]
        h.HidP_GetValueCaps.argtypes = [ctypes.c_int, P, P, P]
        h.HidP_GetUsageValue.argtypes = [ctypes.c_int, wt.USHORT, wt.USHORT, wt.USHORT, P, P, P, UL]
        h.HidP_GetUsages.argtypes = [ctypes.c_int, wt.USHORT, wt.USHORT, P, P, P, P, UL]

    def present(self):
        """Is there a precision touchpad (HID page 0x0D, usage 0x05)?"""
        n, size = wt.UINT(0), ctypes.sizeof(RAWINPUTDEVICELIST)
        self.u.GetRawInputDeviceList(None, ctypes.byref(n), size)
        items = (RAWINPUTDEVICELIST * max(1, n.value))()
        got = self.u.GetRawInputDeviceList(items, ctypes.byref(n), size)
        for d in items[:0 if got == BAD else got]:
            if d.type != 2:
                continue
            info = (ctypes.c_uint32 * 8)()          # RID_DEVICE_INFO, 32 bytes
            info[0] = 32
            c = wt.UINT(32)
            if self.u.GetRawInputDeviceInfoW(d.handle, RIDI_INFO, info, ctypes.byref(c)) == BAD:
                continue
            if info[5] & 0xFFFF == 0x0D and info[5] >> 16 == 0x05:
                return self.device(d.handle)
        return None

    def device(self, handle):
        if handle in self.devices:
            return self.devices[handle]
        self.devices[handle] = None
        n = wt.UINT(0)
        self.u.GetRawInputDeviceInfoW(handle, RIDI_PREPARSED, None, ctypes.byref(n))
        if not n.value:
            return None
        pre = ctypes.create_string_buffer(n.value)
        if self.u.GetRawInputDeviceInfoW(handle, RIDI_PREPARSED, pre, ctypes.byref(n)) == BAD:
            return None
        caps = HIDP_CAPS()
        if self.h.HidP_GetCaps(pre, ctypes.byref(caps)) != HID_OK or not caps.in_values:
            return None
        vals, m = (HIDP_VALUE_CAPS * caps.in_values)(), wt.USHORT(caps.in_values)
        if self.h.HidP_GetValueCaps(0, vals, ctypes.byref(m), pre) != HID_OK:
            return None
        xs = {v.link: v for v in vals[:m.value] if v.page == 1 and v.usage == 0x30}
        ys = {v.link: v for v in vals[:m.value] if v.page == 1 and v.usage == 0x31}
        links = sorted(set(xs) & set(ys))
        if not links:
            return None
        x, y = xs[links[0]], ys[links[0]]
        w, h = x.pmax - x.pmin, y.pmax - y.pmin
        if w <= 0 or h <= 0 or not 1 <= w / h <= 3:
            w, h = x.lmax - x.lmin, y.lmax - y.lmin
        self.devices[handle] = d = dict(pre=pre, xs=xs, ys=ys, links=links, aspect=w / h if w > 0 and h > 0 else 1.6)
        return d

    def value(self, d, page, link, usage, rep, size):
        v = ctypes.c_uint32(0)
        ok = self.h.HidP_GetUsageValue(0, page, link, usage, ctypes.byref(v), d["pre"], rep, size)
        return v.value if ok & 0xFFFFFFFF == HID_OK else None

    def on_input(self, lparam):
        hs, n = ctypes.sizeof(RAWINPUTHEADER), wt.UINT(0)
        self.u.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(n), hs)
        if n.value <= hs + 8:
            return
        buf = ctypes.create_string_buffer(n.value)
        if self.u.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(n), hs) == BAD:
            return
        head = RAWINPUTHEADER.from_buffer(buf)
        d = self.device(head.device) if head.type == 2 else None
        if not d:
            return
        size, count = (ctypes.c_uint32 * 2).from_buffer(buf, hs)
        for i in range(count):
            at = hs + 8 + i * size
            rep = ctypes.create_string_buffer(buf.raw[at:at + size], size)
            out = []
            for link in d["links"]:
                x, y = self.value(d, 1, link, 0x30, rep, size), self.value(d, 1, link, 0x31, rep, size)
                if x is None or y is None:
                    continue
                us, m = (wt.USHORT * 16)(), ctypes.c_uint32(16)
                ok = self.h.HidP_GetUsages(0, 0x0D, link, us, ctypes.byref(m), d["pre"], rep, size)
                on = set(us[:m.value]) if ok & 0xFFFFFFFF == HID_OK else set()
                cx, cy = d["xs"][link], d["ys"][link]
                out.append((self.value(d, 0x0D, link, 0x51, rep, size) or 0, 0x42 in on, 0x47 in on,
                            (x - cx.lmin) / max(1, cx.lmax - cx.lmin), (y - cy.lmin) / max(1, cy.lmax - cy.lmin)))
            n_down = self.value(d, 0x0D, 0, 0x54, rep, size)
            self.frames.report(len(out) if n_down is None else n_down, out)

    def run(self):
        def proc(hwnd, msg, w, l):
            if msg == WM_INPUT:
                try:
                    self.on_input(l)
                except Exception as e:
                    print("Touchpad report skipped:", e)
            return self.u.DefWindowProcW(hwnd, msg, w, l)
        self.proc = self.WNDPROC(proc)                       # keep a reference
        inst = self.k.GetModuleHandleW(None)
        wc = self.WNDCLASS(proc=self.proc, inst=inst, name="TouchpadWhiteboard")
        self.u.RegisterClassW(ctypes.byref(wc))
        hwnd = self.u.CreateWindowExW(0, wc.name, "", 0, 0, 0, 0, 0, None, None, inst, None)
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        rid = RAWINPUTDEVICE(0x0D, 0x05, 0x100, hwnd)        # 0x100: also when another window is in front
        if not self.u.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
            raise ctypes.WinError(ctypes.get_last_error())
        d = self.present()
        if not d:
            hub.set_info(ok=False, error="Windows does not show a precision touchpad here, so I can't read your finger. Hold Ctrl and slide instead.")
            print("No precision touchpad found.")
        else:
            hub.set_info(ok=True, aspect=round(d["aspect"], 3), error="")
            print("Touchpad found. Shape %.2f : 1" % d["aspect"])
        msg = wt.MSG()
        while self.u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self.u.DispatchMessageW(ctypes.byref(msg))


def read_touchpad():
    try:
        Touchpad(hub.touch).run()
    except Exception as e:
        print("Touchpad error:", repr(e))
        hub.set_info(ok=False, error=f"The touchpad could not be read ({e}). Hold Ctrl and slide instead.")


# ---------------------------------------------------------------- web page
class Handler(BaseHTTPRequestHandler):
    disable_nagle_algorithm = True          # send every touch at once, never in bunches

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.headers.get("Host") != f"127.0.0.1:{PORT}":
            return self.send_error(403)
        if self.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/touch":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            q = hub.join()
            try:
                while True:
                    try:
                        data = q.get(timeout=10)
                        while not q.empty():
                            data += q.get()
                    except queue.Empty:
                        data = b": still here\n\n"
                    self.wfile.write(data)
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                hub.leave(q)
        else:
            self.send_error(404)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def open_window():
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
        for exe in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            p = os.path.join(os.environ.get(base, ""), exe)
            if os.environ.get(base) and os.path.exists(p):
                subprocess.Popen([p, "--app=" + URL, "--start-maximized"])
                return
    webbrowser.open(URL)


def main():
    if sys.platform != "win32":
        sys.exit("This version is for Windows.")
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print("The whiteboard is already running. Opening it.")
        open_window()
        time.sleep(2)
        return
    threading.Thread(target=read_touchpad, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    open_window()
    print("Whiteboard is open. Keep this window open while you write; close it to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass


PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Touchpad whiteboard</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:wght@400;700&family=Patrick+Hand&display=swap">
<style>
/* Aluminium frame, white board, ballpoint-blue accent. The board is the picture. */
:root{color-scheme:light dark;--wall:light-dark(#e3e3e0,#1a1b1f);--bar:light-dark(#f7f7f5,#26272d);--ink:light-dark(#17181c,#f1f1ee);--dim:light-dark(#55575f,#b0b2ba);--line:light-dark(#c6c6c1,#43454e);--pen:light-dark(#2538c9,#9aa7ff);--onpen:light-dark(#fff,#12142b);--slab:light-dark(#fbfbfa,#303239);--hand:'Patrick Hand','Comic Sans MS',cursive}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
html,body{height:100%}
body{margin:0;background:var(--wall);color:var(--ink);font:16px/1.4 'Atkinson Hyperlegible',system-ui,sans-serif;display:flex;flex-direction:column;overflow:hidden}
button,select,input,textarea{font:inherit;color:inherit}
button{min-height:44px;padding:0 13px;border:1px solid transparent;border-radius:9px;background:none;cursor:pointer;white-space:nowrap}
button:hover{background:color-mix(in srgb,var(--ink) 9%,transparent)}
button[aria-pressed=true]{background:var(--pen);color:var(--onpen)}
button:disabled{opacity:.4;cursor:default}
:focus-visible{outline:3px solid var(--pen);outline-offset:2px}
[hidden]{display:none!important}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<style>
#menu{position:fixed;top:12px;left:50%;z-index:5;width:max-content;max-width:calc(100vw - 24px);background:var(--bar);border:1px solid var(--line);border-radius:18px;box-shadow:0 12px 36px #0003;transform:translate(-50%,calc(-100% - 24px));visibility:hidden;pointer-events:none;transition:transform .22s cubic-bezier(.2,.8,.3,1),visibility .22s}
body.menu #menu{transform:translate(-50%,0);visibility:visible;pointer-events:auto}
header,#tools{display:flex;align-items:center;gap:4px;padding:8px 12px;flex-wrap:wrap}
header{border-bottom:1px solid var(--line)}
h1{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
#tools .ic{display:grid;justify-items:center;gap:1px;padding:5px 9px;font-size:13px;line-height:1.2}
.ic svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
#name{flex:1 1 150px;font:25px/1.1 var(--hand);border:0;border-bottom:2px solid transparent;background:none;height:44px;padding:0 4px;text-overflow:ellipsis}
#name:hover,#name:focus{border-color:var(--line);outline:0}
#state{font-size:14px;color:var(--dim);padding:0 6px}
#wipe{border-color:var(--ink);font-weight:700}
#tools i{width:1px;height:26px;background:var(--line);margin:0 6px}
select{height:44px;border:1px solid var(--line);border-radius:9px;background:var(--slab);padding:0 8px}
#pens{display:flex;gap:2px}
#pens button{padding:0 8px;display:grid;place-items:center}
#pens span{width:26px;height:26px;border-radius:50%;border:2px solid #0003;display:block}
#pens button[aria-pressed=true]{background:none;border-color:var(--ink)}
#mb{position:fixed;top:8px;right:12px;z-index:4;color:#6b6d75;background:#fffb;opacity:.55}
#mb:hover,#mb:focus-visible{opacity:1}
body.lock #mb,body.menu #mb{display:none}
body.chalk #mb{color:#dfe6e0;background:#23382fbb}
#ins{border-top:1px solid var(--line);padding:10px 14px 14px;display:flex;gap:24px;flex-wrap:wrap}
#ins h2{font:22px/1.1 var(--hand);margin:0 0 6px}
#shps{display:flex;flex-wrap:wrap;gap:2px;max-width:470px}
#shps button{touch-action:none;cursor:grab}
#grid{display:grid;grid-template-columns:repeat(8,26px);gap:3px}
#grid button{min-height:26px;height:26px;padding:0;border:1.5px solid var(--line);border-radius:4px;background:var(--slab)}
#grid button.on{background:var(--pen);border-color:var(--pen)}
#gsay{font-size:15px;color:var(--dim);margin:6px 0 0}
#ghost{position:fixed;z-index:20;pointer-events:none;transform:translate(-50%,-50%);color:#2538c9}
#ghost svg{width:70px;height:70px;fill:none;stroke:currentColor;stroke-width:1.2}
#kit{position:absolute;inset:0;width:100%;height:100%;z-index:3;pointer-events:none;overflow:visible}
#kit .g{pointer-events:all;cursor:grab;touch-action:none}#kit text{font:700 15px 'Atkinson Hyperlegible',sans-serif;fill:#17181c;user-select:none}
body.lock #kit{opacity:.75}
</style>
<h1>Touchpad whiteboard</h1>
<button id="mb">Menu</button>
<div id="menu">
<header>
  <input id="name" aria-label="Board name" maxlength="80" autocomplete="off">
  <span id="state" role="status">Starting</span>
  <button id="boards">My boards</button>
  <button id="openpdf">Open PDF</button>
  <button id="export">Export</button>
  <button id="setbtn">Settings</button>
  <button id="wipe">Save and wipe</button>
  <input type="file" id="file" accept="application/pdf,.pdf" hidden>
</header>
<div id="tools" role="toolbar" aria-label="Tools"></div>
<div id="ins" hidden><div><h2>Pull a shape onto the board</h2><div id="shps"></div></div><div><h2>Table</h2><div id="grid"></div><p id="gsay">Pick a size</p></div></div>
</div>

<style>
main{flex:1;overflow:auto;position:relative;overscroll-behavior:contain;background:#fff;scrollbar-width:none;outline:0}
main::-webkit-scrollbar{display:none}
body.chalk main{background:#23382f}
body.lock,body.lock *{cursor:none!important}
.page{position:relative;margin:0 auto;background:#fff;user-select:none;-webkit-user-select:none}
.page+.page{border-top:1px solid #0001}
body.pdf main{background:var(--wall)}body.pdf .page+.page{margin-top:14px;border:0}
body.chalk .page{background:#23382f}
.page canvas{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
main[data-tool=write] .page{cursor:var(--dot,crosshair);touch-action:none}main[data-tool=pen] .page{cursor:var(--dot,crosshair);touch-action:none}main[data-tool=high] .page,main[data-tool=shape] .page,main[data-tool=cover] .page{cursor:crosshair;touch-action:none}
main[data-tool=select] .page,main[data-tool=erase] .page{touch-action:none}main[data-tool=text] .page{cursor:text}
#edit{position:absolute;z-index:3;border:2px dashed #2538c9;background:#fffc;color:#17181c;font-family:var(--hand);line-height:1.25;padding:0;margin:-2px;resize:none;overflow:hidden;outline:0;white-space:pre}
main.drop{outline:4px dashed var(--pen);outline-offset:-10px}
</style>
<main id="main" tabindex="-1" data-tool="write"><div id="pages"></div></main>

<style>
dialog{border:0;border-radius:16px;background:var(--bar);color:var(--ink);padding:20px;width:min(900px,calc(100vw - 32px));max-height:85vh;overflow:auto}
dialog::backdrop{background:#0008}
dialog h2{font:32px/1.05 var(--hand);margin:0 0 12px}
.top{display:flex;justify-content:space-between;align-items:start}
#list{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:16px}
#list article{display:flex;flex-direction:column}
#list .open{height:auto;padding:0;border:1px solid var(--line);overflow:hidden;background:#fff;aspect-ratio:14/9}
#list img{width:100%;height:100%;object-fit:cover;object-position:top;display:block}
#list b{font:21px/1.2 var(--hand);overflow-wrap:anywhere;margin-top:6px}
#list small{font-size:14px;color:var(--dim)}
#list .del{align-self:start;padding:0;font-size:14px;text-decoration:underline}
#set{width:min(520px,calc(100vw - 32px))}
#set label{display:grid;grid-template-columns:1fr 1.2fr;gap:12px;align-items:center;padding:6px 0}
#set p{font-size:14px;color:var(--dim);margin:8px 0 0}
#set input{width:100%;height:44px;accent-color:var(--pen)}
#toast,#hint{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:9;max-width:calc(100vw - 32px)}
#toast{background:#17181c;color:#fff;border-radius:12px;padding:6px 8px 6px 16px;display:flex;gap:8px;align-items:center;min-height:48px;padding-right:16px}
#hint{color:#6b6d75;font-size:15px;pointer-events:none;transition:opacity .4s;background:#fffc;padding:4px 10px;border-radius:8px;text-align:center}
#hint.off,#toast:not([hidden])~#hint{opacity:0}body.chalk #hint{color:#dfe6e0;background:#23382fcc}
#toast{pointer-events:none}#toast button{pointer-events:auto;text-decoration:underline;font-weight:700}
</style>
<dialog id="lib"><div class="top"><h2>My boards</h2><button data-close>Close</button></div><div id="list"></div></dialog>
<dialog id="exp"><div class="top"><h2>Export</h2><button data-close>Close</button></div>
  <button id="xpdf">Whole board as PDF</button> <button id="xpng">This page as an image</button>
  <p id="xmsg" role="status">Covers are left out, so everything is readable.</p></dialog>
<dialog id="set"><div class="top"><h2>Settings</h2><button data-close>Close</button></div>
  <label for="s-size">Touchpad size on the board<select id="s-size"><option value="320">Small</option><option value="500">Medium</option><option value="800">Large</option><option value="9999">Whole screen</option></select></label>
  <label for="s-mode">Writing with a key<select id="s-mode"><option value="hold">Hold the key and slide</option><option value="tap">Tap the key on and off</option></select></label>
  <label for="s-key">Writing key<select id="s-key"><option value="Control">Ctrl</option><option value="Shift">Shift</option></select></label>
  <label for="s-speed" class="nopad">Pen speed<input type="range" id="s-speed" min="0.4" max="2.5" step="0.1"></label>
  <label for="s-go">Keep writing without stopping<select id="s-go"><option value="1">On: go back to the left and it continues</option><option value="0">Off (for fractions and drawings)</option></select></label>
  <label for="s-lm">How I write<select id="s-lm"><option value="1">Big letters, one after the other in the same place</option><option value="0">Whole words, moving to the right</option></select></label>
  <label for="s-back">Give me the mouse back<select id="s-back"><option value="2">2 seconds after I stop</option><option value="4">4 seconds after I stop</option><option value="12">12 seconds after I stop</option><option value="30">30 seconds after I stop</option><option value="0">Only when I say</option></select></label>
  <label for="s-land">When my finger lands<select id="s-land"><option value="write">Write right away (hold Ctrl to aim)</option><option value="aim">Only show the dot (hold Ctrl to write)</option></select></label>
  <label for="s-smooth">Handwriting smoothing<select id="s-smooth"><option value="0">Off</option><option value="1">Light</option><option value="2">Medium</option><option value="3">Strong</option></select></label>
  <label for="s-level">Line up my letters<select id="s-level"><option value="1">On</option><option value="0">Off</option></select></label>
  <label for="s-line">Fit writing to the lines<select id="s-line"><option value="1">On</option><option value="0">Off</option></select></label>
  <label for="s-ink">Pen line<select id="s-ink"><option value="pen">Like a real pen</option><option value="even">Same thickness</option></select></label>
  <label for="s-thick">Pen thickness<input type="range" id="s-thick" min="1.5" max="7" step="0.5"></label>
  <p id="recp" class="yespad">Writing goes wrong? <button id="rec">Save a recording</button><br>It holds the last two minutes of finger positions and this board, nothing else.</p>
</dialog>
<div id="toast" role="status" hidden></div>
<div id="hint" role="status"></div>

<script>
{
const $=i=>document.getElementById(i), W=1400, LOCAL=location.hostname==='127.0.0.1';
const newH=()=>clamp(Math.round(W*innerHeight/innerWidth),500,1500);
/* ruled lines: writing sits on these */
const TOP=100,RULE=84;
const uid=()=>Date.now().toString(36)+Math.random().toString(36).slice(2,7);
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v)), r1=v=>Math.round(v*10)/10;
/* ---------- settings ---------- */
const S={mode:'hold',key:'Control',size:500,speed:1,thick:3.5,color:'black',smooth:2,level:1,line:1,ink:'pen',land:'write',back:12,go:1,lm:1,tool:'write',fit:{}};
try{Object.assign(S,JSON.parse(localStorage.getItem('tw-set2')||'{}'))}catch{}
const _v12=(()=>{if(S.v!==15){if(!(S.v>=11)){if(+S.back&&+S.back<12)S.back=12;S.lm=1;S.go=1}S.v=15;S.tool='write'}})(),saveS=()=>{try{localStorage.setItem('tw-set2',JSON.stringify(S))}catch{}};
const PENS=[['black','Black'],['blue','Blue'],['red','Red: exam'],['green','Green'],['yellow','Yellow highlighter: learn by heart']];
const LIGHT={black:'#1b1d22',blue:'#1f3fd0',red:'#d3202c',green:'#12803c',yellow:'#ffdf2e'};
const CHALK={black:'#f3f3ea',blue:'#8fc0ff',red:'#ff8d86',green:'#9be39b',yellow:'#ffe66b'};
const keyName=()=>({Control:'Ctrl',Shift:'Shift',' ':'Space'})[S.key];
/* ---------- state ---------- */
let B=null,tool='write',Z=1,zoom=1,hist=[],redo=[],sel=null,reg=null;
let G=[],cur=null,surf='',pen={x:0,y:0},touch=null,armed=false,two=null,padOK=false,aspect=1.6,hover=null,drag=null,tapOn=false,locked=false,els=[],pdf=null,pdfLoad=0;
const pal=()=>B.bg==='chalk'&&!B.pdf?CHALK:LIGHT;
const main=$('main');
const live=document.createElement('canvas');live.style.zIndex=2;
const now=()=>new Date().toLocaleString([],{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
const newB=(bg='white')=>({id:uid(),name:'Board '+now(),bg,pages:[newH()],items:[],updated:0,pdf:null,sent:{},ids:[]});

/* ---------- ink of the Simple pen: perfect-freehand 1.2.3 ----------
MIT License

Copyright (c) 2021 Stephen Ruiz Ltd

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/
const freehand=(()=>{const{PI:e}=Math,t=e+1e-4,n=.5,r=[1,1];function i(e,t,n,r=e=>e){return e*r(.5-t*(.5-n))}const{min:a}=Math;function o(e,t,n){let r=a(1,t/n);return a(1,e+(a(1,1-r)-e)*(r*.275))}function s(e){return[-e[0],-e[1]]}function c(e,t){return[e[0]+t[0],e[1]+t[1]]}function l(e,t,n){return e[0]=t[0]+n[0],e[1]=t[1]+n[1],e}function u(e,t){return[e[0]-t[0],e[1]-t[1]]}function d(e,t,n){return e[0]=t[0]-n[0],e[1]=t[1]-n[1],e}function f(e,t){return[e[0]*t,e[1]*t]}function p(e,t,n){return e[0]=t[0]*n,e[1]=t[1]*n,e}function m(e,t){return[e[0]/t,e[1]/t]}function h(e){return[e[1],-e[0]]}function g(e,t){let n=t[0];return e[0]=t[1],e[1]=-n,e}function ee(e,t){return e[0]*t[0]+e[1]*t[1]}function _(e,t){return e[0]===t[0]&&e[1]===t[1]}function v(e){return Math.hypot(e[0],e[1])}function y(e,t){let n=e[0]-t[0],r=e[1]-t[1];return n*n+r*r}function b(e){return m(e,v(e))}function x(e,t){return Math.hypot(e[1]-t[1],e[0]-t[0])}function S(e,t,n){let r=Math.sin(n),i=Math.cos(n),a=e[0]-t[0],o=e[1]-t[1],s=a*i-o*r,c=a*r+o*i;return[s+t[0],c+t[1]]}function C(e,t,n,r){let i=Math.sin(r),a=Math.cos(r),o=t[0]-n[0],s=t[1]-n[1],c=o*a-s*i,l=o*i+s*a;return e[0]=c+n[0],e[1]=l+n[1],e}function w(e,t,n){return c(e,f(u(t,e),n))}function te(e,t,n,r){let i=n[0]-t[0],a=n[1]-t[1];return e[0]=t[0]+i*r,e[1]=t[1]+a*r,e}function T(e,t,n){return c(e,f(t,n))}const E=[0,0],D=[0,0],O=[0,0];function k(e,n){let r=T(e,b(h(u(e,c(e,[1,1])))),-n),i=[],a=1/13;for(let n=a;n<=1;n+=a)i.push(S(r,e,t*2*n));return i}function A(e,n,r){let i=[],a=1/r;for(let r=a;r<=1;r+=a)i.push(S(n,e,t*r));return i}function j(e,t,n){let r=u(t,n),i=f(r,.5),a=f(r,.51);return[u(e,i),u(e,a),c(e,a),c(e,i)]}function M(e,n,r,i){let a=[],o=T(e,n,r),s=1/i;for(let n=s;n<1;n+=s)a.push(S(o,e,t*3*n));return a}function ne(e,t,n){return[c(e,f(t,n)),c(e,f(t,n*.99)),u(e,f(t,n*.99)),u(e,f(t,n))]}function N(e,t,n){return e===!1||e===void 0?0:e===!0?Math.max(t,n):e}function re(e,t,n){return e.slice(0,10).reduce((e,r)=>{let i=r.pressure;return t&&(i=o(e,r.distance,n)),(e+i)/2},e[0].pressure)}function P(e,n={}){let{size:r=16,smoothing:a=.5,thinning:f=.5,simulatePressure:m=!0,easing:_=e=>e,start:v={},end:b={},last:x=!1}=n,{cap:S=!0,easing:w=e=>e*(2-e)}=v,{cap:T=!0,easing:P=e=>--e*e*e+1}=b;if(e.length===0||r<=0)return[];let F=e[e.length-1].runningLength,I=N(v.taper,r,F),L=N(b.taper,r,F),R=(r*a)**2,z=[],B=[],V=re(e,m,r),H=i(r,f,e[e.length-1].pressure,_),U,W=e[0].vector,G=e[0].point,K=G,q=G,J=K,Y=!1;for(let n=0;n<e.length;n++){let{pressure:a}=e[n],{point:s,vector:h,distance:v,runningLength:b}=e[n],x=n===e.length-1;if(!x&&F-b<3)continue;f?(m&&(a=o(V,v,r)),H=i(r,f,a,_)):H=r/2,U===void 0&&(U=H);let S=b<I?w(b/I):1,T=F-b<L?P((F-b)/L):1;H=Math.max(.01,H*Math.min(S,T));let k=(x?e[n]:e[n+1]).vector,A=x?1:ee(h,k),j=ee(h,W)<0&&!Y,M=A!==null&&A<0;if(j||M){g(E,W),p(E,E,H);for(let e=0;e<=1;e+=.07692307692307693)d(D,s,E),C(D,D,s,t*e),q=[D[0],D[1]],z.push(q),l(O,s,E),C(O,O,s,t*-e),J=[O[0],O[1]],B.push(J);G=q,K=J,M&&(Y=!0);continue}if(Y=!1,x){g(E,h),p(E,E,H),z.push(u(s,E)),B.push(c(s,E));continue}te(E,k,h,A),g(E,E),p(E,E,H),d(D,s,E),q=[D[0],D[1]],(n<=1||y(G,q)>R)&&(z.push(q),G=q),l(O,s,E),J=[O[0],O[1]],(n<=1||y(K,J)>R)&&(B.push(J),K=J),V=a,W=h}let X=[e[0].point[0],e[0].point[1]],Z=e.length>1?[e[e.length-1].point[0],e[e.length-1].point[1]]:c(e[0].point,[1,1]),Q=[],$=[];if(e.length===1){if(!(I||L)||x)return k(X,U||H)}else{I||L&&e.length===1||(S?Q.push(...A(X,B[0],13)):Q.push(...j(X,z[0],B[0])));let t=h(s(e[e.length-1].vector));L||I&&e.length===1?$.push(Z):T?$.push(...M(Z,t,H,29)):$.push(...ne(Z,t,H))}return z.concat($,B.reverse(),Q)}const F=[0,0];function I(e){return e!=null&&e>=0}function L(e,t={}){let{streamline:i=.5,size:a=16,last:o=!1}=t;if(e.length===0)return[];let s=.15+(1-i)*.85,l=Array.isArray(e[0])?e:e.map(({x:e,y:t,pressure:r=n})=>[e,t,r]);if(l.length===2){let e=l[1];l=l.slice(0,-1);for(let t=1;t<5;t++)l.push(w(l[0],e,t/4))}l.length===1&&(l=[...l,[...c(l[0],r),...l[0].slice(2)]]);let u=[{point:[l[0][0],l[0][1]],pressure:I(l[0][2])?l[0][2]:.25,vector:[...r],distance:0,runningLength:0}],f=!1,p=0,m=u[0],h=l.length-1;for(let e=1;e<l.length;e++){let t=o&&e===h?[l[e][0],l[e][1]]:w(m.point,l[e],s);if(_(m.point,t))continue;let r=x(t,m.point);if(p+=r,e<h&&!f){if(p<a)continue;f=!0}d(F,m.point,t),m={point:t,pressure:I(l[e][2])?l[e][2]:n,vector:b(F),distance:r,runningLength:p},u.push(m)}return u[0].vector=u[1]?.vector||[0,0],u}function R(e,t={}){return P(L(e,t),t)}return R})();
const freePath=(s,last)=>{const p=s.p,o=new Path2D;if(p.length<4){o.arc(p[0],p[1],s.w*.75,0,7);return o}const q=[];for(let i=0;i<p.length;i+=2)q.push(s.f===3?[p[i],p[i+1],clamp((s.r[i>>1]-.55)/.8,.05,.95)]:[p[i],p[i+1]]);
  const v=freehand(q,{simulatePressure:s.f!==3,size:s.w*(s.f===2?1:s.f===3?.88:1.35),thinning:s.f===2?0:.6,smoothing:.5,streamline:.5,easing:t=>Math.sin(t*Math.PI/2),last}),n=v.length;if(!n)return o;
  o.moveTo((v[n-1][0]+v[0][0])/2,(v[n-1][1]+v[0][1])/2);v.forEach((a,i)=>{const b=v[(i+1)%n];o.quadraticCurveTo(a[0],a[1],(a[0]+b[0])/2,(a[1]+b[1])/2)});o.closePath();return o};

/* ---------- drawing ---------- */
function path(c,p){c.beginPath();c.moveTo(p[0],p[1]);
  if(p.length<4){c.lineTo(p[0]+.01,p[1]);return}
  for(let i=2;i<p.length-2;i+=2)c.quadraticCurveTo(p[i],p[i+1],(p[i]+p[i+2])/2,(p[i+1]+p[i+3])/2);
  c.lineTo(p[p.length-2],p[p.length-1])}
/* a pen line: one outline whose width follows s.r, kept so a full board stays quick to redraw */
const inkCache=new WeakMap;
function inkRun(s,o,st,p,upto,last){const h=s.w/2,r=s.r,n=p.length/2;
  const dot=(x,y,k)=>{o.moveTo(x+k,y);o.arc(x,y,k,0,6.2832)};
  const to=(x,y,k)=>{const d=Math.hypot(x-st.X,y-st.Y);if(d>.01){const nx=(y-st.Y)/d,ny=(st.X-x)/d;o.moveTo(st.X+nx*st.K,st.Y+ny*st.K);o.lineTo(x+nx*k,y+ny*k);o.lineTo(x-nx*k,y-ny*k);o.lineTo(st.X-nx*st.K,st.Y-ny*st.K);o.closePath()}dot(x,y,k);st.X=x;st.Y=y;st.K=k};
  if(!st.i){st.X=p[0];st.Y=p[1];st.K=h*r[0];dot(st.X,st.Y,st.K);st.i=1}
  for(;st.i<upto;st.i++){const i=st.i,a=p[2*i],b=p[2*i+1],ex=(a+p[2*i+2])/2,ey=(b+p[2*i+3])/2,k=h*(r[i]+r[i+1])/2,x0=st.X,y0=st.Y,k0=st.K;for(const t of[.33,.67,1]){const u=1-t;to(u*u*x0+2*u*t*a+t*t*ex,u*u*y0+2*u*t*b+t*t*ey,k0+(k-k0)*t)}}
  if(last&&n>1)to(p[2*n-2],p[2*n-1],h*r[n-1])}
function inkPath(s,p){const o=new Path2D;inkRun(s,o,{i:0},p,p.length/2-1,true);return o}
function curPath(c,s,P){c.fillStyle=P[s.c]||P.black;s.o??=new Path2D;s.st??={i:0};inkRun(s,s.o,s.st,s.p,s.p.length/2-1,false);c.fill(s.o);const tail=new Path2D;inkRun(s,tail,{...s.st},s.p,0,true);c.fill(tail)}
function stroke(c,s,P){
  if(s.f){let q;const m=s.from?Math.min(1,(performance.now()-s.t)/170):1;if(m<1){const e=1-(1-m)**3;q=freePath({...s,p:s.p.map((v,i)=>s.from[i]+(v-s.from[i])*e)},true);soon()}else if(s===cur)q=freePath(s,false);else{q=inkCache.get(s);if(!q)inkCache.set(s,q=freePath(s,true))}c.fillStyle=P[s.c]||P.black;c.fill(q);return}
  if(s.r&&s.c!=='yellow'){let q;const m=s.from?Math.min(1,(performance.now()-s.t)/170):1;
    if(m<1){const e=1-(1-m)**3;q=inkPath(s,s.p.map((v,i)=>s.from[i]+(v-s.from[i])*e));soon()}
    else if(s===cur){curPath(c,s,P);return}else{q=inkCache.get(s);if(!q)inkCache.set(s,q=inkPath(s,s.p))}
    c.fillStyle=P[s.c]||P.black;c.fill(q);return}
  c.save();c.lineCap=c.lineJoin='round';c.strokeStyle=P[s.c]||P.black;c.lineWidth=s.w;if(s.c==='yellow')c.globalAlpha=P===CHALK?.35:.5;path(c,s.p);c.stroke();c.restore()}
function drawItem(c,it,P,covers=true){
  c.save();c.translate(it.x,it.y);c.scale(it.k,it.k);
  if(it.t==='ink')it.s.forEach(s=>stroke(c,s,P));
  else if(it.t==='text'){c.fillStyle=P[it.c]||P.black;c.font=it.fs+'px "Patrick Hand","Comic Sans MS",cursive';c.textBaseline='top';it.text.split('\n').forEach((l,i)=>c.fillText(l,0,i*it.fs*1.25+it.fs*.1))}
  else if(it.t==='shape'){c.strokeStyle=P[it.c]||P.black;c.lineWidth=it.w;c.lineCap=c.lineJoin='round';c.beginPath();const{bw:w,bh:h,a}=it;
    if(it.kind==='rect')c.rect(0,0,w,h);else if(it.kind==='ellipse')c.ellipse(w/2,h/2,w/2,h/2,0,0,7);
    else if(it.kind==='arc')c.arc(a[0],a[1],a[2],a[3],a[3]+a[4],a[4]<0);
    else if(it.kind==='tri'||it.kind==='poly'){a.forEach((v,i)=>i%2||(i?c.lineTo(v,a[i+1]):c.moveTo(v,a[i+1])));c.closePath()}
    else{c.moveTo(a[0],a[1]);c.lineTo(a[2],a[3]);if(it.kind==='arrow'){const t=Math.atan2(a[3]-a[1],a[2]-a[0]),L=12+it.w*3;for(const d of[2.6,-2.6]){c.moveTo(a[2],a[3]);c.lineTo(a[2]+L*Math.cos(t+d),a[3]+L*Math.sin(t+d))}}}
    c.stroke()}
  else if(it.t==='table')drawTable(c,it,P);
  else if(it.t==='cover'&&covers){
    if(it.open){c.strokeStyle='#e0457b';c.setLineDash([10,8]);c.lineWidth=2.5;c.strokeRect(0,0,it.bw,it.bh)}
    else{c.fillStyle='#ffb0c8';c.fillRect(0,0,it.bw,it.bh);c.fillStyle='#6b1236';c.font=clamp(it.bh*.6,18,60)+'px "Patrick Hand",cursive';c.textAlign='center';c.textBaseline='middle';c.fillText('?',it.bw/2,it.bh/2)}}
  c.restore()}
/* ---------- tables: cells is one flat list, row after row ---------- */
const TF=(b,fs)=>(b?'bold ':'')+fs+'px "Patrick Hand","Comic Sans MS",cursive';
function wrap(c,t,w){const o=[];for(const l of t.split('\n')){let r='';for(const k of l.split(' ')){const n=r?r+' '+k:k;if(r&&c.measureText(n).width>w){o.push(r);r=k}else r=n}o.push(r)}return o}
function drawTable(c,it,P){const col=P[it.c]||P.black,n=it.cw.length;c.save();c.fillStyle=col;c.globalAlpha=.1;c.fillRect(0,0,it.bw,it.rh[0]);c.globalAlpha=1;c.strokeStyle=col;c.lineWidth=2;c.lineJoin='round';c.strokeRect(0,0,it.bw,it.bh);c.beginPath();
  let x=0,y=0;it.cw.slice(0,-1).forEach(w=>{x+=w;c.moveTo(x,0);c.lineTo(x,it.bh)});it.rh.slice(0,-1).forEach(h=>{y+=h;c.moveTo(0,y);c.lineTo(it.bw,y)});c.stroke();c.textBaseline='top';y=0;
  it.rh.forEach((h,r)=>{x=0;it.cw.forEach((w,q)=>{const t=it.cells[r*n+q];if(t){c.font=TF(!r,it.fs);wrap(c,t,w-18).forEach((l,i)=>c.fillText(l,x+9,y+7+i*it.fs*1.2))}x+=w});y+=h});c.restore()}
function sizeTable(it){const c=document.createElement('canvas').getContext('2d'),n=it.cw.length,rh=it.rh.map((h,r)=>{c.font=TF(!r,it.fs);return Math.max(h,...it.cw.map((w,q)=>wrap(c,it.cells[r*n+q]||'',w-18).length*it.fs*1.2+14))});return{...it,rh:rh.map(r1),bw:r1(it.cw.reduce((a,b)=>a+b)),bh:r1(rh.reduce((a,b)=>a+b))}}
function newTable(cols,rows){return sizeTable({id:uid(),t:'table',k:1,x:0,y:0,p:0,c:S.color==='yellow'?'black':S.color,fs:28,cw:Array(cols).fill(Math.min(170,Math.floor(1240/cols))),rh:Array(rows).fill(54),cells:Array(cols*rows).fill('')})}
function cellAt(it,q){let x=(q.x-it.x)/it.k,y=(q.y-it.y)/it.k,c=0,r=0;while(c<it.cw.length-1&&x>it.cw[c])x-=it.cw[c++];while(r<it.rh.length-1&&y>it.rh[r])y-=it.rh[r++];return r*it.cw.length+c}
function grow(row){const it=B.items.find(i=>i.id===sel);if(it?.t!=='table')return;const n=it.cw.length;commit(swap(sel,sizeTable(row?{...it,rh:[...it.rh,54],cells:[...it.cells,...Array(n).fill('')]}:{...it,cw:[...it.cw,it.cw[n-1]],cells:it.rh.flatMap((_,r)=>[...it.cells.slice(r*n,r*n+n),''])})))}
function paper(c,h,bg){c.fillStyle=bg==='chalk'?'#23382f':'#fff';c.fillRect(0,0,W,h);
  if(bg==='lined'){c.strokeStyle='#b9cdf0';c.lineWidth=1.5;for(let y=TOP;y<h;y+=RULE){c.beginPath();c.moveTo(0,y);c.lineTo(W,y);c.stroke()}c.strokeStyle='#f0a3a8';c.beginPath();c.moveTo(110,0);c.lineTo(110,h);c.stroke()}
  if(bg==='grid'){c.strokeStyle='#d3dcec';c.lineWidth=1;c.beginPath();for(let x=35;x<W;x+=35){c.moveTo(x,0);c.lineTo(x,h)}for(let y=35;y<h;y+=35){c.moveTo(0,y);c.lineTo(W,y)}c.stroke()}}
const dpr=()=>Math.min(devicePixelRatio||1,2);
function fitC(cv,h){const s=Z*dpr(),w=Math.round(W*s),H=Math.round(h*s);if(cv.width!==w||cv.height!==H){cv.width=w;cv.height=H}const c=cv.getContext('2d');c.setTransform(s,0,0,s,0,0);c.clearRect(0,0,W,h);return c}
function drawInk(p){const e=els[p];if(!e||!e.vis)return;const c=fitC(e.ink,B.pages[p]);B.items.forEach(i=>i.p===p&&i.id!==gl?.id&&drawItem(c,i,pal()))}
function drawBase(p){const e=els[p];if(!e||!e.vis)return;const c=fitC(e.base,B.pages[p]);paper(c,B.pages[p],B.pdf?'white':B.bg);
  if(B.pdf&&pdf){const my=e.job=(e.job||0)+1,doc=pdf;(async()=>{const pg=await doc.getPage(p+1);if(e.job!==my)return;const v0=pg.getViewport({scale:1}),v=pg.getViewport({scale:W*Z*dpr()/v0.width});
    const t=document.createElement('canvas');t.width=v.width;t.height=v.height;await pg.render({canvasContext:t.getContext('2d'),viewport:v}).promise;
    if(e.job!==my||!e.vis)return;const x=e.base.getContext('2d');x.setTransform(1,0,0,1,0,0);x.drawImage(t,0,0,e.base.width,e.base.height)})().catch(()=>toast('This PDF page could not be drawn.'))}}
const io=new IntersectionObserver(es=>es.forEach(x=>{const p=+x.target.dataset.p,e=els[p];if(!e||e.el!==x.target)return;
  if(x.isIntersecting&&!e.vis){e.vis=true;drawBase(p);drawInk(p)}else if(!x.isIntersecting&&e.vis){e.vis=false;e.job=(e.job||0)+1;e.base.width=e.ink.width=1}}),{root:main,rootMargin:'500px'});
function build(){els.forEach(e=>io.unobserve(e.el));$('pages').textContent='';els=B.pages.map((h,p)=>{const el=document.createElement('div');el.className='page';el.dataset.p=p;const base=document.createElement('canvas'),ink=document.createElement('canvas');base.width=ink.width=1;el.append(base,ink);$('pages').append(el);return{el,base,ink,vis:false}});
  layout();drawKit();els.forEach(e=>io.observe(e.el));$('addpage').hidden=!!B.pdf;look();$('bg').hidden=!!B.pdf;$('bg').value=B.bg;$('name').value=B.name;ui()}
const look=()=>{document.body.classList.toggle('chalk',B.bg==='chalk'&&!B.pdf);document.body.classList.toggle('pdf',!!B.pdf)};
function layout(){look();Z=Math.max(.15,main.clientWidth/W)*zoom;els.forEach((e,p)=>{e.el.style.width=W*Z+'px';e.el.style.height=B.pages[p]*Z+'px';drawBase(p);drawInk(p)});drawLive()}
let rt;const ro=new ResizeObserver(()=>{clearTimeout(rt);rt=setTimeout(()=>{B&&layout()},80)});

/* the touchpad's area on the board: reg is in board units, pen is the finger */
const fitKey=()=>B.bg+S.size;
/* finger went back to the left of the touchpad: set the last piece down and carry on after it */
let one=false,endP=0,maxR=0,prov=null,chunks=[],up1=0;
/* how far above the line this hand usually starts a word, learned from the last one */
const offY=()=>up1?clamp(up1,8,400):ruled()?RULE*.6:flow?.h||40;
const PAUSE=260;
/* does this stroke finish the letter that is already there (dot, bar, the stem of a d, the second line of an x)? */
function belongs(p,ink,w,dt,dotted){const[a,b,X,Y]=box(p),B0=boxes(ink),cx=(a+X)/2,cy=(b+Y)/2,sw=X-a,sh=Y-b,W0=Math.max(1,B0[2]-B0[0]),H0=B0[3]-B0[1];
  if(sw<w*.035&&sh<w*.035)return true;
  if(sh<Math.max(w*.03,sw*.3)&&sw<w*.27&&(sw<w*.09||straight(p))&&cy>B0[1]-w*.05&&cy<B0[3]+w*.05&&ink.some(s=>{for(let i=0;i<s.p.length;i+=2)for(let j=0;j<p.length;j+=4)if(Math.hypot(s.p[i]-p[j],s.p[i+1]-p[j+1])<w*.045)return true}))return true;
  /* no pause and it touches the letter: the second part of a K, an R, a Y */
  const near=()=>ink.some(s=>{for(let i=0;i<s.p.length;i+=2)for(let j=0;j<p.length;j+=4)if(Math.hypot(s.p[i]-p[j],s.p[i+1]-p[j+1])<w*.03)return true});
  if(dt<PAUSE&&!dotted&&ink.length<4&&!(sh>H0*.6&&a<B0[0]+W0*.25&&X>B0[2]-W0*.25&&W0>w*.12&&sw>w*.12&&!(straight(p)&&ink.length===1&&straight(ink[0].p)))&&near())return true;
  /* two slanted lines that cross are an X */
  {const g=ink.length===1&&straight(ink[0].p),q=straight(p);if(g&&q&&dt<600){const sl=v=>(v[2]-v[0])/(v[3]-v[1]||1),m=sl(g),n=sl(q);if(m*n<0&&Math.min(Math.abs(m),Math.abs(n))>.25&&Math.max(Math.abs(m),Math.abs(n))<2.5&&near())return true}}
  const st=straight(p);if(st&&sw<sh*.35&&dt<PAUSE&&a>B0[0]+W0*.6&&X<B0[2]+W0*.25)return true;
  return !!(st&&!dotted&&dt<PAUSE&&ink.length===1&&straight(ink[0].p)&&Math.min(X,B0[2])-Math.max(a,B0[0])>.3*Math.min(sw,W0))}
/* a full letter drawn on top of the last one is the next letter */
function onTop(p,ink,dt){const[a,b,X,Y]=box(p),B0=boxes(ink),sw=Math.max(1,X-a);/* dotted: that letter is finished */if(dt>200&&G.some(tiny)&&Y-b>reg.h*.12&&a<B0[2]+reg.w*.02&&X>B0[0])return true;if(dt>240&&sw>reg.w*.08&&Y-b>(B0[3]-B0[1])*.35&&B0[0]-a>sw*.08&&X-B0[2]>sw*.08)return true;if(dt>=PAUSE&&Y-b>reg.h*.12&&a<B0[2]+reg.w*.12)return true;return(Math.min(X,B0[2])-Math.max(a,B0[0]))/sw>.4&&Y-b>(B0[3]-B0[1])*.35&&Y-b>reg.h*.12}
let baseF=0;
function split(x,y,dt){const sv={items:B.items,hist:[...hist],G,flow:flow&&{...flow},reg:{...reg},spot:spot&&{...spot},maxR};keep();const L=ruled(),gap=dt<(one?1100:230)?one?L?RULE*.09:11:7:L?RULE*.36:Math.max(20,(flow?.h||40)*.7);
  if(flow){flow.x+=gap;if(flow.x>W-15-(L||60)*.9){flow.x=flow.x0;flow.y+=L||Math.max(60,flow.h*3);if(!B.pdf&&flow.y>B.pages[reg.p]-8){if(reg.p+1>=B.pages.length)addPage();reg.p++;flow.y=L?line1():70}}
    spot={x:flow.x,y:flow.y,x0:flow.x0};reg.x=flow.x-x*reg.w;reg.y=+S.lm&&baseF?flow.y-baseF*reg.h:flow.y-offY()-y*reg.h}else if(inkBox)reg.x=inkBox[2]+gap-x*reg.w;
  const e=els[reg.p].el.getBoundingClientRect(),yb=e.top+(reg.y+reg.h)*Z,yt=e.top+reg.y*Z;if(yb>innerHeight)main.scrollTop+=yb-innerHeight+20;else if(yt<0)main.scrollTop+=yt-10;
  maxR=x;return sv}
function unsplit(v){gl=null;hist=v.hist;setItems(v.items);({G,flow,reg,spot,maxR}=v)}
/* the paper moves along when the writing reaches its border */
function pan(dx,dy){const mv=p=>p.map((v,i)=>r1(v+(i%2?dy:dx))),one=g=>{if(g.it)return{...g,it:{...g.it,x:g.it.x+dx,y:g.it.y+dy},...(g.raw?{raw:one(g.raw)}:{}),...(g.parts?{parts:g.parts.map(one)}:{})};return{...g,p:mv(g.p),from:null}};reg.x+=dx;reg.y+=dy;const m=new Map(G.map(g=>[g,one(g)]));G=[...m.values()];if(shaft){shaft={...shaft,l:mv(shaft.l),ref:m.get(shaft.ref)||shaft.ref};if(shaft.barb)shaft.barb={...shaft.barb,ref:m.get(shaft.barb.ref)||shaft.barb.ref}}
  if(cur){cur.p=mv(cur.p);cur.at=mv(cur.at);if(cur.raw)cur.raw=mv(cur.raw);delete cur.o;delete cur.st}}
const tiny=g=>{if(g.it)return false;const[a,b,c,d]=box(g.p);return Math.max(c-a,d-b)<9};
function region(q){let w=Math.min(+S.size,W),h=w/aspect;const v=innerHeight/Z;if(+S.size>W||h>v){h=Math.min(h,v);w=Math.min(W,h*aspect);if(+S.size>W)w=Math.min(W,innerWidth/Z)}
  h=Math.min(h,B.pages[q.p]);return{p:q.p,w,h,x:clamp(q.x-w*.04,0,W-w),y:clamp(q.y-h*.3,0,B.pages[q.p]-h)}}
function drawLive(){
  const p=drag?.p??(surf==='board'&&cur?cur.pg:reg?reg.p:gl?gl.it.p:sel?B.items.find(i=>i.id===sel)?.p:null);
  if(p==null||!els[p]){if(gl){const q=gl.it.p;gl=null;drawInk(q)}live.remove();return}
  if(live.parentNode!==els[p].el)els[p].el.append(live);
  const c=fitC(live,B.pages[p]),P=pal(),col=P===CHALK?'#fff':'#2538c9';
  if(gl&&gl.it.p===p)drawGlide(c,P);
  if(reg){
    G.forEach(s=>s.it?drawItem(c,s.it,P):stroke(c,s,P));if(cur&&surf==='pad')drawCur(c,P);
    if(two?.er){c.save();c.strokeStyle=col;c.lineWidth=1.5/Z;c.globalAlpha=.7;c.beginPath();c.arc(pen.x,pen.y,rub(),0,7);c.stroke();c.restore()}
    if(padOK&&!cur){c.save();c.lineWidth=2/Z;c.strokeStyle=c.fillStyle=col;const r=9/Z;
      if(fresh&&spot){c.fillStyle=P[S.color];c.beginPath();c.arc(spot.x,flow&&!flow.free?flow.y-offY():spot.y,4.5/Z,0,7);c.fill()}
      else if(touch&&!inks()){c.beginPath();c.arc(pen.x,pen.y,r,0,7);for(const[i,j]of[[1,0],[-1,0],[0,1],[0,-1]]){c.moveTo(pen.x+i*r,pen.y+j*r);c.lineTo(pen.x+i*r*2,pen.y+j*r*2)}c.stroke();c.fillStyle=P[S.color];c.beginPath();c.arc(pen.x,pen.y,3/Z,0,7);c.fill()}
      else{c.globalAlpha=.5;c.fillStyle=P[S.color];c.beginPath();c.arc(pen.x,pen.y,3.5/Z,0,7);c.fill()}c.restore()}
    if(!cur&&!padOK){c.fillStyle=P[S.color];c.beginPath();c.arc(pen.x,pen.y,4/Z,0,7);c.fill()}}
  if(surf==='board'&&cur)drawCur(c,P);
  if(drag?.t==='cover'){c.fillStyle='#ffb0c8cc';c.fillRect(Math.min(drag.x,drag.x2),Math.min(drag.y,drag.y2),Math.abs(drag.x2-drag.x),Math.abs(drag.y2-drag.y))}
  const it=sel&&B.items.find(i=>i.id===sel);
  if(it&&it.p===p){const w=it.bw*it.k,h=it.bh*it.k;c.strokeStyle=col;c.lineWidth=2;c.setLineDash([8,6]);c.strokeRect(it.x-5,it.y-5,w+10,h+10);c.setLineDash([]);c.fillStyle=col;if(isLine(it))for(const e of ends(it)){c.beginPath();c.arc(e[0],e[1],9,0,7);c.fill()}else c.fillRect(it.x+w-3,it.y+h-3,18,18)}
  if(arcing&&arcing.p===p)drawItem(c,arcing,P);
  if(cur?.rul&&cur.rul.len>8)tag(c,(cur.rul.len/cm(cur.pg)).toFixed(1)+' cm',cur.p.at(-2)-Math.sign(cur.rul.off)*cur.rul.s*62-45,cur.p.at(-1)+Math.sign(cur.rul.off)*cur.rul.c*42-14)}
function tag(c,t,x,y){c.save();c.font='700 20px "Atkinson Hyperlegible",sans-serif';c.textBaseline='top';const w=c.measureText(t).width;x=clamp(x,0,W-w-16);y=Math.max(2,y);c.fillStyle='#17181c';c.beginPath();c.roundRect(x,y,w+16,28,7);c.fill();c.fillStyle='#fff';c.fillText(t,x+8,y+4);c.restore()}
const isLine=i=>i.t==='shape'&&(i.kind==='line'||i.kind==='arrow'),ends=i=>[[i.x+i.a[0]*i.k,i.y+i.a[1]*i.k],[i.x+i.a[2]*i.k,i.y+i.a[3]*i.k]];
let pq=0;const soon=()=>{pq||=requestAnimationFrame(()=>{pq=0;drawLive()})};

/* ---------- history and saving ---------- */
function commit(items){hist.push(B.items);if(hist.length>150)hist.shift();redo=[];setItems(items)}
function setItems(n){const o=B.items,ps=new Set;B.items=n;const a=new Set(o),b=new Set(n);o.forEach(i=>b.has(i)||ps.add(i.p));n.forEach(i=>a.has(i)||ps.add(i.p));if(sel&&!n.some(i=>i.id===sel))sel=null;ps.forEach(drawInk);drawLive();ui();dirty()}
const swap=(id,f)=>B.items.map(i=>i.id===id?{...i,...f}:i);
const undo=()=>{if(hist.length){redo.push(B.items);setItems(hist.pop())}},redoIt=()=>{if(redo.length){hist.push(B.items);setItems(redo.pop())}};
let db=null,assets=null,downloads=null,idb=null,st,chain=Promise.resolve();
const idbReady=new Promise(r=>{try{const q=indexedDB.open('tw',1);q.onupgradeneeded=()=>{q.result.createObjectStore('boards',{keyPath:'id'});q.result.createObjectStore('pdf')};q.onsuccess=()=>r(idb=q.result);q.onerror=q.onblocked=()=>r(null);setTimeout(()=>r(idb),3000)}catch{r(null)}});
const ix=(s,m,f)=>idbReady.then(d=>d?new Promise((r,j)=>{const q=f(d.transaction(s,m).objectStore(s));q.onsuccess=()=>r(q.result);q.onerror=()=>j(q.error)}):null);
const state=t=>$('state').textContent=t;
function dirty(){B.updated=Date.now();state('Saving');clearTimeout(st);st=setTimeout(flush,700)}
const plain=b=>({id:b.id,name:b.name,bg:b.bg,pages:b.pages,items:b.items,updated:b.updated,pdf:b.pdf,thumb:b.thumb||''});
function thumb(b){const c=document.createElement('canvas');c.width=280;c.height=180;const x=c.getContext('2d');x.scale(.2,.2);const P=b.bg==='chalk'&&!b.pdf?CHALK:LIGHT;paper(x,900,b.pdf?'white':b.bg);if(b===B&&b.pdf&&els[0]?.vis&&els[0].base.width>1)x.drawImage(els[0].base,0,0,W,b.pages[0]);else if(b.pdf&&b.thumb)return b.thumb;b.items.forEach(i=>i.p===0&&drawItem(x,i,P));return c.toDataURL('image/jpeg',.6)}
const once=async f=>{try{return await f()}catch(e){if(e?.code!=='unavailable'&&e?.code!=='resource_exhausted')throw e;await new Promise(r=>setTimeout(r,900+Math.random()*900));return f()}};
function flush(){clearTimeout(st);const b=B;if(!b||!b.updated)return chain;b.thumb=thumb(b);const v=plain(b);
  chain=chain.then(async()=>{let local=false;
    try{local=!!await ix('boards','readwrite',s=>s.put(v))}catch{}
    if(!db){if(b===B&&b.updated===v.updated)state(local?'Saved on this computer':'Not saved');return}
    try{const col=db.doc('boards/'+b.id).collection('parts'),by={},ids=[];
      v.items.forEach(i=>(by[i.p]??=[]).push(i));
      for(const p in by){let n=0,buf=[],len=0;const put=async()=>{const id='p'+p+'-'+n++,j=JSON.stringify(buf);ids.push(id);if(b.sent[id]!==j){await once(()=>col.doc(id).set({items:JSON.parse(j)}));b.sent[id]=j}buf=[];len=0};
        for(const i of by[p]){const l=JSON.stringify(i).length;if(len+l>150000&&buf.length)await put();buf.push(i);len+=l}await put()}
      const{items,...meta}=v;meta.pdf=b.pdf;await once(()=>db.doc('boards/'+b.id).set({...meta,ids}));
      for(const o of b.ids)if(!ids.includes(o)){await once(()=>col.doc(o).delete());delete b.sent[o]}b.ids=ids;
      if(b===B&&b.updated===v.updated)state('Saved')}
    catch(e){if(b===B)state(local?'Saved on this computer only':'Not saved');if(e?.code==='quota_exceeded')toast('Online storage is full. Delete old boards to free space.')}});
  return chain}
async function allBoards(){const m=new Map;try{(await ix('boards','readonly',s=>s.getAll())||[]).forEach(b=>m.set(b.id,{...b,where:'local'}))}catch{}
  if(db)(await once(()=>db.collection('boards').get())).docs.forEach(d=>{const r=d.data(),l=m.get(d.id);if(!l||r.updated>l.updated)m.set(d.id,{...r,id:d.id,where:'db'});else m.set(d.id,{...l,ids:r.ids,pdf:r.pdf?.asset?r.pdf:l.pdf})});
  return[...m.values()].sort((a,b)=>b.updated-a.updated)}
async function openBoard(m){await flush();let items=m.items;const sent={};
  if(m.where==='db'){const q=await once(()=>db.doc('boards/'+m.id).collection('parts').get()),by=new Map(q.docs.map(d=>[d.id,d.data().items]));if(m.ids.some(i=>!by.has(i)))throw Error('missing part');items=m.ids.flatMap(i=>JSON.parse(JSON.stringify(by.get(i))));m.ids.forEach(i=>sent[i]=JSON.stringify(by.get(i)))}
  show({...m,pages:[...m.pages],pdf:m.pdf?{...m.pdf}:null,items:items||[],sent,ids:[...(m.ids||[])]})}
function show(b){clearTimeout(gt);grp=wd=null;B=b;gl=null;kit.r=kit.c=arcing=shaft=null;hist=[];redo=[];sel=reg=flow=drag=cur=null;G=[];surf='';pdf=null;main.scrollTop=0;build();state(b.updated?'Saved':'Ready');if(b.pdf)loadPdf(b)}

/* ---------- PDF ---------- */
const libs={};const lib=u=>libs[u]??=new Promise((r,j)=>{const s=document.createElement('script');s.src=u;s.onload=r;s.onerror=()=>{delete libs[u];j(Error('library'))};document.head.append(s)});
const CDN='https://cdnjs.cloudflare.com/ajax/libs/';
async function pdfjs(){await lib(CDN+'pdf.js/3.11.174/pdf.min.js');pdfjsLib.GlobalWorkerOptions.workerSrc=CDN+'pdf.js/3.11.174/pdf.worker.min.js';return pdfjsLib}
async function bytes(b){let d=null;try{d=await ix('pdf','readonly',s=>s.get(b.id))}catch{}if(d)return d.slice(0);if(!b.pdf.asset)throw Error('PDF missing');const r=await fetch('/_blob/'+b.pdf.asset);if(!r.ok)throw Error('PDF missing');return r.arrayBuffer()}
async function loadPdf(b){const my=++pdfLoad;state('Opening PDF');try{const L=await pdfjs(),d=await L.getDocument({data:await bytes(b)}).promise;if(B!==b||my!==pdfLoad)return;pdf=d;els.forEach((e,p)=>drawBase(p));state('Saved')}catch{if(B===b){state('PDF not loaded');toast('The PDF itself could not be loaded, but your writing is here.')}}}
async function openPdf(f){if(!f)return;state('Opening PDF');
  try{const buf=await f.arrayBuffer(),L=await pdfjs(),d=await L.getDocument({data:buf.slice(0)}).promise,pages=[];
    for(let i=1;i<=d.numPages;i++){const v=(await d.getPage(i)).getViewport({scale:1});pages.push(Math.round(W*v.height/v.width))}
    await flush();const b=newB();b.name=f.name.replace(/\.pdf$/i,'').slice(0,80);b.pages=pages;b.pdf={asset:'',n:d.numPages};b.updated=Date.now();
    let kept=false;try{kept=!!await ix('pdf','readwrite',s=>s.put(buf,b.id))}catch{}
    show(b);pdfLoad++;pdf=d;els.forEach((e,p)=>drawBase(p));
    if(assets){state('Uploading PDF');try{b.pdf.asset=(await assets.upload(new Blob([buf],{type:'application/pdf'}))).id;kept=true}catch(e){toast(kept?'PDF kept on this computer only.':'PDF could not be saved.')}}
    if(B===b)dirty();if(!kept)toast('This PDF will not be here after you close the page.')}
  catch(e){state('');toast(e?.name==='PasswordException'?'This PDF has a password. Remove it first.':'That file could not be opened as a PDF.')}}
async function exportPdf(){const m=$('xmsg'),b=B;m.textContent='Making the PDF';
  try{await lib(CDN+'pdf-lib/1.17.1/pdf-lib.min.js');const{PDFDocument}=PDFLib;let out=null;
    const P=pal(),ink=(p,s,bg)=>{const c=document.createElement('canvas');c.width=W*s;c.height=b.pages[p]*s;const x=c.getContext('2d');x.scale(s,s);if(bg)bg(x);b.items.forEach(i=>i.p===p&&drawItem(x,i,P,false));return c};
    const blob=(c,t)=>new Promise(r=>c.toBlob(z=>r(z.arrayBuffer()),t,.92));
    if(b.pdf){const raw=await bytes(b);try{out=await PDFDocument.load(raw);if(out.getPages().some(p=>p.getRotation().angle))out=null}catch{out=null}
      if(out){for(let p=0;p<b.pages.length;p++)if(b.items.some(i=>i.p===p&&i.t!=='cover')){const g=out.getPage(p),q=g.getCropBox();g.drawImage(await out.embedPng(await blob(ink(p,1.6),'image/png')),{x:q.x,y:q.y,width:q.width,height:q.height})}}}
    if(!out){out=await PDFDocument.create();for(let p=0;p<b.pages.length;p++){let under=null;if(b.pdf){const g=await pdf.getPage(p+1),v0=g.getViewport({scale:1}),v=g.getViewport({scale:W*1.6/v0.width});under=document.createElement('canvas');under.width=v.width;under.height=v.height;await g.render({canvasContext:under.getContext('2d'),viewport:v}).promise}
      const c=ink(p,1.6,x=>under?x.drawImage(under,0,0,W,b.pages[p]):paper(x,b.pages[p],b.bg)),w=842,h=842*b.pages[p]/W;out.addPage([w,h]).drawImage(await out.embedJpg(await blob(c,'image/jpeg')),{x:0,y:0,width:w,height:h})}}
    await give(new Blob([await out.save()],{type:'application/pdf'}),'pdf')}catch(e){m.textContent='The PDF could not be made.';window.__err=e}}
const fname=()=>(B.name.replace(/[^\p{L}\p{N} ._-]/gu,' ').trim()||'Board');
async function give(data,ext){try{await downloads.save({filename:fname()+'.'+ext,data});$('xmsg').textContent='Exported.'}catch(e){$('xmsg').textContent=e?.code==='declined'?'Export cancelled.':'The file could not be saved here.'}}
function nowPage(){const m=main.getBoundingClientRect(),y=m.top+m.height/2;const i=els.findIndex(e=>e.el.getBoundingClientRect().bottom>=y);return i<0?els.length-1:i}
function exportPng(){const p=nowPage(),e=els[p],c=document.createElement('canvas');c.width=W*2;c.height=B.pages[p]*2;const x=c.getContext('2d');if(B.pdf&&e.vis)x.drawImage(e.base,0,0,c.width,c.height);x.scale(2,2);if(!B.pdf)paper(x,B.pages[p],B.bg);B.items.forEach(i=>i.p===p&&drawItem(x,i,pal(),false));c.toBlob(b=>give(b,'png'),'image/png')}

/* ---------- pen ---------- */
let keyed=false,leaving=false,startT=-1e9;const free=()=>{if(document.pointerLockElement){leaving=true;document.exitPointerLock()}};
const drawCur=(c,P)=>cur.snap?drawItem(c,cur.snap,P):stroke(c,cur,P);
const pace={pad:{v:0,n:0},board:{v:0,n:0}},rub=()=>Math.max(12,reg.w*.03);
let lockT=0,hold;const small=()=>surf==='pad'?reg.w*.14:45;
function still(){clearTimeout(hold);hold=setTimeout(()=>{if(!cur||cur.snap||cur.rul||cur.c==='yellow')return;const f=clean(cur.p,small());if(f&&(tool==='shape'||f.kind!=='line')){cur.snap=shapeItem(f,cur);soon()}},650)}
function begin(where){if(cur)return;surf=where;const q=where==='pad'?{...pen,p:reg.p}:hover;if(!q)return;const c=tool==='high'&&where==='board'?'yellow':S.color;
  cur={c,w:c==='yellow'?26:+S.thick,p:[r1(q.x),r1(q.y)],pg:q.p,t0:performance.now(),at:[q.x,q.y]};if(c!=='yellow'&&S.ink==='pen')cur.r=[1];const e=where==='pad'?reg.rul&&{...reg.rul}:edge(q);if(e){cur.rul=e;delete cur.r;if(where==='pad')e.t0=alongE(e,spot.x,spot.y);const z=where==='pad'?atE(e,e.t0):onEdge(e,q.x,q.y);cur.p=[r1(z[0]),r1(z[1])]}else if(where==='board'&&/pen|write/.test(tool)&&c!=='yellow'){clearTimeout(gt);$('toast').hidden=true;cur.f=S.ink==='even'?2:1;delete cur.r;soon();return}else if(where==='pad'&&tool==='write'&&c!=='yellow')cur.f=cur.r?3:2;still();soon()}
function extend(x,y){if(cur.snap)return;if(cur.f&&surf==='board'){const p=cur.p;if(Math.hypot(x-p.at(-2),y-p.at(-1))>.5){p.push(r1(x),r1(y));soon()}return}if(cur.rul){const z=onEdge(cur.rul,x,y);cur.p=[cur.p[0],cur.p[1],r1(z[0]),r1(z[1])];cur.rul.len=Math.hypot(z[0]-cur.p[0],z[1]-cur.p[1]);soon();return}const p=cur.p,n=p.length;cur.raw=[x,y];
  if(Math.hypot(x-cur.at[0],y-cur.at[1])>(surf==='pad'?reg.w*.012:5)){cur.at=[x,y];still()}
  const a=surf==='pad'&&padOK?clamp(.55+Math.hypot(x-p[n-2],y-p[n-1])/(reg.w*.03),.55,1):.6,sx=p[n-2]+(x-p[n-2])*a,sy=p[n-1]+(y-p[n-1])*a,d=Math.hypot(sx-p[n-2],sy-p[n-1]);
  if(d>.6){p.push(r1(sx),r1(sy));if(cur.r){const k=pace[surf];k.n++;k.v+=(d-k.v)*Math.max(.01,1/k.n);const o=cur.r[cur.r.length-1];cur.r.push(o+(clamp(1.32-.32*d/(k.v||1),.6,1.3)-o)*.2)}soon()}}
/* the Simple pen keeps exactly what was drawn */
let dot0=null;
let grp=null,gt=0,wd=null;
const dist=(p,q,lim)=>{let m=1e9;for(let i=0;i<p.length;i+=2)for(let j=0;j<q.length;j+=2){const d=Math.hypot(p[i]-q[j],p[i+1]-q[j+1]);if(d<m){m=d;if(m<lim)return m}}return m};
/* is this stroke the next bit of the same line of writing? l: the last letter as it was written */
function goesOn(l,b,H){const dy=b[3]-l[3];if(b[0]<l[0]-H&&b[1]>l[3]-H*.3)return false;/* back to the left and lower: a new line */
  return b[0]<l[2]+H*1.9&&b[2]>l[0]-H*3&&dy<H*1.1&&l[1]-b[3]<H*.9}
function join(it){const b=[it.x+5,it.y+5,it.x+it.bw-5,it.y+it.bh-5],h=b[3]-b[1];
  if(grp&&(grp.p!==it.p||!goesOn(grp.l,b,Math.max(40,grp.h))))tidy();
  if(!grp){const w=wd;wd=null;grp={p:it.p,i:[],h:0,l:b};if(w&&w.p===it.p&&B.items.includes(w.it)&&w.raw.length<90&&performance.now()-w.t<15000&&(goesOn(w.l,b,Math.max(40,w.h))||goesOn(w.l2,b,Math.max(40,w.h)))){grp.w=w;grp.h=w.h}}
  grp.i.push(it.id);grp.h=Math.max(grp.h,Math.min(h,260));if(h>grp.h*.3||b[0]>grp.l[2])grp.l=b;later()}
function later(){clearTimeout(gt);if(grp)gt=setTimeout(tidy,1500)}
/* strokes that make one letter: they touch, or it is a dot or a bar beside it */
function letters(st){const o=[],bx=st.map(s=>box(s.p)),hs=bx.map(b=>b[3]-b[1]).sort((x,y)=>x-y),H=Math.max(20,hs[Math.floor(hs.length*.6)]),bit=i=>{const b=bx[i],w=b[2]-b[0],h=b[3]-b[1];return h<H*.3&&(h<w*.35||Math.max(w,h)<H*.16)};
  st.forEach((s,i)=>{if(bit(i))return;const L=o.filter(l=>l.some(j=>dist(s.p,st[j].p,H*.05)<H*.05));if(!L.length){o.push([i]);return}L[0].push(i);for(const l of L.slice(1)){L[0].push(...l);o.splice(o.indexOf(l),1)}});
  if(!o.length)return null;
  st.forEach((s,i)=>{if(!bit(i))return;let m=1e9,k=o[0];for(const l of o)for(const j of l){const d=dist(s.p,st[j].p,1);if(d<m){m=d;k=l}}k.push(i)});
  return{H,l:o.map(l=>l.sort((x,y)=>x-y)).sort((x,y)=>x[0]-y[0])}}
/* where does each letter stand? Either on its lowest point, or, for a tail (g p q y), one small letter below its top.
   Every combination is weighed and the one giving the calmest line wins. L: {x,t,y} */
function stand(L){const n=L.length,hs=mid(L.map(a=>a.y-a.t)),C=[...new Set(L.map(a=>a.y-a.t).filter(h=>h>hs*.18))].sort((x,y)=>x-y),Q=C[Math.min(C.length-1,Math.floor(C.length*.25))];let best=null;
  for(const c0 of C)for(const f of[1,1.12]){const sm=c0*f,opt=L.map(a=>{const h=a.y-a.t,o=[{y:a.y,c:h<sm*.6?.3:h<sm*.75?.1:0,d:0}];if(h>sm*1.28&&h<sm*4.2)o.push({y:a.t+sm,c:.14+(h>sm*3.3?.2:0),d:1});return o});
    const step=(u,v,i,j)=>(v.y-u.y)/Q,go=(k)=>L[k].x-L[k-1].x;let S;
    if(n===1)S=opt[0].map(o=>({c:o.c,p:[o]}));else{S=[];for(const u of opt[0])for(const v of opt[1])S.push({c:u.c+v.c+.5*Math.abs(step(u,v)),p:[u,v]});
      for(let k=2;k<n;k++){const N=[];for(const w of opt[k])for(const s of S){const u=s.p.at(-2),v=s.p.at(-1),r=clamp(go(k)/Math.max(1,go(k-1)),.4,2.5);N.push({c:s.c+w.c+.3*Math.abs(step(v,w))+.45*Math.abs(step(v,w)-r*step(u,v)),p:[...s.p,w]})}
        const m=new Map;for(const q of N){const key=q.p.at(-1).d*2+q.p.at(-2).d,z=m.get(key);if(!z||q.c<z.c)m.set(key,q)}S=[...m.values()]}}
    for(const q of S)if(!best||q.c<best.c-1e-9)best={c:q.c,p:q.p,sm:Math.min(sm,Q*1.5)}}
  return best}
/* set a line of writing straight. Every letter moves, and turns if the line was climbing, as one piece: its shape is never bent.
   When it is not clear where a letter belongs, it stays as written */
function line(st,y0){const g=letters(st);if(!g)return null;const{H,l}=g,firm=(k,P)=>{const v=k.filter(i=>{const q=box(P(i));return q[3]-q[1]>H*.3});return box((v.length?v:k).flatMap(P))},P0=i=>st[i].p;
  let all=l.map(k=>{const b=box(k.flatMap(P0)),m=firm(k,P0);return{k,b,x:(m[0]+m[2])/2,t:m[1],y:m[3],r:0}}).sort((p,q)=>p.x-q.x);
  if(all.some(a=>a.b[3]-a.b[1]>270||a.b[2]-a.b[0]>1200))return null;const n=all.length;
  const slopes=v=>{const s=[];for(let i=1;i<n;i++)s.push(Math.atan2(v.p[i].y-v.p[i-1].y,Math.max(1,all[i].x-all[i-1].x)));const run=(i,j)=>i>=0&&j<s.length&&s[i]*s[j]>0&&Math.min(Math.abs(s[i]),Math.abs(s[j]))>.12&&Math.max(Math.abs(s[i]),Math.abs(s[j]))<Math.min(Math.abs(s[i]),Math.abs(s[j]))*4&&Math.max(Math.abs(s[i]),Math.abs(s[j]))<1.15?(s[i]+s[j])/2:0;return all.map((_,i)=>run(i-1,i)||(i===n-1?run(i-2,i-1):0)||(i===0?run(0,1):0))};
  let v=stand(all),climb=slopes(v);
  /* how far the letters themselves lean, from their downward strokes */
  const lean=a=>{let X=0,Y=0;for(const i of a.k){const p=st[i].p;for(let j=2;j<p.length;j+=2){const e=p[j+1]-p[j-1];if(e>0){X+=p[j]-p[j-2];Y+=e}}}return Y?Math.atan2(X,Y):0};
  all.forEach((a,i)=>{const c=climb[i];if(!c)return;const w=[];for(let j=Math.max(0,i-1);j<=Math.min(n-1,i+1);j++)if(climb[j])w.push(lean(all[j]));const f=w.reduce((p,q)=>p+q)/w.length;a.r=c<0?Math.min(-c,Math.max(0,f)):-Math.min(c,Math.max(0,-f-.15))});
  const turn=a=>{const co=Math.cos(a.r),si=Math.sin(a.r),cy=(a.t+a.y)/2;a.q=new Map(a.k.map(i=>[i,st[i].p.map((z,j,p)=>j%2?cy+(p[j-1]-a.x)*si+(z-cy)*co:a.x+(z-a.x)*co-(p[j+1]-cy)*si)]));const m=firm(a.k,i=>a.q.get(i));a.t2=m[1];a.y2=m[3]};
  all.forEach(turn);
  if(all.some(a=>a.r)){const L=all.map(a=>({x:a.x,t:a.t2,y:a.y2}));v=stand(L);climb=slopes(v)}
  const sm=v.sm,bent=climb.some(Boolean),rest=all.map((a,i)=>v.p[i].d?null:a.y2);
  /* the line under each letter, as written; for a tail, the neighbours know best */
  const at=all.map((a,i)=>{if(!v.p[i].d)return a.y2;let p=i-1,q=i+1;while(p>=0&&rest[p]==null)p--;while(q<n&&rest[q]==null)q++;const e=p>=0&&q<n?rest[p]+(rest[q]-rest[p])*(a.x-all[p].x)/Math.max(1,all[q].x-all[p].x):p>=0&&!bent?rest[p]:q<n&&!bent?rest[q]:v.p[i].y;return Math.abs(e-v.p[i].y)<sm*.4?e:v.p[i].y});
  const raw0=bent?at[0]:mid(at),base=y0?y0(raw0):raw0,out=[...st];let right=null,rawR=null;
  all.forEach((a,i)=>{const far=!bent&&Math.abs(at[i]-raw0)>sm*.55,dy=far?base-raw0:base-at[i],b=box([...a.q.values()].flat());let dx=0;if(bent&&right!=null)dx=right+Math.max(sm*.1,Math.min(a.b[0]-rawR,sm*4))-b[0];right=b[2]+dx;rawR=a.b[2];
    a.q.forEach((p,i)=>out[i]={...st[i],p:p.map((z,j)=>r1(j%2?z+dy:z+dx))})});
  return{st:out,base}}
function tidy(){clearTimeout(gt);const g=grp;grp=null;if(!g)return;const its=B.items.filter(i=>g.i.includes(i.id)&&i.p===g.p&&i.t==='ink');if(!its.length)return;
  const w=g.w&&B.items.includes(g.w.it)?g.w:null,abs=i=>i.s.map(s=>({...s,p:s.p.map((v,j)=>r1(v*i.k+(j%2?i.y:i.x)))})),now=its.flatMap(abs);
  /* the earlier letters are worked out again from how they were written, so the whole line agrees */
  const raw=[...(w?w.raw:[]),...now],shown=[...(w?abs(w.it):[]),...now],h=boxes(raw)[3]-boxes(raw)[1];let moved=false,st=raw.map(s=>({...neat(s,1),from:null})),q=+S.level&&h>=16?line(st,w?r=>Math.abs(r-w.y)<(ruled()||w.h)*.7?w.y:(moved=true,r):null):null;
  if(q){const L=ruled(),f=L?line1():0;if((!w||moved)&&L){const near=f+Math.max(0,Math.round((q.base-f)/L))*L,d=near-q.base;q.base=near;q.st=q.st.map(s=>({...s,p:s.p.map((v,i)=>r1(i%2?v+d:v))}))}st=q.st}
  const over=boxes(st)[2]-(W-8);if(over>0&&boxes(st)[0]-over>8)st=st.map(s=>({...s,p:s.p.map((v,i)=>i%2?v:r1(v-over))}));
  const it=inkItem(st,g.p),ids=new Set(its.map(i=>i.id));if(w)ids.add(w.it.id);commit([...B.items.filter(i=>!ids.has(i.id)),it]);
  if(q)wd={p:g.p,it,raw,y:q.base,h:Math.min(260,g.h),l:g.l,l2:[it.x+it.bw-g.h,q.base-g.h,it.x+it.bw-5,q.base],t:performance.now()};glide(it,shown)}
function endFree(c){const key=keyed;cur=null;surf='';keyed=false;if(tool==='write'&&c.p.length<4&&!key&&c.m){later();return soon()}const it=inkItem([{c:c.c,w:c.w,f:c.f,p:c.p}],c.pg),now=performance.now();
  /* tap, then slide: the tap was the start of this line, not a dot of its own */
  if(dot0&&c.p.length>3&&B.items.at(-1)===dot0.it&&c.t0-dot0.t<450&&Math.hypot(c.p[0]-dot0.x,c.p[1]-dot0.y)<12&&hist.length)B.items=hist.pop();
  commit([...B.items,it]);dot0=c.p.length<4?{it,t:now,x:c.p[0],y:c.p[1]}:null;if(tool==='write')join(it)}
function end(){clearTimeout(hold);if(!cur)return;if(cur.f&&surf==='board')return endFree(cur);keyed=false;const c=cur,w=surf;
  if(prov&&w==='pad'){const v=prov,o={...reg},to=(q,i)=>i%2?v.reg.y+(q-o.y)/o.h*v.reg.h:v.reg.x+(q-o.x)/o.w*v.reg.w;prov=null;
    if(belongs(c.p.map(to),v.G.filter(g=>!g.it),v.reg.w,v.dt,v.G.some(tiny))){unsplit(v);c.p=c.p.map((q,i)=>r1(to(q,i)));if(c.raw)c.raw=c.raw.map(to);c.pg=reg.p}else chunks.push(v)}
  else if(w==='pad'&&+S.go&&tool==='write'&&!c.snap&&!c.rul){const ink=G.filter(g=>!g.it&&!tiny(g)),d=c.t0-endP;
    if(ink.length&&onTop(c.p,ink,d)&&!belongs(c.p,ink,reg.w,d,G.some(tiny))&&!(shaft&&G.includes(shaft.ref)&&Math.abs(shaft.l[2]-shaft.l[0])>=Math.hypot(shaft.l[2]-shaft.l[0],shaft.l[3]-shaft.l[1])*.45&&head(c.p,shaft.l))){cur=null;if(!+S.lm){S.lm=1;saveS()}const o={...reg},v=split((c.p[0]-o.x)/o.w,(c.p[1]-o.y)/o.h,d),mv=p=>p.map((q,i)=>r1(q+(i%2?reg.y-o.y:reg.x-o.x)));c.p=mv(c.p);if(c.raw)c.raw=mv(c.raw);c.pg=reg.p;c.jump=[o.x-reg.x,o.y-reg.y];chunks.push(v);maxR=Math.max(...c.p.filter((_,i)=>!(i%2)).map(q=>(q-reg.x)/reg.w))}}
  if(w==='pad')endP=performance.now();
  if(c.raw&&!c.snap&&c.p.length>2){c.p.push(r1(c.raw[0]),r1(c.raw[1]));c.r?.push(c.r[c.r.length-1])}
  const u=w==='pad'?reg.w/500:1;cur=null;surf='';
  if(c.rul){const L=Math.hypot(c.p.at(-2)-c.p[0],c.p.at(-1)-c.p[1]);if(L<5){soon();return}const it=c.c==='yellow'?null:shapeItem({kind:'line',a:[c.p[0],c.p[1],c.p.at(-2),c.p.at(-1)]},c);
    let ref;if(w==='pad')G.push(ref=it?{it}:{c:c.c,w:c.w,p:c.p});else commit([...B.items,ref=it||inkItem([{c:c.c,w:c.w,p:c.p}],c.pg)]);if(it)shaft={ref,w,pg:c.pg,t:performance.now(),l:[c.p[0],c.p[1],c.p.at(-2),c.p.at(-1)]};soon();if(w==='pad')done();return}
  const add=()=>{let r;if(w==='pad')G.push(r=neat(c,u));else commit([...B.items,r=inkItem([neat(c,u)],c.pg)]);return r};
  if(c.c!=='yellow'&&(!c.snap||/line|arrow/.test(c.snap.kind))&&arrowed(c,w,add)){soon();return}
  let sh=c.snap;if(!sh&&tool==='shape'){const f=clean(c.p,25);if(f)sh=shapeItem(f,c);else toast('Not a shape I know, so I kept your drawing. Try a line, arrow, box, diamond, circle, triangle or star.')}
  const ink=neat(c,u);if(c.jump&&ink.from)ink.from=ink.from.map((q,i)=>q+c.jump[i%2]);
  let ref;if(w==='pad')G.push(ref=sh?{it:sh,raw:ink}:ink);
  else{const it=ref=inkItem([ink],c.pg);commit([...B.items,it]);if(sh)commit([...B.items.filter(i=>i!==it),ref=sh])}
  const l=c.c!=='yellow'&&(sh?sh.kind==='line'&&ends(sh).flat():straight(c.p));if(l)shaft={ref,w,pg:c.pg,t:performance.now(),l};
  soon()}
function cancel(){clearTimeout(hold);keyed=false;if(prov){unsplit(prov);prov=null}cur=null;surf='';tapOn=false;later();soon()}
/* an arrow drawn as a line first and its head after: one V, or two short strokes */
let shaft=null;
function straight(p){const n=p.length;if(n<4)return null;let[a,b,c,d]=[p[0],p[1],p[n-2],p[n-1]];const q=Math.floor(n/2*.06)*2;if(n>40){a=p[q];b=p[q+1];c=p[n-2-q];d=p[n-1-q]}const L=Math.hypot(c-a,d-b);if(L<45)return null;let len=0,off=0;for(let i=q;i<n-q;i+=2){off=Math.max(off,Math.abs((p[i]-a)*(d-b)-(p[i+1]-b)*(c-a))/L);if(i>q)len+=Math.hypot(p[i]-p[i-2],p[i+1]-p[i-1])}return off<L*.09&&len<L*1.15?[a,b,c,d]:null}
function head(p,l){const L=Math.hypot(l[2]-l[0],l[3]-l[1]);for(const e of[1,0]){const E=e?[l[2],l[3]]:[l[0],l[1]],O=e?[l[0],l[1]]:[l[2],l[3]],u=[(O[0]-E[0])/L,(O[1]-E[1])/L],back=(x,y,o)=>(x-o[0])*u[0]+(y-o[1])*u[1],side=(x,y,o)=>(x-o[0])*u[1]-(y-o[1])*u[0],n=p.length;
    let t=[p[0],p[1]];for(let i=2;i<n;i+=2)if(back(p[i],p[i+1],E)<back(t[0],t[1],E))t=[p[i],p[i+1]];if(Math.hypot(t[0]-E[0],t[1]-E[1])>L*.2+14)continue;
    const A=[back(p[0],p[1],t),side(p[0],p[1],t)],C=[back(p[n-2],p[n-1],t),side(p[n-2],p[n-1],t)],ok=v=>v[0]>4&&v[0]<L*.65&&Math.abs(v[1])>4&&Math.abs(v[1])<L*.5&&Math.abs(v[1])<v[0]*4;
    /* a V whose point is at the end of the line and which opens back towards it, even if it is a bit twisted */
    const v=[p[0]-t[0],p[1]-t[1]],z=[p[n-2]-t[0],p[n-1]-t[1]],lv=Math.hypot(...v),lz=Math.hypot(...z);if(lv>8&&lz>8&&lv<L*.7&&lz<L*.7){const g=Math.acos(clamp((v[0]*z[0]+v[1]*z[1])/lv/lz,-1,1)),b=[v[0]/lv+z[0]/lz,v[1]/lv+z[1]/lz];if(g>.25&&g<2.4&&(b[0]*u[0]+b[1]*u[1])/Math.hypot(...b)>.55)return{tip:t,from:O}}
    const far=A[0]>C[0]?A:C,near=far===A?C:A;if(ok(far)&&near[0]<far[0]*.25&&Math.abs(near[1])<Math.abs(far[1])*.4+4)return{tip:E,from:O,barb:Math.sign(far[1]),e}}return null}
/* returns true when the stroke finished an arrow */
function arrowed(c,w,add){const list=()=>w==='pad'?G:B.items,h=shaft&&shaft.w===w&&shaft.pg===c.pg&&performance.now()-shaft.t<7000&&list().includes(shaft.ref)?head(c.p,shaft.l):null;
  if(h&&tool!=='shape'){const[a,b,q,d]=shaft.l,len=Math.hypot(q-a,d-b),need=(w==='pad'?reg.w:500)*.15;if(len<need||Math.abs(q-a)<len*.45||performance.now()-shaft.t>2500)return false}
  if(h&&h.barb&&!(shaft.barb&&shaft.barb.e===h.e&&shaft.barb.s===-h.barb&&list().includes(shaft.barb.ref))){const ref=add();shaft.barb={e:h.e,s:h.barb,ref};shaft.t=performance.now();return true}
  if(h){let a=[...h.from],b=[...h.tip];const t=Math.atan2(b[1]-a[1],b[0]-a[0]),q=Math.round(t/(Math.PI/2))*Math.PI/2;if(Math.abs(t-q)<.11){if(Math.abs(Math.cos(q))>.5)a[1]=b[1]=(a[1]+b[1])/2;else a[0]=b[0]=(a[0]+b[0])/2}
    const it=shapeItem({kind:'arrow',a:[...a,...b]},c),old=[shaft.ref,...(h.barb?[shaft.barb.ref]:[])];shaft=null;
    if(w==='pad'){G=G.filter(g=>!old.includes(g));G.push({it,parts:[...old,neat(c,reg.w/500)]})}else commit([...B.items.filter(i=>!old.includes(i)),it]);return true}
  return false}
/* undo while writing: a neat shape first turns back into your own drawing */
function unG(){rest(+S.back+3);if(!G.length&&chunks.length){const v=chunks.pop();gl=null;undo();({flow,reg}=v);spot=flow?{x:flow.x,y:flow.y,x0:flow.x0}:v.spot;fresh=true;drawLive();return}const g=G.pop();if(!G.length&&reg)fresh=true;if(g?.raw)G.push(g.raw);if(g?.parts)G.push(...g.parts);drawLive()}

/* ---------- ruler and compass: sizes are right when the page is printed on A4 ---------- */
const kit={r:null,c:null},KS=document.createElementNS('http://www.w3.org/2000/svg','svg');KS.id='kit';let arcing=null,rtap=0;
const cm=p=>W/(B.pdf&&B.pages[p]>W*1.1?21:29.7),RH=66,rad=Math.PI/180;
const topOf=p=>els[p]?els[p].el.offsetTop/Z:0;
function edge(q,reach=surf==='pad'?70:34){const r=kit.r;if(!r||!els[r.p]||!els[q.p])return null;const ry=r.y+topOf(r.p)-topOf(q.p),c=Math.cos(r.a*rad),s=Math.sin(r.a*rad),x=(q.x-r.x)*c+(q.y-ry)*s,y=-(q.x-r.x)*s+(q.y-ry)*c;if(Math.abs(x)>r.len/2+30||Math.abs(y)>RH/2+reach)return null;const e=y<0?-RH/2:RH/2;return{c,s,x:r.x-e*s,y:ry+e*c,h:r.len/2,off:Math.sign(e)*(S.thick/2+1),len:0,u:cm(r.p)/10}}
const alongE=(e,x,y)=>(x-e.x)*e.c+(y-e.y)*e.s,atE=(e,t)=>{t=clamp(Math.round((t+e.h)/e.u)*e.u-e.h,-e.h,e.h);return[e.x+t*e.c-e.off*e.s,e.y+t*e.s+e.off*e.c]},onEdge=(e,x,y)=>atE(e,alongE(e,x,y));
/* the whole touchpad reaches along the whole ruler */
function slide(x,y){const e=cur.rul;if(!e)return;e.p0??=[x,y];const z=atE(e,e.t0+((x-e.p0[0])*e.c+(y-e.p0[1])/aspect*e.s)*e.h*2.3);cur.p=[cur.p[0],cur.p[1],r1(z[0]),r1(z[1])];e.len=Math.hypot(z[0]-cur.p[0],z[1]-cur.p[1]);soon()}
const arcItem=(x,y,r,t,w,p)=>{const full=Math.abs(w)>345*rad,o={id:uid(),p,k:1,t:'shape',c:S.color==='yellow'?'black':S.color,w:+S.thick};if(full)return{...o,kind:'ellipse',x:r1(x-r),y:r1(y-r),bw:r1(2*r),bh:r1(2*r)};
  const q=[];for(let i=0;i<=40;i++)q.push(x+r*Math.cos(t+w*i/40),y+r*Math.sin(t+w*i/40));const[a,b,c,d]=box(q);return{...o,kind:'arc',x:r1(a),y:r1(b),bw:r1(Math.max(1,c-a)),bh:r1(Math.max(1,d-b)),a:[r1(x-a),r1(y-b),r1(r),Math.round(t*1e4)/1e4,Math.round(w*1e4)/1e4]}};
function drawKit(){const r=kit.r,c=kit.c,p=(r||c)?.p;if(p==null||!els[p]){KS.remove();return}if(KS.parentNode!==els[p].el)els[p].el.append(KS);KS.setAttribute('viewBox',`0 0 ${W} ${B.pages[p]}`);let h='';
  if(r){const u=cm(p)/10,n=Math.floor(r.len/u),x0=-r.len/2;let t='';for(let i=0;i<=n;i++){const x=(x0+i*u).toFixed(1),l=i%10?i%5?8:13:19;t+=`M${x} ${-RH/2}v${l}`}let m='';for(let i=0;i<=n;i+=10)if(i*u<r.len-16)m+=`<text x="${(x0+i*u+3).toFixed(1)}" y="${-RH/2+32}">${i/10}</text>`;
    h+=`<g transform="translate(${r.x} ${r.y}) rotate(${r.a})"><rect class="g" data-k="rm" x="${x0}" y="${-RH/2}" width="${r.len}" height="${RH}" rx="5" fill="#ffe27a" fill-opacity=".82" stroke="#9c7a00" stroke-width="1.5"/><path d="${t}" stroke="#3b3000" stroke-width="1.3" pointer-events="none"/><g pointer-events="none">${m}<text x="0" y="${RH/2-9}" text-anchor="middle">${((-r.a%180+180)%180).toFixed(0)}\u00b0</text></g><circle class="g" data-k="rt" cx="${r.len/2+26}" cy="0" r="17" fill="#2538c9"/><path d="M${r.len/2+19} 4a8 8 0 1 1 7 5m0 0l-5-4m5 4l-5 3" fill="none" stroke="#fff" stroke-width="2.2" pointer-events="none"/></g>`}
  if(c){const P=[c.x+c.r*Math.cos(c.a),c.y+c.r*Math.sin(c.a)],leg=Math.max(150,c.r*.62),up=Math.sqrt(leg*leg-c.r*c.r/4),H=[(c.x+P[0])/2+up*Math.sin(c.a),(c.y+P[1])/2-up*Math.cos(c.a)],L=(a,b)=>`M${a[0].toFixed(1)} ${a[1].toFixed(1)}L${b[0].toFixed(1)} ${b[1].toFixed(1)}`,C=[c.x,c.y];
    h+=`<path d="${L(C,P)}" stroke="#2538c9" stroke-width="1.5" stroke-dasharray="6 6"/><path d="${L(H,C)}" stroke="#5d6470" stroke-width="9" stroke-linecap="round"/><path d="${L(H,P)}" stroke="#8b93a1" stroke-width="9" stroke-linecap="round"/><circle cx="${c.x}" cy="${c.y}" r="4" fill="#17181c"/>
    <circle class="g" data-k="cm" cx="${c.x+(H[0]-c.x)*.13}" cy="${c.y+(H[1]-c.y)*.13}" r="17" fill="#17181c"/><circle class="g" data-k="cd" cx="${P[0]}" cy="${P[1]}" r="17" fill="${LIGHT[S.color]}" stroke="#fff" stroke-width="3"/><circle class="g" data-k="cr" cx="${H[0]}" cy="${H[1]}" r="21" fill="#2538c9"/><path d="M${H[0]-11} ${H[1]}h22m-22 0l5-5m-5 5l5 5m17-5l-5-5m5 5l-5 5" stroke="#fff" stroke-width="2.4" fill="none" pointer-events="none"/><g pointer-events="none"><rect x="${H[0]+28}" y="${H[1]-15}" width="104" height="28" rx="7" fill="#17181c"/><text x="${H[0]+37}" y="${H[1]+5}" style="fill:#fff">r = ${(c.r/cm(p)).toFixed(1)} cm</text></g>`}
  KS.innerHTML=h}
function toggleKit(k){if(kit[k])kit[k]=null;else{if(reg)done();const q=viewMid(),o=kit[k==='r'?'c':'r'];if(o&&o.p!==q.p)o.p=q.p;kit[k]=k==='r'?{...q,a:0,len:cm(q.p)*15}:{...q,y:Math.min(B.pages[q.p]-30,q.y+60),r:cm(q.p)*3,a:0};menu(false);toast(k==='r'?'Double-tap next to the ruler, then slide your finger: straight line. Drag the ruler to move it, the blue button to turn it.':'Drag the black point to place it and the blue top to open it. Drag the pencil around to draw, or click it for a full circle.')}drawKit();ui()}
const kitAt=e=>{const r=KS.getBoundingClientRect();return[(e.clientX-r.left)/Z,(e.clientY-r.top)/Z]};
const setR=(c,v)=>{const u=cm(c.p)/10;c.r=clamp(Math.round(v/u)*u,5*u,W*.6)},stick=a=>{const n=Math.round(a/15)*15;return Math.abs(a-n)<2.5?n:Math.round(a)};
KS.addEventListener('pointerdown',e=>{const k=e.target.dataset?.k;if(!k||e.button)return;e.preventDefault();e.stopPropagation();menu(false);const[x,y]=kitAt(e),r=kit.r,c=kit.c,s={x,y,...(k[0]==='r'?r:c)},ox=(k[0]==='r'?r:c).x,oy=(k[0]==='r'?r:c).y,r0=c?.r;let last=c?.a,sw=0,moved=false;
  const mv=e=>{const[X,Y]=kitAt(e);if(Math.hypot(X-x,Y-y)>4)moved=true;
    if(k==='rm'||k==='cm'){const o=k==='rm'?r:c;o.x=clamp(ox+X-x,0,W);o.y=clamp(oy+Y-y,0,B.pages[o.p])}
    else if(k==='rt')r.a=stick(Math.atan2(Y-r.y,X-r.x)/rad);
    else if(k==='cr')setR(c,r0+(X-x)*2);
    else if(moved){let a=Math.atan2(Y-c.y,X-c.x),d=a-last;while(d>Math.PI)d-=2*Math.PI;while(d<-Math.PI)d+=2*Math.PI;last=a;sw=clamp(sw+d,-2*Math.PI,2*Math.PI);c.a=a;arcing=arcItem(c.x,c.y,c.r,s.a,sw,c.p);drawLive()}
    drawKit()};
  const fin=()=>{removeEventListener('pointermove',mv);removeEventListener('pointerup',fin);removeEventListener('pointercancel',fin);if(k==='rm'&&!moved){const n=performance.now();if(n-rtap<420&&onPad()&&!locked){const el=els.findIndex(q=>{const b=q.el.getBoundingClientRect();return e.clientY>=b.top&&e.clientY<=b.bottom});if(el>=0){const b=els[el].el.getBoundingClientRect();aim({p:el,x:(e.clientX-b.left)/Z,y:(e.clientY-b.top)/Z})}rtap=0}else rtap=n}if(k==='cd'){arcing=null;const it=moved?Math.abs(sw)>.03?arcItem(c.x,c.y,c.r,s.a,sw,c.p):null:arcItem(c.x,c.y,c.r,0,2*Math.PI,c.p);if(it)commit([...B.items,it]);drawLive()}};
  addEventListener('pointermove',mv);addEventListener('pointerup',fin);addEventListener('pointercancel',fin)});
KS.addEventListener('click',e=>{if(e.target.dataset?.k)e.stopPropagation()});
KS.addEventListener('wheel',e=>{const k=e.target.dataset?.k;if(!k)return;e.preventDefault();e.stopPropagation();const d=Math.sign(e.deltaY||e.deltaX);if(k[0]==='r')kit.r.a=((kit.r.a+d)%360+360)%360;else setR(kit.c,kit.c.r-d*cm(kit.c.p)/10);drawKit()},{passive:false});

/* ---------- shapes and tables pulled from the menu ---------- */
const PULL=[['line','Line','M4 20L20 4'],['arrow','Arrow','M4 12h16M14 6l6 6-6 6'],['rect','Rectangle','M3 6h18v12H3z'],['square','Square','M5 5h14v14H5z'],['circle','Circle','M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16z'],['oval','Oval','M12 6c-6 0-9 3-9 6s3 6 9 6 9-3 9-6-3-6-9-6z'],['tri','Triangle','M12 4l9 16H3z'],['right','Right triangle','M4 4v16h16z'],['dia','Diamond','M12 3l9 9-9 9-9-9z'],['hex','Hexagon','M7 4h10l5 8-5 8H7l-5-8z'],['star','Star','M12 3l2.7 6 6.3.6-4.8 4.3 1.4 6.3L12 17l-5.6 3.2 1.4-6.3L3 9.6 9.3 9z']];
const viewMid=()=>{const p=nowPage(),r=els[p].el.getBoundingClientRect();return{p,x:W/2,y:clamp((innerHeight/2-r.top)/Z,60,B.pages[p]-60)}};
function pullShape(n){const w=n==='line'||n==='arrow'?240:/rect|oval/.test(n)?240:170,h=n==='line'||n==='arrow'?0:/rect|oval/.test(n)?140:170,P={tri:[.5,0,1,1,0,1],right:[0,0,1,1,0,1],dia:[.5,0,1,.5,.5,1,0,.5],hex:[.25,0,.75,0,1,.5,.75,1,.25,1,0,.5]}[n];let kind={rect:'rect',square:'rect',circle:'ellipse',oval:'ellipse',tri:'tri',line:'line',arrow:'arrow'}[n]||'poly',a=P?P.map((v,i)=>v*(i%2?h:w)):n==='star'?[...Array(10)].flatMap((_,i)=>{const r=i%2?.382:1,t=-Math.PI/2+i*Math.PI/5;return[w/2+w/2*r*Math.cos(t),h/2+h/2*r*Math.sin(t)]}):[0,0,w,h];return shapeItem({kind,a},{pg:0,c:S.color})}
function putIn(it,q){it={...it,p:q.p,x:r1(clamp(q.x-it.bw/2,0,Math.max(0,W-it.bw))),y:r1(clamp(q.y-it.bh/2,0,Math.max(0,B.pages[q.p]-it.bh)))};setTool('select');commit([...B.items,it]);sel=it.id;menu(false);drawLive();ui();hint()}
$('shps').innerHTML=PULL.map(([i,n,d])=>`<button class="ic" data-s="${i}" title="${n}" aria-label="${n}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg></button>`).join('');
$('shps').addEventListener('pointerdown',e=>{const b=e.target.closest('button');if(!b||e.button)return;e.preventDefault();const x=e.clientX,y=e.clientY;let g=null;
  const mv=e=>{if(!g&&Math.hypot(e.clientX-x,e.clientY-y)>8){g=document.createElement('div');g.id='ghost';g.append(b.querySelector('svg').cloneNode(true));document.body.append(g);menu(false)}if(g){g.style.left=e.clientX+'px';g.style.top=e.clientY+'px'}};
  const fin=e=>{removeEventListener('pointermove',mv);removeEventListener('pointerup',fin);removeEventListener('pointercancel',fin);if(!g){if(e.type==='pointerup')putIn(pullShape(b.dataset.s),viewMid());return}g.remove();const el=e.type==='pointerup'&&document.elementFromPoint(e.clientX,e.clientY)?.closest('.page');if(el){const r=el.getBoundingClientRect();putIn(pullShape(b.dataset.s),{p:+el.dataset.p,x:(e.clientX-r.left)/Z,y:(e.clientY-r.top)/Z})}};
  addEventListener('pointermove',mv);addEventListener('pointerup',fin);addEventListener('pointercancel',fin)});
$('shps').addEventListener('keydown',e=>{const b=e.target.closest('button');if(b&&(e.key==='Enter'||e.key===' ')){e.preventDefault();e.stopPropagation();putIn(pullShape(b.dataset.s),viewMid())}});
$('grid').innerHTML=[...Array(48)].map((_,i)=>`<button data-i="${i}" aria-label="${i%8+1} columns, ${(i>>3)+1} rows"></button>`).join('');
const gsay=e=>{const b=e.target.closest('button');if(!b)return;const i=+b.dataset.i,c=i%8,r=i>>3;[...$('grid').children].forEach((x,j)=>x.classList.toggle('on',j%8<=c&&(j>>3)<=r));$('gsay').textContent=`${c+1} columns, ${r+1} rows`};$('grid').addEventListener('pointerover',gsay);$('grid').addEventListener('focusin',gsay);
$('grid').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;const i=+b.dataset.i;putIn(newTable(i%8+1,(i>>3)+1),viewMid());toast('Double-click a cell to type in it. Tab goes to the next one.')});

/* ---------- handwriting smoothing ---------- */
function resample(p,r,st){const x=[p[0]],y=[p[1]],k=[r?r[0]:1];let need=st;
  for(let i=1;i<p.length/2;i++){let ax=p[2*i-2],ay=p[2*i-1];const bx=p[2*i],by=p[2*i+1],L=Math.hypot(bx-ax,by-ay);let g=0;while(L-g>=need){g+=need;need=st;const t=g/L;x.push(ax+(bx-ax)*t);y.push(ay+(by-ay)*t);k.push(r?r[i-1]+(r[i]-r[i-1])*t:1)}need-=L-g}
  const n=p.length;if(Math.hypot(p[n-2]-x[x.length-1],p[n-1]-y[y.length-1])>st*.3){x.push(p[n-2]);y.push(p[n-1]);k.push(r?r[r.length-1]:1)}return[x,y,k]}
/* gaussian average along the line; the ends stay where they are */
function blur(v,sg){const n=v.length,R=Math.min(Math.ceil(sg*3),n-1);if(R<1)return v.slice();const w=[];for(let j=0;j<=R;j++)w.push(Math.exp(-j*j/(2*sg*sg)));
  return v.map((_,i)=>{let a=0,b=0;for(let j=-R;j<=R;j++){const q=i+j,z=q<0?2*v[0]-v[-q]:q>=n?2*v[n-1]-v[2*n-2-q]:v[q],g=w[Math.abs(j)];a+=z*g;b+=g}return a/b})}
/* 2G-GG: removes the shake without shrinking the loops */
const soft=(v,sg)=>{const a=blur(v,sg),b=blur(a,sg);return a.map((z,i)=>2*z-b[i])};
function corners(x,y,m){const n=x.length,t=[];for(let i=0;i<n;i++){const a=i-m,b=i+m;if(a<0||b>=n){t.push(0);continue}const u=[x[i]-x[a],y[i]-y[a]],v=[x[b]-x[i],y[b]-y[i]];t.push(Math.abs(Math.atan2(u[0]*v[1]-u[1]*v[0],u[0]*v[0]+u[1]*v[1])))}
  const o=[];t.forEach((v,i)=>{if(v<1.75)return;for(let j=i-m;j<=i+m;j++)if(t[j]>v||t[j]===v&&j<i)return;o.push(i)});return o}
function neat(c,u){const o={c:c.c,w:c.w,p:c.p};if(c.f)o.f=c.f;if(c.r)o.r=c.r.map(v=>Math.round(v*100)/100);const[a,b,X,Y]=box(c.p),D=Math.hypot(X-a,Y-b);
  if(!+S.smooth||c.p.length<8||D<12*u)return o;
  const st=clamp(3*u,1.5,5),[x,y,k]=resample(c.p,c.r,st),n=x.length;if(n<5)return o;
  const sg=Math.min([0,3,6,9.5][S.smooth]*u,D*[0,.07,.1,.13][S.smooth])/st,x0=blur(x,1.2),y0=blur(y,1.2),cut=[0,...corners(x0,y0,Math.max(2,Math.round(7*u/st))),n-1],qx=[],qy=[];
  for(let i=1;i<cut.length;i++){const f=cut[i-1],t=cut[i]+1,sx=soft(x.slice(f,t),sg),sy=soft(y.slice(f,t),sg);qx.push(...(i>1?sx.slice(1):sx));qy.push(...(i>1?sy.slice(1):sy))}
  if(c.f){const m=c.p.length,out=[c.p[0],c.p[1]];let L=0;for(let i=2;i<m;i+=2){L+=Math.hypot(c.p[i]-c.p[i-2],c.p[i+1]-c.p[i-1]);const f=Math.min(n-1,L/st),q=Math.min(n-2,Math.floor(f)),t=f-q;out.push(r1(qx[q]+(qx[q+1]-qx[q])*t),r1(qy[q]+(qy[q+1]-qy[q])*t))}out[m-2]=c.p[m-2];out[m-1]=c.p[m-1];o.p=out;
    if(!matchMedia('(prefers-reduced-motion:reduce)').matches){o.from=c.p;o.t=performance.now()}return o}
  o.p=qx.flatMap((v,i)=>[r1(v),r1(qy[i])]);
  if(c.r){const e=Math.min(9,n/5);o.r=blur(k,3).map((v,i)=>Math.round(100*v*Math.min(1,.7+.3*i/e,.5+.5*(n-1-i)/e))/100);if(!matchMedia('(prefers-reduced-motion:reduce)').matches){o.from=x.flatMap((v,i)=>[v,y[i]]);o.t=performance.now()}}
  return o}
/* a line of writing that climbs or falls: find the baseline from the letter bottoms and level it */
function tilt(ss){const pts=[];ss.forEach(s=>{const p=s.p;for(let i=0;i<p.length;i+=2)pts.push([p[i],p[i+1]])});const[a,b,c,d]=box(pts.flat()),w=c-a;if(w<120)return 0;
  const lo=[];ss.forEach(s=>{const p=s.p,need=Math.min(d-b,w*.3)*.16;let up=1e9,best=-1e9,bi=0,rose=false;
    for(let i=0;i<p.length;i+=2){const y=p[i+1];if(y>best){best=y;bi=i;if(y-up>need)rose=true}if(best-y>need){if(rose||bi===0&&best-y>need)lo.push([p[bi],best]);best=y;up=y;rose=false}up=Math.min(up,y);}
    if(rose)lo.push([p[bi],best])});
  if(lo.length<4)return 0;const sl=[];for(let i=0;i<lo.length;i++)for(let j=0;j<i;j++){const e=lo[i][0]-lo[j][0];if(Math.abs(e)>w*.2)sl.push((lo[i][1]-lo[j][1])/e)}
  if(sl.length<4)return 0;const med=v=>v.sort((p,q)=>p-q)[v.length>>1],m=med(sl);if(Math.abs(m)<.012||Math.abs(m)>.3)return 0;
  const rs=lo.map(q=>q[1]-m*q[0]),r0=med([...rs]),bad=med(rs.map(v=>Math.abs(v-r0)));const ys=pts.map(q=>q[1]-m*q[0]).sort((p,q)=>p-q),h=ys[ys.length-1]-ys[0];return w>h*1.8&&bad<h*.13?m:0}
function box(p){let a=1e9,b=1e9,c=-1e9,d=-1e9;for(let i=0;i<p.length;i+=2){a=Math.min(a,p[i]);c=Math.max(c,p[i]);b=Math.min(b,p[i+1]);d=Math.max(d,p[i+1])}return[a,b,c,d]}
/* ---------- fitting writing to the lines ---------- */
const ruled=()=>B.pdf||!+S.line?0:B.bg==='lined'?RULE:B.bg==='grid'?70:0, line1=()=>B.bg==='grid'?70:TOP;
const lineAt=y=>{const L=ruled(),f=line1();return f+Math.max(0,Math.ceil((y-f)/L-.25))*L};
let flow=null,sizes=[];const mid=a=>[...a].sort((x,y)=>x-y)[a.length>>1],boxes=st=>box(st.flatMap(s=>s.p));
/* turning points: bottoms rest on the baseline, tops give the letter height */
function turns(st,h){const lo=[],hi=[],e=h*.07;for(const s of st){const p=s.p;s.q=[];let dir=0,m=1;const L=()=>{lo.push([p[m-1],p[m]]);s.q.push([m,1])},H=()=>{hi.push([p[m-1],p[m]]);s.q.push([m,0])};
  for(let i=3;i<p.length;i+=2){const y=p[i];if(dir>0&&y>p[m]||dir<0&&y<p[m])m=i;if(dir>=0&&p[m]-y>e){L();dir=-1;m=i}else if(dir<=0&&y-p[m]>e){H();dir=1;m=i}}if(dir>0)L();if(dir<0)H()}return{lo,hi}}
function rows(st){const a=st.map(s=>({s,b:box(s.p)})),H=Math.max(...a.map(o=>o.b[3]-o.b[1])),big=a.filter(o=>o.b[3]-o.b[1]>=H*.3).sort((x,y)=>x.b[1]+x.b[3]-y.b[1]-y.b[3]),out=[];
  for(const o of big){const r=out.at(-1),ov=r?Math.min(r.d,o.b[3])-Math.max(r.t,o.b[1]):-1;if(r&&ov>.25*Math.min(r.d-r.t,o.b[3]-o.b[1])){r.t=Math.min(r.t,o.b[1]);r.d=Math.max(r.d,o.b[3]);r.s.push(o.s)}else out.push({t:o.b[1],d:o.b[3],s:[o.s]})}
  for(const o of a)if(!big.includes(o)){const y=(o.b[1]+o.b[3])/2;out.reduce((m,r)=>{const g=Math.max(r.t-y,y-r.d,0);return g<m.g?{g,r}:m},{g:1e9,r:out[0]}).r.s.push(o.s)}
  return out.map(r=>st.filter(s=>r.s.includes(s)))}
/* one row: level it, find its baseline and small-letter height, even out the bottoms */
function rowFit(st){let[a,b,c,d]=boxes(st);const h=Math.max(1,d-b),w=c-a,word=w>h*1.3;st=st.map(s=>({...s,from:null}));let t=turns(st,h);
  if(+S.level&&t.lo.length>2&&word){const sl=[];t.lo.forEach((u,i)=>t.lo.slice(0,i).forEach(v=>{const x=u[0]-v[0];if(Math.abs(x)>w*.15)sl.push((u[1]-v[1])/x)}));const m=sl.length?mid(sl):0;if(m&&Math.abs(m)<.6){st=st.map(s=>({...s,p:s.p.map((v,i)=>i%2?v-(s.p[i-1]-a)*m:v)}));t=turns(st,h)}}
  const ys=t.lo.map(q=>q[1]),near=y=>ys.filter(v=>Math.abs(v-y)<h*.1).length;let base=boxes(st)[3];if(ys.length){base=ys.reduce((m,y)=>near(y)>near(m)||near(y)===near(m)&&y>m?y:m);base=mid(ys.filter(v=>Math.abs(v-base)<h*.1))}
  const asc=Math.max(1,base-boxes(st)[1]),up=t.hi.map(q=>base-q[1]).filter(v=>v>asc*.2).sort((x,y)=>x-y),xh=Math.min(asc,up.length?up[Math.floor((up.length-1)*.35)]:asc);
  if(t.lo.length>2&&word)st=st.map(s=>{const z=s.q.map(([m,low])=>{const g=(low?base:base-xh)-s.p[m];return[m,Math.abs(g)<xh*(low?.55:.4)?g*(low?.9:.6):0]});if(!z.length)return s;let k=0;
    return{...s,p:s.p.map((v,i)=>{if(i%2===0)return v;while(k<z.length-1&&z[k+1][0]<=i)k++;const a=z[k],b=z[k+1];if(i<=a[0]||!b)return v+a[1];const u=(i-a[0])/(b[0]-a[0]);return v+a[1]+(b[1]-a[1])*u*u*(3-2*u)})}});
  return{st,base,xh,asc}}
let gl=null;
function glide(it,ss){if(matchMedia('(prefers-reduced-motion:reduce)').matches||it.s.length!==ss.length||it.s.some(s=>!s.r&&!s.f))return;const a=it.s.map(s=>s.p),src=boxes(ss);
  const f=it.s.map(s=>{const m=ss.find(q=>q.p.length===s.p.length&&q.c===s.c&&!q.used);if(m)m.used=1;return m&&m.p.map((v,i)=>v-(i%2?it.y:it.x))});ss.forEach(q=>delete q.used);if(f.some(v=>!v))return;gl={it,f,t:performance.now(),id:it.id};drawInk(it.p);soon()}
function drawGlide(c,P){const m=(performance.now()-gl.t)/260,it=gl.it;if(m>=1||!B.items.includes(it)){const p=it.p;gl=null;drawInk(p);return}const e=m<.5?4*m**3:1-(2-2*m)**3/2;c.save();c.translate(it.x,it.y);c.fillStyle=P[it.s[0].c]||P.black;it.s.forEach((s,j)=>{c.fillStyle=P[s.c]||P.black;{const p=s.p.map((v,i)=>gl.f[j][i]+(v-gl.f[j][i])*e);c.fill(s.f?freePath({...s,p},true):inkPath(s,p))}});c.restore();soon()}
/* sets one piece of writing down where the last one ended; returns the strokes and their page */
function fitLines(st){const L=ruled(),q=rowFit(st),[a,,c,d]=boxes(q.st);let pg=reg.p;const down=n=>{if(!B.pdf&&n>B.pages[pg]-8){pg++;if(pg>=B.pages.length)addPage();return L?line1():70}return n};
  up1=q.base-q.st[0].p[1];const tb=boxes(q.st)[1],LH=d-tb;baseF=clamp((d-reg.y)/reg.h,.3,1);
  one=+S.lm&&(c-a<LH*1.5||c-a<reg.w*.4&&LH<reg.h*.12);if(one){/* a single letter: tall ones reach up, the others stay small, so big and small come out even */
    const V=L||130,k=LH<reg.h*.12?Math.min(1,V*.5/Math.max(1,c-a)):(LH>1.6*(c-a)?.86:.46)*V/LH;let{x,y,x0}=flow||{x:a,y:L?lineAt(d):d,x0:a};const w=(c-a)*k;if(x+w>W-15&&x>x0+5){x=x0;y=down(y+(L||V*1.15))}
    flow={...(L?{}:{free:1,h:V*.46}),x:x+w,y,x0};return{pg,st:st.map(s=>({...s,from:null,w:s.c==='yellow'?r1(s.w*k*1.4):+S.thick,p:s.p.map((v,i)=>r1(i%2?y-(d-v)*k:x+(v-a)*k))}))}}
  if(!L){if(!flow){flow={free:1,x:c,y:q.base,x0:a,h:q.xh};return{st:q.st,pg}}
    let x=flow.x,y=flow.y;if(x+c-a>W-15&&x>flow.x0+5){x=flow.x0;y=down(y+Math.max(60,flow.h*3))}flow={...flow,x:x+c-a,y};return{pg,st:q.st.map(s=>({...s,p:s.p.map((v,i)=>r1(i%2?v+y-q.base:v+x-a))}))}}
  const g=reg.w/Math.min(+S.size,W);let k=clamp(L*.44/q.xh,.12,2);sizes.push(k*g);if(sizes.length>5)sizes.shift();k=clamp(mid(sizes)/g,k*.75,k*1.3);S.fit={...S.fit,[fitKey()]:Math.round(clamp(mid(sizes),.3,1.5)*1000)/1000};saveS();
  /* small letters set the size; tall and hanging parts are shortened to fit between the lines */
  const X=q.xh*k,up=Math.min(1,(L*.95-X)/Math.max(1,q.asc*k-X)),dn=Math.min(1,L*.38/Math.max(1,(d-q.base)*k)),Y=v=>{const h=(q.base-v)*k;return h>X?X+(h-X)*up:h<0?h*dn:h};
  let{x,y,x0}=flow||{x:a,y:lineAt(q.base),x0:a};const w=(c-a)*k;if(x+w>W-15){if(x>x0+5){x=x0;y=down(y+L)}x=Math.max(10,Math.min(x,W-15-w))}
  flow={x:x+w,y,x0};return{pg,st:q.st.map(s=>({...s,w:s.c==='yellow'?r1(s.w*k*1.4):+S.thick,p:s.p.map((v,i)=>r1(i%2?y-Y(v):x+(v-a)*k))}))}}
function follow(){if(!reg||!flow||flow.free)return;reg.x=clamp(flow.x-reg.w*.04,0,W-reg.w);reg.y=clamp(flow.y-reg.h*.68,0,B.pages[reg.p]-reg.h)}
function baseOff(fs){const c=document.createElement('canvas').getContext('2d');c.font=fs+'px "Patrick Hand","Comic Sans MS",cursive';c.textBaseline='alphabetic';const a=c.measureText('x').fontBoundingBoxAscent;c.textBaseline='top';return a-c.measureText('x').fontBoundingBoxAscent+fs*.1}
/* ---------- shapes ---------- */
function ring(V,p){let e=0;const n=V.length;for(const q of p){let m=1e9;for(let i=0;i<n;i++){const j=(i+1)%n;m=Math.min(m,seg(q[0],q[1],V[i][0],V[i][1],V[j][0],V[j][1]))}e+=m}return e/p.length}
/* straight line through points: centre and direction */
function fitL(q){let x=0,y=0,a=0,b=0,c=0;q.forEach(v=>{x+=v[0];y+=v[1]});x/=q.length;y/=q.length;q.forEach(v=>{const i=v[0]-x,j=v[1]-y;a+=i*i;b+=i*j;c+=j*j});const t=.5*Math.atan2(2*b,a-c);return[x,y,Math.cos(t),Math.sin(t)]}
function meet(A,C){const d=A[2]*C[3]-A[3]*C[2];if(Math.abs(d)<.2)return null;const t=((C[0]-A[0])*C[3]-(C[1]-A[1])*C[2])/d;return[A[0]+t*A[2],A[1]+t*A[3]]}
/* best polygon with k corners: drop the flattest corner until k are left, then fit each side */
function poly(p,k){const n=p.length;let id=[...Array(n).keys()];
  while(id.length>k){let m=1e9,w=0;for(let i=0;i<id.length;i++){const a=p[id[(i+id.length-1)%id.length]],b=p[id[i]],c=p[id[(i+1)%id.length]],s=Math.abs((b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0]));if(s<m){m=s;w=i}}id.splice(w,1)}
  const raw=id.map(i=>p[i]),L=id.map((a,i)=>{const b=id[(i+1)%k],m=(b-a+n)%n,q=[];for(let j=Math.floor(m*.18);j<=Math.ceil(m*.82);j++)q.push(p[(a+j)%n]);return q.length>1?fitL(q):null});
  const V=raw.map((v,i)=>{const A=L[(i+k-1)%k],C=L[i],m=A&&C&&meet(A,C);return m&&Math.hypot(m[0]-v[0],m[1]-v[1])<.2*Math.hypot(raw[0][0]-raw[k>>1][0],raw[0][1]-raw[k>>1][1])?m:v});
  return ring(V,p)<ring(raw,p)?V:raw}
const flat=V=>V.flatMap(v=>[v[0],v[1]]);
function clean(P,min){const[a0,b0,c0,d0]=box(P),D=Math.hypot(c0-a0,d0-b0);if(D<min||P.length<6)return null;
  let[x,y]=resample(P,null,D/60);x=blur(x,1);y=blur(y,1);let p=x.map((v,i)=>[v,y[i]]),n=p.length;const ds=(u,v)=>Math.hypot(u[0]-v[0],u[1]-v[1]);
  /* where the two ends come together, minus any overshoot */
  let g=1e9,I=0,J=n-1;const z=Math.floor(n*.16);for(let i=0;i<=z;i++)for(let j=n-1;j>=n-1-z;j--){const e=ds(p[i],p[j])+D*.004*(i+n-1-j);if(e<g){g=e;I=i;J=j}}
  if(ds(p[I],p[J])<D*.24&&n*D/60>D*1.75){let q=p.slice(I,J+1);const[a,b,c,d]=box(q.flat()),w=c-a,h=d-b,cx=(a+c)/2,cy=(b+d)/2;if(Math.min(w,h)<D*.1)return null;
    const W=Math.max(3,Math.round(q.length/14));let turn=0;for(let i=0;i<q.length;i++){const m=q.length,u=q[i],v=q[(i+W)%m],k=q[(i+2*W)%m];turn+=Math.atan2((v[0]-u[0])*(k[1]-v[1])-(v[1]-u[1])*(k[0]-v[0]),(v[0]-u[0])*(k[0]-v[0])+(v[1]-u[1])*(k[1]-v[1]))}turn=Math.abs(turn)/W/6.283;
    if(turn>1.6&&turn<2.4){const V=poly(q,5);if(ring(V,q)>D*.035)return null;const R=V.reduce((s,v)=>s+Math.hypot(v[0]-cx,v[1]-cy),0)/5,o=[];const mx=V.reduce((s,v)=>s+v[0],0)/5,my=V.reduce((s,v)=>s+v[1],0)/5;for(let i=0;i<10;i++){const r=i%2?R*.382:R,t=-Math.PI/2+i*Math.PI/5;o.push(mx+r*Math.cos(t),my+r*Math.sin(t))}return{kind:'poly',name:'star',a:o}}
    if(turn<.7||turn>1.45)return null;
    const el=q.reduce((s,v)=>s+Math.abs(Math.hypot((v[0]-cx)/(w/2),(v[1]-cy)/(h/2))-1),0)/q.length*Math.min(w,h)/2/D;
    const E={},V={};for(const k of[3,4,5,6]){V[k]=poly(q,k);E[k]=ring(V[k],q)/D}
    let k=0;if(E[3]<.03&&E[3]<el*.75&&E[3]<E[4]*2.2)k=3;else if(E[4]<.032&&E[4]<el*.85)k=4;
    if(!k&&E[5]<.013&&E[5]<el*.45)k=5;else if(!k&&E[6]<.012&&E[6]<el*.4)k=6;
    if(!k){if(el>.075)return null;if(Math.abs(w-h)<Math.max(w,h)*.18){const r=(w+h)/4;return{kind:'ellipse',name:'circle',a:[cx-r,cy-r,cx+r,cy+r]}}return{kind:'ellipse',name:'ellipse',a:[a,b,c,d]}}
    const T=V[k];
    if(k===3){for(let i=0;i<3;i++){const u=T[i],v=T[(i+1)%3];if(Math.abs(v[1]-u[1])<Math.abs(v[0]-u[0])*.16){const m=(u[1]+v[1])/2;T[i]=[u[0],m];T[(i+1)%3]=[v[0],m];const t=T[(i+2)%3],mid=(u[0]+v[0])/2,wd=Math.abs(u[0]-v[0]);if(Math.abs(t[0]-mid)<wd*.1)t[0]=mid;else for(const e of[u,v])if(Math.abs(t[0]-e[0])<wd*.1)t[0]=e[0];break}}return{kind:'tri',name:'triangle',a:flat(T)}}
    if(k===4){const ed=T.map((v,i)=>{const u=T[(i+1)%4];return[u[0]-v[0],u[1]-v[1]]}),ln=ed.map(e=>Math.hypot(...e)),an=ed.map((e,i)=>{const f=ed[(i+1)%4];return Math.abs(e[0]*f[0]+e[1]*f[1])/(ln[i]*ln[(i+1)%4]||1)});
      const mx=T.reduce((s,v)=>s+v[0],0)/4,my=T.reduce((s,v)=>s+v[1],0)/4,ax=T.reduce((s,v)=>Math.min(s,Math.abs(v[0]-mx)/w+Math.abs(v[1]-my)/h),9),dia=T.every(v=>Math.min(Math.abs(v[0]-mx)/w,Math.abs(v[1]-my)/h)<.13)&&ax>.3;
      if(dia)return{kind:'poly',name:'diamond',a:[cx,b,c,cy,cx,d,a,cy]};
      if(Math.max(...an)<.36){let W2=(ln[0]+ln[2])/2,H2=(ln[1]+ln[3])/2;if(Math.abs(W2-H2)<Math.max(W2,H2)*.14)W2=H2=(W2+H2)/2;let t=Math.atan2(ed[0][1]-ed[2][1],ed[0][0]-ed[2][0]);const q4=Math.round(t/(Math.PI/2));
        if(Math.abs(t-q4*Math.PI/2)<.24){if(q4%2)[W2,H2]=[H2,W2];return{kind:'rect',name:W2===H2?'square':'rect',a:[mx-W2/2,my-H2/2,mx+W2/2,my+H2/2]}}
        const ux=Math.cos(t)*W2/2,uy=Math.sin(t)*W2/2,vx=-Math.sin(t)*H2/2,vy=Math.cos(t)*H2/2;return{kind:'poly',name:'rect turned',a:[mx-ux-vx,my-uy-vy,mx+ux-vx,my+uy-vy,mx+ux+vx,my+uy+vy,mx-ux+vx,my-uy+vy]}}
      return{kind:'poly',name:'quad',a:flat(T)}}
    return{kind:'poly',name:k+' sides',a:flat(T)}}
  /* open: a line, or a line that turns back at its tip */
  let far=0,fi=0;p.forEach(v=>far=Math.max(far,ds(v,p[0])));fi=p.findIndex(v=>ds(v,p[0])>=far*.93);while(fi<n-1&&ds(p[fi+1],p[0])>ds(p[fi],p[0]))fi++;far=ds(p[fi],p[0]);const s=D/60,l1=fi*s,l2=(n-1-fi)*s;if(far<l1*.86)return null;
  let off=0;for(let i=0;i<fi;i++)off=Math.max(off,Math.abs((p[i][0]-p[0][0])*(p[fi][1]-p[0][1])-(p[i][1]-p[0][1])*(p[fi][0]-p[0][0]))/far);if(off>far*.12)return null;
  const e=[...p[fi]],o=[...p[0]],t=Math.atan2(e[1]-o[1],e[0]-o[0]),q=Math.round(t/(Math.PI/2))*Math.PI/2;if(Math.abs(t-q)<.11){if(Math.abs(Math.cos(q))>.5)e[1]=o[1]=(e[1]+o[1])/2;else e[0]=o[0]=(e[0]+o[0])/2}
  if(l2>far*1.6)return null;const back=p.slice(fi).some(v=>ds(v,p[fi])>far*.55);if(back)return null;const ar=l2>far*.09;return{kind:ar?'arrow':'line',name:ar?'arrow':'line',a:[...o,...e]}}
function shapeItem(f,c){const[x,y,X,Y]=box(f.a),o={id:uid(),p:c.pg,k:1,x:r1(x),y:r1(y),bw:r1(Math.max(X-x,1)),bh:r1(Math.max(Y-y,1)),t:'shape',kind:f.kind,c:c.c==='yellow'?'black':c.c,w:+S.thick};
  if(!/rect|ellipse/.test(f.kind))o.a=f.a.map((v,i)=>r1(v-(i%2?y:x)));return o}
function inkItem(ss,pg){const[a,b,c,d]=box(ss.flatMap(s=>s.p)),m=5;return{id:uid(),p:pg,t:'ink',k:1,x:r1(a-m),y:r1(b-m),bw:r1(c-a+2*m),bh:r1(d-b+2*m),s:ss.map(s=>({c:s.c,w:s.w,...(s.r?{r:s.r}:{}),...(s.f?{f:s.f}:{}),p:s.p.map((v,i)=>r1(v-(i%2?b-m:a-m)))}))}}
function keep(){if(cur)end();if(!G.length||!reg)return;const ss=G.filter(g=>!g.it),sh=G.filter(g=>g.it).map(g=>g.it),old=B.items;if(!sh.length&&ss.every(tiny)){G=[];return}if(ss.length)inkBox=boxes(ss);
  const mine=g=>g.it?g.raw?[g.raw]:g.parts?g.parts.flatMap(mine):[]:[g],raw=G.some(g=>g.raw||g.parts)?G.flatMap(mine):[];G=[];if(raw.length)commit([...old,inkItem(raw,reg.p)]);
  if(sh.length||!ss.length||ss.every(s=>s.c==='yellow')){commit([...old,...sh,...(ss.length?[inkItem(ss,reg.p)]:[])]);return}
  if(+S.line){const f=fitLines(ss),it=inkItem(f.st,f.pg);commit([...old,it]);if(f.pg===reg.p)glide(it,ss);reg.p=f.pg;return}
  const m=+S.level?tilt(ss):0,[a,,c]=boxes(ss),mx=(a+c)/2;commit([...old,inkItem(m?ss.map(s=>({...s,p:s.p.map((v,i)=>i%2?r1(v-m*(s.p[i-1]-mx)):v)})):ss,reg.p)])}
let last=null,inkBox=null;function done(){note('done',0);clearTimeout(rt2);keep();prov=null;chunks=[];lastTap=dn=null;last=reg&&spot?{reg:{...reg},flow:flow&&{...flow},spot:{...spot},id:B.id,bg:B.bg}:null;reg=flow=spot=null;fresh=false;tapOn=false;free();drawLive();hint()}
function step(dx,dy){if(!reg)return;rest(5);const L=ruled(),ink=boxes(G.filter(g=>!g.it).length?G.filter(g=>!g.it):[{p:inkBox?[...inkBox]:[pen.x,pen.y]}]);
  if(L&&flow){keep();if(dx)flow.x=clamp(flow.x+(dx>0?RULE*.3:-RULE*2),10,W-60);else{flow={x:flow.x0,y:Math.max(line1(),flow.y+dy*L),x0:flow.x0};if(flow.y>B.pages[reg.p]-10){const p=reg.p+1;if(p>=B.pages.length)addPage();reg={...reg,p};flow.y=line1()}}
    follow();const e=els[reg.p].el.getBoundingClientRect(),t=e.top+reg.y*Z,b=t+reg.h*Z;if(b>innerHeight)main.scrollTop+=b-innerHeight+10;else if(t<0)main.scrollTop+=t-10;pen.x=reg.x+reg.w*.05;pen.y=reg.y+reg.h*.5;spot={x:flow.x,y:flow.y,x0:flow.x0};fresh=padOK;drawLive();return}
  const r=reg;keep();flow=null;let p=r.p,x=clamp(r.x+dx*r.w*.92,0,W-r.w),y=r.y+dy*r.h*.8;
  if(y+r.h>B.pages[p]+1){if(r.y+r.h<B.pages[p]-20)y=B.pages[p]-r.h;else{if(p===B.pages.length-1){if(B.pdf){y=B.pages[p]-r.h;return go()}addPage()}p++;y=0}}else if(y<0)y=0;go();
  function go(){reg={...r,p,x,y};pen.x=x+r.w*.05;pen.y=y+r.h*.5;
    if(padOK&&spot){spot=p!==r.p?{x:spot.x0,y:Math.min(B.pages[p]-40,60),x0:spot.x0}:dx>0?{...spot,x:Math.min(ink[2]+34,W-60)}:dx<0?{...spot,x:Math.max(10,ink[0]-90)}:{x:spot.x0,x0:spot.x0,y:clamp(dy>0?Math.max(ink[3]+25+(ink[3]-ink[1])*.6,spot.y+60):spot.y-90,30,B.pages[p]-30)};reg.x=clamp(spot.x-r.w*.04,0,W-r.w);reg.y=clamp(spot.y-r.h*.4,0,B.pages[p]-r.h);y=reg.y;fresh=true}
    const e=els[p].el.getBoundingClientRect(),t=e.top+y*Z,b=t+r.h*Z;if(b>innerHeight)main.scrollTop+=b-innerHeight+10;else if(t<0)main.scrollTop+=t-10;drawLive()}}
document.addEventListener('pointerlockchange',()=>{locked=document.pointerLockElement===main;lockT=performance.now();document.body.classList.toggle('lock',locked);if(!locked&&reg&&(leaving||performance.now()-startT<600)){leaving=false;tries=0;try{main.requestPointerLock()?.catch?.(()=>nolock())}catch{nolock()}return}leaving=false;if(!locked&&reg)done();else hint()});
/* without the helper app the page only sees mouse movement */
document.addEventListener('pointermove',e=>{if(!locked||!reg||padOK)return;const g=+S.speed/Z*.8;pen.x=clamp(pen.x+e.movementX*g,reg.x,reg.x+reg.w);pen.y=clamp(pen.y+e.movementY*g,reg.y,reg.y+reg.h);if(cur&&surf==='pad')extend(pen.x,pen.y);else soon()});
/* with it, every touch arrives as [fingers, x, y], x and y from 0 to 1 */
let spot=null,fresh=false,ctrl=false,pend=null,lastXY=[0,0],lift=null,rt2;
/* no finger for a moment: keep the writing and give the mouse back */
function rest(t){clearTimeout(rt2);if(+S.back&&padOK)rt2=setTimeout(()=>{if(!reg)return;if(touch||ctrl||cur)return rest(+S.back);done()},t*1000)}
const inks=()=>S.land==='aim'?ctrl:!ctrl;
function anchor(x,y){if(!fresh||!spot)return;fresh=false;reg.x=spot.x-x*reg.w;reg.y=(flow&&!flow.free?flow.y-offY():spot.y)-y*reg.h;maxR=x}
let quiet=0,dn=null,lastTap=null,stopT=-1e9,endT=0;
const log=[];const note=(k,v)=>{const t=Math.round(performance.now());log.push([t,k,v]);while(log.length&&(t-log[0][0]>120000||log.length>20000))log.shift()};
function onTouch([n,x,y]){note('t',[n,x,y]);touch=n;if(n)lastXY=[x,y];if(!reg)return;
  if(n)clearTimeout(rt2);else rest(G.length||cur?+S.back:8);
  /* what is left of the double tap itself is not writing */
  if(performance.now()<quiet){armed=!n;pend=n===1?pend||[x,y]:null;return}
  if(!armed){if(!n){armed=true;pend=null;return}
    /* second tap held down: write with this same touch as soon as it moves */
    if(!pend||n>1||Math.hypot(x-pend[0],y-pend[1])<.015)return;armed=true;if(reg.rul)fresh=false;else anchor(...pend);if(inks()){pen.x=reg.x+pend[0]*reg.w;pen.y=reg.y+pend[1]*reg.h;begin('pad')}pend=null}
  if(n>=2){if(!two){two={t:performance.now(),x,y,ok:!cur||performance.now()-cur.t0<180};if(cur&&surf==='pad'){if(two.ok){cancel();if(!G.length)fresh=true}else end()}}else{if(Math.hypot(x-two.x,y-two.y)>.07&&!two.er){two.ok=false;two.er={}}if(two.er){pen.x=reg.x+x*reg.w;pen.y=reg.y+y*reg.h;const q={p:reg.p,x:pen.x,y:pen.y};G=G.filter(g=>g.it?wipeItem(g.it,q,rub())===g.it:wipeItem({t:'ink',x:0,y:0,k:1,s:[g]},q,rub()));erase(q,two.er,rub());soon()}}return}
  if(two){if(!n){const t=two;two=null;if(t.er)drawLive();else if(t.ok&&performance.now()-t.t<350)done()}return}
  if(!n){const now=performance.now(),tap=dn&&now-dn.t<230&&Math.hypot(lastXY[0]-dn.x,lastXY[1]-dn.y)<.025?dn:null;dn=null;endT=now;end();if(!reg)return;
    /* double-tap again: finished, the mouse is back, and the two taps are not dots */
    if(tap&&lastTap&&tap.t-lastTap.t<380&&Math.hypot(tap.x-lastTap.x,tap.y-lastTap.y)<.04){for(let i=0;i<2;i++)if(G.length&&tiny(G.at(-1)))G.pop();stopT=now;done();return}lastTap=tap;soon();return}
  dn??={t:performance.now(),x,y};
  if(!cur&&reg.rul)fresh=false;else if(!cur){if(fresh)anchor(x,y);else if(+S.go&&tool==='write'&&inks()&&!prov&&maxR>.3&&G.some(g=>!g.it&&!tiny(g))){const b=boxes(G.filter(g=>!g.it)),px=reg.x+x*reg.w;if(x<maxR-.28||+S.lm&&px<b[0]+(b[2]-b[0])*.55&&b[2]-b[0]>reg.w*.06){const d=performance.now()-endT;prov=split(x,y,d);prov.dt=d}}}
  if(reg.rul){if(!cur){if(!inks())return;begin('pad');return}slide(x,y);return}
  if(inks())maxR=Math.max(maxR,x);pen.x=reg.x+x*reg.w;pen.y=reg.y+y*reg.h;const H=B.pages[reg.p],ox=pen.x>W-14?W-14-pen.x:pen.x<8?8-pen.x:0,oy=pen.y>H-8?H-8-pen.y:pen.y<8?8-pen.y:0;if(ox||oy){if(inks())pan(ox,oy);pen.x+=ox;pen.y+=oy}
  if(!inks()){if(cur&&surf==='pad')end();soon();return}
  if(!cur)begin('pad');else if(surf==='pad')extend(pen.x,pen.y)}
/* Ctrl switches between the dot and the pen while the finger stays down */
for(const t of['keydown','keyup'])addEventListener(t,e=>{if(e.key!=='Control'||e.repeat)return;ctrl=t==='keydown';if(!padOK||!reg||!locked||two)return;if(inks()){if(touch===1&&armed&&!cur)begin('pad')}else if(cur&&surf==='pad')end();soon()});
addEventListener('blur',()=>ctrl=false);
if(LOCAL){const es=new EventSource('/touch');es.onmessage=e=>onTouch(JSON.parse(e.data));
  es.addEventListener('info',e=>{const d=JSON.parse(e.data);padOK=d.ok;if(d.aspect)aspect=clamp(d.aspect,1,3);document.querySelectorAll('.nopad').forEach(l=>l.hidden=padOK);if(d.error)toast(d.error,'OK',()=>{});hint()});
  es.onerror=()=>{if(padOK){padOK=false;if(reg)done();toast('The touchpad program was closed. Start it again to write.')}}}
const typing=()=>/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName)||document.querySelector('dialog[open]');
addEventListener('keydown',e=>{
  if(typing())return;const k=e.key,mod=e.ctrlKey||e.metaKey;
  if(k===S.key&&(!padOK||!reg&&/pen|high|write/.test(tool))){if(e.repeat)return;const w=locked&&reg?'pad':hover&&/pen|high|shape|write/.test(tool)?'board':'';
    if(S.mode==='tap'){if(cur){end();tapOn=false}else if(w){tapOn=true;begin(w)}}else if(w&&!cur){begin(w);keyed=true}return}
  /* Ctrl is still down after a stroke and Z follows: finish it first, then undo it */
  if(cur?.f){if(cur.p.length<8)cancel();else{tapOn=false;end()}}
  if(cur&&!padOK&&cur.p.length<8)cancel();
  if(mod&&/^z$/i.test(k)){e.preventDefault();if(e.shiftKey)redoIt();else if(G.length||reg&&chunks.length)unG();else undo();return}
  if(mod&&/^y$/i.test(k)){e.preventDefault();redoIt();return}
  if(reg){const d={ArrowRight:[1,0],ArrowLeft:[-1,0],ArrowDown:[0,1],ArrowUp:[0,-1]}[k];if(d){e.preventDefault();step(...d);return}
    if(k==='Enter'){e.preventDefault();done();return}if(k==='Backspace'){e.preventDefault();unG();return}}
  /* the arrows still lead on to the next word or line after the mouse came back */
  if(/^Arrow(Right|Down|Left|Up)$/.test(k)&&!reg&&last&&onPad()&&last.id===B.id&&last.bg===B.bg&&last.reg.p<B.pages.length){e.preventDefault();const d={ArrowRight:[1,0],ArrowLeft:[-1,0],ArrowDown:[0,1],ArrowUp:[0,-1]}[k];({reg,flow,spot}=last);last=null;tries=0;startT=performance.now();armed=!touch;pend=lift=two=null;ctrl=false;step(...d);rest(5);try{main.requestPointerLock()?.catch?.(()=>nolock())}catch{nolock()}hint();return}
  if((k==='Backspace'||k==='Delete')&&sel){e.preventDefault();commit(B.items.filter(i=>i.id!==sel));return}
  if(k==='Escape'){if(cur)cancel();if(reg){done();return}sel=null;menu(false);drawLive();ui();return}
  if(mod||e.altKey)return;const n='12345'.indexOf(k);if(n>=0)return color(PENS[n][0]);const t=TOOLS.find(t=>t[2].toLowerCase()===k.toLowerCase());if(t)setTool(t[0]);else if(k.toLowerCase()==='r')toggleKit('r');else if(k.toLowerCase()==='o')toggleKit('c');else if(k.toLowerCase()==='m')menu(!document.body.classList.contains('menu'))});
addEventListener('keyup',e=>{if(e.key===S.key&&S.mode==='hold'&&cur&&(!padOK||keyed))end()});
addEventListener('blur',()=>{if(cur)end();tapOn=false});addEventListener('wheel',e=>{if(locked||e.ctrlKey&&/pen|high|write/.test(tool))e.preventDefault();if(cur&&cur.p.length<8)cancel()},{passive:false});

/* ---------- board pointer ---------- */
const at=e=>{const g=e.target.closest?.('.page')||(drag&&els[drag.p]?.el);if(!g)return null;const r=g.getBoundingClientRect(),p=+g.dataset.p;return{p,x:clamp((e.clientX-r.left)/Z,0,W),y:clamp((e.clientY-r.top)/Z,0,B.pages[p])}};
const hit=q=>[...B.items].reverse().find(i=>i.p===q.p&&q.x>i.x-8&&q.x<i.x+i.bw*i.k+8&&q.y>i.y-8&&q.y<i.y+i.bh*i.k+8);
function seg(px,py,a,b,c,d){const l=(c-a)**2+(d-b)**2,t=l?clamp(((px-a)*(c-a)+(py-b)*(d-b))/l,0,1):0;return Math.hypot(px-a-t*(c-a),py-b-t*(d-b))}
/* what is left of an item after rubbing at q: the item itself, a smaller one, or null */
function wipeItem(i,q,r){const x=(q.x-i.x)/i.k,y=(q.y-i.y)/i.k,R=r/i.k;
  if(i.t==='ink'){const s=i.s.filter(s=>{const p=s.p;if(p.length<4)return Math.hypot(x-p[0],y-p[1])>R+s.w;for(let j=2;j<p.length;j+=2)if(seg(x,y,p[j-2],p[j-1],p[j],p[j+1])<R+s.w/2)return false;return true});return s.length===i.s.length?i:s.length?{...i,s}:null}
  if(i.t==='table')return i;/* delete a table with Move and Delete, so rubbing inside it is safe */
  if(!(x>-R&&y>-R&&x<i.bw+R&&y<i.bh+R))return i;const T=R+4;
  if(i.t==='shape'){let a=i.a;if(i.kind==='arc')return Math.abs(Math.hypot(x-a[0],y-a[1])-a[2])<T?null:i;if(i.kind==='ellipse')return Math.abs(Math.hypot((x-i.bw/2)/(i.bw/2),(y-i.bh/2)/(i.bh/2))-1)*Math.min(i.bw,i.bh)/2<T?null:i;
    if(i.kind==='rect')a=[0,0,i.bw,0,i.bw,i.bh,0,i.bh];const n=a.length;for(let j=0;j<n;j+=2)if(seg(x,y,a[j],a[j+1],a[(j+2)%n],a[(j+3)%n])<T)return null;return i}
  return null}
function erase(q,st=drag,r=9){let ch=false;const n=B.items.flatMap(i=>{if(i.p!==q.p)return[i];const k=wipeItem(i,q,r);if(k===i)return[i];ch=true;return k?[k]:[]});
  if(ch){if(!st.did){st.did=true;commit(n)}else setItems(n)}}
$('pages').addEventListener('pointerdown',e=>{if(e.button||e.target.id==='edit')return;if($('edit'))return closeText();const q=at(e);if(!q)return;hover=q;document.activeElement?.blur();menu(false);
  if(locked)return;if(onPad()){if(e.pointerType==='mouse'){if(edge(q,34)&&!cur&&!e.target.dataset?.k){hold1(els[q.p].el,e);begin('board')}else if(tool==='write'&&!reg&&!cur&&!e.target.dataset?.k){hold1(els[q.p].el,e);begin('board');if(cur)cur.m=1}return}begin2(e,q);return}
  e.preventDefault();hold1(els[q.p].el,e);
  if(/pen|high|shape/.test(tool)){if(!cur)begin('board')}
  else if(tool==='erase'){drag={t:'erase',p:q.p};erase(q)}
  else if(tool==='cover')drag={t:'cover',p:q.p,x:q.x,y:q.y,x2:q.x,y2:q.y};
  else if(tool==='select'){const s=B.items.find(i=>i.id===sel),z=s&&s.p===q.p&&(isLine(s)?[1,0].map(e=>Math.hypot(q.x-ends(s)[e][0],q.y-ends(s)[e][1])<18&&'end'+e).find(Boolean):Math.abs(q.x-(s.x+s.bw*s.k+6))<18&&Math.abs(q.y-(s.y+s.bh*s.k+6))<18&&'size'),i=z?s:hit(q);sel=i?.id||null;if(i)drag={t:z||'move',p:q.p,x:q.x,y:q.y,o:i,base:B.items};drawLive();ui()}});
/* a pen or finger on a touch screen writes directly */
function begin2(e,q){hold1(els[q.p].el,e);if(!cur)begin('board')}
function aim(q){if(locked)return;if(cur)cancel();tidy();tries=0;startT=performance.now();quiet=startT+70;lockT=performance.now();lift=inkBox=prov=lastTap=dn=null;chunks=[];maxR=0;const rl=edge(q,60);reg=region(q);reg.rul=rl;flow=rl?null:ruled()?{x:q.x,y:lineAt(q.y),x0:q.x}:null;follow();pen.x=q.x;pen.y=q.y;spot={x:q.x,y:q.y,x0:q.x};if(rl){const z=onEdge(rl,q.x,q.y);spot.x=z[0];spot.y=z[1]}fresh=padOK;ctrl=false;armed=!touch;pend=touch===1&&padOK?[...lastXY]:null;rest(5);two=null;try{const r=main.requestPointerLock();r?.catch?.(()=>nolock())}catch{nolock()}note('aim',[r1(q.x),r1(q.y),{...reg}]);drawLive();hint()}
const onPad=()=>tool==='write'||tool==='shape'&&padOK;
let tries=0;const hold1=(el,e)=>{try{el.setPointerCapture(e.pointerId)}catch{/* the mouse is only just back */}};
const nolock=()=>{if(!reg||locked)return;if(tries++<4){clearTimeout(nolock.t);nolock.t=setTimeout(()=>{if(reg&&!locked)try{main.requestPointerLock()?.catch?.(()=>{})}catch{}},90);return}if(cur||G.length)return;reg=null;drawLive();toast('Double-tap once more to start writing.')};
document.addEventListener('pointerlockerror',nolock);
$('pages').addEventListener('mousedown',e=>{if(e.button||e.detail!==2||!onPad()||locked||$('edit')||performance.now()-stopT<500)return;const q=at(e);if(q&&!edge(q,34)){e.preventDefault();aim(q)}});
/* beside the ruler a drag already draws, so there the double-tap counts once it is complete */
$('pages').addEventListener('dblclick',e=>{if(!onPad()||locked||reg||$('edit')||performance.now()-stopT<500)return;const q=at(e);if(q&&edge(q,34)){if(cur)cancel();aim(q)}});
$('pages').addEventListener('click',e=>{if(tool==='text'&&!$('edit')){const q=at(e);if(q){const i=hit(q);i?.t==='table'?editCell(i,cellAt(i,q)):i?.t==='text'?editText(q,i):editText(q)}}});
$('pages').addEventListener('dblclick',e=>{const q=at(e),i=q&&hit(q);if(tool==='select'&&i?.t==='text')editText(q,i);if(tool==='select'&&i?.t==='table')editCell(i,cellAt(i,q))});
$('pages').addEventListener('pointermove',e=>{if(locked)return;const q=at(e);if(!q)return;hover=q;
  if(cur&&surf==='board'){if(q.p===cur.pg)for(const m of!cur.f&&e.getCoalescedEvents?.().length?e.getCoalescedEvents():[e]){const r=els[q.p].el.getBoundingClientRect();extend((m.clientX-r.left)/Z,(m.clientY-r.top)/Z)}return}
  if(!drag)return;if(drag.t==='erase')return erase({...q,p:drag.p});if(drag.t==='cover'){drag.x2=q.x;drag.y2=q.y;return drawLive()}
  const o=drag.o,dx=q.x-drag.x,dy=q.y-drag.y;if(!drag.did&&Math.hypot(dx,dy)*Z<4)return;drag.did=true;let f;
  if(drag.t==='move')f={x:r1(clamp(o.x+dx,-o.bw*o.k+20,W-20)),y:r1(clamp(o.y+dy,-o.bh*o.k+20,B.pages[drag.p]-20))};
  else if(drag.t.startsWith('end')){const E=ends(o),m=+drag.t[3],z=E[1-m];let n=[q.x,q.y];if(Math.abs(n[1]-z[1])<Math.abs(n[0]-z[0])*.03)n[1]=z[1];if(Math.abs(n[0]-z[0])<Math.abs(n[1]-z[1])*.03)n[0]=z[0];const a=m?[...z,...n]:[...n,...z],[l,t,r,b]=box(a);f={k:1,w:o.w*o.k,x:r1(l),y:r1(t),bw:r1(Math.max(1,r-l)),bh:r1(Math.max(1,b-t)),a:a.map((v,i)=>r1(v-(i%2?t:l)))}}
  else if(o.t==='table'){const u=Math.max(o.cw.length*40,o.bw*o.k+dx)/(o.bw*o.k),v=Math.max(o.rh.length*30,o.bh*o.k+dy)/(o.bh*o.k);const n=sizeTable({...o,k:1,cw:o.cw.map(w=>r1(w*o.k*u)),rh:o.rh.map(h=>r1(h*o.k*v))});f={k:1,cw:n.cw,rh:n.rh,bw:n.bw,bh:n.bh}}
  else if(o.t==='shape'&&o.kind!=='arc'){let w=Math.max(12,o.bw*o.k+dx),h=Math.max(12,o.bh*o.k+dy);if(e.shiftKey){const m=Math.max(w/(o.bw*o.k),h/(o.bh*o.k));w=o.bw*o.k*m;h=o.bh*o.k*m}else if(Math.abs(w-h)<Math.max(w,h)*.05)w=h=Math.max(w,h);f={k:1,w:o.w*o.k,bw:r1(w),bh:r1(h),...(o.a?{a:o.a.map((v,i)=>r1(v*(i%2?h/o.bh:w/o.bw)))}:{})}}
  else if(o.t==='cover')f={bw:Math.max(20,r1(o.bw+dx)),bh:Math.max(20,r1(o.bh+dy))};else f={k:clamp(o.k*Math.max((o.bw*o.k+dx)/(o.bw*o.k),(o.bh*o.k+dy)/(o.bh*o.k)),.15,12)};
  B.items=swap(o.id,f);drawInk(drag.p);drawLive()});
const up=()=>{if(cur&&surf==='board'&&!tapOn)end();if(!drag)return;const d=drag;drag=null;
  if(d.t==='cover'){const w=Math.abs(d.x2-d.x),h=Math.abs(d.y2-d.y);if(w>14&&h>14)commit([...B.items,{id:uid(),p:d.p,t:'cover',k:1,x:r1(Math.min(d.x,d.x2)),y:r1(Math.min(d.y,d.y2)),bw:r1(w),bh:r1(h),open:false}]);else{const i=hit({p:d.p,x:d.x,y:d.y});if(i?.t==='cover')commit(swap(i.id,{open:!i.open}))}}
  else if(d.did&&d.o){const n=B.items;B.items=d.base;commit(n)}else if(d.o?.t==='cover'&&d.t==='move')commit(swap(d.o.id,{open:!d.o.open}));drawLive()};
$('pages').addEventListener('pointerup',up);$('pages').addEventListener('pointercancel',up);$('pages').addEventListener('pointerleave',()=>{if(!drag){hover=null}});
/* text */
function editCell(it,n){const c=it.cw.length,q=n%c,r=(n-q)/c,x=it.x+it.k*it.cw.slice(0,q).reduce((a,b)=>a+b,0),y=it.y+it.k*it.rh.slice(0,r).reduce((a,b)=>a+b,0),t=document.createElement('textarea');t.id='edit';t.setAttribute('aria-label',`Row ${r+1}, column ${q+1}`);t.value=it.cells[n];t._={cell:n,id:it.id};
  Object.assign(t.style,{left:x*Z+'px',top:y*Z+'px',width:it.cw[q]*it.k*Z+4+'px',height:it.rh[r]*it.k*Z+4+'px',fontSize:it.fs*it.k*Z+'px',lineHeight:1.2,padding:`${7*it.k*Z}px ${9*it.k*Z}px`,whiteSpace:'pre-wrap',fontWeight:r?400:700,background:'#fff'});
  t.oninput=()=>{t.style.height=Math.max(t.offsetHeight,t.scrollHeight+4)+'px'};t.onkeydown=e=>{e.stopPropagation();if(e.key==='Tab'||e.key==='Enter'&&!e.shiftKey){e.preventDefault();const m=n+(e.key==='Enter'?c:e.shiftKey?-1:1);closeText();const i=B.items.find(i=>i.id===it.id);if(i&&m>=0&&m<i.cells.length)editCell(i,m)}if(e.key==='Escape'){t.onblur=null;t.remove()}};t.onblur=closeText;els[it.p].el.append(t);setTimeout(()=>t.focus(),0)}
function editText(q,it){const t=document.createElement('textarea');t.id='edit';t.setAttribute('aria-label','Text on the board');const x=it?it.x:q.x,y=it?it.y:q.y-18,fs=it?it.fs*it.k:34;t.value=it?.text||'';t._={it,p:q.p,x,y};
  Object.assign(t.style,{left:x*Z+'px',top:y*Z+'px',fontSize:fs*Z+'px'});const fit=()=>{t.style.width='60px';t.style.height='10px';t.style.width=t.scrollWidth+24+'px';t.style.height=t.scrollHeight+4+'px'};t.oninput=fit;
  t.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();closeText()}if(e.key==='Escape'){t.onblur=null;t.remove()}};t.onblur=closeText;els[q.p].el.append(t);fit();setTimeout(()=>t.focus(),0)}
function closeText(){const t=$('edit');if(!t)return;if(t._.cell!=null){const v=t.value.replace(/\s+$/,''),i=B.items.find(i=>i.id===t._.id);t.onblur=null;t.remove();if(i&&v!==i.cells[t._.cell])commit(swap(i.id,sizeTable({...i,cells:i.cells.map((x,j)=>j===t._.cell?v:x)})));return}const{it,p,x,y}=t._,v=t.value.replace(/\s+$/,'');t.onblur=null;t.remove();if(it&&v===it.text)return;if(!v){if(it)commit(B.items.filter(i=>i.id!==it.id));return}
  const fs=it?.fs||34,c=document.createElement('canvas').getContext('2d');c.save();c.font=fs+'px "Patrick Hand","Comic Sans MS",cursive';const L=v.split('\n'),bw=Math.max(...L.map(l=>c.measureText(l).width));c.restore();const f={text:v,bw:r1(bw),bh:r1(L.length*fs*1.25)};
  commit(it?swap(it.id,f):[...B.items,{id:uid(),t:'text',p,k:1,x:r1(x),y:r1(ruled()?lineAt(y+fs*.6)-baseOff(fs):Math.max(0,y)),fs,c:S.color==='yellow'?'black':S.color,...f}])}

/* ---------- interface ---------- */
const IC={write:'M4 20l1-4L16 5l3 3L8 19zM14 7l3 3M12 20h8',select:'M6 3l12 9-5 1 3 6-2 1-3-6-4 4z',pen:'M3 17c3-9 6-9 6-3s3 5 5 0 4-5 7-2',high:'M9 14l-2 4h5l1-1M9 14l7-9 4 3-7 9zM4 21h16',shape:'M3 4h9v9H3zM16 21a5 5 0 1 0 0-10 5 5 0 0 0 0 10z',text:'M5 6V4h14v2M12 4v16M9 20h6',erase:'M8 20l-5-5L14 4l6 6-10 10zM8 9l7 7M8 20h12',cover:'M3 12s3-6 9-6 9 6 9 6-3 6-9 6-9-6-9-6zM4 4l16 16',undo:'M8 5L4 9l4 4M4 9h10a5 5 0 0 1 0 10h-4',redo:'M16 5l4 4-4 4M20 9H10a5 5 0 0 0 0 10h4'};
Object.assign(IC,{ins:'M4 4h7v7H4zM17.5 4a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7zM4 14h16v6H4zM12 14v6M4 17h16',rul:'M3 16L16 3l5 5L8 21zM7 12l2 2M10 9l3 3M13 6l2 2',comp:'M12 6l-6 15M12 6l6 15M12 6V3M8 15c2.5 1.500 5.5 1.500 8 0'});
const icon=i=>`<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${IC[i]}"/></svg>`;
const TOOLS=[['write','Write','W'],['pen','Simple pen','P'],['select','Move','V'],['high','Highlighter','H'],['shape','Draw shape','S'],['text','Type','T'],['erase','Eraser','E'],['cover','Cover','C']];
$('tools').innerHTML='<div id="pens" role="group" aria-label="Pen color"></div><i></i>'+TOOLS.map(([i,n,k])=>`<button class="ic" id="t-${i}" title="${n} (${k})">${icon(i)}${n}</button>`).join('')+`<i></i><button class="ic" id="insb" aria-expanded="false" title="Shapes and tables">${icon('ins')}Insert</button><button class="ic" id="rulb" title="Ruler (R)">${icon('rul')}Ruler</button><button class="ic" id="comb" title="Compass (O)">${icon('comp')}Compass</button><i></i><button class="ic" id="undo" title="Undo (Ctrl+Z)">${icon('undo')}Undo</button><button class="ic" id="redo" title="Redo (Ctrl+Y)">${icon('redo')}Redo</button><button id="delsel" hidden>Delete</button><button id="addr" hidden>Add row</button><button id="addc" hidden>Add column</button><button id="quiz" hidden>Hide all</button><i></i><select id="bg" aria-label="Background"><option value="white">White</option><option value="lined">Lined</option><option value="grid">Grid</option><option value="chalk">Chalkboard</option></select><button id="addpage">Add page</button><button id="zo" aria-label="Zoom out">&minus;</button><button id="zi" aria-label="Zoom in">+</button>`;
$('pens').innerHTML=PENS.map(([c,n],i)=>`<button id="c-${c}" title="${n} (${i+1})" aria-label="${n}"><span style="background:${LIGHT[c]}"></span></button>`).join('');
TOOLS.forEach(([i])=>$('t-'+i).onclick=()=>setTool(i));PENS.forEach(([c])=>$('c-'+c).onclick=()=>color(c));
function setTool(t){closeText();if(cur){tapOn=false;end()}tidy();tool=t;if(/pen|write/.test(t)&&S.tool!==t){S.tool=t;saveS()}main.dataset.tool=t;if(t!=='select')sel=null;if(reg&&!onPad())done();drawLive();ui();hint()}
function color(c){S.color=c;saveS();const i=sel&&B.items.find(i=>i.id===sel);if(i&&i.t!=='cover')commit(swap(i.id,i.t==='ink'?{s:i.s.map(s=>({...s,c}))}:{c:c==='yellow'?'black':c}));ui();drawKit();soon()}
function ui(){main.style.setProperty('--dot',`url("data:image/svg+xml,${encodeURIComponent(`<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16'><circle cx='8' cy='8' r='4.500' fill='${pal()[S.color]}' stroke='${pal()===CHALK?'#17181c':'#fff'}' stroke-width='1.500'/></svg>`)}") 8 8,crosshair`);TOOLS.forEach(([i])=>$('t-'+i).setAttribute('aria-pressed',i===tool));PENS.forEach(([c])=>$('c-'+c).setAttribute('aria-pressed',c===S.color));$('undo').disabled=!hist.length;$('redo').disabled=!redo.length;$('delsel').hidden=!sel;$('addr').hidden=$('addc').hidden=B.items.find(i=>i.id===sel)?.t!=='table';$('rulb').setAttribute('aria-pressed',!!kit.r);$('comb').setAttribute('aria-pressed',!!kit.c);
  const cv=B.items.filter(i=>i.t==='cover');$('quiz').hidden=!cv.length;$('quiz').textContent=cv.some(i=>!i.open)?'Reveal all':'Hide all'}
let ht,seen=0;function hint(){const k=keyName();clearTimeout(ht);const h=$('hint');
  h.textContent=onPad()&&(tool==='write'||reg)?(reg?(reg.rul?'Slide your finger to draw along the ruler.':padOK?''+(tool==='shape'?'Draw one shape at a time on your touchpad.':S.land==='aim'?'Slide to aim, hold Ctrl to write.':+S.lm?'Write your letters big, one after the other.':'Keep writing: go back to the left of the touchpad and it continues.')+' Double-tap to finish.':`Hold ${k} and slide to write. Enter when done.`):seen<3?`Hold ${k} and slide your finger to write. Or double-tap to use the whole touchpad.`:'')
  :{select:'Drag to move. Pull the corner to resize. Double-click a table cell to type.',pen:S.mode==='tap'?`Tap ${k} and slide to write, tap ${k} again to stop. Or click and drag.`:`Hold ${k} and slide your finger to write. Or click and drag.`,high:'Hold '+k+' and slide, or drag, over what you must learn by heart.',shape:padOK?'Move the mouse, double-tap, then draw a shape. Arrows can be a line, then a head.':'Drag a line, arrow, box, diamond, circle, triangle or star in one stroke.',text:'Click and type. Enter finishes, Shift+Enter adds a line.',erase:'Drag over strokes to remove them.',cover:'Drag a box over an answer. Click it to reveal or hide.'}[tool];
  if(tool==='write'&&reg)seen++;h.classList.toggle('off',!h.textContent||(reg&&seen>4));ht=setTimeout(()=>h.classList.add('off'),5000)}
function menu(o){if(!o){$('ins').hidden=true;$('insb').setAttribute('aria-expanded',false)}document.body.classList.toggle('menu',o);if(!o&&$('menu').contains(document.activeElement))document.activeElement.blur()}
let my=-1;$('mb').onclick=()=>menu(true);$('menu').addEventListener('click',e=>{if(e.detail&&e.target.closest('button'))document.activeElement?.blur()});addEventListener('mousemove',e=>{if(locked||drag||cur||document.querySelector('dialog[open]'))return;const from=my;my=e.clientY;if(e.clientY<4&&from>=4&&from<260&&performance.now()-lockT>700)menu(true);else if(document.body.classList.contains('menu')&&e.clientY>$('menu').offsetHeight+45&&!(typing()&&$('menu').contains(document.activeElement)))menu(false)});
function addPage(){B.pages.push(newH());dirty();const t=main.scrollTop;build();main.scrollTop=t}
let tt;function toast(m,b,f){clearTimeout(tt);const t=$('toast');t.textContent=m;if(b){const x=document.createElement('button');x.textContent=b;x.onclick=()=>{t.hidden=true;f()};t.append(x)}t.hidden=false;tt=setTimeout(()=>t.hidden=true,b?9000:5000)}
$('rec').onclick=()=>give(new Blob([JSON.stringify({v:15,aspect,S,W,win:[innerWidth,innerHeight],bg:B.bg,log,items:B.items})]),'json');$('undo').onclick=undo;$('addr').onclick=()=>grow(true);$('addc').onclick=()=>grow(false);$('rulb').onclick=()=>toggleKit('r');$('comb').onclick=()=>toggleKit('c');$('insb').onclick=()=>{const o=$('ins').hidden;$('ins').hidden=!o;[...$('grid').children].forEach(x=>x.classList.remove('on'));$('gsay').textContent='Pick a size';$('insb').setAttribute('aria-expanded',o)};$('redo').onclick=redoIt;$('delsel').onclick=()=>commit(B.items.filter(i=>i.id!==sel));
$('quiz').onclick=()=>{const o=B.items.some(i=>i.t==='cover'&&!i.open);commit(B.items.map(i=>i.t==='cover'?{...i,open:o}:i))};
$('bg').onchange=e=>{B.bg=e.target.value;layout();dirty();e.target.blur()};
$('zi').onclick=()=>{zoom=Math.min(3,zoom*1.25);layout()};$('zo').onclick=()=>{zoom=Math.max(.4,zoom/1.25);layout()};
$('name').onchange=e=>{B.name=e.target.value.trim()||'Board '+now();e.target.value=B.name;dirty()};$('name').onkeydown=e=>{if(e.key==='Enter')e.target.blur()};
$('addpage').onclick=()=>{addPage();main.scrollTop=1e9};
$('wipe').onclick=async()=>{closeText();menu(false);if(!B.items.length&&!B.pdf){toast('The board is already empty.');return}const old=B;await flush();const bad=$('state').textContent==='Not saved';if(bad){toast('Saving failed, so I did not wipe the board.');return}
  show(newB(old.pdf?'white':old.bg));hint();toast('Saved in My boards.','Reopen it',async()=>{await flush();show(old)})};
$('openpdf').onclick=()=>$('file').click();$('file').onchange=e=>{openPdf(e.target.files[0]);e.target.value=''};
main.ondragover=e=>{e.preventDefault();main.classList.add('drop')};main.ondragleave=()=>main.classList.remove('drop');main.ondrop=e=>{e.preventDefault();main.classList.remove('drop');openPdf(e.dataTransfer.files[0])};
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
$('export').onclick=()=>{closeText();menu(false);$('xmsg').textContent=downloads?'Covers are left out, so everything is readable.':'Saving files is not available in this view.';$('xpdf').disabled=$('xpng').disabled=!downloads;$('exp').showModal()};$('xpdf').onclick=exportPdf;$('xpng').onclick=exportPng;
$('boards').onclick=async()=>{closeText();menu(false);$('lib').showModal();const L=$('list');L.textContent='Loading';await flush();let a;try{a=await allBoards()}catch{L.textContent='Your boards could not be reached. Try again in a moment.';return}
  L.textContent=a.length?'':'Nothing saved yet. Everything you write is saved here by itself.';
  a.forEach(m=>{const r=document.createElement('article'),o=document.createElement('button'),n=document.createElement('b'),s=document.createElement('small'),d=document.createElement('button');o.className='open';o.setAttribute('aria-label','Open '+m.name);if(/^data:image\/jpeg/.test(m.thumb)){const i=new Image;i.src=m.thumb;i.alt='';o.append(i)}
    n.textContent=m.name;s.textContent=(m.pdf?'PDF, ':'')+(m.id===B.id?'open now':new Date(m.updated).toLocaleString([],{dateStyle:'medium',timeStyle:'short'}));d.className='del';d.textContent='Delete';
    o.onclick=async()=>{if(m.id!==B.id)try{await openBoard(m)}catch{toast('That board could not be opened. Try again.');return}$('lib').close()};
    d.onclick=async()=>{if(!d.sure){d.sure=true;d.textContent='Delete for good?';return}d.disabled=true;try{if(db){const ps=await once(()=>db.doc('boards/'+m.id).collection('parts').get());for(const x of ps.docs)await once(()=>db.doc('boards/'+m.id+'/parts/'+x.id).delete());await once(()=>db.doc('boards/'+m.id).delete());if(m.pdf?.asset&&assets)await assets.delete(m.pdf.asset).catch(()=>{})}await ix('boards','readwrite',s=>s.delete(m.id));await ix('pdf','readwrite',s=>s.delete(m.id));r.remove();if(m.id===B.id){show(newB());hint()}}catch{d.disabled=false;d.textContent='Could not delete'}};
    r.append(o,n,s,d);L.append(r)})};
$('setbtn').onclick=()=>{menu(false);$('s-lm').value=S.lm;$('set').showModal()};for(const i of['mode','key','size','speed','thick','smooth','level','line','ink','land','back','go','lm']){const e=$('s-'+i);e.value=S[i];e.oninput=()=>{S[i]=/size|speed|thick|smooth|level|line|back|go|lm/.test(i)?+e.value:e.value;sizes=[];saveS();hint()}}
addEventListener('pagehide',flush);document.addEventListener('visibilitychange',()=>document.hidden&&B?.updated&&flush());

/* ---------- start ---------- */
show(newB());ro.observe(main);setTool(S.tool==='pen'?'pen':'write');
document.fonts?.load('30px "Patrick Hand"').then(()=>layout()).catch(()=>{});
const first=B;async function resume(){let a=[];try{a=await allBoards()}catch{return}if(B===first&&!B.updated&&!reg&&a[0])try{await openBoard(a[0])}catch{}}
navigator.storage?.persist?.().catch(()=>{});
(async()=>{if(LOCAL)downloads={save:async({filename,data})=>{const a=document.createElement('a');a.href=URL.createObjectURL(data);a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),60000)}};
  await resume();if(B.updated&&B===first)dirty()})();
}
</script>
</body>
</html>
'''

if __name__ == "__main__":
    main()
