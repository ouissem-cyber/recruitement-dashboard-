"""SDR screening backend for Vercel (also runs locally: python api/index.py).
Talks to ClickUp live. No database. Data is behind a login (token kept per browser tab).
Env var needed: CLICKUP_KEY. Also set APP_PASSWORD (and optionally APP_USER) on the host.
"""
import base64, datetime, hashlib, hmac, json, os, re, sys, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

LIST_ID = "1200600000014381"  # SDR Applicants
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STAGES = ["sourced", "interesting", "interview"]
MOVES = {"sourced": ["interesting", "not interesting", "second chance"],
         "interesting": ["interview", "not interesting"],
         "interview": ["hired", "rejected"]}
ALL_STATUSES = {s for v in MOVES.values() for s in v} | set(MOVES)
STAT_LIST = ["sourced", "interesting", "not interesting", "not answered", "screening failed", "second chance",
             "interview", "interview booked", "interview not booked", "showed up to interview",
             "didn't show up", "interview no response", "gave up", "hired", "rejected"]


def read_env_file():
    p = os.path.join(ROOT, ".env")
    out = {}
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            m = re.match(r"\s*([A-Z_]+)\s*=\s*(\S+)", line)
            if m:
                out[m.group(1)] = m.group(2)
    return out


_env = read_env_file()
KEY = os.environ.get("CLICKUP_KEY") or _env.get("CLICKUP_KEY")
# Username default is public; the password must be set as APP_PASSWORD on the host (repo is public).
APP_USER = os.environ.get("APP_USER") or _env.get("APP_USER") or "unscale"
APP_PASSWORD = os.environ.get("APP_PASSWORD") or _env.get("APP_PASSWORD") or ""  # set in Render, never in the code
LOGIN_ON = (os.environ.get("OPEN_ACCESS") or _env.get("OPEN_ACCESS") or "no").lower() != "yes"
TOKEN_HOURS = 12
_fails = {}  # ip -> recent failed login times


def cu(path, method="GET", body=None, tries=3):
    for i in range(tries):
        req = urllib.request.Request("https://api.clickup.com/api/v2" + path, method=method,
                                     headers={"Authorization": KEY, "Content-Type": "application/json"})
        data = json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(req, data, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < tries - 1:
                time.sleep(1.5 * (i + 1))
                continue
            raise


def fval(task, name):
    f = next((x for x in task.get("custom_fields", []) if x["name"] == name or x["id"] == name), None)
    if not f or f.get("value") in (None, ""):
        return ""
    v = f["value"]
    if f["type"] == "drop_down":
        for o in f["type_config"]["options"]:
            if o.get("id") == v or o.get("orderindex") == v:
                return o["name"]
        return ""
    if f["type"] == "date":
        return datetime.datetime.fromtimestamp(int(v) / 1000).strftime("%a %d %b %Y %H:%M")
    return str(v)


def simplify(t):
    desc = t.get("text_content") or t.get("description") or ""
    mode = fval(t, "Work mode")
    return {
        "id": t["id"], "name": t["name"], "status": t["status"]["status"], "url": t["url"],
        "email": fval(t, "f5b4cca1-7e22-4626-9edf-86169579e02d"),
        "phone": fval(t, "20a32660-87ed-4688-86f1-f07c0ebbc7f9") or
                 (re.search(r"Phone[^:\n]*:\s*(?:undefined)?([+\d][\d \-]{7,})", desc) or [None, ""])[1].strip(),
        "city": fval(t, "City"), "mode": "Remote" if mode == "Remote" else "Office",
        "date": fval(t, "Interview date") or fval(t, "Interview Date") or fval(t, "Date"),
        "desc": desc[:1500], "updated": t.get("date_updated"), "created": t.get("date_created"),
    }


# short memory of the last answers (only lives while the function instance is warm)
_cache, _lock, TTL, _refreshing = {}, threading.Lock(), 300, set()


def get_page(status, page):
    q = urllib.parse.urlencode([("statuses[]", status), ("page", page), ("subtasks", "false")])
    return cu(f"/list/{LIST_ID}/task?{q}")["tasks"]


def _load(status):
    out, page, BATCH = [], 0, 6
    with ThreadPoolExecutor(BATCH) as ex:  # fetch several pages at once
        while True:
            pages = list(ex.map(lambda p: get_page(status, p), range(page, page + BATCH)))
            for r in pages:
                out += r
            if any(len(r) < 100 for r in pages):
                break
            page += BATCH
    out = [t for t in out if t["status"]["status"].lower() == status.lower()]  # exact status only
    with _lock:
        _cache[status] = (time.time(), out)
    _refreshing.discard(status)
    return out


def fetch_all(status):
    with _lock:
        hit = _cache.get(status)
    if hit:
        if time.time() - hit[0] > TTL and status not in _refreshing:  # stale: answer now, refresh behind
            _refreshing.add(status)
            threading.Thread(target=_load, args=(status,), daemon=True).start()
        return hit[1]
    return _load(status)


def warm():
    with ThreadPoolExecutor(5) as ex:
        list(ex.map(fetch_all, STAT_LIST))

def count_modes(raw):
    d = {"Remote": 0, "Office": 0}
    for t in raw:
        d[simplify(t)["mode"]] += 1
    return d


def route(method, path, qs, body):
    """returns (code, obj, content_type)"""
    if method == "GET":
        if path in ("/", "/index.html"):
            for p in (os.path.join(ROOT, "index.html"), os.path.join(HERE, "index.html")):
                if os.path.exists(p):
                    return 200, open(p, "rb").read(), "text/html"
            return 404, {"error": "index.html missing"}, "application/json"
        if path == "/api/counts":
            with ThreadPoolExecutor(3) as ex:
                res = dict(zip(STAGES, ex.map(lambda s: count_modes(fetch_all(s)), STAGES)))
            return 200, res, "application/json"
        if path == "/api/stats":
            with ThreadPoolExecutor(8) as ex:
                res = dict(zip(STAT_LIST, ex.map(lambda s: count_modes(fetch_all(s)), STAT_LIST)))
            return 200, {"by": res, "days": {}}, "application/json"
        if path == "/api/cards":
            st, mode = qs["status"][0], qs["mode"][0]
            if st not in STAGES:
                return 400, {"error": "bad status"}, "application/json"
            ts = [x for x in map(simplify, fetch_all(st)) if x["mode"] == mode]
            ts.sort(key=lambda x: int(x["updated"] or 0))
            return 200, {"cards": ts, "moves": MOVES[st]}, "application/json"
        if path == "/api/bookings":
            for p in (os.path.join(ROOT, "bookings.json"), os.path.join(HERE, "bookings.json")):
                if os.path.exists(p):
                    return 200, json.load(open(p, encoding="utf-8")), "application/json"
            return 200, {"interviews": []}, "application/json"
        if path == "/api/comments":
            cs = cu(f"/task/{qs['id'][0]}/comment")["comments"]
            return 200, [{"user": (c.get("user") or {}).get("username", "?"),
                          "date": datetime.datetime.fromtimestamp(int(c["date"]) / 1000).strftime("%d %b %H:%M"),
                          "text": c.get("comment_text", "")} for c in cs], "application/json"
        if path == "/api/attachments":
            t = cu(f"/task/{qs['id'][0]}")
            return 200, [{"title": a.get("title"), "url": a.get("url"), "ext": a.get("extension")}
                         for a in t.get("attachments", [])], "application/json"
    if method == "POST":
        if path == "/api/move":
            if body.get("status") not in ALL_STATUSES:
                return 400, {"error": "status not allowed"}, "application/json"
            cu(f"/task/{body['id']}", "PUT", {"status": body["status"]})  # status only, no comment
            with _lock:  # keep the saved lists correct now; they refresh in the background
                moved = None
                for k in list(_cache):
                    ts, lst = _cache[k]
                    keep = [t for t in lst if t["id"] != body["id"]]
                    if len(keep) != len(lst):
                        moved = next(t for t in lst if t["id"] == body["id"])
                    _cache[k] = (0, keep)
                if moved and body["status"] in _cache:
                    moved["status"]["status"] = body["status"]
                    _cache[body["status"]][1].append(moved)
            return 200, {"ok": True}, "application/json"
        if path == "/api/comment":
            text = (body.get("text") or "").strip()
            if not text:
                return 400, {"error": "empty comment"}, "application/json"
            cu(f"/task/{body['id']}/comment", "POST", {"comment_text": text, "notify_all": False})
            return 200, {"ok": True}, "application/json"
    return 404, {"error": "not found"}, "application/json"


class handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj, ctype="application/json", extra=None):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _secret(self):
        return hashlib.sha256(("unscale-login:" + (KEY or "") + APP_PASSWORD).encode()).digest()

    def _make_token(self):
        exp = str(int(time.time()) + TOKEN_HOURS * 3600)
        sig = hmac.new(self._secret(), exp.encode(), hashlib.sha256).hexdigest()
        return exp + "." + sig

    def _authed(self):
        if not KEY:  # nothing works without the ClickUp key
            return False
        if not LOGIN_ON:
            return True
        exp, _, sig = self.headers.get("X-Auth", "").partition(".")
        if not exp.isdigit() or int(exp) < time.time():
            return False
        good = hmac.new(self._secret(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good)

    def _ip(self):
        return (self.headers.get("X-Forwarded-For", "") or self.client_address[0]).split(",")[0].strip()

    def _login(self, body):
        ip, now = self._ip(), time.time()
        recent = [t for t in _fails.get(ip, []) if now - t < 60]
        if len(recent) >= 5:
            return self._send(429, {"error": "Too many tries. Wait a minute."})
        ok = bool(APP_PASSWORD) and hmac.compare_digest(str(body.get("user", "")), APP_USER) and \
            hmac.compare_digest(str(body.get("password", "")), APP_PASSWORD)
        if not ok:
            _fails[ip] = recent + [now]
            return self._send(401, {"error": "Wrong username or password"})
        _fails.pop(ip, None)
        return self._send(200, {"token": self._make_token()})

    def _run(self, method):
        u = urllib.parse.urlparse(self.path)
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
        if method == "GET" and u.path in ("/", "/index.html"):  # the page holds no data; data needs the login
            code, obj, ctype = route(method, u.path, {}, {})
            return self._send(code, obj, ctype)
        if method == "GET" and u.path == "/api/session":
            return self._send(200, {"login": LOGIN_ON})
        if method == "POST" and u.path == "/api/login":
            return self._login(body)
        if not self._authed():
            msg = "Sign in" if KEY else "Server not configured (set CLICKUP_KEY)"
            return self._send(401, {"error": msg})
        try:
            code, obj, ctype = route(method, u.path, urllib.parse.parse_qs(u.query), body)
            return self._send(code, obj, ctype)
        except Exception as e:
            return self._send(500, {"error": str(e)})

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")


if __name__ == "__main__":
    from http.server import ThreadingHTTPServer
    port = int(os.environ.get("PORT", 8766))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"  # hosts like Render set PORT
    threading.Thread(target=warm, daemon=True).start()
    print(f"Running on {host}:{port}")
    ThreadingHTTPServer((host, port), handler).serve_forever()