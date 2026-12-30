import json, os, sys, threading, importlib.util, urllib.request, urllib.error, tempfile
from http.server import ThreadingHTTPServer
spec_ = importlib.util.spec_from_file_location("b", sys.argv[1]); B = importlib.util.module_from_spec(spec_); spec_.loader.exec_module(B)
calls = []
MODE = {"bt": "proposal", "pilot": True}
def fake_call(m, p, body=None, timeout=90):
    calls.append((m, p, body))
    if m == "GET" and p.startswith("/v1/Itineraries/0000"): return 200, {}
    if m == "POST" and p == "/v1/Itineraries":
        return 200, {"id": "11111111-1111-1111-1111-111111111111", "currentVersionId": "v1", "referenceCode": "TC-TESTTEST"}
    if "/copy" in p: raise AssertionError("copy endpoint called")
    if m == "GET" and p.endswith("/items"): return 200, []
    return 404, None
B.call = fake_call
def fake_prop(pid):
    if MODE["bt"] == "proposal" and MODE["pilot"] is True: return None
    return "ERROR: TRIPCREATOR PLAN IS NOT A VERIFIED PROPOSAL"
B._proposal_error = fake_prop
ok = True
def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok = ok and cond

base = {"job_key": "unit-test-1", "create": {"title": "TEST", "bookingType": "Booking", "pilot": False}, "items": []}
calls.clear()
r = B.build(dict(base), tempfile.mkdtemp())
post = [c for c in calls if c[0] == "POST" and c[1] == "/v1/Itineraries"]
check("create forced to Proposal/pilot true even if caller asked Booking", len(post) == 1 and post[0][2].get("bookingType") == "Proposal" and post[0][2].get("pilot") is True)
check("proposal build ok", r.get("ok") is True and r.get("bookingType") == "proposal")

for i, extra in enumerate([{"copy_from": "abc"}, {"action": "copy"}, {"create": {"title": "x", "copyFromItineraryId": "abc"}}, {"source_plan_id": "abc"}]):
    calls.clear()
    sp = dict(base, job_key="unit-copy-%d" % i); sp.update(extra)
    try:
        r = B.build(sp, tempfile.mkdtemp())
    except Exception as e:
        r = {"exc": str(e)}
    check("copy request refused %s" % extra, r.get("refused") is True and not any(c[0] == "POST" for c in calls))

MODE.update(bt="booking", pilot=False)
r = B.build(dict(base, job_key="unit-booking"), tempfile.mkdtemp())
check("booking-mode result -> ok false + do_not_share", r.get("ok") is False and r.get("do_not_share") is True)
MODE.update(bt="proposal", pilot=True)

B.TOKEN = "t"
srv = ThreadingHTTPServer(("127.0.0.1", 0), B.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
def req(method, path, body=None, auth=True):
    rq = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **({"Authorization": "Bearer t"} if auth else {})})
    try:
        with urllib.request.urlopen(rq) as x: return x.status, json.loads(x.read())
    except urllib.error.HTTPError as e:
        t = e.read()
        try: return e.code, json.loads(t)
        except Exception: return e.code, {}
st, h = req("GET", "/health")
check("health reports proposal_mode_enforced", st == 200 and h.get("proposal_mode_enforced") is True)
calls.clear()
st, h = req("POST", "/copy", {"id": "x"})
check("POST /copy refused 400", st == 400 and h.get("refused") is True and not calls)
st, h = req("POST", "/v1/Itineraries/x/copy", {"id": "x"})
check("POST .../copy refused 400", st == 400 and h.get("refused") is True)
st, h = req("POST", "/copy", {"id": "x"}, auth=False)
check("POST /copy without token 401", st == 401)
st, h = req("POST", "/build", dict(base, job_key="unit-http-copy", copy_from="abc"))
check("POST /build copy request refused", st == 200 and h.get("refused") is True)
st, h = req("POST", "/build", dict(base, job_key="unit-http-ok"))
check("POST /build normal ok proposal", st == 200 and h.get("ok") is True and h.get("bookingType") == "proposal")
print("ALL PASS" if ok else "SOME FAIL")
sys.exit(0 if ok else 1)
