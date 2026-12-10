"""`menuscan ingest`: intake -> group -> triage -> extract -> venues -> persist (-> normalize -> resolve -> search).

Every stage is idempotent: files are known by hash, model calls are cached by content, and stored page
extractions are reused while the prompt/schema/validator version is unchanged. A rate limit stops the run;
running the same command again continues where it stopped.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import db, extract, group, intake, llm, manage, merge, triage, venue

EXTRACT_ROLES = ("menu", "section_title", "cover", "intro")


def start_run(con, command: str, input_path: str | None) -> int:
    return db.insert(con, "run", command=command, input_path=input_path, status="running")


def finish_run(con, run_id: int, status: str, summary: dict) -> None:
    con.execute("UPDATE run SET finished_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'), status = ?, summary = ? WHERE id = ?",
                (status, json.dumps(summary, ensure_ascii=False), run_id))


def visits_of(con, asset_ids: list[int]) -> list[int]:
    if not asset_ids:
        return []
    q = f"SELECT DISTINCT visit_id FROM asset WHERE id IN ({','.join('?' * len(asset_ids))}) AND visit_id IS NOT NULL"
    return [r[0] for r in con.execute(q, asset_ids)]


def page_jobs(con, visit_id: int, force: bool = False) -> list[tuple[int, dict]]:
    """(page_id, ctx) for every page of the visit that should be extracted."""
    v = db.one(con, "SELECT * FROM visit WHERE id = ?", visit_id)
    tri = json.loads(v["triage"]) if v["triage"] else {}
    menus = {m["menu_ref"]: m for m in tri.get("menus") or []}
    tv = tri.get("venue") or {}
    rows = triage.visit_pages(con, visit_id)
    by_menu: dict[str, list] = {}
    for r in rows:
        pt = json.loads(db.val(con, "SELECT triage FROM page WHERE id = ?", r["page_id"]) or "{}")
        if r["role"] in EXTRACT_ROLES and pt.get("menu_ref"):
            by_menu.setdefault(pt["menu_ref"], []).append((r, pt))
    jobs = []
    # only triage facts go into the task text: it is part of the cache key, so it must not change between runs
    ven = tv.get("name") if tv.get("evidence") in ("printed", "filename") else None
    for ref, pages in by_menu.items():
        m = menus.get(ref, {})
        carried = None
        prev_r = None
        for i, (r, pt) in enumerate(pages, 1):
            if prev_r is not None and prev_r["asset_id"] != r["asset_id"]:
                carried = None
            ctx = {"venue": ven, "menu_kind": m.get("kind", "other"), "title": m.get("title"),
                   "page_index": i, "page_count": len(pages), "file": r["orig_name"],
                   "item_type": pt.get("item_type") or "other", "role": r["role"], "menu_ref": ref,
                   "printed_page_no": pt.get("printed_page_no"), "carried_section": carried}
            jobs.append((r["page_id"], ctx))
            if pt.get("section_heading"):
                carried = pt["section_heading"]
            prev_r = r
    return jobs


def _extract_worker(page_id: int, ctx: dict, run_id: int, dry_run: bool, force: bool, log) -> tuple[int, str, bool]:
    """Returns (page id, status line, whether the stored extraction changed)."""
    con = db.connect(init=False)
    try:
        before = db.one(con, "SELECT result, problems FROM page_extract WHERE page_id = ?", page_id)
        extract.extract_page(con, page_id, ctx, run_id=run_id, dry_run=dry_run, force=force, log=log)
        r = db.one(con, "SELECT rung, ok, problems, version, result FROM page_extract WHERE page_id = ?", page_id)
        # a new answer, or the same answer with other problems (items carry the page's problems as review notes)
        changed = bool(r and r["result"]) and (
            before is None or before["result"] is None or json.loads(before["result"]) != json.loads(r["result"])
            or json.loads(before["problems"] or "[]") != json.loads(r["problems"] or "[]"))
        if dry_run and (not r or r["version"] != extract.version()):
            return page_id, "dry run: needs a model call", False
        return page_id, (f"{r['rung']} ok" if r and r["ok"] else
                         f"{r['rung'] if r else '?'} needs review: {(json.loads(r['problems'])[:1] if r else '')}"), changed
    finally:
        con.close()


def ingest(paths: list[str], *, venue_name: str | None = None, dry_run: bool = False, force: bool = False,
           workers: int = 4, log=print, normalize_too: bool = True, web: bool = True, max_web: int | None = None,
           observed: str | None = None, observed_source: str = "user", source_url: str | None = None,
           place_lookup: bool = True, one_visit: bool = False) -> dict:
    with db.write_lock():
        return _ingest_locked(paths, venue_name=venue_name, dry_run=dry_run, force=force, workers=workers, log=log,
                              normalize_too=normalize_too, web=web, max_web=max_web, observed=observed,
                              observed_source=observed_source, source_url=source_url, place_lookup=place_lookup,
                              one_visit=one_visit)


def _ingest_locked(paths: list[str], *, venue_name: str | None = None, dry_run: bool = False, force: bool = False,
                   workers: int = 4, log=print, normalize_too: bool = True, web: bool = True, max_web: int | None = None,
                   observed: str | None = None, observed_source: str = "user", source_url: str | None = None,
                   place_lookup: bool = True, one_visit: bool = False) -> dict:
    con = db.connect()
    run_id = start_run(con, "ingest", " ".join(paths))
    summary: dict = {"run_id": run_id}
    t0 = time.time()
    try:
        log("1/6 intake")
        skipped: list = []
        res = intake.intake(con, [Path(p) for p in paths], log=log, skipped=skipped)
        if skipped:
            summary["skipped"] = skipped
        asset_ids = [a for a, _ in res]
        for aid, created in res:  # dates / origin given by the caller (pasted text, URL imports)
            if created and observed:
                con.execute("UPDATE asset SET taken_at = ?, taken_at_source = ? WHERE id = ?", (observed, observed_source, aid))
            if created and source_url:
                con.execute("UPDATE asset SET source_url = ? WHERE id = ?", (source_url, aid))
        structured = [aid for aid in asset_ids if db.val(con, "SELECT kind FROM asset WHERE id = ?", aid) == "structured"]
        if structured:
            from . import importer
            for aid in structured:
                a = db.one(con, "SELECT * FROM asset WHERE id = ?", aid)
                if not a["visit_id"]:
                    if dry_run:
                        log(f"  structured {a['orig_name']}: dry run (would import JSON)")
                        continue
                    data = json.loads(Path(db.abspath(a["path"])).read_text())
                    if venue_name:
                        data.setdefault("venue", {})["name"] = venue_name
                    con.execute("DELETE FROM asset WHERE id = ?", (aid,))  # re-created per menu by the importer
                    importer.import_structured(con, data, origin=Path(a["orig_path"] or a["path"]), web=web,
                                               max_web=max_web, log=log)
            asset_ids = [a for a in asset_ids if a not in structured]
        summary["files"] = len(asset_ids)
        summary["new_files"] = sum(1 for _, c in res if c)
        log("2/6 group")
        group.group(con, asset_ids, [Path(p) for p in paths if Path(p).is_dir()] or [Path(p).parent for p in paths],
                    one_visit=one_visit, log=log)
        visit_ids = visits_of(con, asset_ids)
        summary["visits"] = len(visit_ids)

        log("3/6 triage")
        for vid in visit_ids:
            t = triage.triage_visit(con, vid, run_id=run_id, dry_run=dry_run, force=force)
            roles = [p["role"] for p in t.get("pages", [])]
            log(f"  visit {vid}: {len(t.get('menus', []))} menu(s), pages: "
                + ", ".join(f"{roles.count(r)} {r}" for r in dict.fromkeys(roles)))

        log("4/6 extract")
        jobs = [(pid, ctx) for vid in visit_ids for pid, ctx in page_jobs(con, vid, force)]
        done = 0
        changed_pages: set[int] = set()  # re-extracted with a different answer (e.g. after a validator change)
        dry_uncached = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_extract_worker, pid, ctx, run_id, dry_run, force, log): pid for pid, ctx in jobs}
            for f in as_completed(futs):
                pid, status, changed = f.result()
                if changed:
                    changed_pages.add(pid)
                if status.startswith("dry run:"):
                    dry_uncached += 1
                done += 1
                log(f"  page {pid}: {status}  [{done}/{len(jobs)}]")
        summary["pages_extracted"] = len(jobs)
        if dry_run:
            summary["dry_run"] = True
            summary["uncached_pages"] = dry_uncached
            summary["seconds"] = round(time.time() - t0, 1)
            finish_run(con, run_id, "dry_run", summary)
            return summary

        log("5/6 venues")
        with db.tx(con):
            from . import place
            venue.assign(con, visit_ids, flag=venue_name, log=log,
                         lookup=place_lookup and not dry_run and place.lookup_enabled())
        if visit_ids and place_lookup and place.lookup_enabled():  # city / country from the photos' GPS (Apple)
            for r in db.rows(con, f"""SELECT DISTINCT venue_id FROM visit WHERE id IN ({','.join('?' * len(visit_ids))})
                                       AND venue_id IS NOT NULL AND lat IS NOT NULL""", *visit_ids):
                loc = venue.locate(con, r["venue_id"], log=log)
                if loc["status"].startswith("set"):
                    log(f"  {loc['venue']}: {', '.join(x for x in (loc['city'], loc['country']) if x)}")

        log("6/6 persist")
        order = db.rows(con, f"""SELECT id FROM visit WHERE id IN ({','.join('?' * len(visit_ids))})
                                 ORDER BY started_at, id""", *visit_ids) if visit_ids else []
        captures = []
        # PDFs with an edition date sort by it: persist in document order so earlier editions come first
        for v in sorted(order, key=lambda r: _visit_sort_key(con, r["id"])):
            vid = v["id"]
            tri = json.loads(db.val(con, "SELECT triage FROM visit WHERE id = ?", vid) or "{}")
            taken: set[int] = set()
            for m in tri.get("menus") or []:
                exists = db.val(con, "SELECT id FROM capture WHERE visit_id = ? AND ref = ?", vid, m["menu_ref"])
                if exists:
                    stored_pages = {r["page_id"] for r in db.rows(con, "SELECT page_id FROM capture_page WHERE capture_id = ?", exists)}
                    cur_pages = {r["page_id"] for r in db.rows(con, """SELECT p.id AS page_id FROM page p JOIN asset a ON a.id = p.asset_id
                                                                       WHERE a.visit_id = ? AND json_extract(p.triage, '$.menu_ref') = ?""",
                                                               vid, m["menu_ref"])}
                    stale = bool(stored_pages & changed_pages) or (cur_pages != stored_pages)
                else:
                    stale = False
                if exists and not force and not stale:
                    captures.append(exists)
                    taken.add(db.val(con, "SELECT menu_id FROM capture WHERE id = ?", exists))
                    continue
                with db.tx(con):
                    cap = merge.persist_capture(con, vid, m["menu_ref"], taken_menus=taken, log=log)
                if cap:
                    captures.append(cap)
        with db.tx(con):
            gone = manage.cleanup(con)
        if any(gone.values()):
            log(f"  removed rows left without a sighting: {gone}")
        summary["captures"] = len(captures)
        summary["items"] = db.val(con, f"SELECT count(*) FROM observation WHERE capture_id IN ({','.join('?' * len(captures))})",
                                  *captures) if captures else 0
        summary["needs_review"] = db.val(con, f"SELECT count(*) FROM observation WHERE needs_review = 1 AND capture_id IN "
                                         f"({','.join('?' * len(captures))})", *captures) if captures else 0
        summary["capture_ids"] = captures

        summary.update(post_persist(con, captures, run_id=run_id, dry_run=dry_run, web=web, max_web=max_web,
                                    normalize_too=normalize_too, log=log))
        from . import place
        unsure = [v for v in place.unsure_visits(con) if v in visit_ids]
        summary["unsure_venues"] = unsure
        if unsure:
            log(f"{len(unsure)} visit(s) with no venue name: `menuscan places` lists suggestions; ask the user, "
                f"then `menuscan place <visit> \"Name\"`")
        summary["seconds"] = round(time.time() - t0, 1)
        finish_run(con, run_id, "ok", summary)
    except llm.RateLimited as e:
        summary["error"] = str(e)
        finish_run(con, run_id, "rate_limited", summary)
        log(f"Rate limited: {e}. Re-run the same command later; finished work is kept.")
    except llm.LLMError as e:
        summary["error"] = str(e)
        finish_run(con, run_id, "dry_run" if dry_run else "failed", summary)
        log(str(e))
    finally:
        con.close()
    return summary


def post_persist(con, captures: list[int], *, run_id=None, dry_run: bool = False, web: bool = True,
                 max_web: int | None = None, normalize_too: bool = True, log=print) -> dict:
    """normalize -> resolve -> search index -> cost summary (shared by ingest and import)."""
    from . import normalize, queries, resolve
    out: dict = {"captures": len(captures), "capture_ids": captures}
    if normalize_too and captures:
        log("normalize")
        out["normalize"] = normalize.normalize_captures(con, captures, run_id=run_id, dry_run=dry_run, log=log)
        log("resolve")
        out["resolve"] = resolve.resolve_queue(con, run_id=run_id, dry_run=dry_run, web=web, max_web=max_web,
                                               fresh_only=True, log=log)
    try:
        queries.rebuild_search(con)
    except Exception as e:  # search is a convenience; never fail a run on it
        log(f"  search rebuild skipped: {e}")
    if run_id:
        out.update(cost(con, run_id))
    return out


def _visit_sort_key(con, visit_id: int) -> str:
    d = db.val(con, "SELECT min(COALESCE(document_date, taken_at, '9999')) FROM asset WHERE visit_id = ?", visit_id)
    return d or "9999"


def cost(con, run_id: int) -> dict:
    r = db.one(con, """SELECT count(*) AS calls, COALESCE(sum(cost_usd), 0) AS usd,
                              COALESCE(sum(input_tokens + COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0)), 0) AS tin,
                              COALESCE(sum(output_tokens), 0) AS tout, COALESCE(sum(web_searches), 0) AS web,
                              COALESCE(sum(CASE WHEN model LIKE '%haiku%' THEN input_tokens + output_tokens
                                    + COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0) END), 0) AS haiku_tokens
                       FROM llm_call WHERE run_id = ? AND ok = 1""", run_id)
    total = (r["tin"] or 0) + (r["tout"] or 0)
    return {"model_calls": r["calls"], "cost_usd_equiv": round(r["usd"], 4), "web_searches": r["web"],
            "haiku_token_share": round(r["haiku_tokens"] / total, 3) if total else None}
