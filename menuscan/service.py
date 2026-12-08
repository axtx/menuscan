"""`menuscan api`: an HTTP service so other programs (a scraper, a bot, another agent) can send menus and read
the results. Stdlib only. JSON in and out.

    menuscan api [--host 127.0.0.1] [--port 8766] [--max-web 20]

It runs on the Mac that holds the Claude Code login: models are called the same way the CLI calls them, so jobs
spend that login's plan usage. Jobs run one at a time, in the order received; reads never wait for jobs.

Auth: when MENUSCAN_API_TOKEN is set, every endpoint except /v1/health needs `Authorization: Bearer <token>`.
A non-loopback --host refuses to start without a token.

    GET  /v1/health
    POST /v1/jobs                  files (multipart or base64 JSON), urls, text, structured JSON; options
    GET  /v1/jobs                  recent jobs
    GET  /v1/jobs/{id}             status, cost, and the menus the job produced (export shape), unsure venues
    POST /v1/visits/{id}/venue     {"name": "Bar Name"} or {"unknown": true}
    GET  /v1/places                visits with no venue, with the stored candidates
    GET  /v1/venues                GET /v1/venues/{id}      (full export of one venue)
    GET  /v1/menus?venue=          GET /v1/menus/{id}/changes
    GET  /v1/uses?term=&venue=&type=                        GET /v1/search?q=&venue=&limit=

See docs/API.md for request and response shapes.
"""
from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import re
import threading
import time
import traceback
import urllib.parse
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db

VERSION = "menuscan-api/1"
MAX_BODY = 300 << 20
MAX_FILES = 200
MAX_URLS = 20
WRITE = threading.Lock()  # one writer at a time: a running job, or a venue answer
_LOG: dict[int, list[str]] = {}  # job id -> recent log lines (memory only)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- jobs

def jobs_dir(job_id: int) -> Path:
    d = db.data_dir() / "imports" / "api" / f"job-{job_id}"  # imports/<kind>/<id>/: never read as a venue name
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_name(name: str, taken: set[str]) -> str:
    """A caller's file name, reduced to a plain base name (no folders, no leading dots), unique within the job."""
    base = Path(name.replace("\\", "/")).name
    base = re.sub(r"[\x00-\x1f/:]+", "_", base).lstrip(". ").strip()[:120] or "upload"
    stem, ext = os.path.splitext(base)
    out, n = base, 2
    while out.lower() in taken:
        out, n = f"{stem} ({n}){ext}", n + 1
    taken.add(out.lower())
    return out


def create_job(con, req: dict, uploads: list[tuple[str, bytes]], *, max_web_cap: int) -> int:
    """Validate a request, save its files, queue it. Returns the job id."""
    urls = req.get("urls") or []
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list) or len(urls) > MAX_URLS:
        raise ApiError(400, f"urls: a list of at most {MAX_URLS} http(s) URLs")
    for u in urls:
        if not isinstance(u, str) or urllib.parse.urlsplit(u).scheme not in ("http", "https"):
            raise ApiError(400, f"only http(s) URLs are accepted: {str(u)[:80]}")
    text = req.get("text")
    structured = req.get("structured")
    if text is not None and not isinstance(text, str):
        raise ApiError(400, "text: a string")
    if structured is not None and not isinstance(structured, dict):
        raise ApiError(400, "structured: an object in the import format (skills/menuscan/IMPORT_FORMAT.md)")
    if len(uploads) > MAX_FILES:
        raise ApiError(400, f"at most {MAX_FILES} files per job")
    if not (uploads or urls or text or structured):
        raise ApiError(400, "nothing to read: send files, urls, text or structured")
    date = req.get("date")
    if date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?", str(date)):
        raise ApiError(400, "date: YYYY-MM-DD (when the menu was seen)")
    web = bool(req.get("web", False))  # web lookups spend plan usage with nobody watching: off unless asked
    if web:
        raw_mw = req.get("max_web", 10)
        try:
            mw = int(10 if raw_mw is None else raw_mw)
        except (TypeError, ValueError):
            raise ApiError(400, "max_web: must be an integer") from None
        max_web = max(0, min(mw, max_web_cap))
    else:
        max_web = 0
    opts = {"venue": (str(req["venue"]).strip() or None) if req.get("venue") else None, "date": date,
            "web": web, "max_web": max_web, "place_lookup": bool(req.get("place_lookup", True)),
            "one_visit": req.get("group", "one") != "auto", "follow_links": bool(req.get("follow_links", True)),
            "client": str(req.get("client") or "")[:80] or None}
    with db.tx(con):
        jid = db.insert(con, "job", request=json.dumps({**opts, "urls": urls}), status="queued")
        d = jobs_dir(jid)
        files, taken = [], set()
        for name, data in uploads:
            p = d / safe_name(name, taken)
            p.write_bytes(data)
            files.append(str(p))
        if text:
            p = d / safe_name("pasted text.txt", taken)
            p.write_text(text)
            files.append(str(p))
        if structured:
            p = d / safe_name("structured.json", taken)
            p.write_text(json.dumps(structured, ensure_ascii=False))
            files.append(str(p))
        con.execute("UPDATE job SET request = ? WHERE id = ?",
                    (json.dumps({**opts, "urls": urls, "files": files}, ensure_ascii=False), jid))
    return jid


def run_job(req: dict, log) -> dict:
    """Do the work of one job. Returns {"visit_ids", "runs", "model_calls", "cost_usd_equiv", "web_searches", ...}."""
    from . import importer, pipeline
    con = db.connect()
    runs = []
    common = {"venue_name": req["venue"], "web": req["web"], "max_web": req["max_web"], "log": log}
    files = [f for f in req.get("files") or [] if not f.endswith("structured.json")]
    if files:
        runs.append(pipeline.ingest(files, observed=req["date"], place_lookup=req["place_lookup"],
                                    one_visit=req["one_visit"], **common))
    for f in req.get("files") or []:
        if f.endswith("structured.json"):
            data = json.loads(Path(f).read_text())
            if req["venue"]:
                data.setdefault("venue", {})["name"] = req["venue"]
            runs.append(importer.import_structured(con, data, origin=Path(f), web=req["web"],
                                                   max_web=req["max_web"], log=log))
    for u in req.get("urls") or []:
        try:
            runs.append(importer.import_url(u, date=req["date"], follow=req["follow_links"], **common))
        except (OSError, ValueError) as e:  # one unreachable URL must not fail the others
            runs.append({"url": u, "error": str(e)[:300]})
    caps = [c for r in runs for c in r.get("capture_ids") or []]
    marks = ",".join("?" * len(caps)) or "NULL"
    visits = sorted({r[0] for r in con.execute(f"SELECT DISTINCT visit_id FROM capture WHERE id IN ({marks})", caps)
                     if r[0]})
    con.close()
    out = {"visit_ids": visits, "runs": runs}
    for k in ("model_calls", "cost_usd_equiv", "web_searches"):
        out[k] = round(sum(r.get(k) or 0 for r in runs), 4)
    skipped = [s for r in runs for s in r.get("skipped") or []]
    if skipped:
        out["skipped"] = skipped
    errors = [r["error"] for r in runs if r.get("error")]
    if errors:
        out["errors"] = errors
    return out


def job_view(con, jid: int, *, full: bool = True) -> dict:
    j = db.one(con, "SELECT * FROM job WHERE id = ?", jid)
    if not j:
        raise ApiError(404, f"no job {jid}")
    req = json.loads(j["request"])
    out = {"id": j["id"], "status": j["status"], "created_at": j["created_at"], "started_at": j["started_at"],
           "finished_at": j["finished_at"], "client": req.get("client"),
           "request": {k: req.get(k) for k in ("venue", "date", "web", "max_web", "place_lookup", "urls")}
           | {"files": [Path(f).name for f in req.get("files") or []]}}
    if j["error"]:
        out["error"] = j["error"]
    if j["status"] == "running":
        out["log_tail"] = _LOG.get(jid, [])[-15:]
    if j["summary"]:
        s = json.loads(j["summary"])
        out.update({k: s[k] for k in ("model_calls", "cost_usd_equiv", "web_searches", "skipped", "errors") if k in s})
        if full:
            out.update(result(con, s.get("visit_ids") or []))
    return out


def result(con, visit_ids: list[int]) -> dict:
    """The menus a job produced, read live (so a venue answered later shows), plus the visits still unsure."""
    from . import export, place
    caps, unsure = [], []
    for vid in visit_ids:
        for c in db.rows(con, """SELECT c.*, m.id AS m_id, m.name AS m_name, m.kind AS m_kind, v.id AS v_id,
                                        v.name AS v_name, v.needs_review AS v_unsure, vi.venue_via
                                 FROM capture c JOIN menu m ON m.id = c.menu_id JOIN venue v ON v.id = m.venue_id
                                 JOIN visit vi ON vi.id = c.visit_id WHERE c.visit_id = ? ORDER BY c.id""", vid):
            d = export.capture_export(con, c)
            caps.append({"visit_id": vid, "venue": {"id": c["v_id"], "name": c["v_name"], "unsure": bool(c["v_unsure"]),
                                                    "via": c["venue_via"]},
                         "menu": {"id": c["m_id"], "name": c["m_name"], "kind": c["m_kind"]}} | d)
        if vid in place.unsure_visits(con):
            s = place.summary(con, vid)
            unsure.append({k: s.get(k) for k in ("visit", "when", "files", "titles", "items", "candidates")})
    return {"captures": caps, "unsure_venues": unsure}


class Worker(threading.Thread):
    """Runs queued jobs one at a time. A job left 'running' by a stopped server is queued again on start
    (model answers are cached, so the repeat costs nothing for work already done)."""

    def __init__(self, runner=run_job):
        super().__init__(daemon=True, name="menuscan-jobs")
        self.runner = runner
        self.wake = threading.Event()
        self.stop = False

    def run(self):
        con = db.connect()
        con.execute("UPDATE job SET status = 'queued', started_at = NULL WHERE status = 'running'")
        while not self.stop:
            j = db.one(con, "SELECT * FROM job WHERE status = 'queued' ORDER BY id LIMIT 1")
            if not j:
                self.wake.wait(2.0)
                self.wake.clear()
                continue
            jid = j["id"]
            _LOG[jid] = []

            def log(*a, _jid=jid):
                buf = _LOG.setdefault(_jid, [])
                buf.append(" ".join(map(str, a))[:300])
                del buf[:-200]

            con.execute("UPDATE job SET status = 'running', started_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
                        (jid,))
            try:
                with WRITE:
                    s = self.runner(json.loads(j["request"]), log)
                status = "failed" if s.get("errors") and not s.get("visit_ids") else "done"
                con.execute("UPDATE job SET status = ?, summary = ?, error = ?, finished_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                            "WHERE id = ?", (status, json.dumps(s, ensure_ascii=False, default=str),
                                             "; ".join(s.get("errors") or [])[:1000] or None, jid))
            except Exception as e:  # noqa: BLE001 - a job failure must not stop the worker
                log(traceback.format_exc()[-1500:])
                con.execute("UPDATE job SET status = 'failed', error = ?, finished_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                            "WHERE id = ?", (f"{type(e).__name__}: {e}"[:1000], jid))
            finally:
                _LOG.pop(jid, None)


# ---------------------------------------------------------------- HTTP

def parse_multipart(ctype: str, body: bytes) -> tuple[dict, list[tuple[str, bytes]]]:
    """multipart/form-data -> (fields, [(filename, bytes)]). Any part with a filename is a file."""
    msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + body)
    if not msg.is_multipart():
        raise ApiError(400, "malformed multipart body")
    fields: dict = {}
    files = []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        data = part.get_payload(decode=True) or b""
        if filename:
            files.append((filename, data))
        elif name:
            val = data.decode("utf-8", errors="replace")
            if name in ("urls", "url"):
                fields.setdefault("urls", []).extend(u for u in re.split(r"\s+", val) if u)
            else:
                fields[name] = val
    for k in ("web", "place_lookup", "follow_links", "wait"):
        if isinstance(fields.get(k), str):
            fields[k] = fields[k].strip().lower() in ("1", "true", "yes", "on")
    if isinstance(fields.get("structured"), str):
        try:
            fields["structured"] = json.loads(fields["structured"])
        except json.JSONDecodeError as e:
            raise ApiError(400, f"structured: not JSON ({e})") from None
    return fields, files


def parse_json_files(req: dict) -> list[tuple[str, bytes]]:
    out = []
    for f in req.pop("files", None) or []:
        if not isinstance(f, dict) or not f.get("name") or not f.get("data_base64"):
            raise ApiError(400, 'files: [{"name": "menu.jpg", "data_base64": "..."}]')
        try:
            out.append((str(f["name"]), base64.b64decode(f["data_base64"], validate=True)))
        except ValueError:
            raise ApiError(400, f"files: {f['name']!r} is not valid base64") from None
    return out


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_handler(*, token: str | None, worker: Worker, max_web_cap: int):
    class Handler(BaseHTTPRequestHandler):
        server_version = "menuscan"
        sys_version = ""

        # ------------------------------------------------ plumbing
        def log_message(self, *args):
            pass

        def send_json(self, status: int, obj) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def authorized(self) -> bool:
            if not token:
                return True
            got = self.headers.get("Authorization", "")
            return got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip().encode(), token.encode())

        def body(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len == "":
                return b""
            try:
                n = int(raw_len)
            except ValueError:
                raise ApiError(400, "invalid Content-Length") from None
            if n < 0:
                raise ApiError(400, "invalid Content-Length")
            if n > MAX_BODY:
                raise ApiError(413, f"body larger than {MAX_BODY >> 20} MB")
            return self.rfile.read(n) if n else b""

        def check_csrf(self, method: str) -> None:
            """Block cross-site browser POSTs (e.g. multipart form CSRF) when running unauthenticated on loopback."""
            if method != "POST" or token:
                return
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs == "cross-site":
                raise ApiError(403, "cross-site POST rejected; set MENUSCAN_API_TOKEN for remote clients")
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                host = urllib.parse.urlsplit(origin).hostname or ""
                if not is_loopback(host):
                    raise ApiError(403, "cross-origin POST rejected; set MENUSCAN_API_TOKEN for remote clients")

        def route(self, method: str):
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path.rstrip("/")
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query).items()}
            if path == "/v1/health":
                return self.send_json(200, self.health())
            if not self.authorized():
                return self.send_json(401, {"error": "missing or wrong bearer token"})
            self.check_csrf(method)
            con = db.connect()
            try:
                handler, args = self.dispatch(method, path)
                return handler(con, q, *args)
            finally:
                con.close()

        def dispatch(self, method: str, path: str):
            table = [
                ("POST", r"/v1/jobs", self.post_job), ("GET", r"/v1/jobs", self.list_jobs),
                ("GET", r"/v1/jobs/(\d+)", self.get_job), ("POST", r"/v1/visits/(\d+)/venue", self.post_venue),
                ("GET", r"/v1/places", self.get_places), ("GET", r"/v1/venues", self.get_venues),
                ("GET", r"/v1/venues/(\d+)", self.get_venue), ("GET", r"/v1/menus", self.get_menus),
                ("GET", r"/v1/menus/(\d+)/changes", self.get_changes), ("GET", r"/v1/uses", self.get_uses),
                ("GET", r"/v1/search", self.get_search),
            ]
            allowed = []
            for m, pat, fn in table:
                hit = re.fullmatch(pat, path)
                if hit:
                    if m == method:
                        return fn, [int(g) for g in hit.groups()]
                    allowed.append(m)
            raise ApiError(405 if allowed else 404, f"{method} not allowed here" if allowed else f"no route {path}")

        def handle_any(self, method: str):
            try:
                self.route(method)
            except ApiError as e:
                self.send_json(e.status, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                self.send_json(500, {"error": f"{type(e).__name__}: {e}"[:500]})

        def do_GET(self):
            self.handle_any("GET")

        def do_POST(self):
            self.handle_any("POST")

        # ------------------------------------------------ endpoints
        def health(self) -> dict:
            con = db.connect()
            try:
                counts = {r[0]: r[1] for r in con.execute("SELECT status, count(*) FROM job GROUP BY status")}
            finally:
                con.close()
            return {"ok": True, "version": VERSION, "jobs": counts, "auth": bool(token)}

        def post_job(self, con, q):
            ctype = self.headers.get("Content-Type", "")
            raw = self.body()
            if ctype.startswith("multipart/form-data"):
                req, files = parse_multipart(ctype, raw)
            elif ctype.startswith("application/json") or raw[:1] in (b"{", b"["):
                try:
                    req = json.loads(raw or b"{}")
                except json.JSONDecodeError as e:
                    raise ApiError(400, f"body is not JSON ({e})") from None
                if not isinstance(req, dict):
                    raise ApiError(400, "body must be a JSON object")
                files = parse_json_files(req)
            else:
                raise ApiError(415, "send multipart/form-data or application/json")
            jid = create_job(con, req, files, max_web_cap=max_web_cap)
            worker.wake.set()
            wait = req.get("wait") or q.get("wait") in ("1", "true")
            if wait:  # block until the job ends (at most 30 min), then answer as GET /v1/jobs/{id}
                deadline = time.time() + 1800
                while time.time() < deadline and db.val(con, "SELECT status FROM job WHERE id = ?", jid) in ("queued", "running"):
                    time.sleep(0.5)
                return self.send_json(200, job_view(con, jid))
            return self.send_json(202, {"id": jid, "status": "queued", "url": f"/v1/jobs/{jid}"})

        def list_jobs(self, con, q):
            limit = max(1, min(int(q.get("limit", 20)), 200))
            ids = [r[0] for r in con.execute("SELECT id FROM job ORDER BY id DESC LIMIT ?", (limit,))]
            return self.send_json(200, {"jobs": [job_view(con, j, full=False) for j in ids]})

        def get_job(self, con, q, jid):
            return self.send_json(200, job_view(con, jid))

        def post_venue(self, con, q, vid):
            from . import place
            try:
                req = json.loads(self.body() or b"{}")
            except json.JSONDecodeError:
                raise ApiError(400, "body is not JSON") from None
            if not db.val(con, "SELECT 1 FROM visit WHERE id = ?", vid):
                raise ApiError(404, f"no visit {vid}")
            name, unknown = (req.get("name") or "").strip(), bool(req.get("unknown"))
            if not name and not unknown:
                raise ApiError(400, '{"name": "Bar Name"} or {"unknown": true}')
            with WRITE, db.write_lock():
                s = place.answer(con, vid, name or None, unknown=unknown, log=lambda *_: None)
            return self.send_json(200, s)

        def get_places(self, con, q):
            from . import place
            return self.send_json(200, {"visits": [place.summary(con, v) for v in place.unsure_visits(con)]})

        def get_venues(self, con, q):
            rows = db.rows(con, """SELECT v.id, v.name, v.city, v.needs_review,
                                          (SELECT count(*) FROM menu m WHERE m.venue_id = v.id) AS menus
                                   FROM venue v ORDER BY v.name""")
            return self.send_json(200, {"venues": [dict(r) for r in rows]})

        def get_venue(self, con, q, vid):
            from . import export
            out = export.export(con, vid)
            if not out["venues"]:
                raise ApiError(404, f"no venue {vid}")
            return self.send_json(200, out)

        def get_menus(self, con, q):
            from . import queries
            return self.send_json(200, {"menus": [dict(r) for r in queries.menus(con, q.get("venue"))]})

        def get_changes(self, con, q, mid):
            from . import diff
            if not db.val(con, "SELECT 1 FROM menu WHERE id = ?", mid):
                raise ApiError(404, f"no menu {mid}")
            return self.send_json(200, {"menu": mid, "history": diff.menu_history(con, mid)})

        def get_uses(self, con, q):
            from . import queries
            if not q.get("term"):
                raise ApiError(400, "term= is required")
            rows = queries.items_using(con, q["term"], venue=q.get("venue"), kind=q.get("type"))
            return self.send_json(200, {"term": q["term"], "items": [dict(r) for r in rows]})

        def get_search(self, con, q):
            from . import queries
            if not q.get("q"):
                raise ApiError(400, "q= is required")
            limit = max(1, min(int(q.get("limit", 30)), 200))
            rows = queries.search(con, q["q"], limit=limit, venue=q.get("venue"))
            return self.send_json(200, {"q": q["q"], "results": [dict(r) for r in rows]})

    return Handler


def serve(host: str = "127.0.0.1", port: int = 8766, *, max_web_cap: int = 20, runner=run_job,
          ready=None) -> ThreadingHTTPServer:
    """Start the worker and the server; blocks unless `ready` is given (then returns the started server)."""
    token = os.environ.get("MENUSCAN_API_TOKEN") or None
    if not is_loopback(host) and not token:
        raise SystemExit(f"refusing to listen on {host} without MENUSCAN_API_TOKEN (anyone on the network could "
                         "spend your plan usage and read your menus)")
    db.connect().close()  # create / migrate the database before threads start
    worker = Worker(runner)
    worker.start()
    srv = ThreadingHTTPServer((host, port), make_handler(token=token, worker=worker, max_web_cap=max_web_cap))
    srv.worker = worker  # type: ignore[attr-defined]
    if ready is not None:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        ready(srv)
        return srv
    print(f"menuscan api: http://{host}:{srv.server_address[1]}/v1/health  (auth {'on' if token else 'off'})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop = True
    return srv
