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
from types import SimpleNamespace


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0):
        self.sent.append((topic, payload))

    def subscribe(self, *a):
        pass


sys.modules["broker"] = types.SimpleNamespace(connect=None)  # demo_server only needs the name at import
import demo_server as ds  # noqa: E402

ds.client = FakeClient()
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
assert call(P + "/api/dose", {"actions": [{"compartment": 1, "quantity": 1}]})[0] == 401
assert call(P + "/api/status")[0] == 401

# fresh code -> session cookie -> app page
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
assert st == 303 and "HttpOnly" in h["Set-Cookie"]
cookie = h["Set-Cookie"].split(";")[0]
assert b"Open the box" in call(P + "/", cookie=cookie)[2]

# bad doses are refused and never published
for bad in ({"actions": []}, {"actions": [{"compartment": 7, "quantity": 1}]},
            {"actions": [{"compartment": 1, "quantity": 11}]},
            {"actions": [{"compartment": 2, "quantity": 1}, {"compartment": 2, "quantity": 1}]},
            {"nope": 1}, {"actions": [{"compartment": "x", "quantity": 1}]}):
    assert call(P + "/api/dose", bad, cookie)[0] == 400, bad
assert ds.client.sent == []

# good dose -> published once; a second one while busy is refused
st, _, body = call(P + "/api/dose", {"actions": [{"compartment": 3, "quantity": 2}, {"compartment": 1, "quantity": 1}]}, cookie)
assert st == 200 and len(ds.client.sent) == 1
topic, payload = ds.client.sent[0]
msg = json.loads(payload)
assert topic == "pills/intake" and [a["compartment"] for a in msg["actions"]] == [1, 3]
assert msg["deviceName"].startswith("Phone ")   # the phone that asked, e.g. "Phone 1 · Windows"
assert call(P + "/api/dose", {"actions": [{"compartment": 1, "quantity": 1}]}, cookie)[0] == 409


def status(s):
    ds.on_message(None, None, SimpleNamespace(payload=json.dumps({"eventid": msg["eventid"], "status": s}).encode()))


status("taken"); status("failed"); status("taken")  # a repeat and a stray copy: the first summary wins
assert json.loads(call(P + "/api/status", cookie=cookie)[2])["dose"]["status"] == "taken"
assert call(P + "/api/dose", {"actions": [{"compartment": 1, "quantity": 1}]}, cookie)[0] == 200  # free again

# presenter controls: pause blocks doses, kick logs every phone out
call(L + "/api/reset", {}); call(L + "/api/toggle", {})
assert call(P + "/api/dose", {"actions": [{"compartment": 1, "quantity": 1}]}, cookie)[0] == 409
call(L + "/api/kick", {})
assert call(P + "/api/status", cookie=cookie)[0] == 401
call(L + "/api/taken", {})
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
c2 = h["Set-Cookie"].split(";")[0]
assert f"Max-Age={ds.state['session_s']}" in h["Set-Cookie"]
ds.sessions[c2.split("=", 1)[1]] = time.time() - 1  # pretend the 2 minutes are over
assert call(P + "/api/status", cookie=c2)[0] == 401
assert ds.client.sent[-1][0] == "pills/test/taken"

# settings: bad values refused and not sent; good ones change new sessions and the lid motion
M = dict(ds.MOTION)
for bad in ({}, {"session_min": "x", "motion": M}, {"session_min": 0.1, "motion": M},
            {"session_min": 2, "motion": {**M, "open": 200}},           # past the servo's 180
            {"session_min": 2, "motion": {**M, "rest": M["open"]}},   # rest not below open: lid would turn the wrong way
            {"session_min": 2, "motion": {**M, "sweep_ms": 10}},
            {"session_min": 2, "motion": {k: v for k, v in M.items() if k != "settle_ms"}}):
    assert call(L + "/api/settings", bad)[0] == 400, bad
assert ds.client.sent[-1][0] == "pills/test/taken"
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "open": 70, "return_ms": 300}})[0] == 200
assert ds.client.sent[-1] == ("pills/test/motion", "70 65 31 500 300 200")
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "open": 150}})[0] == 200  # no 90 cap any more
assert call(L + "/api/settings", {"session_min": 5, "motion": {**M, "close": 40}})[0] == 200  # close may sit past rest
st, h, _ = call(P + f"/?c={ds.code(int(time.time() // ds.WINDOW_S))}")
assert "Max-Age=300" in h["Set-Cookie"]


# QR toggle: app mode points at the MobileApp web version on this laptop, toggling again goes back to the demo
assert call(L + "/api/qr", {})[0] == 200
_, _, b = call(L + "/api/state")
assert json.loads(b)["url"].startswith("http://") and json.loads(b)["url"].endswith(":8090"), b
call(L + "/api/qr", {})
_, _, b = call(L + "/api/state")
assert not (json.loads(b)["url"] or "").endswith(":8090"), b

# new public link: clears the old one (QR hidden) and starts a fresh tunnel; phones can't trigger it
started, real_start, old_url = [], ds.start_tunnel, ds.state["public_url"]
ds.start_tunnel = lambda: started.append(1)
ds.state["public_url"] = "https://old.trycloudflare.com"
assert call(P + "/api/tunnel", {})[0] == 404
assert call(L + "/api/tunnel", {})[0] == 200
time.sleep(0.2)
assert started == [1] and json.loads(call(L + "/api/state")[2])["url"] is None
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
assert ds.client.sent[-1] == ("pills/test/motion", "66 65 31 500 500 200")
assert call(L + "/api/allow", {"id": me["id"], "allow": False})[0] == 200
assert call(P + "/api/motion", {"motion": good}, tc)[0] == 403
assert call(L + "/api/allow", {"id": 9999, "allow": True})[0] == 404

# the phone port must not serve the presenter API (nor the QR toggle)
assert call(P + "/api/qr", {})[0] == 404 and call(P + "/api/allow", {"id": 1, "allow": True})[0] == 404
assert call(P + "/api/state")[0] == 404 and call(P + "/api/toggle", {})[0] == 404
print("all demo_server checks passed")
