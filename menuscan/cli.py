"""menuscan command line. `python3 -m menuscan <command> --help`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import os
import sys

from . import db


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def cmd_ingest(a):
    from . import pipeline
    s = pipeline.ingest(a.paths, venue_name=a.venue, dry_run=a.dry_run, force=a.force, workers=a.workers,
                        normalize_too=not a.no_normalize, web=not a.no_web, max_web=a.max_web,
                        place_lookup=not a.no_place_lookup,
                        log=(lambda *_: None) if a.quiet else print)
    print("\nSUMMARY " + json.dumps(s, ensure_ascii=False))


def cmd_intake(a):
    from pathlib import Path
    from . import group, intake
    con = db.connect()
    res = intake.intake(con, [Path(p) for p in a.paths])
    group.group(con, [x for x, _ in res], [Path(p) for p in a.paths if Path(p).is_dir()])


def cmd_status(a):
    con = db.connect()
    q = lambda sql: db.val(con, sql)
    _print_json({
        "venues": q("SELECT count(*) FROM venue"), "venues_needing_review": q("SELECT count(*) FROM venue WHERE needs_review"),
        "menus": q("SELECT count(*) FROM menu"), "captures": q("SELECT count(*) FROM capture"),
        "items": q("SELECT count(*) FROM item"), "observations": q("SELECT count(*) FROM observation"),
        "observations_needing_review": q("SELECT count(*) FROM observation WHERE needs_review"),
        "assets": q("SELECT count(*) FROM asset"), "pages": q("SELECT count(*) FROM page"), "lines": q("SELECT count(*) FROM line"),
        "kb_entities": q("SELECT count(*) FROM entity"), "kb_stubs": q("SELECT count(*) FROM entity WHERE status = 'stub'"),
        "model_calls": q("SELECT count(*) FROM llm_call WHERE ok = 1"),
        "last_run": dict(db.one(con, "SELECT id, command, status, started_at, finished_at FROM run ORDER BY id DESC LIMIT 1") or {}),
    })


def cmd_venues(a):
    con = db.connect()
    for v in db.rows(con, """SELECT v.id, v.name, trim(coalesce(v.city, '') || ', ' || coalesce(v.country, ''), ', ') AS city,
                                    v.needs_review,
                                    (SELECT count(*) FROM menu m WHERE m.venue_id = v.id) AS menus,
                                    (SELECT count(DISTINCT i.id) FROM item i JOIN menu m ON m.id = i.menu_id WHERE m.venue_id = v.id) AS items
                             FROM venue v ORDER BY v.name"""):
        print(f"{v['id']:>4}  {v['name']}{' (' + v['city'] + ')' if v['city'] else ''}  menus={v['menus']} items={v['items']}"
              + ("  [needs review]" if v["needs_review"] else ""))


def cmd_show(a):
    from . import queries
    con = db.connect()
    if a.what == "venue":
        print("menu [kind] | section | item | type | first seen .. last seen | captures | current | observation id | price")
        for r in queries.venue_items(con, int(a.id)):
            cur = {1: "current", 0: "gone"}.get(r["is_current"], "not seen lately")
            print(f"{r['menu']} [{r['menu_kind']}] | {r['section'] or ''} | {r['item']} | {r['item_type']} | "
                  f"{(r['first_seen'] or '?')[:10]} .. {(r['last_seen'] or '?')[:10]} | {r['n_captures']} | {cur} | "
                  f"{r['last_observation_id']} | {r['last_prices'] or ''}")
    elif a.what == "item":
        _print_json(queries.observation_detail(con, int(a.id)))
    elif a.what == "capture":
        c = db.one(con, "SELECT c.*, m.name AS menu, v.name AS venue FROM capture c JOIN menu m ON m.id = c.menu_id "
                        "JOIN venue v ON v.id = m.venue_id WHERE c.id = ?", int(a.id))
        _print_json(dict(c))
        for o in db.rows(con, "SELECT o.id, o.name_verbatim, s.name_verbatim AS section, o.needs_review, "
                              "(SELECT group_concat(price_verbatim, ' / ') FROM price p WHERE p.observation_id = o.id) AS prices "
                              "FROM observation o LEFT JOIN section s ON s.id = o.section_id WHERE o.capture_id = ? ORDER BY o.seq",
                         int(a.id)):
            print(f"  {o['id']:>5}  {o['name_verbatim']}  [{o['section'] or ''}]  {o['prices'] or ''}"
                  + ("  *review*" if o["needs_review"] else ""))


def _table(rows, cols: list[str]) -> None:
    print(" | ".join(cols))
    for r in rows:
        print(" | ".join("" if r[c] is None else str(r[c]).replace("\n", " / ") for c in cols))


def cmd_search(a):
    from . import queries
    con = db.connect()
    rows = queries.search(con, a.query, limit=a.limit, venue=a.venue)
    _table(rows, ["kind", "ref", "name", "venue", "menu", "seen", "snip"])
    if len(rows) == a.limit:
        print(f"(first {a.limit} hits; --limit N for more)")


def cmd_uses(a):
    from . import queries
    con = db.connect()
    rows = queries.items_using(con, a.term, venue=a.venue, kind=a.type)
    if not rows:
        print(f"nothing in the KB or on any menu matches {a.term!r} (try `menuscan search {a.term!r}`)")
        return
    _table(rows, ["venue", "menu", "item", "seen", "printed_as", "via", "site", "observation_id"])
    print(f"({len(rows)} rows; `menuscan show item <observation_id>` for the full item)")


def cmd_places(a):
    from . import place
    con = db.connect()
    ids = [int(x) for x in a.visit] if a.visit else place.unsure_visits(con)
    out = []
    for vid in ids:
        if not a.cached:
            s = place.refresh(con, vid, lookup=place.lookup_enabled(), log=print if not a.json else (lambda *_: None))
        out.append(place.summary(con, vid) | ({"strong_match": s["auto"]["name"]} if not a.cached and s["auto"] else {}))
    if a.json:
        _print_json(out)
        return
    if not out:
        print("every visit has a venue")
    for o in out:
        print(f"\nvisit {o['visit']} · {o['when'] or 'undated'} · {len(o['files'])} file(s): {', '.join(o['files'][:3])}"
              + (" …" if len(o['files']) > 3 else "") + ("" if o["has_gps"] else " · no GPS"))
        if o["titles"]:
            print(f"   menu: {' / '.join(o['titles'])}")
        if o["items"]:
            print(f"   items: {', '.join(o['items'])}")
        if o.get("strong_match"):
            print(f"   strong evidence for {o['strong_match']} (re-run ingest on these files, or answer below)")
        for k, c in enumerate(o["candidates"], 1):
            print(f"   {k}. {c['name']}{' (in your database)' if c['in_database'] else ''} — " + "; ".join(c["why"]))
        if not o["candidates"]:
            print("   no candidates" + ("" if o["has_gps"] else " (no GPS, no same-night neighbour)"))
        print(f"   answer: menuscan place {o['visit']} \"<name>\"   or   menuscan place {o['visit']} --unknown")


def cmd_place(a):
    from . import place
    if not a.unknown and not a.name:
        sys.exit("give the venue name, or --unknown")
    with db.write_lock():
        con = db.connect()
        try:
            r = place.answer(con, int(a.visit), a.name, unknown=a.unknown, log=(lambda *_: None) if a.quiet else print)
        finally:
            con.close()
    print("\nSUMMARY " + json.dumps(r, ensure_ascii=False))


def cmd_menus(a):
    from . import queries
    _table(queries.menus(db.connect(), a.venue), ["id", "venue", "menu", "kind", "captures", "first", "last", "items"])


def cmd_changes(a):
    from . import diff
    con = db.connect()
    m = db.one(con, "SELECT m.id, m.name, v.name AS venue FROM menu m JOIN venue v ON v.id = m.venue_id WHERE m.id = ?",
               int(a.menu_id))
    if not m:
        sys.exit(f"no menu with id {a.menu_id} (`menuscan menus` lists them)")
    hist = diff.menu_history(con, m["id"])
    if a.json:
        _print_json(hist)
        return
    print(f"{m['venue']} — {m['name']} (menu {m['id']})")
    if not hist:
        caps = diff.captures_in_order(con, m["id"])
        print(f"  only {len(caps)} capture(s): nothing to compare")
    for h in hist:
        f, t = h["from"], h["to"]
        print(f"\n{(f['when_date'] or '?')[:10]} {f['title'] or ''!r} (capture {f['id']}, {f['coverage']}) -> "
              f"{(t['when_date'] or '?')[:10]} {t['title'] or ''!r} (capture {t['id']}, {t['coverage']})")
        if t["coverage"] != "full":
            print("  (newer capture is not known to be the full menu: missing items are not_seen, not removed;"
                  f" `menuscan coverage {t['id']} full` if it was)")
        if not h["changes"]:
            print("  no changes")
        for c in h["changes"]:
            if c["change"] == "price":
                print(f"  price     {c['item']}  {c['old']} -> {c['new']}" + (f"  ({c['what']})" if c["what"] not in (None, "default") else ""))
            elif c["change"] == "text":
                new = " ".join((c["new"] or "").split("\n")[1:])[:110]
                print(f"  text      {c['item']}  now: {new}")
            else:
                print(f"  {c['change']:<9} {c['item']}")


def cmd_queue(a):
    con = db.connect()
    print("Observations needing review:")
    for r in db.rows(con, "SELECT o.id, o.name_verbatim, o.review_note FROM observation o WHERE needs_review = 1 LIMIT ?", a.limit):
        print(f"  {r['id']:>5}  {r['name_verbatim']}: {(r['review_note'] or '')[:120]}")
    print("Venues needing review:")
    for r in db.rows(con, "SELECT id, name FROM venue WHERE needs_review = 1"):
        print(f"  {r['id']:>5}  {r['name']}")
    print("Unresolved KB terms (most mentioned first):")
    for r in db.rows(con, "SELECT * FROM v_resolve_queue LIMIT ?", a.limit):
        print(f"  {r['entity_id']:>5}  {r['kind']:<10} {r['name']}  ({r['mentions']} mentions; tried {r['tried']})")


def cmd_cost(a):
    con = db.connect()
    where, args = ("WHERE run_id = ?", (a.run,)) if a.run else ("", ())
    rows = con.execute(f"""SELECT stage, model, rung, count(*) AS calls, sum(ok) AS ok,
                                  sum(input_tokens) AS input, sum(cache_read_tokens) AS cache_read,
                                  sum(cache_write_tokens) AS cache_write, sum(output_tokens) AS output,
                                  sum(COALESCE(web_searches,0)) AS web, round(sum(COALESCE(cost_usd,0)), 4) AS usd,
                                  round(avg(duration_ms)/1000.0, 1) AS avg_s
                           FROM llm_call {where} GROUP BY stage, model, rung ORDER BY stage, model""", args).fetchall()
    print(f"{'stage':<10}{'model':<28}{'rung':<8}{'calls':>6}{'ok':>5}{'in+cache':>10}{'out':>8}{'web':>5}{'usd*':>9}{'avg s':>7}")
    tot = 0.0
    for r in rows:
        tin = (r["input"] or 0) + (r["cache_read"] or 0) + (r["cache_write"] or 0)
        print(f"{r['stage'] or '':<10}{(r['model'] or '')[:27]:<28}{r['rung'] or '':<8}{r['calls']:>6}{r['ok'] or 0:>5}"
              f"{tin:>10}{r['output'] or 0:>8}{r['web']:>5}{r['usd']:>9.4f}{r['avg_s'] or 0:>7}")
        tot += r["usd"] or 0
    print(f"total ≈ ${tot:.4f} API-equivalent (*billed to the Claude plan, not an API key)")


def cmd_view(a):
    from . import view
    path = view.build(db.connect())
    print(path)


def cmd_serve(a):
    """Serve data/ over HTTP (localhost only) so the browser can load data.js and the page images."""
    import functools
    import http.server
    from . import view
    view.build(db.connect())
    import posixpath
    import urllib.parse

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):  # only the site and the page images; never the database or the archived originals
            path = posixpath.normpath(urllib.parse.unquote(urllib.parse.urlsplit(self.path).path))
            if path in ("/", "/site"):
                self.send_response(302)
                self.send_header("Location", "/site/index.html")
                self.end_headers()
                return
            if not path.startswith(("/site/", "/derived/")) or "\\" in path:
                self.send_error(404)
                return
            super().do_GET()

        def do_HEAD(self):
            self.send_error(405)

        def list_directory(self, path):
            self.send_error(404)
            return None

        def end_headers(self):
            self.send_header("Cache-Control", "no-cache")  # a rebuilt data.js shows on reload
            super().end_headers()

        def log_message(self, *args):
            pass

    handler = functools.partial(Handler, directory=str(db.data_dir()))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), handler)
    print(f"menuscan browser: http://127.0.0.1:{a.port}/site/index.html", flush=True)
    srv.serve_forever()


def cmd_forget(a):
    import hashlib
    from . import manage
    with db.write_lock():
        con = db.connect()
        try:
            p = Path(a.file)
            if p.is_file():
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                rows = db.rows(con, "SELECT id, orig_name FROM asset WHERE sha256 = ?", digest)
            else:
                rows = db.rows(con, "SELECT id, orig_name FROM asset WHERE orig_name = ?", a.file)
            if not rows:
                print(f"not in the database: {a.file}")
                return
            for r in rows:
                print(f"forgot {r['orig_name']}: " + json.dumps(manage.forget_asset(con, r["id"])))
        finally:
            con.close()


def cmd_export(a):
    from . import export
    con = db.connect()
    data = export.export(con, venue_id=a.venue)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(a.out)
    else:
        _print_json(data)


def cmd_normalize(a):
    from . import normalize
    with db.write_lock():
        con = db.connect()
        try:
            caps = [int(x) for x in a.capture] if a.capture else [r[0] for r in con.execute("SELECT id FROM capture")]
            normalize.normalize_captures(con, caps, force=a.force)
        finally:
            con.close()


def cmd_resolve(a):
    from . import resolve
    with db.write_lock():
        con = db.connect()
        try:
            _print_json(resolve.resolve_queue(con, web=not a.no_web, max_web=a.max_web, limit=a.limit,
                                              dry_run=a.dry_run, retry=a.retry, max_sonnet=a.max_sonnet))
            if not a.dry_run:
                from . import queries
                queries.rebuild_search(con)  # search tags are KB ancestors
        finally:
            con.close()


def _venue_arg(con, ref: str):
    from . import venue
    r = db.one(con, "SELECT * FROM venue WHERE id = ?", int(ref)) if ref.isdigit() else venue.find(con, ref)
    if not r:
        sys.exit(f"no venue {ref!r} (`menuscan venues` lists them)")
    return r


def cmd_venue(a):
    """venue set <venue> --city C --country CC [--admin A] | venue locate [<venue> ...] [--again]"""
    from . import place, venue
    with db.write_lock():
        con = db.connect()
        try:
            if a.action == "set":
                if len(a.venues) != 1 or (a.city is None and a.country is None):
                    sys.exit('usage: menuscan venue set <id or name> --city "City" --country CC [--admin "Area"]')
                ven = _venue_arg(con, a.venues[0])
                try:
                    venue.set_locality(con, ven["id"], city=a.city, country=a.country, admin_area=a.admin)
                except ValueError as e:
                    sys.exit(str(e))
                r = db.one(con, "SELECT name, city, admin_area, country, locality_via FROM venue WHERE id = ?", ven["id"])
                print(f"{r['name']}: {', '.join(x for x in (r['city'], r['admin_area'], r['country']) if x)} (user)")
                return
            if not place.lookup_enabled():
                sys.exit("place lookups are off (MENUSCAN_PLACE_LOOKUP=0): nothing is sent to Apple")
            ids = [_venue_arg(con, x)["id"] for x in a.venues] or [r[0] for r in con.execute(
                "SELECT DISTINCT venue_id FROM visit WHERE venue_id IS NOT NULL AND lat IS NOT NULL ORDER BY venue_id")]
            out = [venue.locate(con, i, again=a.again) for i in ids]
        finally:
            con.close()
    if a.json:
        _print_json(out)
        return
    for o in out:
        where = ", ".join(x for x in (o.get("city"), o.get("admin_area"), o.get("country")) if x)
        print(f"{o['venue_id']:>4}  {o['venue']}: {o['status']}{'  · ' + where if where else ''}")
    print("(correct any with: menuscan venue set <id or name> --city \"City\" --country CC)")


def cmd_kb(a):
    from . import kb
    con = db.connect()
    if a.action == "show":
        e = kb.best(con, a.args[0])
        if not e:
            print("not found")
            return
        _print_json({"entity": dict(e), "ancestors": [r["name"] for r in kb.ancestors(con, e["id"])],
                     "edges": [dict(r) for r in con.execute(
                         "SELECT r.predicate, o.name AS object, r.method, r.conf, r.source FROM entity_rel r "
                         "JOIN entity o ON o.id = r.object_id WHERE r.subject_id = ?", (e["id"],))]})
    elif a.action == "set":  # kb set "<term>" is_a "<category>"
        term, pred, obj = a.args[:3]
        s = kb.best(con, term)
        o = kb.best(con, obj)
        if not s or not o:
            sys.exit("both terms must exist in the KB")
        kb.add_rel(con, s["id"], pred, o["id"], "user", 1.0)
        con.execute("UPDATE entity SET status = 'ok' WHERE id = ?", (s["id"],))
        print(f"{s['name']} {pred} {o['name']} (user)")
    elif a.action == "unset":  # kb unset "<term>" is_a "<category>": drop a wrong learned edge
        term, pred, obj = a.args[:3]
        s = kb.best(con, term)
        o = kb.best(con, obj)
        if not s or not o:
            sys.exit("both terms must exist in the KB")
        n = con.execute("DELETE FROM entity_rel WHERE subject_id = ? AND predicate = ? AND object_id = ? AND method <> 'seed'",
                        (s["id"], pred, o["id"])).rowcount
        print(f"removed {n} edge(s): {s['name']} {pred} {o['name']}" if n else "no learned edge to remove (seed edges: edit the seed)")
        if n and pred == "is_a" and s["kind"] != "brand" and not kb.is_categorised(con, s["id"]):
            con.execute("UPDATE entity SET status = 'stub' WHERE id = ?", (s["id"],))
            print(f"{s['name']} has no category now: back in the resolve queue (`menuscan kb set` to give one)")
    elif a.action == "merge":  # kb merge <keep_id> <drop_id>
        kb.merge_entity(con, int(a.args[0]), int(a.args[1]))
        print("merged")
    if a.action != "show":
        from . import queries
        queries.rebuild_search(con)  # search tags are KB ancestors


def cmd_doctor(a):
    """Check what menuscan needs on this machine. Exit 1 if something required is missing."""
    import platform
    import shutil
    import sqlite3
    import subprocess
    from . import llm, place, vision
    rows: list[tuple[bool, str, str]] = []
    rows.append((sys.platform == "darwin", "macOS", platform.mac_ver()[0] or sys.platform))
    rows.append((sys.version_info >= (3, 9), "python >= 3.9", platform.python_version()))
    v = tuple(int(x) for x in sqlite3.sqlite_version.split("."))
    rows.append((v >= (3, 35), "sqlite >= 3.35", sqlite3.sqlite_version))
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        rows.append((True, "sqlite FTS5", "available"))
    except sqlite3.Error as e:
        rows.append((False, "sqlite FTS5", str(e)))
    try:
        rows.append((True, "vision helper", str(vision.ensure_built())))
    except Exception as e:  # noqa: BLE001
        rows.append((False, "vision helper", str(e)[:200]))
    rows.append((bool(shutil.which("textutil")), "textutil (Word/RTF/HTML files)", shutil.which("textutil") or "missing"))
    cb = llm.claude_bin()
    try:
        out = subprocess.run([cb, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                             env=llm.scrubbed_env())
        rows.append((out.returncode == 0, "claude CLI", f"{cb}: {(out.stdout or out.stderr).strip()[:60]}"))
    except OSError as e:
        rows.append((False, "claude CLI", f"{cb}: {e} (install Claude Code and log in; or set MENUSCAN_CLAUDE)"))
    d = db.data_dir()
    rows.append((os.access(d, os.W_OK), "data folder", f"{d} (MENUSCAN_DATA to move it)"))
    rows.append((True, "Apple Maps lookups", "on (MENUSCAN_PLACE_LOOKUP=0 turns off)" if place.lookup_enabled() else "off"))
    rows.append((True, "API token", "set" if os.environ.get("MENUSCAN_API_TOKEN") else "not set (api: loopback only)"))
    for ok, what, detail in rows:
        print(f"{'ok  ' if ok else 'FAIL'}  {what:32} {detail}")
    print("\nmodel calls run through the claude CLI under its own login (plan usage); never an API key.")
    if not all(ok for ok, _, _ in rows):
        sys.exit(1)


def cmd_api(a):
    from . import service
    service.serve(a.host, a.port, max_web_cap=a.max_web)


def cmd_coverage(a):
    con = db.connect()
    c = db.one(con, "SELECT id, title, coverage FROM capture WHERE id = ?", int(a.capture_id))
    if not c:
        sys.exit(f"no capture {a.capture_id} (`menuscan changes <menu id>` shows capture ids)")
    with db.tx(con):
        con.execute("UPDATE capture SET coverage = ?, coverage_via = 'user' WHERE id = ?", (a.coverage, c["id"]))
    print(f"capture {c['id']} {c['title'] or ''!r}: {c['coverage']} -> {a.coverage} (kept on rebuilds)")


def cmd_menu_merge(a):
    from . import manage
    with db.write_lock():
        con = db.connect()
        try:
            manage.merge_menus(con, int(a.keep), int(a.drop))
        finally:
            con.close()
    print("merged")


def cmd_import(a):
    from . import importer
    con = db.connect()
    import contextlib
    import io
    for path in a.path:  # one SUMMARY line per input
        with contextlib.redirect_stdout(io.StringIO()) if a.quiet else contextlib.nullcontext():
            try:
                s = importer.import_path(con, path, venue_name=a.venue, date=a.date, url=a.url, web=not a.no_web,
                                         max_web=a.max_web)
            except (OSError, ValueError) as e:  # an unreachable URL or unreadable file: say so, go on
                s = {"input": path, "error": str(e)[:300]}
        print("\nSUMMARY " + json.dumps(s, ensure_ascii=False))


def main(argv=None):
    p = argparse.ArgumentParser(prog="menuscan", description="Read menus into a structured local database.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ingest", help="photos / PDFs / screenshots / folders -> database (full pipeline)")
    s.add_argument("paths", nargs="+")
    s.add_argument("--venue", help="venue name for everything in this run")
    s.add_argument("--dry-run", action="store_true", help="stop before the first uncached model call")
    s.add_argument("--force", action="store_true", help="redo triage/extraction/persist even if stored")
    s.add_argument("--no-web", action="store_true", help="resolve terms from cache and model knowledge only")
    s.add_argument("--max-web", type=int, default=None, help="cap on web-search resolutions this run")
    s.add_argument("--no-normalize", action="store_true")
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--quiet", action="store_true")
    s.add_argument("--no-place-lookup", action="store_true",
                   help="never send photo GPS to Apple Maps to see what is there (also MENUSCAN_PLACE_LOOKUP=0)")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("import", help="pasted text file, URL, or structured JSON from another agent")
    s.add_argument("path", nargs="+", help="http(s) URLs, a .txt/.md of menu text or of links, .webloc, a .json "
                                          "import, or '-' for stdin")
    s.add_argument("--venue")
    s.add_argument("--date", default=None, help="date the menu was seen (YYYY-MM-DD)")
    s.add_argument("--url", default=None, help="where the text came from")
    s.add_argument("--no-web", action="store_true", help="resolve terms from cache and model knowledge only")
    s.add_argument("--max-web", type=int, default=None, help="cap web searches for this import")
    s.add_argument("--quiet", action="store_true", help="print only the SUMMARY line")
    s.set_defaults(fn=cmd_import)

    s = sub.add_parser("forget", help="remove one file and everything built from it (ingest it again to re-read)")
    s.add_argument("file", help="the file's path, or its original file name")
    s.set_defaults(fn=cmd_forget)

    s = sub.add_parser("intake", help="only archive + OCR + group (no model calls)")
    s.add_argument("paths", nargs="+")
    s.set_defaults(fn=cmd_intake)

    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("venues").set_defaults(fn=cmd_venues)

    s = sub.add_parser("show")
    s.add_argument("what", choices=["venue", "item", "capture"])
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("places", help="visits with no venue name: suggestions from same-night photos, scene and "
                                      "GPS (Apple Maps), to ask the user about")
    s.add_argument("visit", nargs="*", help="visit ids (default: every unsure visit)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--cached", action="store_true", help="show stored suggestions only (no lookups)")
    s.set_defaults(fn=cmd_places)

    s = sub.add_parser("place", help="answer where a visit was: re-files its menus under that venue (no model calls)")
    s.add_argument("visit")
    s.add_argument("name", nargs="?")
    s.add_argument("--unknown", action="store_true", help="the user does not know: stop asking")
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_place)

    s = sub.add_parser("venue", help="venue set <venue> --city C --country CC: say where a venue is | "
                                     "venue locate [<venue> ...]: city and country from photo GPS (Apple)")
    s.add_argument("action", choices=["set", "locate"])
    s.add_argument("venues", nargs="*", help="venue ids or names (locate: default every venue with GPS)")
    s.add_argument("--city")
    s.add_argument("--country", help="two-letter ISO code: SG, JP, GB ...")
    s.add_argument("--admin", help="the area above the city (state, prefecture), optional")
    s.add_argument("--again", action="store_true", help="locate: ask Apple again for venues it already placed")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_venue)

    s = sub.add_parser("menus", help="menu ids with venue, kind, captures and date range")
    s.add_argument("--venue", help="venue name contains")
    s.set_defaults(fn=cmd_menus)

    s = sub.add_parser("search", help="full-text search over items, ingredients, brands, categories")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--venue", help="venue name contains")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("uses", help="items that use a term or anything under it in the KB (mezcal, Campari, pasta, "
                                    "fat-washing ...), with venue, menu and date")
    s.add_argument("term")
    s.add_argument("--venue", help="venue name contains")
    s.add_argument("--type", help="item type or menu kind: cocktail, food, wine, coffee, spirit ...")
    s.set_defaults(fn=cmd_uses)

    s = sub.add_parser("changes", help="change list between consecutive captures of a menu (ids: `menuscan menus`)")
    s.add_argument("menu_id")
    s.add_argument("--json", action="store_true", help="full rows instead of the summary")
    s.set_defaults(fn=cmd_changes)

    s = sub.add_parser("queue", help="review queue: flagged items, unknown venues, unresolved terms")
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(fn=cmd_queue)

    s = sub.add_parser("cost", help="model calls by stage and model")
    s.add_argument("--run", type=int)
    s.set_defaults(fn=cmd_cost)

    sub.add_parser("view", help="write the static HTML browser to data/site/").set_defaults(fn=cmd_view)

    s = sub.add_parser("serve", help="build the browser and serve it on http://127.0.0.1:PORT/site/index.html")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("export", help="JSON export")
    s.add_argument("--venue", type=int)
    s.add_argument("--out")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("normalize")
    s.add_argument("--capture", nargs="*")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_normalize)

    s = sub.add_parser("resolve")
    s.add_argument("--no-web", action="store_true")
    s.add_argument("--max-web", type=int)
    s.add_argument("--limit", type=int)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--max-sonnet", type=int, default=5, help="cap Sonnet + web lookups for what Haiku missed (0 = skip)")
    s.add_argument("--retry", action="store_true",
                   help="after adding KB categories: run unresolved/not_found terms through the model tier again "
                        "(web lookups already made are not repeated)")
    s.set_defaults(fn=cmd_resolve)

    s = sub.add_parser("kb", help="kb show <term> | kb set|unset <term> is_a <category> | kb merge <keep> <drop>")
    s.add_argument("action", choices=["show", "set", "unset", "merge"])
    s.add_argument("args", nargs="*")
    s.set_defaults(fn=cmd_kb)

    s = sub.add_parser("doctor", help="check this machine has what menuscan needs")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("api", help="HTTP service for other programs: send menus, read results (docs/API.md)")
    s.add_argument("--host", default="127.0.0.1", help="non-loopback hosts need MENUSCAN_API_TOKEN")
    s.add_argument("--port", type=int, default=8766)
    s.add_argument("--max-web", type=int, default=20, help="cap on web lookups a single job may ask for")
    s.set_defaults(fn=cmd_api)

    s = sub.add_parser("coverage", help="say whether a capture shows the whole menu (full: missing items count as removed)")
    s.add_argument("capture_id")
    s.add_argument("coverage", choices=["full", "partial", "unknown"])
    s.set_defaults(fn=cmd_coverage)

    s = sub.add_parser("menu-merge", help="fold one menu into another (repair a wrong split)")
    s.add_argument("keep")
    s.add_argument("drop")
    s.set_defaults(fn=cmd_menu_merge)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
