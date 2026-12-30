#!/usr/bin/env python3
"""Tourismo Filipino TripCreator plan builder (same API steps the bots use).

Modes
  python3 tc_plan_builder.py build spec.json      # run here, state next to spec
  python3 tc_plan_builder.py serve                # HTTP service (Render / any server)

Spec (JSON):
  {"job_key": "client-folder-rev1",              # required, stable per plan
   "plan_id": null, "version_id": null,           # optional: resume an existing NEW plan
   "create": {...POST /v1/Itineraries body...},   # used only when no plan exists yet
   "items": [[day,type,productId,start,end,label,{extra}], ...]}

Safety: creates a plan at most once per job_key, never edits or deletes items,
skips items already present (same start/end), verifies every add by read-back
and stops at the first unverified item. Never prints the API key.
Proposal mode (Yiftach, Dec 29 2026): every create is forced to
bookingType Proposal + pilot true, copy requests are refused, and the plan is
verified as a proposal (public API) before items are added and again at the end;
if verification fails the result is ok false with do_not_share true.
"""
import json, os, sys, threading, time, socket, re, urllib.request, urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

V3 = os.environ.get("TRIPCREATOR_API_BASE", "https://api3.tripcreator.io")
LINK = "https://trips.tourismo-filipino.com/itinerary/?planId={}"
WHERE = os.environ.get("BUILDER_NAME") or socket.gethostname()


class Unavailable(Exception):
    """TripCreator could not be reached at all before anything was written."""


def _key():
    k = os.environ.get("TRIPCREATOR_API_KEY")
    if not k:
        raise RuntimeError("TRIPCREATOR_API_KEY is not set")
    return k


def call(m, p, body=None, timeout=90):
    r = urllib.request.Request(V3 + p, method=m,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"X-API-KEY": _key(), "Content-Type": "application/json",
                                        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as x:
            t = x.read().decode()
            return x.status, (json.loads(t) if t else None)
    except urllib.error.HTTPError as e:
        t = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(t)
        except Exception:
            return e.code, t[:500]
    except Exception as e:  # network level
        return -1, f"{type(e).__name__}: {e}"


def _proposal_error(plan_id):
    """Self-contained check: this builder also runs on Render and on the laptop."""
    detail = "unknown"
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                "https://trips.tourismo-filipino.com/itinerary/api/plan/" + str(plan_id),
                headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as x:
                text = x.read().decode("utf-8", "replace")
            i = text.find("{")
            d = json.loads(text[i:]) if i >= 0 else {}
            bt = str(d.get("bookingType") or "").lower()
            pilot = (d.get("flags") or {}).get("pilot")
            if d.get("id") == plan_id and bt == "proposal" and pilot is True:
                if os.path.isfile("/workspace/tools/tc_proposal_guard.py"):
                    try:
                        if "/workspace/tools" not in sys.path:
                            sys.path.insert(0, "/workspace/tools")
                        from tc_proposal_guard import register
                        register([{"id": plan_id, "ref": d.get("referenceCode")}])
                    except Exception:
                        pass
                return None
            detail = f"bookingType={bt or 'unknown'}, pilot={pilot}"
        except Exception as e:
            detail = f"could not verify public plan ({type(e).__name__})"
        if attempt < 2:
            time.sleep(2)
    return ("ERROR: TRIPCREATOR PLAN IS NOT A VERIFIED PROPOSAL — DO NOT SHARE THIS PLAN. "
            f"id={plan_id}; {detail}")


COPY_KEYS = {"copy", "copy_from", "copyfrom", "copy_of", "copyof", "source_plan_id", "sourceplanid",
             "source_id", "clone", "clone_from", "duplicate", "duplicate_from", "from_plan_id"}


def _copy_request_reason(spec):
    """TripCreator's copy endpoint creates booking-mode copies. This builder never copies."""
    if not isinstance(spec, dict):
        return None
    for k, v in spec.items():
        kl = str(k).lower()
        if kl in COPY_KEYS and v not in (None, False, "", [], {}):
            return f"field '{k}'"
        if kl in ("action", "mode", "operation") and str(v).lower().startswith(("copy", "copied")):
            return f"{k}={v}"
        if kl in ("action", "mode", "operation") and str(v).lower().startswith("clone"):
            return f"{k}={v}"
    c = spec.get("create")
    if isinstance(c, dict):
        for k, v in c.items():
            kl = str(k).lower()
            if (kl in COPY_KEYS or "copy" in kl or "clone" in kl) and v not in (None, False, "", [], {}):
                return f"create.{k}"
    return None


def _sig(x):
    return (x["startTime"][:16], (x.get("departureTime") or "")[:16])


def _safe_name(k):
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,120}", k or ""):
        raise ValueError("job_key must be 3-120 chars of A-Z a-z 0-9 . _ -")
    return k


def build(spec, state_dir, log=None):
    log = log or (lambda o: None)
    key = _safe_name(spec.get("job_key"))
    why = _copy_request_reason(spec)
    if why:
        return {"ok": False, "builder": WHERE, "job_key": key, "refused": True, "do_not_share": True,
                "stopped": "REFUSED: copy request (" + why + "). This builder never copies plans, because "
                            "TripCreator copies come out in booking mode. Make a revision as a fresh plan "
                            "(new job_key, its own create body and items)."}
    if "create" in spec and spec["create"] is not None and not isinstance(spec["create"], dict):
        return {"ok": False, "builder": WHERE, "job_key": key, "refused": True,
                "stopped": "REFUSED: 'create' must be an object"}
    os.makedirs(state_dir, exist_ok=True)
    sf = os.path.join(state_dir, key + ".plan.json")
    res = {"ok": False, "builder": WHERE, "job_key": key, "added": 0, "skipped": 0,
           "verified": 0, "items_total": len(spec.get("items") or []), "stopped": None}
    P = None
    if os.path.exists(sf):
        P = json.load(open(sf))
    elif spec.get("plan_id") and spec.get("version_id"):
        P = {"id": spec["plan_id"], "version": spec["version_id"], "ref": spec.get("ref")}
    if P is None:
        # probe first so an unreachable API fails over before anything is written
        s, d = call("GET", "/v1/Itineraries/00000000-0000-0000-0000-000000000000", timeout=20)
        if s == -1:
            raise Unavailable(d)
        create_body = dict(spec["create"])
        create_body.update(bookingType="Proposal", pilot=True)
        s, d = call("POST", "/v1/Itineraries", create_body)
        log({"step": "create", "http": s})
        if s == -1:
            res["stopped"] = f"create: network error after sending ({d}); check TripCreator before retrying"
            return res
        if s != 200:
            res["stopped"] = f"create: HTTP {s}: {str(d)[:300]}"
            return res
        P = {"id": d["id"], "version": d["currentVersionId"], "ref": d.get("referenceCode")}
        json.dump(P, open(sf, "w"))
    res.update(plan_id=P["id"], version_id=P["version"], ref=P.get("ref"), link=LINK.format(P["id"]))
    I, V = P["id"], P["version"]
    problem = _proposal_error(I)
    if problem:
        res.update(ok=False, stopped=problem, do_not_share=True)
        return res
    for n, row in enumerate(spec.get("items") or []):
        d, t, pid, s, e, label = row[:6]
        extra = row[6] if len(row) > 6 else {}
        st, before = call("GET", f"/v1/Itineraries/{I}/items")
        if st not in (200, 204):
            res["stopped"] = f"item {n} ({label}): read-back GET failed HTTP {st}"
            break
        before = before or []
        if any(_sig(x) == (s[:16], e[:16]) for x in before):
            res["skipped"] += 1; res["verified"] += 1
            log({"n": n, "label": label, "result": "skip_present"}); continue
        st, resp = call("POST", f"/v1/Itineraries/{I}/versions/{V}/items",
                        dict({"productId": pid, "startTime": s, "endTime": e, "itineraryItemType": "Product"}, **extra))
        st2, after = call("GET", f"/v1/Itineraries/{I}/items")
        after = after or []
        new = [x for x in after if x["id"] not in {b["id"] for b in before}]
        ok = len(new) == 1 and _sig(new[0]) == (s[:16], e[:16])
        log({"n": n, "day": d, "type": t, "label": label, "http": st, "verified": ok})
        if not ok:
            res["stopped"] = f"item {n} ({label}): not verified after add (HTTP {st}); not retried"
            break
        res["added"] += 1; res["verified"] += 1
    res["ok"] = res["stopped"] is None and res["verified"] == res["items_total"]
    problem = _proposal_error(I)
    if problem:
        res.update(ok=False, stopped=problem, do_not_share=True)
    else:
        res["bookingType"] = "proposal"
    return res


# ---------------- HTTP service ----------------
MAX = int(os.environ.get("MAX_CONCURRENT_BUILDS", "4"))
SLOTS = threading.BoundedSemaphore(MAX)
INFLIGHT = {"n": 0}
JOBLOCKS, JL = {}, threading.Lock()
STATE = os.environ.get("STATE_DIR", "/tmp/plan-builder-state")
TOKEN = os.environ.get("PLAN_BUILDER_TOKEN", "")


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % a))

    def _auth(self):
        import hmac
        got = self.headers.get("Authorization", "")
        return bool(TOKEN) and hmac.compare_digest(got, "Bearer " + TOKEN)

    def do_GET(self):
        if self.path in ("/", "/health"):
            return self._send(200, {"ok": True, "service": "tourismo-plan-builder", "builder": WHERE,
                                    "proposal_mode_enforced": True, "copy_refused": True,
                                    "in_flight": INFLIGHT["n"], "max": MAX,
                                    "key_configured": bool(os.environ.get("TRIPCREATOR_API_KEY")),
                                    "token_configured": bool(TOKEN)})
        m = re.fullmatch(r"/job/([A-Za-z0-9._-]{3,120})", self.path)
        if m:
            if not self._auth(): return self._send(401, {"error": "unauthorized"})
            f = os.path.join(STATE, m.group(1) + ".plan.json")
            return self._send(200, json.load(open(f))) if os.path.exists(f) else self._send(404, {"error": "unknown job"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if "copy" in self.path.lower() or "clone" in self.path.lower():
            if not self._auth(): return self._send(401, {"error": "unauthorized"})
            return self._send(400, {"ok": False, "refused": True,
                                    "error": "REFUSED: this builder never copies plans (copies come out in booking mode). "
                                             "Create a fresh plan with POST /build."})
        if self.path != "/build": return self._send(404, {"error": "not found"})
        if not self._auth(): return self._send(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 2_000_000: return self._send(413, {"error": "too large"})
            spec = json.loads(self.rfile.read(n))
            key = _safe_name(spec.get("job_key"))
        except Exception as e:
            return self._send(400, {"error": f"bad request: {e}"})
        if not SLOTS.acquire(blocking=False):
            return self._send(429, {"error": "busy", "in_flight": INFLIGHT["n"], "max": MAX})
        with JL:
            lk = JOBLOCKS.setdefault(key, threading.Lock())
        if not lk.acquire(blocking=False):
            SLOTS.release(); return self._send(409, {"error": "this job_key is already building"})
        INFLIGHT["n"] += 1
        try:
            r = build(spec, STATE, log=lambda o: sys.stderr.write(json.dumps(o) + "\n"))
            self._send(200, r)
        except Unavailable as e:
            self._send(503, {"error": f"TripCreator unreachable from {WHERE}: {e}"})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})
        finally:
            INFLIGHT["n"] -= 1; lk.release(); SLOTS.release()


def serve():
    port = int(os.environ.get("PORT", "10000"))
    if not TOKEN:
        sys.exit("PLAN_BUILDER_TOKEN must be set")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "serve":
        serve()
    elif len(sys.argv) >= 3 and sys.argv[1] == "build":
        spec = json.load(open(sys.argv[2]))
        print(json.dumps(build(spec, os.path.dirname(os.path.abspath(sys.argv[2])),
                               log=lambda o: sys.stderr.write(json.dumps(o) + "\n")), indent=1))
    else:
        sys.exit(__doc__)
