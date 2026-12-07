"""`menuscan export`: the database as nested JSON (venue -> menu -> capture -> items with everything captured).

The per-item shape is the same one `menuscan import` accepts (name, section, type, prices, ingredients_text,
description, fields, notes, extra), plus the parsed and resolved layers (components, preps, base spirits, links),
so another agent can read it without SQL.
"""
from __future__ import annotations

import json

from . import db, diff, queries


def capture_export(con, c) -> dict:
    """One capture with its sources, menu-level text and items (the per-capture part of `export`)."""
    cd = {k: c[k] for k in ("id", "title", "observed_at", "observed_at_source", "document_date",
                            "document_date_source", "coverage")}
    cd["sources"] = [dict(r) for r in con.execute(
        """SELECT DISTINCT a.orig_name, a.kind, a.source_url FROM capture_page cp JOIN page p ON p.id = cp.page_id
           JOIN asset a ON a.id = p.asset_id WHERE cp.capture_id = ?""", (c["id"],))]
    cd["menu_text"] = [{"kind": x["key"], "text": x["value_verbatim"]} for x in con.execute(
        "SELECT key, value_verbatim FROM extra WHERE capture_id = ? AND observation_id IS NULL", (c["id"],))]
    cd["items"] = []
    for o in db.rows(con, "SELECT id FROM observation WHERE capture_id = ? ORDER BY seq", c["id"]):
        d = queries.observation_detail(con, o["id"])
        ob = d["observation"]
        ex = json.loads(db.val(con, "SELECT extract FROM observation WHERE id = ?", o["id"]) or "{}")
        cd["items"].append({
            "item_id": ob["item_id"], "observation_id": o["id"], "name": ob["name_verbatim"],
            "section": ob["section"], "type": ob["item_type"], "printed": ob["text_verbatim"],
            "ingredients_text": ex.get("ingredients_text"), "description": ex.get("description"),
            "notes": ex.get("notes") or [], "fields": ob["detail"],
            "prices": [{k: p[k] for k in ("label_verbatim", "price_verbatim", "amount", "currency", "kind", "scope")}
                       for p in d["prices"]],
            "components": [{k: x[k] for k in ("text_verbatim", "role", "brand", "generic", "generic_origin",
                                              "kb_method", "kb_source", "qualifier", "prep_id")}
                           for x in d["components"]],
            "preps": [{k: x[k] for k in ("id", "technique", "text_verbatim", "basis", "house_made", "component_id")}
                      for x in d["preps"]],
            "base_spirits": sorted({b["base_spirit"] for b in d["base_spirits"]}),
            "links": d["links"], "extras": d["extras"],
            "source_regions": [{k: h[k] for k in ("orig_name", "page_no", "line_no", "x", "y", "w", "h", "used")}
                               for h in d["highlights"]],
            "needs_review": ob["needs_review"],
        })
    return cd


def export(con, venue_id: int | None = None) -> dict:
    out = {"format": "menuscan-export/1", "venues": []}
    venues = db.rows(con, "SELECT * FROM venue" + (" WHERE id = ?" if venue_id else "") + " ORDER BY name",
                     *([venue_id] if venue_id else []))
    for v in venues:
        vd = {k: v[k] for k in ("id", "name", "city", "country", "currency", "url", "needs_review")}  # never lat/lon
        vd["menus"] = []
        for m in db.rows(con, "SELECT * FROM menu WHERE venue_id = ? ORDER BY name", v["id"]):
            md = {"id": m["id"], "name": m["name"], "kind": m["kind"], "captures": [],
                  "changes": [{"from": h["from"]["id"], "to": h["to"]["id"], "changes": h["changes"]}
                              for h in diff.menu_history(con, m["id"])]}
            for c in diff.captures_in_order(con, m["id"]):
                cd = capture_export(con, c)
                md["captures"].append(cd)
            vd["menus"].append(md)
        out["venues"].append(vd)
    return out
