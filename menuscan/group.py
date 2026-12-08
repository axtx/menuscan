"""Group assets into visits (one trip or one coherent drop) using time + GPS + folder."""
from __future__ import annotations

import datetime as dt
import math
import re
from pathlib import Path

from . import db, kb

STRONG_DATES = ("exif", "filename")
MAX_GAP_MIN = 90          # consecutive shots further apart than this start a new visit
MAX_DIST_M = 150          # ... or further apart than this
NO_GPS_GAP_MIN = 15       # without GPS on both sides, only chain very close shots
# a folder named only with these words ("Drinks Menu Photos", "2026 menus") says nothing about the venue
GENERIC_DIR_WORDS = {"sample", "samples", "inbox", "photo", "photos", "image", "images", "pictures", "downloads",
                     "menu", "menus", "misc", "new", "import", "imports", "desktop", "scans", "screenshots",
                     "cocktail", "cocktails", "drink", "drinks", "food", "wine", "wines"}


def generic_dir(name: str) -> bool:
    """Only generic words, or no letters at all ("2026"). Letters of any script count ("居酒屋" is a name)."""
    return all(w in GENERIC_DIR_WORDS for w in re.findall(r"[^\W\d_]+", name.lower()))


def haversine_m(a_lat, a_lon, b_lat, b_lon) -> float:
    r = 6371000.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _t(s: str | None):
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t.replace(tzinfo=None)
    except ValueError:
        return None


def folder_hint(orig_path: str | None, roots: list[Path]) -> str | None:
    if not orig_path:
        return None
    p = Path(orig_path).parent
    imports = (db.data_dir() / "imports").resolve()
    if imports in p.resolve().parents:  # converted / unzipped / downloaded / uploaded: imports/<kind>/<id>/...
        inner = [x for x in p.resolve().relative_to(imports).parts[2:] if not generic_dir(x)]
        return inner[0] if inner else None  # a folder inside a zip ("Bar Name/IMG_1.jpg") still names it
    for r in roots:
        try:
            rel = p.relative_to(r.resolve())
        except ValueError:
            continue
        parts = [x for x in rel.parts if not generic_dir(x)]
        if parts:
            return parts[0]
    if not generic_dir(p.name) and not any(p.resolve() == r.resolve() for r in roots):
        return p.name
    return None


def group(con, asset_ids: list[int], roots: list[Path] | None = None, *, one_visit: bool = False,
          log=print) -> list[int]:
    """Assign unvisited assets to visits. Returns the ids of visits created.
    one_visit: the caller says these files are one place and one sitting (a web page and its linked menus, a
    service job): all new files form one visit."""
    roots = [Path(r) for r in (roots or [])]
    rows = [r for r in (db.one(con, "SELECT * FROM asset WHERE id = ?", a) for a in asset_ids)
            if r and r["visit_id"] is None]
    if one_visit and rows:
        return _make_visits(con, [rows], roots, log)
    strong = sorted([r for r in rows if r["taken_at_source"] in STRONG_DATES and r["kind"] in ("photo", "screenshot")],
                    key=lambda r: (str(Path(r["orig_path"] or "").parent), r["taken_at"]))
    weak = [r for r in rows if r not in strong]
    clusters: list[list] = []
    for r in strong:
        if clusters:
            prev = clusters[-1][-1]
            same_dir = Path(prev["orig_path"] or "").parent == Path(r["orig_path"] or "").parent
            gap = (_t(r["taken_at"]) - _t(prev["taken_at"])).total_seconds() / 60
            if prev["lat"] is not None and r["lat"] is not None:
                near = haversine_m(prev["lat"], prev["lon"], r["lat"], r["lon"]) <= MAX_DIST_M
                ok = gap <= MAX_GAP_MIN and near
            else:
                ok = gap <= NO_GPS_GAP_MIN and prev["kind"] == r["kind"]
            if same_dir and ok:
                clusters[-1].append(r)
                continue
        clusters.append([r])
    # Weak-dated files (downloads, PDFs, pasted text) are their own visit unless a folder names a venue.
    by_hint: dict[str, list] = {}
    for r in weak:
        h = folder_hint(r["orig_path"], roots)
        if h:
            by_hint.setdefault(h, []).append(r)
        else:
            clusters.append([r])
    clusters.extend(by_hint.values())
    return _make_visits(con, clusters, roots, log)


def _make_visits(con, clusters: list[list], roots: list[Path], log) -> list[int]:
    created = []
    for cl in clusters:
        times = sorted(t for t in (r["taken_at"] for r in cl) if t)
        lats = [r["lat"] for r in cl if r["lat"] is not None]
        lons = [r["lon"] for r in cl if r["lon"] is not None]
        hint = folder_hint(cl[0]["orig_path"], roots)
        vid = db.insert(con, "visit", started_at=times[0] if times else None, ended_at=times[-1] if times else None,
                        lat=round(sum(lats) / len(lats), 6) if lats else None,
                        lon=round(sum(lons) / len(lons), 6) if lons else None,
                        source_dir=str(Path(cl[0]["orig_path"] or "").parent), label=hint)
        for r in cl:
            db.update(con, "asset", r["id"], visit_id=vid)
        created.append(vid)
        names = ", ".join((r["orig_name"] or "?")[:28] for r in cl[:6]) + (" …" if len(cl) > 6 else "")
        log(f"  visit {vid}: {len(cl)} file(s) {times[0][:16] if times else 'undated'}"
            f"{' GPS' if lats else ''}{' hint=' + hint if hint else ''} | {names}")
    mark_duplicates(con, created)
    return created


def page_text_set(con, page_id: int) -> set[str]:
    return {kb.norm(r["text"]) for r in con.execute("SELECT text FROM line WHERE page_id = ?", (page_id,))
            if len(kb.norm(r["text"])) > 3}


def mark_duplicates(con, visit_ids: list[int], threshold: float = 0.7) -> None:
    """Photos in one visit whose OCR text mostly overlaps an earlier photo: same page re-shot."""
    for vid in visit_ids:
        pages = con.execute(
            "SELECT p.id AS page_id, a.id AS asset_id FROM asset a JOIN page p ON p.asset_id = a.id "
            "WHERE a.visit_id = ? AND a.kind IN ('photo','screenshot') ORDER BY a.taken_at, a.id", (vid,)).fetchall()
        sets = [(r["asset_id"], page_text_set(con, r["page_id"])) for r in pages]
        for i, (aid, s) in enumerate(sets):
            for prev_aid, ps in sets[:i]:
                if s and ps and len(s & ps) / min(len(s), len(ps)) >= threshold:
                    db.update(con, "asset", aid, duplicate_of=prev_aid)
                    break
