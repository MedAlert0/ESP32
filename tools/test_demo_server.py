"""Self-check for demo_server's access rules, with a fake broker (nothing reaches the box).

    python tools/test_demo_server.py
"""
import json
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0):
        self.sent.append((topic, payload))

    def subscribe(self, *a):
        pass


sys.modules["broker"] = types.SimpleNamespace(connect=None, prefix=lambda: "medalert/pillbox1/")  # demo_server only needs the name at import
import demo_server as ds  # noqa: E402

ds.client = FakeClient()
ds.LIDS_OPEN_S = 0.3   # so the auto-close happens during the test
phone = ThreadingHTTPServer(("127.0.0.1", 0), ds.Phone)
presenter = ThreadingHTTPServer(("127.0.0.1", 0), ds.Presenter)
for s in (phone, presenter):
    threading.Thread(target=s.serve_forever, daemon=True).start()
P = f"http://127.0.0.1:{phone.server_port}"
L = f"http://127.0.0.1:{presenter.server_port}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def call(url, data=None, cookie=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 method="POST" if data is not None else "GET")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        r = opener.open(req)
    except urllib.error.HTTPError as e:
        r = e
    return r.status, r.headers, r.read()


# no code / wrong code / expired code -> scan page, no cookie
st, h, body = call(P + "/")
assert st == 200 and b"Scan the QR code" in body
st, h, _ = call(P + "/?c=000000000000")
assert st == 200 and "Set-Cookie" not in h
old = ds.code(int(time.time() // ds.WINDOW_S) - 2)
st, h, _ = call(P + f"/?c={old}")
assert "Set-Cookie" not in h, "a code from two windows ago must not work"
assert call(P + "/api/open", {"compartments": [1]})[0] == 401
assert call(P + "/api/status")[0] == 401

# fresh code -> session cookie -> app page
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
assert st == 303 and "HttpOnly" in h["Set-Cookie"]
cookie = h["Set-Cookie"].split(";")[0]
assert b"Open the box" in call(P + "/", cookie=cookie)[2]

# bad requests are refused and never published
for bad in ({"compartments": []}, {"compartments": [7]}, {"compartments": [0]}, {"compartments": [2, 2]},
            {"compartments": [1, 2, 3, 4, 5, 6, 1]}, {"nope": 1}, {"compartments": ["x"]}, {"compartments": 3}):
    assert call(P + "/api/open", bad, cookie)[0] == 400, bad
assert ds.client.sent == []

# good request -> one command/lids open (no command/dose, so no beeping); a second one while open is refused
st, _, body = call(P + "/api/open", {"compartments": [3, 1]}, cookie)
assert st == 200 and len(ds.client.sent) == 1
topic, payload = ds.client.sent[0]
msg = json.loads(payload)
LIDS = "medalert/pillbox1/command/lids"
assert topic == LIDS and msg["action"] == "open" and msg["compartments"] == [1, 3]
assert msg["sentAt"].endswith("Z") and "deviceName" not in msg
assert call(P + "/api/open", {"compartments": [2]}, cookie)[0] == 409
assert json.loads(call(P + "/api/status", cookie=cookie)[2])["lids"] == {"compartments": [1, 3], "open": True}

# the lids close by themselves, exactly once, and the box is free again
time.sleep(ds.LIDS_OPEN_S + 0.3)
closes = lambda: [p for t, p in ds.client.sent if t == LIDS and json.loads(p)["action"] == "close"]
assert json.loads(closes()[-1])["compartments"] == [1, 3] and len(closes()) == 1
assert json.loads(call(P + "/api/status", cookie=cookie)[2])["lids"]["open"] is False
assert call(P + "/api/open", {"compartments": [2]}, cookie)[0] == 200

# presenter closes early: one close, and the timer that fires later doesn't send a second one
assert call(L + "/api/close", {})[0] == 200
assert json.loads(ds.client.sent[-1][1]) | {"sentAt": 0} == {"action": "close", "compartments": [2], "sentAt": 0}
time.sleep(ds.LIDS_OPEN_S + 0.3)
assert len(closes()) == 2
assert all(t in (LIDS, "medalert/pillbox1/dev/motion") for t, _ in ds.client.sent)

# presenter controls: pause blocks opening, kick logs every phone out
call(L + "/api/toggle", {})
assert call(P + "/api/open", {"compartments": [1]}, cookie)[0] == 409
call(L + "/api/toggle", {})
call(L + "/api/kick", {})
assert call(P + "/api/status", cookie=cookie)[0] == 401
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
c2 = h["Set-Cookie"].split(";")[0]
assert f"Max-Age={ds.state['session_s']}" in h["Set-Cookie"]
ds.sessions[c2.split("=", 1)[1]] = time.time() - 1  # pretend the 2 minutes are over
assert call(P + "/api/status", cookie=c2)[0] == 401

# settings: bad values refused and not sent; good ones change new sessions and the lid motion
M = dict(ds.MOTION)
sent_before = len(ds.client.sent)
for bad in ({}, {"session_min": "x", "motion": M}, {"session_min": 0.1, "motion": M},
            {"session_min": 2, "motion": {**M, "open": 200}},           # past the servo's 180
            {"session_min": 2, "motion": {**M, "rest": M["open"]}},   # rest not below open: lid would turn the wrong way
            {"session_min": 2, "motion": {**M, "sweep_ms": 10}},
            {"session_min": 2, "motion": {**M, "close_ms": 5000}},
            {"session_min": 2, "motion": {k: v for k, v in M.items() if k != "settle_ms"}}):
    assert call(L + "/api/settings", bad)[0] == 400, bad
assert len(ds.client.sent) == sent_before
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "open": 70, "return_ms": 300, "stay_open": 0}})[0] == 200
assert ds.client.sent[-1] == ("medalert/pillbox1/dev/motion", "70 65 31 500 300 200 500 0")
assert call(L + "/api/settings", {"session_min": 2, "motion": {**M, "stay_open": 2}})[0] == 400
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "stay_open": 1}})[0] == 200
assert ds.client.sent[-1] == ("medalert/pillbox1/dev/motion", "135 65 31 500 500 200 500 1")
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "open": 150}})[0] == 200  # no 90 cap any more
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "close": 40}})[0] == 200  # close may sit past rest
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
assert "Max-Age=300" in h["Set-Cookie"]


# QR toggle: app mode points at the MobileApp's own tunnel (hidden until it's up), toggling again goes back to the demo
assert call(L + "/api/qr", {})[0] == 200
assert json.loads(call(L + "/api/state")[2])["url"] is None
ds.state["expo_url"] = "https://app.trycloudflare.com"
assert json.loads(call(L + "/api/state")[2])["url"] == "https://app.trycloudflare.com"
call(L + "/api/qr", {})
_, _, b = call(L + "/api/state")
assert "app.trycloudflare" not in (json.loads(b)["url"] or ""), b

# new public link: clears both old links (QR hidden) and starts fresh tunnels; phones can't trigger it
started, real_start, old_url = [], ds.start_tunnel, ds.state["public_url"]
ds.start_tunnel = lambda key="public_url", port=None: started.append(key)
ds.state["public_url"] = "https://old.trycloudflare.com"
assert call(P + "/api/tunnel", {})[0] == 404
assert call(L + "/api/tunnel", {})[0] == 200
time.sleep(0.2)
assert sorted(started) == ["expo_url", "public_url"] and json.loads(call(L + "/api/state")[2])["url"] is None
assert ds.state["expo_url"] is None
ds.start_tunnel, ds.state["public_url"] = real_start, old_url

# tuning rights: a normal phone can't tune, an allowed one can, and losing the right stops it again
_, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
tc = h["Set-Cookie"].split(";")[0]
good = {**ds.MOTION, "open": 66}
assert call(P + "/api/motion", {"motion": good}, tc)[0] == 403
me = [p for p in json.loads(call(L + "/api/state")[2])["phones"] if not p["tuner"]][-1]
assert "phone" in me["name"].lower() and "s=" not in json.dumps(me)     # no cookie values on the presenter
assert call(L + "/api/allow", {"id": me["id"], "allow": True})[0] == 200
st, h, b = call(P + "/api/status", cookie=tc)
assert json.loads(b)["tuner"] and "Max-Age=" in h["Set-Cookie"]           # cookie kept alive past 2 min
assert int(h["Set-Cookie"].split("Max-Age=")[1].split(";")[0]) > 60 * 60
assert call(P + "/api/motion", {"motion": {**good, "rest": 80}}, tc)[0] == 400   # still checked
assert call(P + "/api/motion", {"motion": good}, tc)[0] == 200
assert ds.client.sent[-1] == ("medalert/pillbox1/dev/motion", "66 65 31 500 500 200 500 1")
assert call(L + "/api/allow", {"id": me["id"], "allow": False})[0] == 200
assert call(P + "/api/motion", {"motion": good}, tc)[0] == 403
assert call(L + "/api/allow", {"id": 9999, "allow": True})[0] == 404

# openings per phone: the limit holds, rescanning doesn't reset it, a tuning phone has none
assert call(L + "/api/settings", {"session_min": 5, "max_opens": 0, "motion": M})[0] == 400
assert call(L + "/api/settings", {"session_min": 5, "max_opens": 2, "motion": M})[0] == 200
_, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
oc = h["Set-Cookie"].split(";")[0]
for left in (2, 1):
    assert json.loads(call(P + "/api/status", cookie=oc)[2])["opens_left"] == left
    assert call(P + "/api/open", {"compartments": [4]}, oc)[0] == 200
    time.sleep(ds.LIDS_OPEN_S + 0.3)
assert call(P + "/api/open", {"compartments": [4]}, oc)[0] == 429
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}", cookie=oc)
assert st == 303 and "Set-Cookie" not in h                                  # same session, still used up
assert call(P + "/api/open", {"compartments": [4]}, oc)[0] == 429
me = next(p for p in json.loads(call(L + "/api/state")[2])["phones"] if p.get("opens") == 2)
call(L + "/api/allow", {"id": me["id"], "allow": True})
assert call(P + "/api/open", {"compartments": [4]}, oc)[0] == 200

# the phone port must not serve the presenter API (nor the QR toggle)
assert call(P + "/api/qr", {})[0] == 404 and call(P + "/api/allow", {"id": 1, "allow": True})[0] == 404
assert call(P + "/api/state")[0] == 404 and call(P + "/api/toggle", {})[0] == 404
print("all demo_server checks passed")
