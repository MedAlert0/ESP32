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
import urllib.request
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
MOTION = {"open": 172, "rest": 65, "close": 31, "sweep_ms": 500, "return_ms": 500, "settle_ms": 200}  # tuned on the real box; same as main.cpp
MOTION_LIMITS = {"open": (1, 180), "rest": (0, 179), "close": (0, 180),
                 "sweep_ms": (50, 3000), "return_ms": (50, 3000), "settle_ms": (0, 1000)}
DOSE_TIMEOUT_S = 180           # free the box if nobody presses Taken
FINAL = ("taken", "partial", "failed")   # the box sends one summary when the dose ends

lock = threading.Lock()
sessions = {}                  # cookie value -> expiry time
phones = {}                    # cookie value -> {"id", "name", "tuner"}; the presenter only ever sees the id
TUNER_S = 2 * 60 * 60          # a phone allowed to tune keeps its session this long, so the right doesn't vanish
next_phone = [1]
state = {"enabled": True, "public_url": None, "dose": None, "log": [],
         "session_s": SESSION_S, "motion": dict(MOTION),
         "qr": "demo"}                          # "expo" = QR opens the MobileApp (web version) in the phone's browser instead
EXPO_PORT = 8090               # `npm run demo` in the MobileApp repo; not 8081, Expo Go grabs links on that port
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


def set_motion(raw, who):
    """Check and send a lid motion. Returns an error string, or None when it went out. Call with lock held."""
    try:
        m = {k: int(raw[k]) for k in MOTION}
    except (KeyError, TypeError, ValueError):
        return "numbers please"
    bad = [k for k, (lo, hi) in MOTION_LIMITS.items() if not lo <= m[k] <= hi]
    if bad or not m["rest"] < m["open"]:
        return f"out of range: {', '.join(bad) or 'rest must be below open'}"
    state["motion"] = m
    client.publish("pills/test/motion", " ".join(str(m[k]) for k in MOTION), qos=1)
    log(f"{who}: motion {' '.join(f'{k}={v}' for k, v in m.items())}")
    return None


def device(ua):
    for word in ("iPhone", "iPad", "Android", "Windows", "Mac"):
        if word in ua:
            return word
    return "phone"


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


def start_dose(actions, who):
    d = {"eventid": int(time.time()), "actions": actions, "status": "sent", "at": time.time()}
    msg = {"deviceName": who, "eventid": d["eventid"], "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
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
        """The phone's cookie value if its session is live, else None."""
        c = SimpleCookie(self.headers.get("Cookie", "")).get("s")
        with lock:
            now = time.time()
            for k in [k for k, exp in sessions.items() if exp < now]:
                del sessions[k]
                phones.pop(k, None)
            return c.value if c and c.value in sessions else None

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            c = parse_qs(u.query).get("c", [""])[0]
            if c and code_ok(c):
                s = rnd.token_urlsafe(18)
                with lock:
                    n = state["session_s"]
                    sessions[s] = time.time() + n
                    pid, next_phone[0] = next_phone[0], next_phone[0] + 1
                    phones[s] = {"id": pid, "name": f"Phone {pid} · {device(self.headers.get('User-Agent', ''))}",
                                 "tuner": False}
                    log(f"{phones[s]['name']} scanned in")
                cookie = f"s={s}; Max-Age={n}; Path=/; HttpOnly; SameSite=Lax"
                return self.reply(303, headers={"Location": "/", "Set-Cookie": cookie})
            return self.page("phone.html" if self.has_session() else "scan.html")
        if u.path == "/api/status":
            s = self.has_session()
            if not s:
                return self.json(401, {"error": "Scan the QR code on the screen"})
            with lock:
                p = phones.get(s, {})
                out = {**public_state(), "name": p.get("name"), "tuner": p.get("tuner", False)}
                if not out["tuner"]:
                    return self.json(200, out)
                out["motion"] = state["motion"]
                # the cookie was issued for 2 minutes; keep it alive as long as the server-side session
                left = max(1, round(sessions[s] - time.time()))
                return self.reply(200, json.dumps(out).encode(), "application/json",
                                  {"Set-Cookie": f"s={s}; Max-Age={left}; Path=/; HttpOnly; SameSite=Lax"})
        self.reply(404, b"not found")

    def do_POST(self):
        if self.path not in ("/api/dose", "/api/motion"):
            return self.reply(404, b"not found")
        s = self.has_session()
        if not s:
            return self.json(401, {"error": "Scan the QR code on the screen"})
        body = self.body()
        if self.path == "/api/motion":
            with lock:
                p = phones.get(s)
                if not p or not p["tuner"]:   # checked here, not just hidden on the page
                    return self.json(403, {"error": "The presenter hasn't allowed this phone to tune"})
                err = set_motion((body or {}).get("motion"), p["name"])
                return self.json(400, {"error": err}) if err else self.json(200, {"motion": state["motion"]})
        actions = parse_actions(body) if body is not None else None
        if actions is None:
            return self.json(400, {"error": "Pick 1 to 6 boxes with 1 to 10 pills"})
        with lock:
            if not state["enabled"]:
                return self.json(409, {"error": "The demo is paused"})
            if busy():
                return self.json(409, {"error": "Someone else's dose is running, wait for Taken"})
            start_dose(actions, phones.get(s, {}).get("name", "phone"))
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
                    url = f"http://{lan_ip()}:{EXPO_PORT}"   # shortcut: same Wi-Fi only; use `expo start --tunnel` + its URL to go wider
                return self.json(200, {**public_state(), "url": url, "public_url": state["public_url"],
                                       "next_code_in": round(WINDOW_S - time.time() % WINDOW_S),
                                       "sessions": len(sessions), "log": state["log"][-40:],
                                       "session_min": state["session_s"] / 60, "motion": state["motion"],
                                       "phones": [{**p, "left_s": round(sessions[k] - time.time())}
                                                  for k, p in phones.items() if k in sessions],
                                       "qr": state["qr"]})
        self.reply(404, b"not found")

    def do_POST(self):
        body = self.body() or {}
        with lock:
            if self.path == "/api/settings":
                try:
                    session_s = round(float(body["session_min"]) * 60)
                except (KeyError, TypeError, ValueError):
                    return self.json(400, {"error": "numbers please"})
                if not 30 <= session_s <= 30 * 60:
                    return self.json(400, {"error": "phone session 0.5-30 min"})
                err = set_motion(body.get("motion"), "presenter")
                if err:
                    return self.json(400, {"error": err})
                state["session_s"] = session_s
                log(f"presenter: phone session {session_s}s (new scans)")
            elif self.path == "/api/allow":
                k = next((k for k, p in phones.items() if p["id"] == body.get("id")), None)
                if k is None or k not in sessions:
                    return self.json(404, {"error": "That phone is gone"})
                p = phones[k]
                p["tuner"] = bool(body.get("allow"))
                if p["tuner"]:
                    sessions[k] = max(sessions[k], time.time() + TUNER_S)
                log(f"presenter: {p['name']} {'may tune' if p['tuner'] else 'may no longer tune'}")
            elif self.path == "/api/toggle":
                state["enabled"] = not state["enabled"]
                log("demo " + ("on" if state["enabled"] else "paused"))
            elif self.path == "/api/qr":
                state["qr"] = "demo" if state["qr"] == "expo" else "expo"
                log(f"presenter: QR now opens the {'Expo app' if state['qr'] == 'expo' else 'demo page'}")
            elif self.path == "/api/taken":
                client.publish("pills/test/taken", json.dumps({"deviceName": "laptop"}), qos=0)
                log("presenter: Taken")
            elif self.path == "/api/reset":
                state["dose"] = None
                log("presenter: box marked free")
            elif self.path == "/api/tunnel":
                # quick tunnels drop now and then (network change, Cloudflare side); this swaps in a fresh one
                state["public_url"] = None   # hides the QR until the new link is up
                threading.Thread(target=start_tunnel, daemon=True).start()
                log("presenter: getting a new public link")
            elif self.path == "/api/kick":
                sessions.clear()
                phones.clear()
                log("presenter: all phones logged out")
            else:
                return self.reply(404, b"not found")
        self.json(200, {"ok": True})


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 80))  # no packet is sent; this only picks the outgoing interface
        return s.getsockname()[0]


tunnel = [None]  # the running cloudflared, so a new link can replace it


def start_tunnel():
    # PATH first; then next to this file; then winget's install folder (shells opened before the install miss it on PATH)
    spots = [HERE / "cloudflared.exe", Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe")]
    exe = shutil.which("cloudflared") or next((str(x) for x in spots if x.exists()), None)
    if not exe:
        with lock:
            state["public_url"] = f"http://{lan_ip()}:{PHONE_PORT}"
            log(f"no cloudflared: QR points at {state['public_url']} (same Wi-Fi only)")
        return
    if tunnel[0]:
        tunnel[0].terminate()
    p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{PHONE_PORT}"],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
    tunnel[0] = p
    atexit.register(p.terminate)
    found = False
    for line in p.stderr:  # keep reading so the pipe never fills up
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m and not found:
            found = True
            threading.Thread(target=publish_when_live, args=(m.group(0), p), daemon=True).start()


def publish_when_live(url, p):
    # cloudflared prints the link before its name exists in DNS; a phone (or this laptop) that looks it up
    # too early remembers "no such host" for minutes. Ask Cloudflare's DNS directly until it answers.
    q = urllib.request.Request(f"https://cloudflare-dns.com/dns-query?name={urlparse(url).hostname}&type=A",
                               headers={"accept": "application/dns-json"})
    for _ in range(60):
        try:
            with urllib.request.urlopen(q, timeout=5) as r:
                if json.load(r).get("Answer"):
                    break
        except (OSError, ValueError):
            pass
        time.sleep(1)
    with lock:
        if tunnel[0] is p and not state["public_url"]:   # a replaced tunnel never sets its old link
            state["public_url"] = url
            log(f"online at {url}")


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
