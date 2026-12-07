"""Presentation demo: people scan a QR code and open the pill box from their own phone.

Only people in the room get in: the QR code on the presenter page holds a code that
changes every 30 s and is accepted for one more window. Scanning gives that phone a
short session (2 minutes, changeable on the presenter page) with a few box openings
(MAX_OPENS, also changeable); scanning again while the session lives doesn't reset them. The broker login stays on this laptop; phones only talk to this
server, which checks every request and opens one set of lids at a time (command/lids, so the box doesn't beep),
then closes them again after LIDS_OPEN_S.

    python tools/demo_server.py
    phone page      :8000  (put online by a Cloudflare quick tunnel, see below)
    presenter page  http://localhost:8001  (this laptop only: QR code, on/off, close lids, log)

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

from broker import connect, prefix

HERE = Path(__file__).resolve().parent
PHONE_PORT, PRESENTER_PORT = 8000, 8001
KEY = rnd.token_bytes(32)      # new on every start, so old QR codes and sessions die with the server
WINDOW_S = 30                  # one QR code per window; accepted for this window and the previous one
SESSION_S = 2 * 60             # default; a phone must rescan after this
# Lid motion, same defaults and limits as main.cpp (LID_* / *_MS and motionOk); order matters for the payload.
# sweep_ms = open sweep, close_ms = close sweep; stay_open: 1 = the horn stays at `open` instead of returning to rest.
MOTION = {"open": 135, "rest": 65, "close": 31, "sweep_ms": 500, "return_ms": 500, "settle_ms": 200,
          "close_ms": 500, "stay_open": 1}  # tuned on the real box; same as main.cpp
MOTION_LIMITS = {"open": (1, 180), "rest": (0, 179), "close": (0, 180), "sweep_ms": (50, 3000),
                 "return_ms": (50, 3000), "settle_ms": (0, 1000), "close_ms": (50, 3000), "stay_open": (0, 1)}
MAX_OPENS = 3                  # default openings per phone session; phones allowed to tune have no limit
LIDS_OPEN_S = 10               # lids close by themselves after this, then the next phone can go

lock = threading.Lock()
sessions = {}                  # cookie value -> expiry time
phones = {}                    # cookie value -> {"id", "name", "tuner"}; the presenter only ever sees the id
TUNER_S = 2 * 60 * 60          # a phone allowed to tune keeps its session this long, so the right doesn't vanish
next_phone = [1]
state = {"enabled": True, "public_url": None, "expo_url": None, "lids": None, "log": [],
         "session_s": SESSION_S, "max_opens": MAX_OPENS, "motion": dict(MOTION),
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
    lids = state["lids"]
    return bool(lids) and not lids["closed"]


def on_connect(c, *_):
    with lock:
        log("broker connected")


def on_message(*_):
    pass   # the box doesn't report lid moves, so there is nothing to listen to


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
    client.publish(prefix() + "dev/motion", " ".join(str(m[k]) for k in MOTION), qos=1)
    log(f"{who}: motion {' '.join(f'{k}={v}' for k, v in m.items())}")
    return None


def device(ua):
    for word in ("iPhone", "iPad", "Android", "Windows", "Mac"):
        if word in ua:
            return word
    return "phone"


def parse_compartments(body):
    """Returns a sorted list of compartments 1-6 (no duplicates), or None if the request is not valid."""
    try:
        comps = [int(c) for c in body["compartments"]]
    except (KeyError, TypeError, ValueError):
        return None
    if not 1 <= len(comps) <= 6 or len(set(comps)) != len(comps) or not all(1 <= c <= 6 for c in comps):
        return None
    return sorted(comps)


def letters(comps):
    return "+".join("ABCDEF"[c - 1] for c in comps)


def publish_lids(action, comps):
    sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    client.publish(prefix() + "command/lids", json.dumps({"action": action, "compartments": comps, "sentAt": sent_at}), qos=1)


def open_lids(comps, who):
    """Same message as the backend's command/lids (mqtt-spec.md). Call with lock held."""
    lids = {"compartments": comps, "closed": False}
    publish_lids("open", comps)
    state["lids"] = lids
    log(f"{who}: open {letters(comps)}")
    threading.Timer(LIDS_OPEN_S, auto_close, args=(lids,)).start()


def close_lids(lids, who):
    """Closes these lids once; closing them again does nothing. Call with lock held."""
    if lids["closed"]:
        return
    lids["closed"] = True
    publish_lids("close", lids["compartments"])
    log(f"{who}: close {letters(lids['compartments'])}")


def auto_close(lids):
    with lock:
        close_lids(lids, "demo")


def public_state():
    lids = state["lids"]
    return {"enabled": state["enabled"], "busy": busy(),
            "lids": lids and {"compartments": lids["compartments"], "open": not lids["closed"]}}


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
                if self.has_session():   # rescanning keeps the session, so it can't reset the open count
                    return self.reply(303, headers={"Location": "/"})
                s = rnd.token_urlsafe(18)
                with lock:
                    n = state["session_s"]
                    sessions[s] = time.time() + n
                    pid, next_phone[0] = next_phone[0], next_phone[0] + 1
                    phones[s] = {"id": pid, "name": f"Phone {pid} · {device(self.headers.get('User-Agent', ''))}",
                                 "tuner": False, "opens": 0}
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
                    out["opens_left"] = max(0, state["max_opens"] - p.get("opens", 0))
                    return self.json(200, out)
                out["motion"] = state["motion"]
                # the cookie was issued for 2 minutes; keep it alive as long as the server-side session
                left = max(1, round(sessions[s] - time.time()))
                return self.reply(200, json.dumps(out).encode(), "application/json",
                                  {"Set-Cookie": f"s={s}; Max-Age={left}; Path=/; HttpOnly; SameSite=Lax"})
        self.reply(404, b"not found")

    def do_POST(self):
        if self.path not in ("/api/open", "/api/motion"):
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
        comps = parse_compartments(body) if body is not None else None
        if comps is None:
            return self.json(400, {"error": "Pick 1 to 6 boxes"})
        with lock:
            if not state["enabled"]:
                return self.json(409, {"error": "The demo is paused"})
            if busy():
                return self.json(409, {"error": f"Boxes are open, they close within {LIDS_OPEN_S} s"})
            p = phones.get(s, {})
            if not p.get("tuner") and p.get("opens", 0) >= state["max_opens"]:
                return self.json(429, {"error": "You've used all your openings, thanks for trying!"})
            p["opens"] = p.get("opens", 0) + 1
            open_lids(comps, p.get("name", "phone"))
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
                    url = state["expo_url"]   # None until its tunnel answers, so the QR stays hidden till then
                return self.json(200, {**public_state(), "url": url, "public_url": state["public_url"],
                                       "next_code_in": round(WINDOW_S - time.time() % WINDOW_S),
                                       "sessions": len(sessions), "log": state["log"][-40:],
                                       "session_min": state["session_s"] / 60, "max_opens": state["max_opens"], "motion": state["motion"],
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
                max_opens = body.get("max_opens", state["max_opens"])
                if type(max_opens) is not int or not 1 <= max_opens <= 50:
                    return self.json(400, {"error": "openings per phone 1-50"})
                err = set_motion(body.get("motion"), "presenter")
                if err:
                    return self.json(400, {"error": err})
                state["session_s"], state["max_opens"] = session_s, max_opens
                log(f"presenter: phone session {session_s}s (new scans), {max_opens} openings per phone")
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
            elif self.path == "/api/close":
                if state["lids"]:
                    close_lids(state["lids"], "presenter")
            elif self.path == "/api/tunnel":
                # quick tunnels drop now and then (network change, Cloudflare side); this swaps in a fresh one
                state["public_url"] = state["expo_url"] = None   # hides the QR until the new links are up
                start_tunnels()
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


tunnel = {}  # state key -> the running cloudflared, so a new link can replace it


def start_tunnel(key="public_url", port=PHONE_PORT):
    """One quick tunnel per page: "public_url" = the demo phone page, "expo_url" = the MobileApp web version."""
    # PATH first; then next to this file; then winget's install folder (shells opened before the install miss it on PATH)
    spots = [HERE / "cloudflared.exe", Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe")]
    exe = shutil.which("cloudflared") or next((str(x) for x in spots if x.exists()), None)
    if not exe:
        with lock:
            state[key] = f"http://{lan_ip()}:{port}"
            log(f"no cloudflared: {key} is {state[key]} (same Wi-Fi only)")
        return
    if tunnel.get(key):
        tunnel[key].terminate()
    p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{port}"],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
    tunnel[key] = p
    atexit.register(p.terminate)
    found = False
    for line in p.stderr:  # keep reading so the pipe never fills up
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m and not found:
            found = True
            threading.Thread(target=publish_when_live, args=(m.group(0), p, key), daemon=True).start()


def start_tunnels():
    threading.Thread(target=start_tunnel, daemon=True).start()
    threading.Thread(target=start_tunnel, args=("expo_url", EXPO_PORT), daemon=True).start()


def publish_when_live(url, p, key):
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
        if tunnel.get(key) is p and not state[key]:   # a replaced tunnel never sets its old link
            state[key] = url
            log(f"{'app' if key == 'expo_url' else 'demo'} online at {url}")


def main():
    global client
    client, host = connect("demo", on_connect, on_message)
    phone = ThreadingHTTPServer(("0.0.0.0", PHONE_PORT), Phone)
    presenter = ThreadingHTTPServer(("127.0.0.1", PRESENTER_PORT), Presenter)  # never reachable from phones
    threading.Thread(target=phone.serve_forever, daemon=True).start()
    start_tunnels()
    print(f"broker {host}\npresenter page: http://localhost:{PRESENTER_PORT}  (Ctrl+C to stop)")
    try:
        presenter.serve_forever()
    except KeyboardInterrupt:
        pass
    client.loop_stop()


if __name__ == "__main__":
    main()
