"""The HTTP service (menuscan/service.py) end to end over a real socket, with a stand-in job runner: no model
calls, no Vision, a throwaway data folder."""
import base64
import json
import os
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from menuscan import db, service


def fake_runner(calls):
    def run(req, log):
        log("working")
        calls.append(req)
        if req.get("urls") == ["https://down.example/menu"]:
            return {"visit_ids": [], "runs": [], "errors": ["could not reach down.example"]}
        return {"visit_ids": [], "runs": [{"capture_ids": []}], "model_calls": 0, "cost_usd_equiv": 0.0}
    return run


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="menuscan-api-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._env = {k: os.environ.get(k) for k in ("MENUSCAN_DATA", "MENUSCAN_API_TOKEN")}
        os.environ["MENUSCAN_DATA"] = self.tmp
        os.environ.pop("MENUSCAN_API_TOKEN", None)
        self.addCleanup(self._restore)
        self.calls = []

    def _restore(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def start(self, token=None):
        if token:
            os.environ["MENUSCAN_API_TOKEN"] = token
        box = {}
        srv = service.serve("127.0.0.1", 0, runner=fake_runner(self.calls), ready=lambda s: box.setdefault("s", s))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(setattr, srv.worker, "stop", True)
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"
        self.token = token
        return srv

    def call(self, method, path, body=None, ctype=None, token=None):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if ctype:
            req.add_header("Content-Type", ctype)
        if token or self.token:
            req.add_header("Authorization", f"Bearer {token or self.token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def wait_done(self, jid):
        for _ in range(100):
            st, j = self.call("GET", f"/v1/jobs/{jid}")
            if j["status"] in ("done", "failed"):
                return j
            time.sleep(0.05)
        self.fail(f"job {jid} did not finish")

    def test_health_needs_no_token_but_everything_else_does(self):
        self.start(token="s3cret")
        st, h = self.call("GET", "/v1/health", token="wrong")
        self.assertEqual((st, h["ok"], h["auth"]), (200, True, True))
        self.assertEqual(self.call("GET", "/v1/venues", token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/v1/venues")[0], 200)

    def test_refuses_a_network_bind_without_a_token(self):
        with self.assertRaises(SystemExit):
            service.serve("0.0.0.0", 0, runner=fake_runner(self.calls), ready=lambda s: None)

    def test_multipart_upload_is_saved_safely_and_run_with_safe_defaults(self):
        self.start()
        b = "----menuscanTEST"
        parts = [("venue", None, b"Bar Name"), ("date", None, b"2026-11-02"), ("urls", None, b"https://a.example/menu"),
                 ("file", "../../etc/passwd.jpg", b"\xff\xd8\xff fake jpeg"), ("file", "menu.pdf", b"%PDF-1.4 x"),
                 ("file", "menu.pdf", b"%PDF-1.4 y")]
        body = b""
        for name, fn, data in parts:
            disp = f'form-data; name="{name}"' + (f'; filename="{fn}"' if fn else "")
            body += f"--{b}\r\nContent-Disposition: {disp}\r\n\r\n".encode() + data + b"\r\n"
        body += f"--{b}--\r\n".encode()
        st, r = self.call("POST", "/v1/jobs", body, f"multipart/form-data; boundary={b}")
        self.assertEqual(st, 202)
        j = self.wait_done(r["id"])
        self.assertEqual(j["status"], "done")
        req = self.calls[-1]
        names = sorted(Path(f).name for f in req["files"])
        self.assertEqual(names, ["menu (2).pdf", "menu.pdf", "passwd.jpg"])
        for f in req["files"]:  # every file inside this job's folder
            self.assertIn(Path(self.tmp).resolve() / "imports" / "api", Path(f).resolve().parents)
        self.assertEqual((req["venue"], req["date"], req["urls"]), ("Bar Name", "2026-11-02", ["https://a.example/menu"]))
        self.assertEqual((req["web"], req["max_web"], req["one_visit"]), (False, 0, True))  # no web lookups unless asked

    def test_json_job_with_base64_text_and_wait(self):
        self.start()
        payload = {"files": [{"name": "board.png", "data_base64": base64.b64encode(b"\x89PNG data").decode()}],
                   "text": "Garden Spritz 15\ngin, elderflower", "web": True, "max_web": 500, "wait": True,
                   "client": "scraper"}
        st, j = self.call("POST", "/v1/jobs", json.dumps(payload).encode(), "application/json")
        self.assertEqual((st, j["status"], j["client"]), (200, "done", "scraper"))
        self.assertEqual(sorted(j["request"]["files"]), ["board.png", "pasted text.txt"])
        self.assertEqual(self.calls[-1]["max_web"], 20)  # capped by the server
        self.assertEqual(j["captures"], [])

    def test_rejects_bad_input(self):
        self.start()
        bad = [({"urls": ["file:///etc/hosts"]}, 400), ({}, 400), ({"files": [{"name": "x"}]}, 400),
               ({"text": "x", "date": "yesterday"}, 400), ({"text": "x", "web": True, "max_web": "nope"}, 400)]
        for payload, code in bad:
            self.assertEqual(self.call("POST", "/v1/jobs", json.dumps(payload).encode(), "application/json")[0], code,
                             payload)
        self.assertEqual(self.call("POST", "/v1/jobs", b"hello", "text/plain")[0], 415)
        self.assertEqual(self.call("GET", "/v1/nope")[0], 404)
        self.assertEqual(self.call("GET", "/v1/jobs/999")[0], 404)
        self.assertEqual(self.call("POST", "/v1/venues", b"{}", "application/json")[0], 405)

    def test_clamps_negative_max_web_and_blocks_cross_origin_post(self):
        self.start()
        st, j = self.call("POST", "/v1/jobs",
                          json.dumps({"text": "Gin 14", "web": True, "max_web": -5, "wait": True}).encode(),
                          "application/json")
        self.assertEqual(st, 200)
        self.assertEqual(self.calls[-1]["max_web"], 0)
        req = urllib.request.Request(self.base + "/v1/jobs", data=b'{"text":"Gin 14"}', method="POST",
                                     headers={"Content-Type": "application/json", "Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_a_job_whose_only_input_failed_is_failed(self):
        self.start()
        st, r = self.call("POST", "/v1/jobs", json.dumps({"urls": ["https://down.example/menu"]}).encode(),
                          "application/json")
        j = self.wait_done(r["id"])
        self.assertEqual((j["status"], j["errors"]), ("failed", ["could not reach down.example"]))

    def test_reads(self):
        self.start()
        con = db.connect()
        db.insert(con, "venue", name="Bar Name", slug="bar-name")
        con.close()
        self.assertEqual(self.call("GET", "/v1/venues")[1]["venues"][0]["name"], "Bar Name")
        self.assertEqual(self.call("GET", "/v1/places")[1], {"visits": []})
        self.assertEqual(self.call("GET", "/v1/uses")[0], 400)
        self.assertEqual(self.call("GET", "/v1/search?q=spritz")[0], 200)
        self.assertEqual(self.call("POST", "/v1/visits/5/venue", b'{"name": "X"}', "application/json")[0], 404)


if __name__ == "__main__":
    unittest.main()
