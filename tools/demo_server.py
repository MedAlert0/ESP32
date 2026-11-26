"""Presentation demo: people scan a QR code and open the pill box from their own phone.

Only people in the room get in: the QR code on the presenter page holds a code that
changes every 30 s and is accepted for one more window. Scanning gives that phone a
short session (2 minutes, changeable on the presenter page). The broker login stays on this laptop; phones only talk to this
server, which checks every request and runs one dose at a time.

    python tools/demo_server.py
    phone page      :8000  (put online by a Cloudflare quick tunnel, see below)
    presenter page  http://localhost:8001  (this laptop only: QR code, on/off, Taken, log)

If cloudflared.exe is on PATH or next to this file, it is started automatically and its
https://....trycloudflare.com address goes into the QR code. Without it the QR code
points at this laptop's own address, which only works on the same Wi-Fi.
Stop the server (Ctrl+C) and the link, the codes and every session are gone.
"""
import atexit
import hashlib
import hmac
import json
import re
import secrets as rnd
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from broker import connect

HERE = Path(__file__).resolve().parent
PHONE_PORT, PRESENTER_PORT = 8000, 8001
KEY = rnd.token_bytes(32)      # new on every start, so old QR codes and sessions die with the server
WINDOW_S = 30                  # one QR code per window; accepted for this window and the previous one
SESSION_S = 2 * 60             # default; a phone must rescan after this
# Lid motion, same defaults and limits as main.cpp (LID_* / *_MS and motionOk); order matters for the payload.
MOTION = {"open": 58, "rest": 20, "close": 5, "sweep_ms": 500, "return_ms": 200, "settle_ms": 200}
MOTION_LIMITS = {"open": (1, 90), "rest": (1, 89), "close": (0, 88),
                 "sweep_ms": (50, 3000), "return_ms": (50, 3000), "settle_ms": (0, 1000)}
DOSE_TIMEOUT_S = 180           # free the box if nobody presses Taken
FINAL = ("taken", "partial", "failed")   # the box sends one summary when the dose ends

lock = threading.Lock()
sessions = {}                  # cookie value -> expiry time
state = {"enabled": True, "public_url": None, "dose": None, "log": [],
         "session_s": SESSION_S, "motion": dict(MOTION),
         "qr": "demo"}                          # "expo" = QR opens the MobileApp in Expo Go instead
EXPO_PORT = 8081               # `npx expo start` in the MobileApp repo
client = None


def code(window):
    return hmac.new(KEY, str(window).encode(), hashlib.sha256).hexdigest()[:12]


def code_ok(c):
    w = int(time.time() // WINDOW_S)
    return any(hmac.compare_digest(c, code(x)) for x in (w, w - 1))


def log(line):
    state["log"] = (state["log"] + [f"{datetime.now():%H:%M:%S}  {line}"])[-300:]


def busy():
    d = state["dose"]
    return bool(d) and d["status"] == "sent" and time.time() - d["at"] < DOSE_TIMEOUT_S


def on_connect(c, *_):
    with lock:
        log("broker connected")
    c.subscribe("pills/status", 1)


def on_message(c, userdata, msg):
    try:
        m = json.loads(msg.payload)
    except ValueError:
        return
    with lock:
        d = state["dose"]
        s = m.get("status")
        # QoS 1 can repeat a message: only the first summary counts.
        if d and m.get("eventid") == d["eventid"] and s in FINAL and d["status"] == "sent":
            d["status"] = s
            log(f"box: {s} (event {d['eventid']})")


def parse_actions(body):
    """Returns a clean action list, or None if the request is not a valid dose."""
    try:
        actions = [{"compartment": int(a["compartment"]), "quantity": int(a["quantity"])} for a in body["actions"]]
    except (KeyError, TypeError, ValueError):
        return None
    comps = [a["compartment"] for a in actions]
    if not 1 <= len(actions) <= 6 or len(set(comps)) != len(comps):
        return None
    if not all(1 <= a["compartment"] <= 6 and 1 <= a["quantity"] <= 10 for a in actions):
        return None
    return sorted(actions, key=lambda a: a["compartment"])


def start_dose(actions):
    d = {"eventid": int(time.time()), "actions": actions, "status": "sent", "at": time.time()}
    msg = {"eventid": d["eventid"], "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "safeTimeframeMinutes": 30, "actions": actions}
    client.publish("pills/intake", json.dumps(msg), qos=1)
    state["dose"] = d
    letters = "+".join("ABCDEF"[a["compartment"] - 1] for a in actions)
    log(f"dose {d['eventid']}: {letters}")


def public_state():
    d = state["dose"]
    return {"enabled": state["enabled"], "busy": busy(),
            "dose": d and {"actions": d["actions"], "status": d["status"] if busy() or d["status"] != "sent" else "timeout"}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the console quiet
        pass

    def reply(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, obj):
        self.reply(status, json.dumps(obj).encode(), "application/json")

    def page(self, name):
        self.reply(200, (HERE / "demo_pages" / name).read_bytes(), "text/html; charset=utf-8")

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4000:
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None


class Phone(Handler):
    def has_session(self):
        c = SimpleCookie(self.headers.get("Cookie", "")).get("s")
        with lock:
            now = time.time()
            for k in [k for k, exp in sessions.items() if exp < now]:
                del sessions[k]
            return bool(c) and c.value in sessions

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            c = parse_qs(u.query).get("c", [""])[0]
            if c and code_ok(c):
                s = rnd.token_urlsafe(18)
                with lock:
                    n = state["session_s"]
                    sessions[s] = time.time() + n
                cookie = f"s={s}; Max-Age={n}; Path=/; HttpOnly; SameSite=Lax"
                return self.reply(303, headers={"Location": "/", "Set-Cookie": cookie})
            return self.page("phone.html" if self.has_session() else "scan.html")
        if u.path == "/api/status":
            if not self.has_session():
                return self.json(401, {"error": "Scan the QR code on the screen"})
            with lock:
                return self.json(200, public_state())
        self.reply(404, b"not found")

    def do_POST(self):
        if self.path != "/api/dose":
            return self.reply(404, b"not found")
        if not self.has_session():
            return self.json(401, {"error": "Scan the QR code on the screen"})
        body = self.body()
        actions = parse_actions(body) if body is not None else None
        if actions is None:
            return self.json(400, {"error": "Pick 1 to 6 boxes with 1 to 10 pills"})
        with lock:
            if not state["enabled"]:
                return self.json(409, {"error": "The demo is paused"})
            if busy():
                return self.json(409, {"error": "Someone else's dose is running, wait for Taken"})
            start_dose(actions)
            return self.json(200, public_state())


class Presenter(Handler):
    def do_GET(self):
        u = urlparse(self.path).path
        if u == "/":
            return self.page("presenter.html")
        if u == "/api/state":
            with lock:
                w = int(time.time() // WINDOW_S)
                url = f"{state['public_url']}/?c={code(w)}" if state["public_url"] else None
                if state["qr"] == "expo":
                    url = f"exp://{lan_ip()}:{EXPO_PORT}"   # shortcut: same Wi-Fi only; use `expo start --tunnel` + its URL to go wider
                return self.json(200, {**public_state(), "url": url, "public_url": state["public_url"],
                                       "next_code_in": round(WINDOW_S - time.time() % WINDOW_S),
                                       "sessions": len(sessions), "log": state["log"][-40:],
                                       "session_min": state["session_s"] / 60, "motion": state["motion"],
                                       "qr": state["qr"]})
        self.reply(404, b"not found")

    def do_POST(self):
        body = self.body() or {}
        with lock:
            if self.path == "/api/settings":
                try:
                    session_s = round(float(body["session_min"]) * 60)
                    m = {k: int(body["motion"][k]) for k in MOTION}
                except (KeyError, TypeError, ValueError):
                    return self.json(400, {"error": "numbers please"})
                if not 30 <= session_s <= 30 * 60:
                    return self.json(400, {"error": "phone session 0.5-30 min"})
                bad = [k for k, (lo, hi) in MOTION_LIMITS.items() if not lo <= m[k] <= hi]
                if bad or not m["close"] < m["rest"] < m["open"]:
                    return self.json(400, {"error": f"out of range: {', '.join(bad) or 'angles must be close < rest < open'}"})
                state["session_s"], state["motion"] = session_s, m
                client.publish("pills/test/motion", " ".join(str(m[k]) for k in MOTION), qos=1)
                log(f"presenter: phone session {session_s}s (new scans), motion {m}")
            elif self.path == "/api/toggle":
                state["enabled"] = not state["enabled"]
                log("demo " + ("on" if state["enabled"] else "paused"))
            elif self.path == "/api/qr":
                state["qr"] = "demo" if state["qr"] == "expo" else "expo"
                log(f"presenter: QR now opens the {'Expo app' if state['qr'] == 'expo' else 'demo page'}")
            elif self.path == "/api/taken":
                client.publish("pills/test/taken", "1", qos=0)
                log("presenter: Taken")
            elif self.path == "/api/reset":
                state["dose"] = None
                log("presenter: box marked free")
            elif self.path == "/api/kick":
                sessions.clear()
                log("presenter: all phones logged out")
            else:
                return self.reply(404, b"not found")
        self.json(200, {"ok": True})


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 80))  # no packet is sent; this only picks the outgoing interface
        return s.getsockname()[0]


def start_tunnel():
    # PATH first; then next to this file; then winget's install folder (shells opened before the install miss it on PATH)
    spots = [HERE / "cloudflared.exe", Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe")]
    exe = shutil.which("cloudflared") or next((str(x) for x in spots if x.exists()), None)
    if not exe:
        with lock:
            state["public_url"] = f"http://{lan_ip()}:{PHONE_PORT}"
            log(f"no cloudflared: QR points at {state['public_url']} (same Wi-Fi only)")
        return
    p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{PHONE_PORT}"],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
    atexit.register(p.terminate)
    for line in p.stderr:  # keep reading so the pipe never fills up
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m and not state["public_url"]:
            with lock:
                state["public_url"] = m.group(0)
                log(f"online at {m.group(0)}")


def main():
    global client
    client, host = connect("demo", on_connect, on_message)
    phone = ThreadingHTTPServer(("0.0.0.0", PHONE_PORT), Phone)
    presenter = ThreadingHTTPServer(("127.0.0.1", PRESENTER_PORT), Presenter)  # never reachable from phones
    threading.Thread(target=phone.serve_forever, daemon=True).start()
    threading.Thread(target=start_tunnel, daemon=True).start()
    print(f"broker {host}\npresenter page: http://localhost:{PRESENTER_PORT}  (Ctrl+C to stop)")
    try:
        presenter.serve_forever()
    except KeyboardInterrupt:
        pass
    client.loop_stop()


if __name__ == "__main__":
    main()
