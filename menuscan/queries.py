"""Read-side queries shared by the CLI, the browser export and tests."""
from __future__ import annotations

import json
import sqlite3

from . import kb


def items_by_brand(con, brand_text: str) -> list:
    """Every observation whose components name this brand (or one of its products), across venues."""
    return con.execute(
        """SELECT DISTINCT v.observation_id, v.venue, v.menu, v.item, v.when_date, c.text_verbatim AS printed_as,
                  b.name AS linked_to
           FROM entity_alias al
           JOIN v_brand_member bm ON bm.brand_id = al.entity_id
           JOIN component c ON c.brand_id = bm.member_id
           JOIN entity b ON b.id = c.brand_id
           JOIN v_obs v ON v.observation_id = c.observation_id
           WHERE al.alias_norm = ?
           ORDER BY v.venue, v.when_date""", (kb.norm(brand_text),)).fetchall()


def items_by_ingredient(con, text: str, *, top_level_only: bool = False) -> list:
    """Observations with a component (or nested component) that is, or rolls up to, the named ingredient.
    Includes components linked only by brand (Beefeater -> gin) with how the link was made."""
    ents = [r["id"] for r in kb.lookup(con, text, kb.INGREDIENT_KINDS + ("course", "dish"))]
    if not ents:
        return []
    marks = ",".join("?" * len(ents))
    extra = "AND c.prep_id IS NULL AND c.role IN ('ingredient','base')" if top_level_only else ""
    return con.execute(
        f"""SELECT v.venue, v.menu, v.item, v.when_date, v.observation_id, vc.text_verbatim AS printed_as,
                   vc.brand, vc.generic, vc.generic_origin AS how, vc.kb_method, vc.kb_conf, vc.kb_source,
                   c.prep_id IS NOT NULL AS nested
            FROM entity_up u
            JOIN component c ON (c.entity_id = u.entity_id OR c.brand_id = u.entity_id)
            JOIN v_component vc ON vc.component_id = c.id
            JOIN v_obs v ON v.observation_id = c.observation_id
            WHERE u.ancestor_id IN ({marks}) {extra}
            GROUP BY c.id
            ORDER BY v.venue, v.item, v.when_date""", ents).fetchall()


def items_by_technique(con, text: str) -> list:
    ents = [r["id"] for r in kb.lookup(con, text, ("technique",))]
    if not ents:
        return []
    marks = ",".join("?" * len(ents))
    return con.execute(
        f"""SELECT v.venue, v.item, v.when_date, v.observation_id, p.text_verbatim AS cue, p.basis, p.house_made,
                   t.name AS technique, c.text_verbatim AS applied_to
            FROM entity_up u JOIN prep p ON p.technique_id = u.entity_id
            JOIN entity t ON t.id = p.technique_id
            LEFT JOIN component c ON c.id = p.component_id
            JOIN v_obs v ON v.observation_id = p.observation_id
            WHERE u.ancestor_id IN ({marks})
            ORDER BY v.venue, v.item""", ents).fetchall()


def venue_items(con, venue_id: int) -> list:
    return con.execute(
        """SELECT m.name AS menu, m.kind AS menu_kind, v.section, s.item_id, s.name AS item, s.item_type,
                  s.first_seen, s.last_seen, s.n_captures, s.is_current, s.last_observation_id,
                  (SELECT group_concat(COALESCE(p.label_verbatim || ' ', '') || p.price_verbatim, ', ')
                     FROM price p WHERE p.observation_id = s.last_observation_id) AS last_prices
           FROM menu m JOIN v_item s ON s.menu_id = m.id
           JOIN v_obs v ON v.observation_id = s.last_observation_id
           WHERE m.venue_id = ?
           ORDER BY m.name, s.is_current DESC, v.section, s.name""", (venue_id,)).fetchall()


def highlights(con, observation_id: int) -> list:
    return con.execute(
        """SELECT * FROM v_highlight WHERE observation_id = ? ORDER BY asset_id, page_no, line_no""",
        (observation_id,)).fetchall()


def observation_detail(con, observation_id: int) -> dict:
    """Everything captured for one observation: chain, prices, components, preps, fields, extras, highlights."""
    o = con.execute("SELECT * FROM v_obs WHERE observation_id = ?", (observation_id,)).fetchone()
    if not o:
        return {}
    comps = [dict(r) for r in con.execute(
        "SELECT * FROM v_component WHERE observation_id = ? ORDER BY prep_id IS NOT NULL, seq", (observation_id,))]
    preps = [dict(r) for r in con.execute(
        """SELECT p.*, t.name AS technique FROM prep p JOIN entity t ON t.id = p.technique_id
           WHERE p.observation_id = ? ORDER BY p.id""", (observation_id,))]
    spirits = [dict(r) for r in con.execute(
        "SELECT base_spirit, text_verbatim, origin FROM v_base_spirit WHERE observation_id = ? ORDER BY seq",
        (observation_id,))]
    links = [dict(r) for r in con.execute(
        """SELECT oe.key, oe.value, e.name, e.kind, oe.link_via FROM obs_entity oe JOIN entity e ON e.id = oe.entity_id
           WHERE oe.observation_id = ?""", (observation_id,))]
    extras = [dict(r) for r in con.execute(
        "SELECT key, label_verbatim, value_verbatim FROM extra WHERE observation_id = ?", (observation_id,))]
    prices = [dict(r) for r in con.execute(
        "SELECT serve, label_verbatim, price_verbatim, amount, currency, kind, scope FROM v_price "
        "WHERE observation_id = ? ORDER BY seq", (observation_id,))]
    return {
        "observation": dict(o) | {"detail": json.loads(o["detail"] or "{}")},
        "prices": prices, "components": comps, "preps": preps, "base_spirits": spirits,
        "links": links, "extras": extras, "highlights": [dict(r) for r in highlights(con, observation_id)],
    }


def _fts_escape(q: str) -> str:
    """Quote whitespace-separated terms for FTS5 when raw syntax fails (hyphens, colons, stray quotes)."""
    toks = [t.replace('"', '""') for t in q.split() if t.strip()]
    return " ".join(f'"{t}"' for t in toks)


def search(con, q: str, limit: int = 50, venue: str | None = None) -> list:
    """Full-text hits (items, menu text, venues), best first, with the venue and date of item hits."""
    sql = """SELECT x.kind, x.ref, x.name, COALESCE(v.venue, ve.name) AS venue, v.menu, substr(v.when_date, 1, 10) AS seen,
                    x.snip, round(x.score, 2) AS score
             FROM (SELECT kind, ref, name, snippet(search, 1, '[', ']', '…', 12) AS snip, bm25(search) AS score
                   FROM search WHERE search MATCH ?) x
             LEFT JOIN v_obs v ON x.kind = 'item' AND v.observation_id = CAST(x.ref AS INTEGER)
             LEFT JOIN venue ve ON x.kind = 'venue' AND ve.id = CAST(x.ref AS INTEGER)
             WHERE ? IS NULL OR COALESCE(v.venue, ve.name, '') LIKE '%' || ? || '%'
             ORDER BY x.score LIMIT ?"""
    try:
        return con.execute(sql, (q, venue, venue, limit)).fetchall()
    except sqlite3.OperationalError:
        escaped = _fts_escape(q)
        if not escaped:
            return []
        return con.execute(sql, (escaped, venue, venue, limit)).fetchall()


def items_using(con, text: str, *, venue: str | None = None, kind: str | None = None) -> list:
    """Every observation that mentions the term or anything filed under it in the KB: an ingredient or brand
    printed in it (a brand also covers the products it makes), a technique, a dish/origin link, or its section
    heading. "mezcal" finds "Del Maguey Chichicapa"; "pasta" finds "Linguine With Clams".
    kind filters on the item type or the menu kind (cocktail, food, wine, coffee, spirit ...)."""
    ents = [r["id"] for r in kb.lookup(con, text)]
    if not ents:
        return []
    marks = ",".join("?" * len(ents))
    targets = [r[0] for r in con.execute(f"SELECT member_id FROM v_brand_member WHERE brand_id IN ({marks})", ents)]
    targets = sorted(set(targets) | set(ents))
    tmarks = ",".join("?" * len(targets))
    return con.execute(
        f"""SELECT v.venue, v.menu, v.item, substr(v.when_date, 1, 10) AS seen, m.text AS printed_as,
                   m.site, e.name AS via, v.item_type, v.menu_kind, v.observation_id
            FROM v_mention m JOIN entity_up u ON u.entity_id = m.entity_id
            JOIN entity e ON e.id = m.entity_id
            JOIN v_obs v ON v.observation_id = m.observation_id
            WHERE u.ancestor_id IN ({tmarks})
              AND (? IS NULL OR v.venue LIKE '%' || ? || '%')
              AND (? IS NULL OR ? IN (v.item_type, v.menu_kind))
            GROUP BY m.observation_id, m.text
            ORDER BY v.venue, v.menu, v.item, v.when_date""", (*targets, venue, venue, kind, kind)).fetchall()


def menus(con, venue: str | None = None) -> list:
    return con.execute(
        """SELECT m.id, v.name AS venue, m.name AS menu, m.kind, count(c.id) AS captures,
                  substr(min(c.sort_key), 1, 10) AS first, substr(max(c.sort_key), 1, 10) AS last,
                  (SELECT count(DISTINCT i.id) FROM item i WHERE i.menu_id = m.id) AS items
           FROM menu m JOIN venue v ON v.id = m.venue_id LEFT JOIN capture c ON c.menu_id = m.id
           WHERE ? IS NULL OR v.name LIKE '%' || ? || '%'
           GROUP BY m.id ORDER BY v.name, m.name""", (venue, venue)).fetchall()


def rebuild_search(con) -> int:
    con.execute("DELETE FROM search")
    con.execute(
        """INSERT INTO search(name, body, tags, kind, ref)
           SELECT COALESCE(o.name_verbatim, i.name),
                  o.text_verbatim || char(10) || v.venue || ' ' || v.menu || COALESCE(' ' || v.section, ''),
                  t.tags, 'item', o.id
           FROM observation o JOIN item i ON i.id = o.item_id JOIN v_obs v ON v.observation_id = o.id
           LEFT JOIN (SELECT m.observation_id, group_concat(DISTINCT a.name) AS tags
                      FROM v_mention m JOIN entity_up u ON u.entity_id = m.entity_id
                      JOIN entity a ON a.id = u.ancestor_id GROUP BY m.observation_id) t ON t.observation_id = o.id""")
    con.execute(
        """INSERT INTO search(name, body, tags, kind, ref)
           SELECT m.name, group_concat(x.value_verbatim, char(10)), ve.name, 'menu', x.capture_id
           FROM extra x JOIN capture c ON c.id = x.capture_id JOIN menu m ON m.id = c.menu_id
           JOIN venue ve ON ve.id = m.venue_id
           WHERE x.observation_id IS NULL GROUP BY x.capture_id""")
    con.execute(
        """INSERT INTO search(name, body, tags, kind, ref)
           SELECT name, COALESCE(city, '') || ' ' || COALESCE(country, ''), COALESCE(kind, ''), 'venue', id FROM venue""")
    return con.execute("SELECT count(*) FROM search").fetchone()[0]
