"""Repairs: fold a wrongly split menu into another, and remove rows left without any sighting."""
from __future__ import annotations

from . import db


def cleanup(con) -> dict:
    """Items with no observation, menus with no capture, venues with no visit and no menu."""
    n_items = con.execute("DELETE FROM item WHERE NOT EXISTS (SELECT 1 FROM observation o WHERE o.item_id = item.id)").rowcount
    n_menus = con.execute("DELETE FROM menu WHERE NOT EXISTS (SELECT 1 FROM capture c WHERE c.menu_id = menu.id) "
                          "AND NOT EXISTS (SELECT 1 FROM item i WHERE i.menu_id = menu.id)").rowcount
    n_venues = con.execute("DELETE FROM venue WHERE NOT EXISTS (SELECT 1 FROM menu m WHERE m.venue_id = venue.id) "
                           "AND NOT EXISTS (SELECT 1 FROM visit v WHERE v.venue_id = venue.id)").rowcount
    return {"items": n_items, "menus": n_menus, "venues": n_venues}


def merge_menus(con, keep: int, drop: int) -> None:
    """Move every capture of `drop` onto `keep`; items with the same match key become one item."""
    with db.tx(con):
        for it in db.rows(con, "SELECT * FROM item WHERE menu_id = ?", drop):
            target = db.val(con, "SELECT id FROM item WHERE menu_id = ? AND item_type = ? AND match_key = ?",
                            keep, it["item_type"], it["match_key"])
            if target:
                con.execute("UPDATE observation SET item_id = ?, match_via = 'user' WHERE item_id = ?", (target, it["id"]))
                con.execute("DELETE FROM item WHERE id = ?", (it["id"],))
            else:
                con.execute("UPDATE item SET menu_id = ? WHERE id = ?", (keep, it["id"]))
        con.execute("UPDATE capture SET menu_id = ?, menu_via = 'user', menu_conf = 1.0 WHERE menu_id = ?", (keep, drop))
        con.execute("DELETE FROM menu WHERE id = ?", (drop,))
    from . import queries
    queries.rebuild_search(con)


def forget_asset(con, asset_id: int) -> dict:
    """Remove one input file: its pages, lines and extractions, every capture built from them, and its archived
    copy. Ingesting the file (or its folder) again reads it from scratch. Other files of the same visit keep
    their rows; re-ingest the folder to rebuild a capture they shared with this file."""
    import shutil
    a = db.one(con, "SELECT * FROM asset WHERE id = ?", asset_id)
    if not a:
        raise ValueError(f"no asset {asset_id}")
    pages = [r[0] for r in con.execute("SELECT id FROM page WHERE asset_id = ?", (asset_id,))]
    marks = ",".join("?" * len(pages)) or "NULL"
    with db.tx(con):
        caps = [r[0] for r in con.execute(f"SELECT DISTINCT capture_id FROM capture_page WHERE page_id IN ({marks})", pages)]
        for c in caps:
            con.execute("UPDATE observation SET normalize_from = NULL WHERE normalize_from IN "
                        "(SELECT id FROM observation WHERE capture_id = ?)", (c,))
            con.execute("DELETE FROM capture WHERE id = ?", (c,))
        con.execute(f"DELETE FROM cite WHERE line_id IN (SELECT id FROM line WHERE page_id IN ({marks}))", pages)
        for t in ("page_extract", "capture_page", "line"):
            con.execute(f"DELETE FROM {t} WHERE page_id IN ({marks})", pages)
        con.execute("DELETE FROM page WHERE asset_id = ?", (asset_id,))
        con.execute("UPDATE asset SET duplicate_of = NULL WHERE duplicate_of = ?", (asset_id,))
        con.execute("DELETE FROM asset WHERE id = ?", (asset_id,))
        if a["visit_id"] and not db.val(con, "SELECT 1 FROM asset WHERE visit_id = ?", a["visit_id"]) and \
                not db.val(con, "SELECT 1 FROM capture WHERE visit_id = ?", a["visit_id"]):
            con.execute("DELETE FROM visit WHERE id = ?", (a["visit_id"],))
        gone = cleanup(con)
    stored = db.abspath(a["path"]) if a["path"] else None
    if stored and stored.exists() and db.data_dir().resolve() in stored.resolve().parents:
        stored.unlink()
    derived = db.data_dir() / "derived" / a["sha256"][:16]
    if derived.is_dir():
        shutil.rmtree(derived)
    from . import queries
    queries.rebuild_search(con)
    return {"asset": asset_id, "pages": len(pages), "captures": len(caps), **gone}
