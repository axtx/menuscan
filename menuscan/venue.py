"""Venue assignment per visit.

Order of evidence: --venue flag > the user's earlier answer (`menuscan place`) > folder name > name printed on the
menu or in the file name > distinctive item overlap with a venue already in the database (GPS may only veto) >
place.py (same-night neighbour that looks like the same scene; a nearby place's name printed in the photos) >
a per-visit "Unknown venue" flagged for review, with ranked suggestions for the user.

GPS alone is too weak: photos 20 m from a known bar can be a different bar's menu.
"""
from __future__ import annotations

import json
import re

from . import db, kb
from .group import haversine_m

MIN_SHARED = 3          # distinctive item names shared with a venue's menus
MIN_SHARE = 0.3         # ... as a share of this visit's distinctive names
GPS_VETO_M = 2000       # a GPS fix this far from a venue's known position rules it out
UNKNOWN_PREFIX = "unknown-visit-"   # slug of a per-visit Unknown venue (part of docs/read-contract.json)


def find(con, name: str):
    """A venue by name, slug or alias (None if there is none)."""
    r = db.one(con, "SELECT * FROM venue WHERE slug = ?", kb.slug(name))
    if r:
        return r
    n = kb.norm(name)
    for v in db.rows(con, "SELECT * FROM venue WHERE ext IS NOT NULL"):
        if n in [kb.norm(a) for a in (json.loads(v["ext"]).get("aliases") or [])]:
            return v
    return None


def find_or_create(con, name: str, **fields) -> tuple[int, bool]:
    r = find(con, name)
    if r:
        return r["id"], False
    fields = {k: v for k, v in fields.items() if v is not None}
    if fields.get("city"):
        fields.setdefault("locality_via", "print")  # read off the menu by the triage model: a hint, not a fact
    return db.insert(con, "venue", name=name.strip(), slug=kb.slug(name), **fields), True


def visit_item_names(con, visit_id: int) -> set[str]:
    """Item names from this visit's staged extractions (works before anything is persisted)."""
    out = set()
    for r in con.execute("""SELECT pe.result FROM page_extract pe JOIN page p ON p.id = pe.page_id
                            JOIN asset a ON a.id = p.asset_id WHERE a.visit_id = ? AND pe.result IS NOT NULL""",
                         (visit_id,)):
        for it in json.loads(r[0]).get("items") or []:
            k = kb.norm(it.get("name"))
            if k:
                out.add(k)
    return out


def distinctive(con, names: set[str]) -> set[str]:
    """Drop names that are generic classics (KB drinks like Negroni, Daiquiri) or too short to identify a bar."""
    out = set()
    for n in names:
        if len(n) < 5:
            continue
        hit = kb.best(con, n, ("drink", "ingredient", "style"))
        if hit is not None:
            continue
        out.add(n)
    return out


def venue_names(con, venue_id: int, staged: dict[int, set[str]], visit_venue: dict[int, int]) -> set[str]:
    names = {r[0].split("#")[0] for r in con.execute(
        "SELECT i.match_key FROM item i JOIN menu m ON m.id = i.menu_id WHERE m.venue_id = ?", (venue_id,))}
    for vid, ven in visit_venue.items():
        if ven == venue_id:
            names |= staged.get(vid, set())
    return names


def assign(con, visit_ids: list[int], *, flag: str | None = None, lookup: bool = True, log=print) -> dict[int, int]:
    """Set visit.venue_id for each visit. Returns {visit_id: venue_id}.
    lookup: allow Apple Maps lookups of what is at a visit's GPS position (place.py) for visits nothing else names."""
    from . import place as placer
    result: dict[int, int] = {}
    pending = []
    for vid in visit_ids:
        v = db.one(con, "SELECT * FROM visit WHERE id = ?", vid)
        tri = json.loads(v["triage"]) if v["triage"] else {}
        tv = tri.get("venue") or {}
        name, via, conf = None, None, None
        if flag:
            name, via, conf = flag, "flag", 1.0
        elif v["venue_id"] and v["venue_via"] == "user":
            result[vid] = v["venue_id"]  # the user said so: outranks folder and printed names
            continue
        elif v["label"]:
            name, via, conf = v["label"], "folder", 0.9
        elif tv.get("name") and tv.get("evidence") in ("printed", "filename"):
            name, via, conf = tv["name"], "menu_text" if tv["evidence"] == "printed" else "filename", 0.85
            place = (tv.get("place") or "").strip()
            if via == "filename" and place:  # "Lisbon - Tasca Azul.jpg": the place is not part of the name
                for pat in (rf"^{re.escape(place)}[\s,\-–]+", rf"[\s,\-–(]+{re.escape(place)}\)?$"):
                    stripped = re.sub(pat, "", name, flags=re.I).strip()
                    if stripped and stripped != name:
                        name = stripped
                        break
        elif v["venue_id"] and v["venue_via"]:
            result[vid] = v["venue_id"]  # decided earlier (or by the user): keep
            continue
        if name:
            ven, created = find_or_create(con, name, city=tv.get("place"), currency=tv.get("currency"))
            _set(con, vid, ven, via, conf, v, tv)
            result[vid] = ven
            log(f"  visit {vid}: {name} ({via}{', new venue' if created else ''})")
        else:
            pending.append(vid)

    staged = {vid: distinctive(con, visit_item_names(con, vid)) for vid in visit_ids}
    changed = True
    while pending and changed:  # a visit matched by overlap can anchor another
        changed = False
        for vid in list(pending):
            v = db.one(con, "SELECT * FROM visit WHERE id = ?", vid)
            mine = staged.get(vid) or set()
            best = None
            for ven in db.rows(con, "SELECT * FROM venue WHERE needs_review = 0"):
                theirs = venue_names(con, ven["id"], staged, result)
                shared = mine & theirs
                if len(shared) < MIN_SHARED or len(shared) / max(1, len(mine)) < MIN_SHARE:
                    continue
                if v["lat"] is not None and ven["lat"] is not None and \
                        haversine_m(v["lat"], v["lon"], ven["lat"], ven["lon"]) > GPS_VETO_M:
                    continue
                score = len(shared) / len(mine)
                if not best or score > best[1]:
                    best = (ven["id"], score, len(shared), ven["name"])
            if best:
                _set(con, vid, best[0], "item_overlap", round(best[1], 2), v, {})
                result[vid] = best[0]
                pending.remove(vid)
                changed = True
                log(f"  visit {vid}: {best[3]} (item overlap: {best[2]} shared names)")
    # Nothing names the place: same-night neighbours, scene, GPS + Apple Maps (place.py). Decides only on strong
    # evidence; everything else is stored as suggestions for the user (`menuscan places`).
    suggestions: dict[int, dict] = {}
    changed = True
    while pending and changed:
        changed = False
        for vid in list(pending):
            s = placer.suggest(con, vid, lookup=lookup, log=log)
            suggestions[vid] = s
            if not s["auto"]:
                continue
            v = db.one(con, "SELECT * FROM visit WHERE id = ?", vid)
            tv = (json.loads(v["triage"]) if v["triage"] else {}).get("venue") or {}
            ven = s["auto"]["venue_id"] or find_or_create(con, s["auto"]["name"], city=tv.get("place"))[0]
            _set(con, vid, ven, "gps_match", 0.8, v, tv)
            con.execute("UPDATE visit SET venue_evidence = ?, suggest = NULL WHERE id = ?",
                        (json.dumps(s["auto"]["evidence"], ensure_ascii=False), vid))
            result[vid] = ven
            pending.remove(vid)
            changed = True
            why = "; ".join(placer.describe(e) for e in s["auto"]["evidence"])
            log(f"  visit {vid}: {s['auto']['name']} ({why})")
    for vid in pending:
        v = db.one(con, "SELECT * FROM visit WHERE id = ?", vid)
        tri = json.loads(v["triage"]) if v["triage"] else {}
        tv = tri.get("venue") or {}
        s = suggestions.get(vid) or {"candidates": [], "looked_up": False, "auto": None}
        con.execute("UPDATE visit SET suggest = ? WHERE id = ?",
                    (json.dumps({k: s[k] for k in ("candidates", "looked_up", "auto")}, ensure_ascii=False), vid))
        if s["candidates"]:
            log(f"  visit {vid}: venue unsure, maybe " + ", ".join(c["name"] for c in s["candidates"][:3])
                + " (`menuscan places`)")
        day = (v["started_at"] or "")[:10] or f"visit {vid}"
        ven = db.val(con, "SELECT id FROM venue WHERE slug = ?", f"{UNKNOWN_PREFIX}{vid}")
        if ven:
            _set(con, vid, ven, None, None, v, {})
            result[vid] = ven
            continue
        ven = db.insert(con, "venue", name=f"Unknown venue ({day}, visit {vid})", slug=f"{UNKNOWN_PREFIX}{vid}",
                        needs_review=1, city=tv.get("place"), locality_via="print" if tv.get("place") else None,
                        currency=tv.get("currency"),
                        notes=f"No venue name printed or given. Suggestions: `menuscan places {vid}`; answer: `menuscan place {vid} \"Name\"`.")
        _set(con, vid, ven, None, None, v, {})
        result[vid] = ven
        log(f"  visit {vid}: unknown venue (flagged for review)")
    return result


def _set(con, vid, venue_id, via, conf, v, tv) -> None:
    con.execute("UPDATE visit SET venue_id = ?, venue_via = ?, venue_conf = ? WHERE id = ?", (venue_id, via, conf, vid))
    ven = db.one(con, "SELECT * FROM venue WHERE id = ?", venue_id)
    upd = {}
    if ven["lat"] is None and v["lat"] is not None:
        upd.update(lat=v["lat"], lon=v["lon"])  # local only; never sent anywhere
    if not ven["city"] and tv.get("place"):
        upd.update(city=tv["place"], locality_via="print")
    if not ven["currency"] and tv.get("currency"):
        upd["currency"] = tv["currency"]
    db.update(con, "venue", venue_id, **upd)


# ---------------------------------------------------------------- locality (city, admin area, country)
#
# Where a venue is, for grouping by city and region. Only two sources are trusted: Apple reverse geocoding of the
# visits' photo GPS ('apple') and the user ('user'). A city the triage model read off a menu is kept as a hint
# ('print'). Apple's locality is sometimes a ward (Shinjuku, Bang Rak): city and admin area are stored as Apple
# says them; grouping them into a metro is for the reader to decide.

GEO_ROUND = 3   # ~110 m: one cache row per spot, and less precision sent than needed to find the bar


def _geocode(con, lat: float, lon: float, *, allowed: bool, geocode=None, log=print) -> dict | None:
    """Cached Apple answer for a spot, None when lookups are off or the lookup failed."""
    from . import vision
    key = (round(lat, GEO_ROUND), round(lon, GEO_ROUND))
    r = db.one(con, "SELECT result FROM geo_lookup WHERE lat = ? AND lon = ?", *key)
    if r:
        return json.loads(r["result"])
    if not allowed:
        return None
    res = (geocode or vision.locality)(*key)
    if not res.get("ok"):
        log(f"  city lookup failed: {res.get('error', '?')[:120]}")
        return None
    con.execute("INSERT OR REPLACE INTO geo_lookup(lat, lon, result) VALUES (?,?,?)",
                (*key, json.dumps(res, ensure_ascii=False)))
    return res


def locate(con, venue_id: int, *, lookup: bool = True, again: bool = False, geocode=None, log=print) -> dict:
    """Set a venue's city / admin area / country from its visits' GPS when every visit agrees. Never overwrites
    the user's answer; an Apple answer is only re-checked with again=True."""
    ven = db.one(con, "SELECT * FROM venue WHERE id = ?", venue_id)
    out = {"venue_id": venue_id, "venue": ven["name"], "status": "", "city": ven["city"], "country": ven["country"]}
    if ven["locality_via"] == "user" or (ven["locality_via"] == "apple" and not again):
        out["status"] = f"kept ({ven['locality_via']})"
        return out
    spots = {(round(v["lat"], GEO_ROUND), round(v["lon"], GEO_ROUND))
             for v in db.rows(con, "SELECT lat, lon FROM visit WHERE venue_id = ? AND lat IS NOT NULL", venue_id)}
    if not spots:
        out["status"] = "no GPS"
        return out
    answers = []
    for lat, lon in sorted(spots):
        res = _geocode(con, lat, lon, allowed=lookup, geocode=geocode, log=log)
        if res is None:
            out["status"] = "lookup off or failed" if lookup else "lookup off"
            return out
        if res.get("found") and res.get("country_code"):
            answers.append((res.get("locality") or None, res.get("admin_area") or None, res["country_code"].upper()))
    places = sorted(set(answers), key=str)
    if not places:
        out["status"] = "Apple names no city there"
        return out
    if len(places) > 1:
        out["status"] = "visits in different cities: " + "; ".join(", ".join(x for x in p if x) for p in places)
        log(f"  {ven['name']}: {out['status']} (answer with `menuscan venue set`)")
        return out
    city, admin, cc = places[0]
    db.update(con, "venue", venue_id, city=city, admin_area=admin, country=cc, locality_via="apple")
    out.update(status="set (apple)", city=city, admin_area=admin, country=cc)
    return out


def set_locality(con, venue_id: int, *, city: str | None, country: str | None, admin_area: str | None = None) -> None:
    """The user's answer: wins over Apple and over the menu, and survives every re-run."""
    if country is not None and not re.fullmatch(r"[A-Za-z]{2}", country):
        raise ValueError("country is a two-letter ISO code (SG, JP, GB ...)")
    db.update(con, "venue", venue_id, city=(city or None), country=(country.upper() if country else None),
              admin_area=(admin_area or None), locality_via="user")
