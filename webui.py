#!/usr/bin/env python3
"""Whisplay RetroPie web UI.

- Drop game files into ~/RetroPie/roms/<system>
- A phone gamepad (virtual controller through /dev/uinput)

Python 3.7+ standard library only. Runs as root (needed for /dev/uinput).
"""

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("WEBUI_PORT", "7077"))


def find_roms_dir():
    env = os.environ.get("ROMS_DIR")
    if env and os.path.isdir(env):
        return env
    for user in sorted(os.listdir("/home")):
        path = os.path.join("/home", user, "RetroPie", "roms")
        if os.path.isdir(path):
            return path
    return "/home/pi/RetroPie/roms"


ROMS = find_roms_dir()

# File extension -> RetroPie system folder (used only when that folder exists).
EXT_SYSTEM = {
    "nes": "nes", "fds": "fds", "sfc": "snes", "smc": "snes", "fig": "snes",
    "gb": "gb", "gbc": "gbc", "gba": "gba", "nds": "nds",
    "md": "megadrive", "gen": "megadrive", "smd": "megadrive", "32x": "sega32x",
    "sms": "mastersystem", "gg": "gamegear", "sg": "sg-1000",
    "n64": "n64", "z64": "n64", "v64": "n64",
    "pce": "pcengine", "a26": "atari2600", "a52": "atari5200", "a78": "atari7800",
    "lnx": "atarilynx", "ngp": "ngp", "ngc": "ngpc", "ws": "wonderswan",
    "wsc": "wonderswancolor", "vb": "virtualboy", "col": "coleco",
    "pbp": "psx", "vec": "vectrex", "min": "pokemini", "int": "intellivision",
}

def roms_owner():
    st = os.stat(ROMS)
    return st.st_uid, st.st_gid


def list_systems():
    out = []
    if os.path.isdir(ROMS):
        for name in sorted(os.listdir(ROMS)):
            path = os.path.join(ROMS, name)
            if os.path.isdir(path) and not name.startswith("."):
                count = sum(1 for f in os.listdir(path)
                            if not f.startswith(".") and os.path.isfile(os.path.join(path, f)))
                out.append({"name": name, "count": count})
    return out


def system_path(system):
    if not system or "/" in system or system.startswith("."):
        return None
    path = os.path.join(ROMS, system)
    return path if os.path.isdir(path) else None


def clean_name(name):
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    if not name or name.startswith(".") or name in ("..",):
        return None
    return name


SOUND_CARD = "wm8960soundcard"


def get_volume():
    """Speaker volume in percent, or None if the sound card isn't there."""
    try:
        out = subprocess.run(["amixer", "-c", SOUND_CARD, "sget", "Speaker"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\[(\d+)%\]", out)
    return int(m.group(1)) if m else None


def change_volume(step):
    step = max(-100, min(100, step))
    sign = "+" if step >= 0 else "-"
    subprocess.call(["amixer", "-q", "-c", SOUND_CARD, "sset", "Speaker", "%d%%%s" % (abs(step), sign)],
                    stderr=subprocess.DEVNULL)
    subprocess.call(["alsactl", "store", SOUND_CARD], stderr=subprocess.DEVNULL)  # keep it after a reboot
    return get_volume()


def game_running():
    return subprocess.call(["pgrep", "-f", "[r]uncommand.sh"], stdout=subprocess.DEVNULL) == 0


def restart_es():
    """Restart EmulationStation so new games show up (RetroPie's own restart method)."""
    uid, gid = roms_owner()
    flag = "/tmp/es-restart"
    open(flag, "w").close()
    os.chown(flag, uid, gid)  # ES runs as the user and must be able to delete it
    subprocess.call(["pkill", "-TERM", "-f",
                     "/opt/retropie/supplementary/.*/emulationstation([^.]|$)"])


# ---------------------------------------------------------------- virtual gamepad

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
ABS_X, ABS_Y, ABS_HAT0X, ABS_HAT0Y = 0x00, 0x01, 0x10, 0x11
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT = 0x40045564, 0x40045565, 0x40045567
UI_DEV_CREATE = 0x5501

BUTTONS = {
    "a": 0x130, "b": 0x131, "x": 0x133, "y": 0x134,      # BTN_SOUTH/EAST/NORTH/WEST
    "l": 0x136, "r": 0x137, "select": 0x13A, "start": 0x13B, "hotkey": 0x13C,
}
DPAD = ("up", "down", "left", "right")


class Gamepad:
    """Created when the web UI starts at boot, before EmulationStation, so it gets
    picked up. USB controllers are found earlier in boot and stay player 1."""

    NAME = b"Whisplay Web Controller"

    def __init__(self):
        self.lock = threading.Lock()
        self.fd = None
        self.held = {}

    def _ensure(self):
        if self.fd is not None:
            return
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for code in BUTTONS.values():
            fcntl.ioctl(fd, UI_SET_KEYBIT, code)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
        absmax, absmin = [0] * 64, [0] * 64
        for axis in (ABS_X, ABS_Y):
            fcntl.ioctl(fd, UI_SET_ABSBIT, axis)
            absmax[axis], absmin[axis] = 32767, -32767
        for axis in (ABS_HAT0X, ABS_HAT0Y):
            fcntl.ioctl(fd, UI_SET_ABSBIT, axis)
            absmax[axis], absmin[axis] = 1, -1
        dev = struct.pack("80sHHHHi" + "64i" * 4, self.NAME, 0x03, 0x1209, 0x5750, 1, 0,
                          *(absmax + absmin + [0] * 64 + [0] * 64))
        os.write(fd, dev)
        fcntl.ioctl(fd, UI_DEV_CREATE)
        self.fd = fd

    def _emit(self, events):
        data = b"".join(struct.pack("llHHi", 0, 0, t, c, v) for t, c, v in events)
        os.write(self.fd, data + struct.pack("llHHi", 0, 0, EV_SYN, 0, 0))

    def _hat(self):
        x = (1 if self.held.get("right") else 0) - (1 if self.held.get("left") else 0)
        y = (1 if self.held.get("down") else 0) - (1 if self.held.get("up") else 0)
        return [(EV_ABS, ABS_HAT0X, x), (EV_ABS, ABS_HAT0Y, y)]

    def open(self):
        with self.lock:
            self._ensure()

    def set(self, key, down):
        if key not in BUTTONS and key not in DPAD:
            return
        with self.lock:
            self._ensure()
            before = self.held.get(key, 0)
            after = before + 1 if down else max(0, before - 1)
            self.held[key] = after
            if (before == 0) == (after == 0):
                return  # another phone is holding it too
            if key in DPAD:
                self._emit(self._hat())
            else:
                self._emit([(EV_KEY, BUTTONS[key], 1 if after else 0)])


PAD = Gamepad()


# ---------------------------------------------------------------- ready-made button layout
# Written once at startup (before EmulationStation starts at boot) so the phone
# controller works without "Configure Input". Existing layouts are never touched.

ES_INPUT = os.environ.get("ES_INPUT_CFG",
                          "/opt/retropie/configs/all/emulationstation/es_input.cfg")
RA_JOYPADS = os.environ.get("RA_JOYPAD_DIR", "/opt/retropie/configs/all/retroarch-joypads")

ES_CONFIG = """\t<inputConfig type="joystick" deviceName="Whisplay Web Controller" deviceGUID="03000000091200005057000001000000">
\t\t<input name="a" type="button" id="0" value="1"/>
\t\t<input name="b" type="button" id="1" value="1"/>
\t\t<input name="x" type="button" id="2" value="1"/>
\t\t<input name="y" type="button" id="3" value="1"/>
\t\t<input name="leftshoulder" type="button" id="4" value="1"/>
\t\t<input name="rightshoulder" type="button" id="5" value="1"/>
\t\t<input name="select" type="button" id="6" value="1"/>
\t\t<input name="start" type="button" id="7" value="1"/>
\t\t<input name="hotkeyenable" type="button" id="8" value="1"/>
\t\t<input name="up" type="hat" id="0" value="1"/>
\t\t<input name="right" type="hat" id="0" value="2"/>
\t\t<input name="down" type="hat" id="0" value="4"/>
\t\t<input name="left" type="hat" id="0" value="8"/>
\t</inputConfig>
"""

ES_NEW_FILE = """<?xml version="1.0"?>
<inputList>
\t<inputAction type="onfinish">
\t\t<command>/opt/retropie/supplementary/emulationstation/scripts/inputconfiguration.sh</command>
\t</inputAction>
</inputList>
"""

# Same hotkey combos RetroPie sets up: Hotkey+Start quits, Hotkey+X opens the menu,
# Hotkey+R/L save/load state, Hotkey+B resets.
RA_CONFIG = """input_device = "Whisplay Web Controller"
input_driver = "udev"
input_vendor_id = "4617"
input_product_id = "22352"
input_a_btn = "0"
input_b_btn = "1"
input_x_btn = "2"
input_y_btn = "3"
input_l_btn = "4"
input_r_btn = "5"
input_select_btn = "6"
input_start_btn = "7"
input_enable_hotkey_btn = "8"
input_up_btn = "h0up"
input_down_btn = "h0down"
input_left_btn = "h0left"
input_right_btn = "h0right"
input_exit_emulator_btn = "7"
input_menu_toggle_btn = "2"
input_save_state_btn = "5"
input_load_state_btn = "4"
input_reset_btn = "1"
"""


def preconfigure_controller():
    try:
        uid, gid = roms_owner()
    except OSError:
        return

    # EmulationStation
    es_dir = os.path.dirname(ES_INPUT)
    if os.path.isdir(es_dir):
        text = open(ES_INPUT).read() if os.path.isfile(ES_INPUT) else ES_NEW_FILE
        if 'deviceName="Whisplay Web Controller"' not in text and "</inputList>" in text:
            i = text.rindex("</inputList>")
            text = text[:i] + ES_CONFIG + text[i:]
            with open(ES_INPUT, "w") as f:
                f.write(text)
            os.chown(ES_INPUT, uid, gid)
            print("Added the phone controller to EmulationStation's controller list", flush=True)

    # RetroArch (emulators)
    if os.path.isdir(RA_JOYPADS):
        taken = False
        for name in os.listdir(RA_JOYPADS):
            try:
                if '"Whisplay Web Controller"' in open(os.path.join(RA_JOYPADS, name)).read():
                    taken = True
                    break
            except OSError:
                pass
        if not taken:
            path = os.path.join(RA_JOYPADS, "WhisplayWebController.cfg")
            with open(path, "w") as f:
                f.write(RA_CONFIG)
            os.chown(path, uid, gid)
            print("Added the phone controller layout for the emulators", flush=True)


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WhisplayWebUI"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _query(self):
        q = urllib.parse.urlparse(self.path).query
        return {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}

    def _drain(self):
        n = int(self.headers.get("Content-Length") or 0)
        while n > 0:
            chunk = self.rfile.read(min(n, 65536))
            if not chunk:
                break
            n -= len(chunk)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/ws":
            return self._websocket()
        if path == "/api/systems":
            usage = shutil.disk_usage(ROMS) if os.path.isdir(ROMS) else None
            return self._send(200, {
                "systems": list_systems(),
                "extensions": {e: s for e, s in EXT_SYSTEM.items() if system_path(s)},
                "free": usage.free if usage else 0,
                "gameRunning": game_running(),
            })
        if path == "/api/volume":
            return self._send(200, {"volume": get_volume()})
        if path == "/api/files":
            folder = system_path(self._query().get("system"))
            if not folder:
                return self._send(404, {"error": "No such system"})
            files = []
            for f in sorted(os.listdir(folder), key=str.lower):
                full = os.path.join(folder, f)
                if not f.startswith(".") and os.path.isfile(full):
                    files.append({"name": f, "size": os.path.getsize(full)})
            return self._send(200, {"files": files})
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        q = self._query()
        if path == "/api/upload":
            return self._upload(q)
        self._drain()
        if path == "/api/delete":
            folder, name = system_path(q.get("system")), clean_name(q.get("name"))
            if not folder or not name or not os.path.isfile(os.path.join(folder, name)):
                return self._send(404, {"error": "File not found"})
            os.remove(os.path.join(folder, name))
            return self._send(200, {"ok": True})
        if path == "/api/volume":
            try:
                step = int(q.get("step", "0"))
            except ValueError:
                step = 0
            vol = change_volume(step)
            if vol is None:
                return self._send(503, {"error": "No speaker found"})
            return self._send(200, {"volume": vol})
        if path == "/api/refresh":
            if game_running():
                return self._send(409, {"error": "Quit the game first"})
            restart_es()
            return self._send(200, {"ok": True})
        self._send(404, {"error": "Not found"})

    def _upload(self, q):
        folder, name = system_path(q.get("system")), clean_name(q.get("name"))
        length = int(self.headers.get("Content-Length") or 0)
        if not folder or not name:
            self._drain()
            return self._send(400, {"error": "Pick a system for this file"})
        if length > shutil.disk_usage(folder).free - 50 * 1024 * 1024:
            self._drain()
            return self._send(507, {"error": "Not enough free space"})
        final = os.path.join(folder, name)
        part = os.path.join(folder, "." + name + ".part")
        remaining = length
        try:
            with open(part, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining:
                raise IOError("upload cut off")
            uid, gid = roms_owner()
            os.chown(part, uid, gid)
            os.replace(part, final)
        except Exception as e:
            if os.path.exists(part):
                os.remove(part)
            self.close_connection = True
            return self._send(500, {"error": str(e)})
        self._send(200, {"ok": True, "system": q.get("system"), "name": name})

    # -- minimal WebSocket (text frames only) for the gamepad
    def _websocket(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            return self._send(400, {"error": "WebSocket only"})
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.close_connection = True

        mine = set()
        try:
            PAD.open()  # normally already created at startup
        except OSError as e:
            self._ws_send("error " + str(e))
        try:
            while True:
                op, payload = self._ws_read()
                if op is None or op == 0x8:
                    break
                if op == 0x9:
                    self._ws_send(payload, opcode=0xA)
                    continue
                if op != 0x1:
                    continue
                for msg in payload.decode(errors="ignore").split():
                    if msg == "ping":
                        self._ws_send("pong")
                        continue
                    sign, key = msg[:1], msg[1:]
                    try:
                        if sign == "+" and key not in mine:
                            mine.add(key)
                            PAD.set(key, True)
                        elif sign == "-" and key in mine:
                            mine.discard(key)
                            PAD.set(key, False)
                    except OSError:
                        pass
        except (OSError, ValueError):
            pass
        finally:
            for key in mine:  # phone disconnected: let go of everything it held
                try:
                    PAD.set(key, False)
                except OSError:
                    pass

    def _ws_read(self):
        head = self.rfile.read(2)
        if len(head) < 2:
            return None, b""
        op, length = head[0] & 0x0F, head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self.rfile.read(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self.rfile.read(8))[0]
        if length > 65536:
            raise ValueError("frame too big")
        mask = self.rfile.read(4) if head[1] & 0x80 else b"\0\0\0\0"
        data = self.rfile.read(length)
        return op, bytes(b ^ mask[i % 4] for i, b in enumerate(data))

    def _ws_send(self, data, opcode=0x1):
        if isinstance(data, str):
            data = data.encode()
        header = bytes([0x80 | opcode, len(data)]) if len(data) < 126 else \
            bytes([0x80 | opcode, 126]) + struct.pack(">H", len(data))
        self.wfile.write(header + data)
        self.wfile.flush()


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="theme-color" content="#0c0c0c">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>RetroPie</title>
<style>
:root{
  --bg:#0c0c0c; --panel:#141414; --raised:#1c1c1c; --line:#2a2a2a;
  --text:#ebe8e1; --muted:#8b8881; --red:#e23b2e; --r:10px;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
html{touch-action:manipulation}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);
  font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
button{font:inherit;color:inherit}
header{display:flex;align-items:center;gap:16px;padding:12px 20px;border-bottom:1px solid var(--line)}
header h1{font:600 13px var(--mono);letter-spacing:.14em;text-transform:uppercase;margin:0;flex:1}
header h1 i{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--red);margin-right:10px}
.vol{display:flex;align-items:center;gap:2px;background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:3px}
.vol button{width:34px;height:30px;background:none;border:0;border-radius:7px;cursor:pointer;color:var(--text);font:600 17px var(--mono)}
.vol button:active{background:var(--raised)}
.vol span{min-width:52px;text-align:center;font:600 12px var(--mono);letter-spacing:.06em;color:var(--muted)}
.vol[hidden]{display:none}
@media(max-width:560px){header{padding:12px 12px;gap:8px}header h1 span{display:none}
  .tabs button{padding:7px 10px}.vol span{min-width:44px}}
.tabs{display:flex;background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:3px}
.tabs button{background:none;border:0;padding:7px 16px;border-radius:7px;cursor:pointer;color:var(--muted);
  font:600 12px var(--mono);letter-spacing:.08em;text-transform:uppercase}
.tabs button.on{background:var(--raised);color:var(--text)}
.view{display:none}.view.on{display:block}
.label{font:600 11px var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}

/* games */
#games{padding:20px;max-width:1280px;margin:0 auto}
.cols{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);gap:20px}
@media(max-width:820px){.cols{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:18px}
.row{display:flex;align-items:center;gap:10px}
select,.btn{background:var(--raised);border:1px solid var(--line);border-radius:8px;padding:9px 12px;color:var(--text)}
select{flex:1;min-width:0}
.btn{cursor:pointer;white-space:nowrap}
.btn:hover{border-color:#444}
.btn.red{background:var(--red);border-color:var(--red);color:#fff}
.drop{margin-top:14px;border:1px dashed #3a3a3a;border-radius:var(--r);padding:42px 16px;text-align:center;cursor:pointer;color:var(--muted)}
.drop b{display:block;color:var(--text);font-weight:600;margin-bottom:4px}
.drop.over{border-color:var(--red);color:var(--text)}
.queue{margin-top:14px;display:flex;flex-direction:column;gap:8px}
.item{background:var(--raised);border-radius:8px;padding:10px 12px}
.item .top{display:flex;gap:10px;font-size:13px}
.item .top span:first-child{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.item .st{color:var(--muted);font-family:var(--mono);font-size:12px}
.item.err .st{color:var(--red)}
.bar{height:3px;background:#2b2b2b;border-radius:2px;margin-top:8px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--text)}
.item.done .bar i{background:var(--muted)}
.note{margin-top:14px;font-size:13px;color:var(--muted)}
.lib{display:grid;grid-template-columns:200px minmax(0,1fr);gap:16px;min-height:420px}
@media(max-width:560px){.lib{grid-template-columns:1fr}}
.sys{display:flex;flex-direction:column;gap:2px;max-height:520px;overflow:auto}
.sys button{display:flex;justify-content:space-between;background:none;border:0;padding:8px 10px;border-radius:7px;cursor:pointer;text-align:left;color:var(--muted)}
.sys button span:last-child{font-family:var(--mono);font-size:12px}
.sys button.has{color:var(--text)}
.sys button.on{background:var(--raised);color:var(--text);box-shadow:inset 2px 0 0 var(--red)}
.files{max-height:520px;overflow:auto}
.file{display:flex;align-items:center;gap:10px;padding:9px 4px;border-bottom:1px solid var(--line);font-size:14px}
.file span:first-child{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.file .size{font-family:var(--mono);font-size:12px;color:var(--muted)}
.file button{background:none;border:0;color:var(--muted);cursor:pointer;padding:2px 6px;border-radius:6px}
.file button:hover{color:var(--red)}
.empty{color:var(--muted);padding:20px 4px;font-size:14px}
.head{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;gap:10px}

/* controller */
#pad{position:fixed;inset:0;top:63px;touch-action:none;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;overflow:hidden}
.pad{position:absolute;inset:0;display:grid;grid-template-columns:1fr auto 1fr;grid-template-rows:auto 1fr;
  padding:14px max(18px,env(safe-area-inset-right)) max(14px,env(safe-area-inset-bottom)) max(18px,env(safe-area-inset-left));gap:10px}
.shoulders{grid-column:1/4;display:flex;justify-content:space-between}
.sh{width:min(28vw,190px);height:46px;border-radius:12px;background:var(--raised);border:1px solid var(--line);
  display:grid;place-items:center;font:600 13px var(--mono);letter-spacing:.1em}
.side{display:grid;place-items:center}
.dpad{position:relative;width:min(40vmin,230px);aspect-ratio:1}
.dpad div{position:absolute;background:var(--raised);border:1px solid var(--line)}
.dpad .h{left:0;right:0;top:33.3%;height:33.4%;border-radius:12px}
.dpad .v{top:0;bottom:0;left:33.3%;width:33.4%;border-radius:12px}
.dpad .c{left:33.3%;top:33.3%;width:33.4%;height:33.4%;border:0;background:var(--raised);border-radius:4px}
.dpad .arr{position:absolute;border:0;background:none;width:0;height:0}
.dpad .arr::after{content:"";position:absolute;width:10px;height:10px;border-left:2px solid var(--muted);border-top:2px solid var(--muted);transform:translate(-50%,-50%) rotate(var(--rot))}
.dpad .arr.lit::after{border-color:var(--red)}
.face{position:relative;width:min(44vmin,250px);aspect-ratio:1}
.fb{position:absolute;width:34%;aspect-ratio:1;border-radius:50%;background:var(--raised);border:1px solid var(--line);
  display:grid;place-items:center;font:600 18px var(--mono)}
.fb[data-k=x]{left:33%;top:0}.fb[data-k=y]{left:0;top:33%}.fb[data-k=a]{right:0;top:33%}.fb[data-k=b]{left:33%;bottom:0}
.mid{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;padding:0 6px}
.mid .row{gap:12px}
.pill{min-width:74px;padding:9px 12px;border-radius:20px;background:var(--raised);border:1px solid var(--line);
  text-align:center;font:600 11px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--muted)}
.down{background:#2a2a2a!important;border-color:var(--red)!important;color:var(--text)!important}
.status{font:11px var(--mono);color:var(--muted);letter-spacing:.06em}
.status i{display:inline-block;width:7px;height:7px;border-radius:50%;background:#555;margin-right:6px}
.status.ok i{background:var(--red)}
.hint{display:none;position:absolute;inset:0;place-items:center;text-align:center;color:var(--muted);padding:30px;background:var(--bg)}
@media(orientation:portrait) and (max-width:700px){.hint{display:grid}}
.hint b{display:block;color:var(--text);margin-bottom:6px}
.hint button{margin-top:14px}
.toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--raised);border:1px solid var(--line);
  padding:10px 16px;border-radius:8px;font-size:14px;display:none;z-index:9}
</style>
</head>
<body>
<header>
  <h1><i></i><span>RetroPie</span></h1>
  <div class="vol" id="vol" hidden><button id="volDown" aria-label="Volume down">&minus;</button><span id="volLevel">VOL</span><button id="volUp" aria-label="Volume up">+</button></div>
  <div class="tabs"><button data-v="games" class="on">Games</button><button data-v="pad">Controller</button></div>
</header>

<section id="games" class="view on">
  <div class="cols">
    <div class="card">
      <div class="head"><span class="label">Add games</span><span class="label" id="free"></span></div>
      <div class="row">
        <select id="target"><option value="">Auto (by file type)</option></select>
      </div>
      <div class="drop" id="drop"><b>Drop game files here</b>or tap to choose</div>
      <input type="file" id="pick" multiple hidden>
      <div class="queue" id="queue"></div>
      <div class="note" id="refreshNote" hidden>
        New games show up after EmulationStation restarts.
        <div class="row" style="margin-top:10px"><button class="btn red" id="refresh">Restart EmulationStation</button></div>
      </div>
    </div>
    <div class="card">
      <div class="head"><span class="label">Library</span><button class="btn" id="refresh2">Restart EmulationStation</button></div>
      <div class="lib">
        <div class="sys" id="sys"></div>
        <div class="files" id="files"><div class="empty">Pick a system.</div></div>
      </div>
    </div>
  </div>
</section>

<section id="pad" class="view">
  <div class="pad" id="padArea">
    <div class="shoulders"><div class="sh" data-k="l">L</div><div class="sh" data-k="r">R</div></div>
    <div class="side">
      <div class="dpad" id="dpad">
        <div class="h"></div><div class="v"></div><div class="c"></div>
        <span class="arr" data-d="up" style="left:50%;top:16%;--rot:45deg"></span>
        <span class="arr" data-d="down" style="left:50%;top:84%;--rot:225deg"></span>
        <span class="arr" data-d="left" style="left:16%;top:50%;--rot:-45deg"></span>
        <span class="arr" data-d="right" style="left:84%;top:50%;--rot:135deg"></span>
      </div>
    </div>
    <div class="mid">
      <div class="status" id="status"><i></i>connecting</div>
      <div class="row"><div class="pill" data-k="select">Select</div><div class="pill" data-k="start">Start</div></div>
      <div class="row"><div class="pill" data-k="hotkey">Hotkey</div></div>
    </div>
    <div class="side">
      <div class="face">
        <div class="fb" data-k="x">X</div><div class="fb" data-k="y">Y</div>
        <div class="fb" data-k="a">A</div><div class="fb" data-k="b">B</div>
      </div>
    </div>
  </div>
  <div class="hint"><div><b>Turn your phone sideways</b>The controller is made for landscape.<br>
    <button class="btn" onclick="document.querySelector('.hint').style.display='none'">Use it anyway</button></div></div>
</section>

<div class="toast" id="toast"></div>

<script>
const $ = s => document.querySelector(s);
let EXT = {}, current = null;

function toast(msg){ const t=$("#toast"); t.textContent=msg; t.style.display="block";
  clearTimeout(t._h); t._h=setTimeout(()=>t.style.display="none",2600); }
function size(n){ if(n<1024) return n+" B"; const u=["KB","MB","GB"]; let i=-1;
  do{n/=1024;i++}while(n>=1024&&i<2); return n.toFixed(n<10?1:0)+" "+u[i]; }
function esc(s){ return s.replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }

// ---- tabs
document.querySelectorAll(".tabs button").forEach(b=>b.onclick=()=>{
  document.querySelectorAll(".tabs button").forEach(x=>x.classList.toggle("on",x===b));
  document.querySelectorAll(".view").forEach(v=>v.classList.toggle("on",v.id===b.dataset.v));
  if(b.dataset.v==="pad") connect(); else releaseAll();
});

// ---- library
async function loadSystems(){
  const d = await (await fetch("/api/systems")).json();
  EXT = d.extensions;
  $("#free").textContent = size(d.free)+" free";
  const sel=$("#target"), keep=sel.value;
  sel.innerHTML='<option value="">Auto (by file type)</option>'+d.systems.map(s=>`<option>${esc(s.name)}</option>`).join("");
  sel.value=keep;
  const list=$("#sys"); list.innerHTML="";
  d.systems.forEach(s=>{
    const b=document.createElement("button");
    b.className=(s.count?"has ":"")+(s.name===current?"on":"");
    b.innerHTML=`<span>${esc(s.name)}</span><span>${s.count||""}</span>`;
    b.onclick=()=>{current=s.name; loadSystems(); loadFiles();};
    list.appendChild(b);
  });
  if(!current){ const first=d.systems.find(s=>s.count); if(first){current=first.name; loadSystems(); loadFiles();} }
}
async function loadFiles(){
  if(!current) return;
  const d = await (await fetch("/api/files?system="+encodeURIComponent(current))).json();
  const box=$("#files");
  if(!d.files||!d.files.length){ box.innerHTML=`<div class="empty">No games in ${esc(current)} yet.</div>`; return; }
  box.innerHTML="";
  d.files.forEach(f=>{
    const row=document.createElement("div"); row.className="file";
    row.innerHTML=`<span title="${esc(f.name)}">${esc(f.name)}</span><span class="size">${size(f.size)}</span><button title="Delete">&#x2715;</button>`;
    row.querySelector("button").onclick=async()=>{
      if(!confirm("Delete "+f.name+"?")) return;
      await fetch(`/api/delete?system=${encodeURIComponent(current)}&name=${encodeURIComponent(f.name)}`,{method:"POST"});
      loadFiles(); loadSystems(); $("#refreshNote").hidden=false;
    };
    box.appendChild(row);
  });
}

// ---- uploads (one at a time, streamed straight into the roms folder)
const queue=[]; let busy=false;
function addFiles(files){
  for(const f of files){
    const ext=f.name.split(".").pop().toLowerCase();
    const system=$("#target").value||EXT[ext]||"";
    const el=document.createElement("div"); el.className="item";
    el.innerHTML=`<div class="top"><span>${esc(f.name)}</span><span class="st"></span></div><div class="bar"><i></i></div>`;
    $("#queue").prepend(el);
    if(!system){ el.classList.add("err"); el.querySelector(".st").textContent="pick a system"; continue; }
    el.querySelector(".st").textContent=system+" · waiting";
    queue.push({f,system,el});
  }
  next();
}
function next(){
  if(busy||!queue.length) return;
  busy=true;
  const {f,system,el}=queue.shift(), st=el.querySelector(".st"), bar=el.querySelector(".bar i");
  const x=new XMLHttpRequest();
  x.open("POST",`/api/upload?system=${encodeURIComponent(system)}&name=${encodeURIComponent(f.name)}`);
  x.upload.onprogress=e=>{ if(e.lengthComputable){ const p=e.loaded/e.total*100; bar.style.width=p+"%";
    st.textContent=`${system} · ${Math.floor(p)}%`; } };
  x.onload=()=>{
    let msg=""; try{ msg=JSON.parse(x.responseText).error||""; }catch(e){}
    if(x.status===200){ el.classList.add("done"); bar.style.width="100%"; st.textContent=system+" · done";
      $("#refreshNote").hidden=false; if(!current) current=system; loadSystems(); loadFiles(); }
    else{ el.classList.add("err"); st.textContent=msg||("error "+x.status); }
    busy=false; next();
  };
  x.onerror=()=>{ el.classList.add("err"); st.textContent="connection lost"; busy=false; next(); };
  x.send(f);
}
const drop=$("#drop");
drop.onclick=()=>$("#pick").click();
$("#pick").onchange=e=>{ addFiles(e.target.files); e.target.value=""; };
["dragenter","dragover"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.add("over")}));
["dragleave","drop"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.remove("over")}));
drop.addEventListener("drop",e=>addFiles(e.dataTransfer.files));
document.addEventListener("dragover",e=>e.preventDefault());
document.addEventListener("drop",e=>e.preventDefault());

async function refresh(){
  const r=await fetch("/api/refresh",{method:"POST"});
  if(r.ok){ toast("EmulationStation is restarting"); $("#refreshNote").hidden=true; }
  else toast((await r.json()).error||"Couldn't restart");
}
$("#refresh").onclick=refresh; $("#refresh2").onclick=refresh;

// ---- controller
let ws=null, wantPad=false;
const held=new Set();
function connect(){
  wantPad=true;
  if(ws&&ws.readyState<2) return;
  ws=new WebSocket((location.protocol==="https:"?"wss://":"ws://")+location.host+"/ws");
  ws.onopen=()=>{ $("#status").className="status ok"; $("#status").lastChild.textContent="connected"; };
  ws.onmessage=e=>{ if(e.data.startsWith("error")) toast("Controller: "+e.data.slice(6)); };
  ws.onclose=()=>{ $("#status").className="status"; $("#status").lastChild.textContent="reconnecting";
    held.clear(); paint(); if(wantPad) setTimeout(connect,1000); };
}
function send(m){ if(ws&&ws.readyState===1) ws.send(m); }
function press(k){ if(held.has(k)) return; held.add(k); send("+"+k); if(navigator.vibrate) navigator.vibrate(8); paint(); }
function release(k){ if(!held.has(k)) return; held.delete(k); send("-"+k); paint(); }
function releaseAll(){ [...held].forEach(release); }
function paint(){
  document.querySelectorAll("[data-k]").forEach(e=>e.classList.toggle("down",held.has(e.dataset.k)));
  document.querySelectorAll(".arr").forEach(e=>e.classList.toggle("lit",held.has(e.dataset.d)));
}
setInterval(()=>send("ping"),15000);
document.addEventListener("visibilitychange",()=>{ if(document.hidden) releaseAll(); });

// Each finger owns a set of keys; sliding a finger moves between buttons / d-pad directions.
const fingers=new Map();
function keysAt(x,y){
  const d=$("#dpad").getBoundingClientRect();
  const cx=d.left+d.width/2, cy=d.top+d.height/2, dx=x-cx, dy=y-cy, r=Math.hypot(dx,dy);
  if(Math.abs(dx)<d.width*0.62 && Math.abs(dy)<d.height*0.62){
    if(r<d.width*0.1) return [];
    const a=(Math.atan2(dy,dx)*180/Math.PI+360)%360, out=[];   // 8 directions
    if(a>292.5||a<67.5) out.push("right"); if(a>112.5&&a<247.5) out.push("left");
    if(a>22.5&&a<157.5) out.push("down"); if(a>202.5&&a<337.5) out.push("up");
    return out;
  }
  const el=document.elementFromPoint(x,y), k=el&&el.closest("[data-k]");
  return k?[k.dataset.k]:[];
}
function update(id,keys){
  const old=fingers.get(id)||[];
  old.filter(k=>!keys.includes(k)).forEach(k=>{ if(![...fingers].some(([i,ks])=>i!==id&&ks.includes(k))) release(k); });
  keys.filter(k=>!old.includes(k)).forEach(press);
  if(keys.length) fingers.set(id,keys); else fingers.delete(id);
}
const area=$("#padArea");
// No selecting, zooming or scrolling while playing (iOS ignores user-scalable=no).
["touchstart","touchmove","touchend"].forEach(t=>area.addEventListener(t,e=>{ if(e.cancelable) e.preventDefault(); },{passive:false}));
document.addEventListener("gesturestart",e=>e.preventDefault());
document.addEventListener("dblclick",e=>e.preventDefault());
area.addEventListener("contextmenu",e=>e.preventDefault());  // long-press shouldn't open a menu
area.addEventListener("pointerdown",e=>{ e.preventDefault(); area.setPointerCapture(e.pointerId); update(e.pointerId,keysAt(e.clientX,e.clientY)); });
area.addEventListener("pointermove",e=>{ if(fingers.has(e.pointerId)||e.buttons) update(e.pointerId,keysAt(e.clientX,e.clientY)); });
["pointerup","pointercancel"].forEach(t=>area.addEventListener(t,e=>update(e.pointerId,[])));

// Keyboard: arrows, Z=B X=A A=Y S=X, Q=L W=R, Enter=Start, Shift=Select
const KB={ArrowUp:"up",ArrowDown:"down",ArrowLeft:"left",ArrowRight:"right",KeyZ:"b",KeyX:"a",KeyA:"y",KeyS:"x",
  KeyQ:"l",KeyW:"r",Enter:"start",ShiftRight:"select",ShiftLeft:"select"};
addEventListener("keydown",e=>{ if($("#pad").classList.contains("on")&&KB[e.code]){ e.preventDefault(); press(KB[e.code]); } });
addEventListener("keyup",e=>{ if(KB[e.code]) release(KB[e.code]); });

// ---- volume
function showVol(v){ if(v===null||v===undefined){ $("#vol").hidden=true; return; }
  $("#vol").hidden=false; $("#volLevel").textContent="VOL "+v; }
async function loadVol(){ try{ showVol((await (await fetch("/api/volume")).json()).volume); }catch(e){} }
async function stepVol(n){
  const r=await fetch("/api/volume?step="+n,{method:"POST"}); const d=await r.json();
  if(r.ok) showVol(d.volume); else toast(d.error||"Couldn't change the volume");
}
$("#volDown").onclick=()=>stepVol(-5);
$("#volUp").onclick=()=>stepVol(5);

loadSystems();
loadVol();
</script>
</body>
</html>
"""


def main():
    try:
        preconfigure_controller()
    except Exception as e:
        print("Couldn't write the controller layout: %s" % e, flush=True)
    try:
        PAD.open()
    except OSError as e:
        print("Phone controller unavailable: %s" % e, flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print("Whisplay web UI on port %d, roms in %s" % (PORT, ROMS), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
