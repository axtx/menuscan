"""`menuscan view`: write a static browser to data/site/ (index.html + data.js; opens from file://).

Venue -> menu -> item, client-side search over names, printed text and KB tags (an ingredient's ancestors
included, so "rum" finds Ron Zacapa 21), the source photo with the item's lines outlined, dates, change lists,
and brand / generic / technique chips that say where each link came from.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db, diff, queries

SITE_HTML = Path(__file__).resolve().parent / "site" / "index.html"


def _rows(con, sql, *a):
    return [dict(r) for r in con.execute(sql, a)]


def build_data(con) -> dict:
    venues = _rows(con, "SELECT id, name, city, country, currency, needs_review, notes FROM venue ORDER BY needs_review, name")
    menus = _rows(con, "SELECT id, venue_id, name, kind FROM menu ORDER BY venue_id, name")
    captures = _rows(con, """SELECT c.id, c.menu_id, c.title, c.observed_at, c.observed_at_source, c.document_date,
                                    c.document_date_source, c.when_date, c.sort_key, c.coverage, c.menu_via, c.status,
                                    vi.id AS visit_id
                             FROM capture c LEFT JOIN visit vi ON vi.id = c.visit_id ORDER BY c.menu_id, c.sort_key, c.id""")
    for c in captures:
        c["pages"] = _rows(con, """SELECT p.id, p.image_path, p.width_px, p.height_px, p.page_no, a.orig_name, a.kind, a.source_url
                                   FROM capture_page cp JOIN page p ON p.id = cp.page_id JOIN asset a ON a.id = p.asset_id
                                   WHERE cp.capture_id = ? ORDER BY cp.seq""", c["id"])
        c["extras"] = _rows(con, "SELECT key, value_verbatim AS value FROM extra WHERE capture_id = ? AND observation_id IS NULL",
                            c["id"])
        c["n_items"] = con.execute("SELECT count(*) FROM observation WHERE capture_id = ?", (c["id"],)).fetchone()[0]
    for m in menus:
        caps = [c for c in captures if c["menu_id"] == m["id"]]
        m["captures"] = [c["id"] for c in caps]
        m["history"] = [{"from": h["from"]["id"], "to": h["to"]["id"], "changes": h["changes"]}
                        for h in diff.menu_history(con, m["id"])]
    items = _rows(con, """SELECT s.item_id AS id, s.menu_id, s.name, s.item_type AS type, s.first_seen, s.last_seen,
                                 s.n_captures, s.is_current, s.last_observation_id AS last_obs, v.section
                          FROM v_item s JOIN v_obs v ON v.observation_id = s.last_observation_id
                          ORDER BY s.menu_id, v.section, s.name""")
    obs = {}
    tags = {r["observation_id"]: r["tags"] for r in _rows(con, """
        SELECT m.observation_id, group_concat(DISTINCT a.name) AS tags FROM v_mention m
        JOIN entity_up u ON u.entity_id = m.entity_id JOIN entity a ON a.id = u.ancestor_id GROUP BY m.observation_id""")}
    for o in _rows(con, "SELECT observation_id AS id FROM v_obs"):
        d = queries.observation_detail(con, o["id"])
        ob = d["observation"]
        comps = d["components"]
        for c in comps:
            c["nested_in"] = c.pop("prep_id")
        obs[o["id"]] = {
            "id": o["id"], "item_id": ob["item_id"], "capture_id": ob["capture_id"], "name": ob["name_verbatim"],
            "section": ob["section"], "text": ob["text_verbatim"], "detail": ob["detail"], "type": ob["item_type"],
            "needs_review": ob["needs_review"],
            "review_note": con.execute("SELECT review_note FROM observation WHERE id = ?", (o["id"],)).fetchone()[0],
            "prices": d["prices"], "components": comps, "preps": d["preps"], "links": d["links"], "extras": d["extras"],
            "base_spirits": d["base_spirits"], "tags": tags.get(o["id"], ""),
            "extract": json.loads(con.execute("SELECT extract FROM observation WHERE id = ?", (o["id"],)).fetchone()[0] or "{}"),
            "highlights": [{"page_id": h["page_id"], "x": h["x"], "y": h["y"], "w": h["w"], "h": h["h"], "used": h["used"],
                            "part": h["part"], "line_no": h["line_no"], "text": h["text"]} for h in d["highlights"]],
        }
    pages = {}
    for c in captures:
        for p in c["pages"]:
            pages[p["id"]] = {"image": ("../" + p["image_path"]) if p["image_path"] else None, "w": p["width_px"],
                              "h": p["height_px"], "name": p["orig_name"], "page_no": p["page_no"], "kind": p["kind"]}
    stats = {"venues": len(venues), "menus": len(menus), "captures": len(captures), "items": len(items),
             "observations": len(obs)}
    return {"venues": venues, "menus": menus, "captures": captures, "items": items, "obs": obs, "pages": pages,
            "stats": stats}


def build(con) -> Path:
    site = db.data_dir() / "site"
    site.mkdir(parents=True, exist_ok=True)
    data = build_data(con)
    (site / "data.js").write_text("window.MENUSCAN = " + json.dumps(data, ensure_ascii=False, default=str) + ";\n")
    (site / "index.html").write_text(SITE_HTML.read_text())
    return site / "index.html"
