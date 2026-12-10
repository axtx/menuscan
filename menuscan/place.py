"""Which venue is a visit at, when no venue name is printed? (venue.py handles flag, folder, printed name and item
overlap first.) Evidence, and what each may do on its own:

  session     another visit the same night whose venue is known: both strongly dated (EXIF / filename), at most
              SESSION_H apart, taken at the same spot (GPS <= SESSION_NEAR_M, or no GPS to compare) AND looking
              like the same scene (Vision feature print + colour of the table/light around the menu). All of that
              decides; less only suggests. Download / file times never decide.
  nearby      a venue already in the database photographed within CANDIDATE_M. Suggests only, on any day:
              photos a few metres from a known bar can be another bar's menu, and scenes are not compared across days.
  apple_maps  food / drink places Apple Maps lists within POI_RADIUS_M of the photos. Decides only when one
              place's full, distinctive name is printed in the photos; otherwise suggests, nearest first.

Anything undecided becomes a question for the user: `menuscan places` lists it, `menuscan place` answers it.
Coordinates go to Apple Maps only (never to a Claude worker or web search); MENUSCAN_PLACE_LOOKUP=0 or
`--no-place-lookup` turns that off. Measured on 24 photos: feature-print distance < 0.65 with border colour
distance < 30 held for 26/35 same-visit photo pairs and 0/241 cross-visit pairs.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import time
from array import array

from . import db, kb, vision
from .group import haversine_m

SESSION_H = 4.0
SESSION_NEAR_M = 60
CANDIDATE_M = 150
POI_RADIUS_M = 75
SCENE_FP = 0.65
SCENE_BORDER = 30.0
STRONG = ("exif", "filename")
MAX_CANDIDATES = 4
# words that say what a place is, not which one ("Lemon Tavern", "Martini Week" are not evidence when printed)
GENERIC_WORDS = {"the", "and", "a", "of", "at", "on", "in", "by", "co", "bar", "bars", "club", "room", "house", "kitchen",
                 "cafe", "café", "coffee", "restaurant", "tavern", "lounge", "pub", "inn", "wine", "wines", "cocktail",
                 "cocktails", "market", "hotel", "grill", "bistro", "brasserie", "trattoria", "pizzeria", "bakery",
                 "brewery", "distillery", "tap", "taproom", "social", "week", "hall", "garden",
                 "shop", "store", "deli", "eatery", "diner", "cantina", "izakaya", "noodle", "ramen", "sushi", "food",
                 "foods", "drinks", "spirits", "group", "hospitality", "company", "east", "west", "north", "south"}


# How well an Apple Maps category fits the kind of menu photographed (added to that place's score).
DRINKS = {"Nightlife": 0.15, "Restaurant": 0.05, "Hotel": 0.05, "Distillery": 0.05}
KIND_FIT = {"cocktail": DRINKS, "spirits": DRINKS, "mixed": {"Nightlife": 0.1, "Restaurant": 0.1},
            "beer": {"Nightlife": 0.1, "Brewery": 0.15, "Restaurant": 0.05},
            "wine": {"Nightlife": 0.1, "Winery": 0.15, "Restaurant": 0.1},
            "coffee": {"Cafe": 0.15, "Bakery": 0.1}, "tea": {"Cafe": 0.15, "Bakery": 0.05},
            "dessert": {"Bakery": 0.15, "Cafe": 0.1, "Restaurant": 0.05},
            "food": {"Restaurant": 0.15, "Cafe": 0.05, "Bakery": 0.05}}
CATEGORY_PENALTY = {"FoodMarket": -0.1}  # shops and event listings ("Martini Week") rarely hand you a menu


def visit_menu_kinds(con, vid: int) -> set[str]:
    tri = json.loads(db.val(con, "SELECT triage FROM visit WHERE id = ?", vid) or "{}")
    return {m.get("kind") for m in tri.get("menus") or [] if m.get("kind")}


def category_fit(category: str, kinds: set[str]) -> float:
    return CATEGORY_PENALTY.get(category, 0.0) + max([KIND_FIT.get(k, {}).get(category, 0.0) for k in kinds] or [0.0])


def lookup_enabled() -> bool:
    return os.environ.get("MENUSCAN_PLACE_LOOKUP", "1") != "0"


# ---------------------------------------------------------------- scene

def ensure_scenes(con, asset_ids) -> None:
    """Compute missing scene signatures for photos (lazily, so photos ingested before this existed get one too)."""
    for aid in asset_ids:
        if db.val(con, "SELECT 1 FROM scene WHERE asset_id = ?", aid):
            continue
        a = db.one(con, """SELECT a.kind, p.image_path FROM asset a JOIN page p ON p.asset_id = a.id
                           WHERE a.id = ? ORDER BY p.page_no LIMIT 1""", aid)
        if not a or a["kind"] != "photo" or not a["image_path"]:
            continue
        path = db.abspath(a["image_path"])
        if not path or not path.exists():
            continue
        try:
            r = vision.scene(str(path))
        except Exception:
            continue
        con.execute("INSERT OR REPLACE INTO scene(asset_id, featureprint, border_rgb, mean_rgb) VALUES (?,?,?,?)",
                    (aid, base64.b64decode(r["featureprint"]), json.dumps(r["border_rgb"]), json.dumps(r["mean_rgb"])))


def _scenes(con, visit_id: int) -> list[tuple[list[float], list[float]]]:
    ids = [r[0] for r in con.execute("SELECT id FROM asset WHERE visit_id = ? AND kind = 'photo'", (visit_id,))]
    ensure_scenes(con, ids)
    out = []
    for r in con.execute(f"SELECT featureprint, border_rgb FROM scene WHERE asset_id IN ({','.join('?' * len(ids))})", ids):
        v = array("f")
        v.frombytes(r[0])
        out.append((list(v), json.loads(r[1])))
    return out


def _dist(a, b) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def scene_compare(con, visit_a: int, visit_b: int) -> dict | None:
    """Closest photo pair between two visits: {"fp": feature-print distance, "border": colour distance, "same": bool}."""
    sa, sb = _scenes(con, visit_a), _scenes(con, visit_b)
    if not sa or not sb:
        return None
    best = None
    for fa, ba in sa:
        for fb, bb in sb:
            fp, bo = _dist(fa, fb), _dist(ba, bb)
            same = fp < SCENE_FP and bo < SCENE_BORDER
            key = (not same, fp)
            if best is None or key < best[0]:
                best = (key, {"fp": round(fp, 2), "border": round(bo, 1), "same": same})
    return best[1]


# ---------------------------------------------------------------- Apple Maps

def lookup_places(con, lat: float, lon: float, *, allowed: bool = True, log=print) -> list[dict] | None:
    """Food / drink places near a spot (cached per ~11 m). None = no answer (lookup off, failed, or empty reply:
    an empty list is never cached, so a throttled reply is retried next time)."""
    key = (round(lat, 4), round(lon, 4), POI_RADIUS_M)
    r = db.one(con, "SELECT places FROM place_lookup WHERE lat = ? AND lon = ? AND radius_m = ?", *key)
    if r:
        return json.loads(r["places"])
    if not allowed:
        return None
    for attempt in range(2):
        res = vision.places(key[0], key[1], POI_RADIUS_M)
        if res.get("ok") and res.get("places"):
            places = [p for p in res["places"] if p.get("name")]
            con.execute("INSERT OR REPLACE INTO place_lookup(lat, lon, radius_m, places) VALUES (?,?,?,?)",
                        (*key, json.dumps(places, ensure_ascii=False)))
            return places
        time.sleep(1.5)  # Apple throttles bursts
    log(f"  place lookup gave no answer ({(res.get('error') or 'empty reply')[:80]}); will retry on the next run")
    return None


# ---------------------------------------------------------------- evidence

def _visit(con, vid: int) -> dict:
    v = dict(db.one(con, """SELECT vi.*, ve.name AS venue_name, ve.needs_review FROM visit vi
                             LEFT JOIN venue ve ON ve.id = vi.venue_id WHERE vi.id = ?""", vid))
    srcs = [r[0] for r in con.execute("SELECT taken_at_source FROM asset WHERE visit_id = ?", (vid,))]
    v["strong"] = bool(srcs) and all(s in STRONG for s in srcs)
    return v


def _t(s):
    from .group import _t as parse
    return parse(s)


def gap_minutes(a: dict, b: dict) -> float | None:
    a0, a1, b0, b1 = _t(a["started_at"]), _t(a["ended_at"] or a["started_at"]), _t(b["started_at"]), _t(b["ended_at"] or b["started_at"])
    if not all((a0, a1, b0, b1)):
        return None
    if a1 < b0:
        return (b0 - a1).total_seconds() / 60
    if b1 < a0:
        return (a0 - b1).total_seconds() / 60
    return 0.0


def visit_text(con, vid: int) -> str:
    """All OCR text of the visit, normalised (accents and punctuation folded) and joined."""
    t = [kb.norm(r[0]) for r in con.execute(
        """SELECT COALESCE(l.fix, l.text) FROM line l JOIN page p ON p.id = l.page_id JOIN asset a ON a.id = p.asset_id
           WHERE a.visit_id = ?""", (vid,))]
    return " | ".join(x for x in t if x)


def distinctive_name(con, name: str) -> bool:
    """A place name that identifies one place when printed: some word that is not generic and not a menu term."""
    words = kb.norm(name).split()
    for w in words:
        if len(w) < 4 or w in GENERIC_WORDS:
            continue
        if kb.best(con, w, ("ingredient", "drink", "dish", "technique", "style", "descriptor")):
            continue
        return True
    return False


def name_printed(con, name: str, text: str) -> bool:
    n = kb.norm(name)
    if len(n) < 5 or not distinctive_name(con, name):
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", text) is not None


def find_venue(con, name: str):
    from .venue import find
    return find(con, name)


def suggest(con, vid: int, *, lookup: bool = True, places_fn=None, log=print) -> dict:
    """Candidates for an undecided visit, best first, and the one venue the evidence decides (or None)."""
    v = _visit(con, vid)
    cands: dict = {}

    def add(name, venue_id, ev, score):
        k = venue_id or ("name:" + kb.norm(name))
        c = cands.setdefault(k, {"name": name, "venue_id": venue_id, "evidence": [], "score": 0.0})
        c["evidence"].append(ev)
        c["score"] = round(min(1.5, c["score"] + score), 3)

    deciders = []  # (venue_id or None, name, evidence)
    # 1. same night, known venue
    for o in db.rows(con, """SELECT vi.id FROM visit vi JOIN venue ve ON ve.id = vi.venue_id
                             WHERE vi.id <> ? AND vi.venue_via IS NOT NULL AND ve.needs_review = 0""", vid):
        ov = _visit(con, o["id"])
        gap = gap_minutes(v, ov)
        if gap is None or gap > SESSION_H * 60:
            continue
        dist = None
        if v["lat"] is not None and ov["lat"] is not None:
            dist = round(haversine_m(v["lat"], v["lon"], ov["lat"], ov["lon"]))
            if dist > CANDIDATE_M:
                continue
        sc = scene_compare(con, vid, ov["id"])
        strong = v["strong"] and ov["strong"]
        ev = {"kind": "session", "visit": ov["id"], "when": (ov["started_at"] or "")[:16], "gap_min": round(gap),
              "dist_m": dist, "scene": sc, "weak_dates": not strong}
        add(ov["venue_name"], ov["venue_id"], ev,
            0.45 + (0.3 if sc and sc["same"] else 0) + (0.1 if dist is not None and dist <= SESSION_NEAR_M else 0)
            - (0.25 if not strong else 0))
        if strong and sc and sc["same"] and (dist is None or dist <= SESSION_NEAR_M):
            deciders.append((ov["venue_id"], ov["venue_name"], ev))
    # 2. known venues photographed nearby (any day)
    if v["lat"] is not None:
        for ven in db.rows(con, "SELECT id, name FROM venue WHERE needs_review = 0"):
            spots = db.rows(con, "SELECT id, lat, lon, started_at FROM visit WHERE venue_id = ? AND lat IS NOT NULL "
                                 "AND id <> ?", ven["id"], vid)
            near = sorted((haversine_m(v["lat"], v["lon"], s["lat"], s["lon"]), s["id"], s["started_at"]) for s in spots)
            if not near or near[0][0] > CANDIDATE_M or any(e["kind"] == "session" for e in cands.get(ven["id"], {}).get("evidence", [])):
                continue
            d, sid, when = near[0]
            sc = scene_compare(con, vid, sid)
            add(ven["name"], ven["id"], {"kind": "nearby", "visit": sid, "when": (when or "")[:10], "dist_m": round(d),
                                         "scene": sc}, 0.1 + 0.35 * (1 - d / CANDIDATE_M))
    # 3. Apple Maps
    looked = False
    if v["lat"] is not None:
        places = (places_fn or (lambda la, lo: lookup_places(con, la, lo, allowed=lookup, log=log)))(v["lat"], v["lon"])
        looked = places is not None
        text = visit_text(con, vid) if places else ""
        kinds = visit_menu_kinds(con, vid)
        printed = []
        for p in (places or [])[:15]:
            d = p.get("distance_m") or 0
            cat = (p.get("category") or "").replace("MKPOICategory", "")
            ev = {"kind": "apple_maps", "dist_m": d, "category": cat, "url": p.get("url") or None}
            if name_printed(con, p["name"], text):
                ev["printed"] = True
                printed.append(p)
            known = find_venue(con, p["name"])
            add(p["name"], known["id"] if known else None, ev,
                1.0 if ev.get("printed") else max(0.0, 0.05 + 0.3 * max(0.0, 1 - d / POI_RADIUS_M) + category_fit(cat, kinds)))
        if len(printed) == 1:
            p = printed[0]
            known = find_venue(con, p["name"])
            deciders.append((known["id"] if known else None, p["name"],
                             {"kind": "apple_maps", "printed": True, "dist_m": p.get("distance_m")}))
    ranked = sorted(cands.values(), key=lambda c: -c["score"])[:MAX_CANDIDATES]
    auto = None
    names = {(d[0] or kb.norm(d[1])) for d in deciders}
    if len(names) == 1:
        auto = {"venue_id": deciders[0][0], "name": deciders[0][1], "evidence": [d[2] for d in deciders]}
    return {"auto": auto, "candidates": ranked, "looked_up": looked}


# ---------------------------------------------------------------- text for people

def describe(ev: dict) -> str:
    sc = ev.get("scene")
    look = "" if not sc else (", looks like the same scene" if sc["same"] else ", looks different")
    if ev["kind"] == "session":
        where = f", {ev['dist_m']} m away" if ev.get("dist_m") is not None else ""
        dates = " (file dates only)" if ev.get("weak_dates") else ""
        return f"same outing: visit {ev['visit']} at {ev['when'][11:16] or ev['when']}, {ev['gap_min']} min apart{where}{look}{dates}"
    if ev["kind"] == "nearby":
        return f"{ev['dist_m']} m from where it was photographed on {ev['when']}{look}"
    if ev["kind"] == "apple_maps":
        s = f"Apple Maps: {ev['dist_m']} m" + (f" ({ev['category'].lower()})" if ev.get("category") else "")
        return s + (", name printed in the photos" if ev.get("printed") else "")
    return json.dumps(ev)


def unsure_visits(con) -> list[int]:
    return [r[0] for r in con.execute("""SELECT vi.id FROM visit vi JOIN venue ve ON ve.id = vi.venue_id
                                         WHERE ve.needs_review = 1 AND vi.venue_via IS NULL ORDER BY vi.started_at""")]


def summary(con, vid: int) -> dict:
    v = _visit(con, vid)
    files = db.rows(con, "SELECT orig_name, kind FROM asset WHERE visit_id = ? ORDER BY taken_at, id", vid)
    titles = [r[0] for r in con.execute("SELECT DISTINCT title FROM capture WHERE visit_id = ? AND title IS NOT NULL", (vid,))]
    items = [r[0] for r in con.execute("""SELECT o.name_verbatim FROM observation o JOIN capture c ON c.id = o.capture_id
                                          WHERE c.visit_id = ? AND o.name_verbatim IS NOT NULL ORDER BY c.id, o.seq LIMIT 6""",
                                       (vid,))]
    sug = json.loads(v["suggest"]) if v.get("suggest") else {"candidates": []}
    return {"visit": vid, "venue_id": v["venue_id"], "venue": v["venue_name"],
            "when": f"{(v['started_at'] or '')[:16]}" + (f" → {v['ended_at'][11:16]}" if v["ended_at"] and v["ended_at"] != v["started_at"] else ""),
            "files": [f["orig_name"] for f in files], "has_gps": v["lat"] is not None, "titles": titles, "items": items,
            "candidates": [{"name": c["name"], "in_database": bool(c["venue_id"]), "score": c["score"],
                            "why": [describe(e) for e in c["evidence"]]} for c in sug.get("candidates", [])],
            "looked_up": sug.get("looked_up", False)}


def refresh(con, vid: int, *, lookup: bool = True, log=print) -> dict:
    s = suggest(con, vid, lookup=lookup, log=log)
    con.execute("UPDATE visit SET suggest = ? WHERE id = ?",
                (json.dumps({k: s[k] for k in ("candidates", "looked_up")} | {"auto": s["auto"]}, ensure_ascii=False), vid))
    return s


# ---------------------------------------------------------------- the user's answer

def answer(con, vid: int, name: str | None = None, *, unknown: bool = False, log=print) -> dict:
    """Record where a visit was. Re-files its menus under that venue from stored rows (no OCR, cached model answers).
    unknown=True: the user does not know either; stop asking about it."""
    from . import manage, merge, pipeline, venue
    v = db.one(con, "SELECT * FROM visit WHERE id = ?", vid)
    if not v:
        raise ValueError(f"no visit {vid}")
    if unknown:
        with db.tx(con):
            con.execute("UPDATE visit SET venue_via = 'user', venue_conf = NULL, venue_evidence = ? WHERE id = ?",
                        (json.dumps({"kind": "user", "answer": "unknown"}), vid))
            con.execute("UPDATE venue SET needs_review = 0, notes = 'The user does not know where this was.' WHERE id = ?",
                        (v["venue_id"],))
        return {"visit": vid, "venue": db.val(con, "SELECT name FROM venue WHERE id = ?", v["venue_id"]), "captures": []}
    tri = json.loads(v["triage"]) if v["triage"] else {}
    with db.tx(con):
        ven, created = venue.find_or_create(con, name.strip(), city=(tri.get("venue") or {}).get("place"))
        venue._set(con, vid, ven, "user", 1.0, v, tri.get("venue") or {})
        con.execute("UPDATE visit SET venue_evidence = ?, suggest = NULL WHERE id = ?",
                    (json.dumps({"kind": "user", "answer": name.strip()}, ensure_ascii=False), vid))
    # Keep the old captures until the new ones are normalized, so their compositions are copied, not re-asked.
    with db.tx(con):
        old = [r[0] for r in con.execute("SELECT id FROM capture WHERE visit_id = ?", (vid,))]
        con.execute("UPDATE capture SET ref = ref || '#refiled' WHERE visit_id = ? AND ref IS NOT NULL", (vid,))
    caps, taken = [], set()
    for m in tri.get("menus") or []:
        with db.tx(con):
            cap = merge.persist_capture(con, vid, m["menu_ref"], taken_menus=taken, log=log)
        if cap:
            caps.append(cap)
    with db.tx(con):  # a coverage the user set travels with the menu ref
        con.execute("""UPDATE capture SET coverage = o.coverage, coverage_via = 'user' FROM capture o
                       WHERE capture.visit_id = ? AND o.visit_id = capture.visit_id AND o.ref = capture.ref || '#refiled'
                         AND o.coverage_via = 'user'""", (vid,))
    post = pipeline.post_persist(con, caps, web=False, log=log)
    with db.tx(con):
        for cid in old:
            con.execute("UPDATE observation SET normalize_from = NULL WHERE normalize_from IN "
                        "(SELECT id FROM observation WHERE capture_id = ?)", (cid,))
            con.execute("DELETE FROM capture WHERE id = ?", (cid,))
        manage.cleanup(con)
    from . import queries
    queries.rebuild_search(con)
    loc = venue.locate(con, ven, lookup=lookup_enabled(), log=log) if v["lat"] is not None else None
    return {"visit": vid, "venue": name.strip(), "venue_id": ven, "new_venue": created, "captures": caps,
            "normalize": post.get("normalize"), "resolve": post.get("resolve"),
            "locality": loc and {k: loc.get(k) for k in ("status", "city", "country")}}
