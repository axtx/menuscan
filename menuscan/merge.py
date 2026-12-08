"""Persist validated page extractions (page_extract) into the parsed layer.

One capture per (visit, menu_ref). Within a capture:
- sections are carried across contiguous pages only (consecutive PDF pages or consecutive printed page numbers);
- the same item seen on two different photos (overlapping / re-shot) is one observation: the winner is the copy
  that is not cut, then the longer one, then the one with higher OCR confidence; the loser's lines stay as
  cites with used=0;
- a price note ("22 per cocktail") becomes a scope='menu_note' price on each item it covers, citing the note;
- extracted fields are coerced to field_spec types; values that do not fit are kept as item extras.
Re-persisting a capture deletes it and rebuilds it; items (identity across captures) and lines are kept.
"""
from __future__ import annotations

import difflib
import json
import re

from . import db, kb, ocr
from .extract import fold
from .seed import registry

CURRENCY_CODES = {"USD", "SGD", "THB", "IDR", "HKD", "EUR", "GBP", "JPY", "AUD", "MYR", "KRW", "CNY", "RMB", "TWD",
                  "NTD", "PHP", "VND", "INR", "CAD", "NZD", "CHF", "MXN", "AED"}
CURRENCY_SYMBOLS = [("HK$", "HKD"), ("S$", "SGD"), ("A$", "AUD"), ("NT$", "TWD"), ("NZ$", "NZD"), ("C$", "CAD"),
                    ("€", "EUR"), ("£", "GBP"), ("¥", "JPY"), ("₩", "KRW"), ("฿", "THB"), ("₫", "VND"), ("₱", "PHP"),
                    ("Rp", "IDR"), ("RM", "MYR")]
THOUSANDS_DOT = {"IDR", "VND", "KRW"}
MARKET = re.compile(r"^\s*(mp|m\.p\.?|market(\s+price)?|sq|a\.?q\.?|ask)\s*$", re.I)
VOLUME = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ml|cl|oz|l)\b", re.I)
ML_PER = {"ml": 1.0, "cl": 10.0, "oz": 29.5735, "l": 1000.0}


# ───────────────────────── small parsers ─────────────────────────
def parse_price(text: str, label: str | None = None) -> dict:
    t = (text or "").strip()
    out = {"price_verbatim": t, "amount_x100": None, "kind": "fixed", "currency": None, "volume_ml": None}
    if label:
        m = VOLUME.search(label)
        if m:
            out["volume_ml"] = round(float(m.group(1).replace(",", ".")) * ML_PER[m.group(2).lower()], 1)
    if MARKET.match(t):
        out["kind"] = "market"
        return out
    up = t.upper()
    for sym, code in CURRENCY_SYMBOLS:
        hit = re.search(rf"(?<![A-Za-z]){re.escape(sym)}(?![a-z])", t) if sym[0].isalpha() else sym in t
        if hit:
            out["currency"] = code
            break
    if not out["currency"]:
        for code in CURRENCY_CODES:
            if re.search(rf"\b{code}\b", up):
                out["currency"] = "CNY" if code == "RMB" else "TWD" if code == "NTD" else code
                break
    if t.startswith("+"):
        out["kind"] = "supplement"
    elif re.match(r"(?i)^from\b", t):
        out["kind"] = "from"
    num_src = re.sub(r"(?i)^\d+\s+for\s+", "", t)
    m = re.search(r"\d[\d,.\s]*\d|\d", num_src)
    if not m:
        out["kind"] = "unreadable"
        return out
    num = re.sub(r"\s", "", m.group(0))
    if "," in num and "." in num:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")  # European: 1.250,50 -> 1250.50
        else:
            num = num.replace(",", "")                    # US/UK: 1,250.50 -> 1250.50
    elif "," in num:
        num = num.replace(",", "") if re.search(r",\d{3}$", num) else num.replace(",", ".")
    elif "." in num and re.search(r"\.\d{3}$", num) and (out["currency"] in THOUSANDS_DOT or num.count(".") > 1):
        num = num.replace(".", "")
    try:
        val = float(num)
    except ValueError:
        out["kind"] = "unreadable"
        return out
    if re.search(r"\d\s*[kK]\b", t):
        val *= 1000
    out["amount_x100"] = int(round(val * 100))
    return out


NUM = re.compile(r"-?\d+(?:[.,]\d+)?")


def coerce(spec: dict, value):
    """Coerce an extracted (printed) value to the field_spec type. Returns (ok, value)."""
    jt = spec["json_type"]
    vals = value if isinstance(value, list) else [value]
    vals = [v.strip() for v in vals if isinstance(v, str) and v.strip()]
    if not vals:
        return False, None
    if jt == "array":
        out = []
        for v in vals:
            out += [x.strip() for x in re.split(r"\s*(?:,|/|\||·|•|;)\s*", v) if x.strip()] if len(vals) == 1 else [v]
        return True, out
    if jt == "text":
        v = ", ".join(vals)
        if spec.get("enum"):
            enum = json.loads(spec["enum"])
            low = v.casefold()
            hit = next((e for e in enum if e == low or e == low.replace(" ", "-")), None)
            return (True, hit) if hit else (False, None)
        return True, v
    if jt in ("integer", "real"):
        m = NUM.search(vals[0].replace(",", "") if re.search(r"\d,\d{3}", vals[0]) else vals[0])
        if not m:
            return False, None
        x = float(m.group(0).replace(",", "."))
        return True, (int(x) if jt == "integer" else x)
    if jt == "boolean":
        return True, True  # printed words present ("zero proof", "N/A")
    return False, None


def text_key(it: dict) -> str:
    parts = [it.get("name"), it.get("ingredients_text"), it.get("description"), " ".join(it.get("notes") or [])]
    return re.sub(r"[\W_]+", " ", fold(" | ".join(p for p in parts if p))).strip()


def match_key(it: dict, item_type: str) -> str:
    f = it.get("fields") or {}
    if item_type == "wine" and (f.get("producer") or f.get("vintage")):
        return "|".join(kb.norm(str(f.get(k) or "")) for k in ("producer", "wine", "vintage")) + "|" + kb.norm(it.get("name"))
    return kb.norm(it.get("name"))


def similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def near(a: str, b: str, threshold: float) -> bool:
    """Same item despite an OCR slip? Numbers carry identity (Yamazaki 12 vs 18, a 2018 vs 2019 vintage, No. 3),
    so names whose numbers differ never match fuzzily."""
    return re.findall(r"\d+", a) == re.findall(r"\d+", b) and similar(a, b) >= threshold


# ───────────────────────── capture assembly ─────────────────────────
def capture_pages(con, visit_id: int, menu_ref: str) -> list[dict]:
    """Pages of one menu in reading order, with their extraction and triage."""
    rows = db.rows(con, """
        SELECT p.id AS page_id, p.page_no, p.role, p.triage, p.text_source, a.id AS asset_id, a.kind AS asset_kind,
               a.orig_name, a.taken_at, a.taken_at_source, a.document_date, a.document_date_source,
               pe.result, pe.ok, pe.problems, pe.rung, pe.model
        FROM page p JOIN asset a ON a.id = p.asset_id LEFT JOIN page_extract pe ON pe.page_id = p.id
        WHERE a.visit_id = ? AND json_extract(p.triage, '$.menu_ref') = ?
        ORDER BY a.taken_at, a.id, p.page_no""", visit_id, menu_ref)
    out = []
    for r in rows:
        d = dict(r)
        d["triage"] = json.loads(r["triage"]) if r["triage"] else {}
        d["result"] = json.loads(r["result"]) if r["result"] else None
        d["problems"] = json.loads(r["problems"]) if r["problems"] else []
        d["lines"] = {l["line_no"]: dict(l) for l in con.execute("SELECT * FROM line WHERE page_id = ?", (r["page_id"],))}
        try:
            d["printed_no"] = int(re.sub(r"\D", "", d["triage"].get("printed_page_no") or "") or "x")
        except ValueError:
            d["printed_no"] = None
        out.append(d)
    return out


def contiguous(prev: dict, cur: dict) -> bool:
    if prev["asset_id"] == cur["asset_id"]:
        return cur["page_no"] == prev["page_no"] + 1
    if prev.get("printed_no") is not None and cur.get("printed_no") is not None:
        return 0 <= cur["printed_no"] - prev["printed_no"] <= 1
    return False


def line_text(page: dict, n: int) -> str:
    l = page["lines"].get(n)
    return (l.get("fix") or l["text"]) if l else ""


def apply_fixes(con, page: dict) -> None:
    """Write the extraction's accepted OCR corrections into line.fix (the printed text is never changed)."""
    res = page["result"] or {}
    if page["text_source"] != "vision_ocr":
        return
    fixes = {int(k): v for k, v in (res.get("_fixes") or {}).items()}
    implicit = {int(ln) for ln, _, _ in res.get("_implicit_fixes") or []}
    for n, new in fixes.items():
        l = page["lines"].get(n)
        if not l or new == l["text"]:
            continue
        by = f"{page['model'] or 'model'}:{page['rung']}" + (":implicit" if n in implicit else "")
        con.execute("UPDATE line SET fix = ?, fix_by = ? WHERE id = ?", (new, by, l["id"]))
        l["fix"] = new


def cite_part(it: dict, text: str, n: int) -> str:
    if n == it.get("name_line"):
        return "name"
    t = fold(text)
    if not t:
        return "other"
    for k, part in (("ingredients_text", "ingredients"), ("description", "description")):
        v = fold(it.get(k))
        if v and (t in v or v in t or similar(t, v[: len(t) + 10]) > 0.8):
            return part
    if any(fold(p.get("text")) and fold(p.get("text")) in t for p in it.get("prices") or []) and ocr.letters(text) < 12:
        return "price"
    return "other"


def gather(con, pages: list[dict]) -> dict:
    """Collect sections, menu text and item candidates over the capture's pages, carrying sections across
    contiguous pages and merging same-name items from different photos."""
    sections: list[dict] = []       # {name, key, cites:[(page, line)]}
    menu_text: list[dict] = []      # {kind, value, price, applies_to, cites}
    groups: list[dict] = []         # {key, type, members:[cand]}
    carried = None
    prev = None
    for page in pages:
        res = page["result"]
        if prev is not None and not contiguous(prev, page):
            carried = None
        prev = page
        if not res:
            continue
        apply_fixes(con, page)
        # sections on this page, in line order
        page_secs = []
        for s in sorted(res.get("sections") or [], key=lambda s: s.get("line") or 0):
            if s.get("line") not in page["lines"]:
                continue
            name = s["name"]
            fixed = line_text(page, s["line"])
            if fold(name) != fold(fixed) and fold(page["lines"][s["line"]]["text"]) == fold(name) and len(fixed) < 60:
                name = fixed  # heading line was corrected from the image ("Flegant" -> "Elegant")
            sec = _section(sections, name)
            sec["cites"].append((page, s["line"]))
            page_secs.append((s["line"], sec))
        if page["role"] in ("section_title", "cover", "intro") and res.get("items"):
            # a heading page holds no orderable items; a lone "item" there is the heading itself
            if page["role"] == "section_title" and not page_secs and len(res["items"]) == 1:
                it0 = res["items"][0]
                ln = it0.get("name_line") if it0.get("name_line") in page["lines"] else (it0.get("lines") or [None])[0]
                if ln in page["lines"]:
                    sec = _section(sections, it0["name"])
                    sec["cites"].append((page, ln))
                    page_secs.append((ln, sec))
            res = dict(res, items=[])
        if not page_secs and page["role"] == "section_title":
            head = (page["triage"] or {}).get("section_heading")
            ln = next((n for n, l in sorted(page["lines"].items()) if head and fold(head) in fold(l.get("fix") or l["text"])), None)
            if head and ln:
                sec = _section(sections, line_text(page, ln) if len(line_text(page, ln)) < 60 else head)
                sec["cites"].append((page, ln))
                page_secs.append((ln, sec))
        for m in res.get("menu_text") or []:
            lns = [n for n in m.get("lines") or [] if n in page["lines"]]
            if not lns:
                continue
            value = " ".join(line_text(page, n) for n in sorted(lns)).strip()
            menu_text.append({"kind": m["kind"], "value": value, "price": m.get("price"),
                              "applies_to": m.get("applies_to"), "cites": [(page, n) for n in lns]})
        for i, it in enumerate(res.get("items") or []):
            lns = sorted(n for n in it.get("lines") or [] if n in page["lines"])
            if not lns or not (it.get("name") or "").strip():
                continue
            sec = None
            if it.get("section"):
                sec = next((s for _, s in page_secs if fold(s["name"]) == fold(it["section"])), None) \
                    or _section(sections, it["section"])
            if sec is None:
                before = [s for ln, s in page_secs if ln < lns[0]]
                sec = before[-1] if before else carried
            itype = it.get("type") if it.get("type") in registry.FIELDS else "other"
            confs = [page["lines"][n].get("conf") or 0 for n in lns]
            cand = {"page": page, "index": i, "item": it, "lines": lns, "type": itype, "section": sec,
                    "cut": bool(it.get("cut")), "length": sum(len(line_text(page, n)) for n in lns),
                    "conf": sum(confs) / len(confs), "key": match_key(it, itype)}
            _place(groups, cand)
        if page_secs:
            carried = page_secs[-1][1]
    groups = [g for g in groups if not overlap_tail(g, groups)]
    return {"sections": sections, "menu_text": menu_text, "groups": groups}


def overlap_tail(grp: dict, groups: list[dict]) -> bool:
    """A cut-off line at the top of an overlapping photo or screenshot ("Claritied Milk") read as an item:
    name only, flagged cut, and its words already sit inside an item read from a different photo."""
    first = grp["members"][0]
    it = first["item"]
    if not all(c["cut"] for c in grp["members"]) or it.get("ingredients_text") or it.get("description") or it.get("prices"):
        return False
    name = kb.norm(it.get("name"))
    n = len(name.split())
    if len(name) < 4:
        return False
    for g in groups:
        if g is grp or any(c["page"]["asset_id"] == first["page"]["asset_id"] for c in g["members"]):
            continue
        for c in g["members"]:
            words = kb.norm(" ".join(x for x in (c["item"].get("ingredients_text"), c["item"].get("description")) if x)).split()
            if any(similar(name, " ".join(words[i:i + n])) >= 0.85 for i in range(max(0, len(words) - n + 1))):
                return True
    return False


def _section(sections: list[dict], name: str) -> dict:
    key = kb.norm(name)
    for s in sections:
        if s["key"] == key:
            return s
    s = {"name": name.strip(), "key": key, "cites": []}
    sections.append(s)
    return s


def _place(groups: list[dict], cand: dict) -> None:
    """Fragment merge: the same item on a different photo joins its group; a repeat on the same asset is a
    different item and gets a disambiguated key."""
    asset = cand["page"]["asset_id"]
    open_groups = [g for g in groups if g["type"] == cand["type"] and all(m["page"]["asset_id"] != asset for m in g["members"])]
    match = next((g for g in open_groups if g["key"] == cand["key"]), None)  # exact first, then an OCR slip
    if not match and len(cand["key"]) >= 5:
        match = next((g for g in open_groups if near(g["key"], cand["key"], 0.85)), None)
    if match:
        match["members"].append(cand)
        return
    key = cand["key"]
    taken = {g["key"] for g in groups if g["type"] == cand["type"]}
    if key in taken:
        sec = cand["section"]["key"] if cand["section"] else ""
        key = f"{key}#{sec}" if sec and f"{key}#{sec}" not in taken else key
        n = 2
        while key in taken:
            key = f"{cand['key']}#{n}"
            n += 1
    groups.append({"key": key, "type": cand["type"], "members": [cand]})


def winner(g: dict) -> dict:
    return sorted(g["members"], key=lambda c: (c["cut"], -c["length"], -c["conf"]))[0]


# ───────────────────────── item identity ─────────────────────────
FUZZY_MIN = 0.88


def identify(con, menu_id: int, item_type: str, key: str, used: set[int],
             reserved: set[str] = frozenset()) -> tuple[int | None, str, float]:
    """Same item as an earlier capture of this menu? exact match key, else a near-identical name
    ("Smokin' Ace" vs "Smokin Ace", an OCR slip) that this capture has not used yet. Items with no
    observation left (a rebuild deleted them; cleanup has not run yet) count only after live items,
    so a stale OCR-typo item from an earlier run never beats a fuzzy match to the real one. `reserved` = the other
    match keys of this capture: an item one of them will claim exactly is never taken fuzzily."""
    rows = [r for r in db.rows(con, """SELECT i.id, i.match_key, EXISTS (SELECT 1 FROM observation o WHERE o.item_id = i.id) AS live
                                       FROM item i WHERE i.menu_id = ? AND i.item_type = ?""", menu_id, item_type)
            if r["id"] not in used]
    live = [r for r in rows if r["live"]]
    exact = next((r["id"] for r in live if r["match_key"] == key), None)
    if exact:
        return exact, "exact", 1.0
    if len(key) >= 5:
        best = (None, 0.0)
        for r in live:
            if r["match_key"] in reserved and r["match_key"] != key:
                continue
            if not near(key, r["match_key"].split("#")[0], FUZZY_MIN):
                continue
            sc = similar(key, r["match_key"].split("#")[0])
            if sc > best[1]:
                best = (r["id"], sc)
        if best[0] and best[1] >= FUZZY_MIN:
            return best[0], "fuzzy", round(best[1], 3)
    stale = next((r["id"] for r in rows if not r["live"] and r["match_key"] == key), None)
    if stale:
        return stale, "new", 1.0  # no prior sighting; reuse the id so a rebuild keeps item ids stable
    return None, "new", 1.0


# ───────────────────────── menu attach ─────────────────────────
def choose_menu(con, venue_id: int, kind: str, title: str | None, keys: set[str], taken: set[int]) -> tuple[int | None, str, float]:
    """Attach a capture to an existing menu at the venue, or say 'new'. `taken` = menus already used by other
    menu_refs of the same visit (two menus seen together are never the same menu)."""
    menus = [m for m in db.rows(con, "SELECT * FROM menu WHERE venue_id = ? AND kind = ?", venue_id, kind)
             if m["id"] not in taken]
    if not menus:
        return None, "new", 1.0
    best = (None, "new", 0.0)
    for m in menus:
        latest = db.val(con, "SELECT id FROM capture WHERE menu_id = ? ORDER BY sort_key DESC, id DESC LIMIT 1", m["id"])
        mkeys = {r[0] for r in con.execute(
            "SELECT DISTINCT i.match_key FROM observation o JOIN item i ON i.id = o.item_id WHERE i.menu_id = ?", (m["id"],))}
        mtitle = db.val(con, "SELECT title FROM capture WHERE id = ?", latest)
        if title and mtitle and kb.norm(title) == kb.norm(mtitle):
            return m["id"], "title", 0.95
        shared = len(keys & mkeys)
        small = min(len(keys), len(mkeys)) or 1
        contain = shared / small
        if shared >= 2 and contain >= 0.3 and contain > best[2]:
            best = (m["id"], "item_overlap", round(contain, 2))
    if best[0]:
        return best
    if len(menus) == 1:
        m = menus[0]
        latest = db.val(con, "SELECT id FROM capture WHERE menu_id = ? ORDER BY sort_key DESC, id DESC LIMIT 1", m["id"])
        mtitle = db.val(con, "SELECT title FROM capture WHERE id = ?", latest)
        n_m = db.val(con, "SELECT count(*) FROM observation WHERE capture_id = ?", latest) or 0
        titles_conflict = bool(title and mtitle and kb.norm(title) != kb.norm(mtitle))
        evidence_against = len(keys) >= 4 and n_m >= 4  # both have items and none overlap
        if not titles_conflict and not evidence_against:
            return m["id"], "only_of_kind", 0.5
    return None, "new", 1.0


def new_menu(con, venue_id: int, kind: str, title: str | None) -> int:
    base = title.strip() if title else f"{kind.capitalize()} menu" if kind != "other" else "Menu"
    name, n = base, 2
    while db.val(con, "SELECT 1 FROM menu WHERE venue_id = ? AND name = ?", venue_id, name):
        name = f"{base} ({n})"
        n += 1
    return db.insert(con, "menu", venue_id=venue_id, name=name, kind=kind)


# ───────────────────────── persist ─────────────────────────
def persist_capture(con, visit_id: int, menu_ref: str, *, taken_menus: set[int], log=print) -> int | None:
    visit = db.one(con, "SELECT * FROM visit WHERE id = ?", visit_id)
    tri = json.loads(visit["triage"]) if visit["triage"] else {}
    mdef = next((m for m in tri.get("menus", []) if m.get("menu_ref") == menu_ref), {})
    pages = capture_pages(con, visit_id, menu_ref)
    if not pages:
        return None
    kind = mdef.get("kind") or "other"
    g = gather(con, pages)
    title = mdef.get("title") or next((m["value"] for m in g["menu_text"] if m["kind"] == "title"), None)
    keys = {grp["key"] for grp in g["groups"]}

    old = db.one(con, """SELECT c.id, c.menu_id, c.menu_via, c.menu_conf, c.coverage, c.coverage_via, m.venue_id, m.kind
                          FROM capture c
                          JOIN menu m ON m.id = c.menu_id WHERE c.visit_id = ? AND c.ref = ?""", visit_id, menu_ref)
    if old:
        # copied compositions keep their rows; only the provenance pointer goes (DBs made before ON DELETE SET NULL)
        con.execute("""UPDATE observation SET normalize_from = NULL WHERE normalize_from IN
                       (SELECT id FROM observation WHERE capture_id = ?)""", (old["id"],))
        con.execute("DELETE FROM capture WHERE id = ?", (old["id"],))
    if old and old["venue_id"] == visit["venue_id"] and old["kind"] == kind and old["menu_id"] not in taken_menus:
        menu_id, via, conf = old["menu_id"], old["menu_via"], old["menu_conf"]  # rebuild: keep the attach decision
    else:
        menu_id, via, conf = choose_menu(con, visit["venue_id"], kind, title, keys, taken_menus)
    if menu_id is None:
        menu_id = new_menu(con, visit["venue_id"], kind, title)
    taken_menus.add(menu_id)

    # dates: when seen (earliest page) and the edition the document claims
    dated = [p for p in pages if p["taken_at"]]
    first = min(dated, key=lambda p: p["taken_at"]) if dated else None
    doc = next((p for p in pages if p["document_date"]), None)
    doc_date, doc_src = (doc["document_date"], doc["document_date_source"]) if doc else (None, None)
    if not doc_date and mdef.get("edition_date"):
        doc_date, doc_src = mdef["edition_date"], "printed"
    cap = db.insert(con, "capture", menu_id=menu_id, visit_id=visit_id, ref=menu_ref, title=title,
                    menu_via=via, menu_conf=conf,
                    observed_at=first["taken_at"] if first else None,
                    observed_at_source=first["taken_at_source"] if first else "unknown",
                    document_date=doc_date, document_date_source=doc_src,
                    coverage=old["coverage"] if old and old["coverage_via"] == "user" else mdef.get("coverage") or "unknown",
                    coverage_via="user" if old and old["coverage_via"] == "user" else None, status="extracted")
    for seq, p in enumerate(pages, 1):
        con.execute("INSERT INTO capture_page(capture_id, page_id, seq) VALUES (?,?,?)", (cap, p["page_id"], seq))

    sec_ids = {}
    for seq, s in enumerate(g["sections"], 1):
        sid = db.insert(con, "section", capture_id=cap, seq=seq, name_verbatim=s["name"])
        sec_ids[s["key"]] = sid
        for k, (page, n) in enumerate(s["cites"], 1):
            db.insert(con, "cite", line_id=page["lines"][n]["id"], section_id=sid, seq=k, used=1 if k == 1 else 0)

    # menu-level text -> extras (deduped across overlapping photos)
    seen_mt = set()
    notes = []
    for m in g["menu_text"]:
        key = (m["kind"], fold(m["value"]))
        if key in seen_mt:
            continue
        seen_mt.add(key)
        vj = {"price": m["price"], "applies_to": m["applies_to"]} if m["kind"] == "price_note" else None
        eid = db.insert(con, "extra", capture_id=cap, key=m["kind"], value_verbatim=m["value"], value_json=vj)
        for k, (page, n) in enumerate(m["cites"], 1):
            db.insert(con, "cite", line_id=page["lines"][n]["id"], extra_id=eid, seq=k, part="other")
        if m["kind"] == "price_note" and m["price"] and m["applies_to"]:
            notes.append(m)

    specs = {t: registry.specs(con, t) for t in registry.FIELDS}
    n_obs = n_review = 0
    used_items: set[int] = set()
    for seq, grp in enumerate(g["groups"], 1):
        w = winner(grp)
        it, page, itype = w["item"], w["page"], grp["type"]
        item_id, match_via, match_conf = identify(con, menu_id, itype, grp["key"], used_items, keys)
        if not item_id:
            item_id = db.insert(con, "item", menu_id=menu_id, item_type=itype, name=it["name"].strip(), match_key=grp["key"])
        used_items.add(item_id)
        detail, leftovers = {}, []
        for k, v in (it.get("fields") or {}).items():
            sp = specs[itype].get(k)
            ok, cv = coerce(sp, v) if sp and sp["filled_by"] == "extract" else (False, None)
            if ok:
                detail[k] = cv
                if sp["json_type"] in ("integer", "real") and sp["key"].endswith("_masl"):
                    detail.setdefault("altitude_text", v if isinstance(v, str) else ", ".join(v))
            else:
                leftovers.append((k, v))
        detail = {k: v for k, v in detail.items() if k in specs[itype]}
        probs = [p for p in page["problems"] if p.startswith(f"item {w['index'] + 1} ")]
        page_probs = [p for p in page["problems"] if not p.startswith("item ")]
        review = bool(probs) or any("lines not accounted" in p or "looks like part of an item" in p for p in page_probs)
        extract_json = {k: it.get(k) for k in ("name", "ingredients_text", "description", "notes", "markers", "cut",
                                                "prices", "fields", "extra", "section")}
        extract_json["page_id"] = page["page_id"]
        extract_json["also_on_pages"] = [m["page"]["page_id"] for m in grp["members"] if m is not w]
        oid = db.insert(con, "observation", item_id=item_id, capture_id=cap,
                        section_id=sec_ids.get(w["section"]["key"]) if w["section"] else None, seq=seq,
                        name_verbatim=it["name"].strip(),
                        text_verbatim="\n".join(line_text(page, n) for n in w["lines"]),
                        text_key=text_key(it), detail=detail, match_via=match_via,
                        match_conf=match_conf, extract_model=page["model"], extract_rung=page["rung"],
                        extract=extract_json, needs_review=1 if review else 0,
                        review_note="; ".join(probs + page_probs)[:500] or None)
        n_obs += 1
        n_review += review
        # cites: winner lines used=1, other copies used=0
        k = 0
        for m in [w] + [m for m in grp["members"] if m is not w]:
            for n in m["lines"]:
                k += 1
                db.insert(con, "cite", line_id=m["page"]["lines"][n]["id"], observation_id=oid, seq=k,
                          part=cite_part(m["item"], line_text(m["page"], n), n), used=1 if m is w else 0)
        # prices
        serves = set()
        for ps, p in enumerate(it.get("prices") or [], 1):
            pp = parse_price(p.get("text"), p.get("label"))
            serve = kb.norm(p.get("label")) or ("default" if ps == 1 else f"p{ps}")
            while serve in serves:
                serve = f"{serve}#{ps}"
            serves.add(serve)
            db.insert(con, "price", observation_id=oid, seq=ps, label_verbatim=p.get("label"), serve=serve, scope="item", **pp)
        if not it.get("prices") and notes:
            sec_name = w["section"]["key"] if w["section"] else None
            kn = kb.norm(kind)
            menu_wide_targets = {"all", kn, f"{kn}s", f"all {kn}", f"all {kn}s", "all drinks"}
            sec_hit = [m for m in notes if sec_name and kb.norm(m["applies_to"]) == sec_name]
            hit = sec_hit or [m for m in notes if kb.norm(m["applies_to"]) in menu_wide_targets]
            amounts = {parse_price(m["price"])["amount_x100"] for m in hit}
            if len(amounts) == 1:
                m = hit[0]
                pp = parse_price(m["price"])
                db.insert(con, "price", observation_id=oid, seq=1, serve="default",
                          scope="section_note" if sec_hit else "menu_note", **pp)
                page_n = m["cites"][0]
                k += 1
                db.insert(con, "cite", line_id=page_n[0]["lines"][page_n[1]]["id"], observation_id=oid, seq=k, part="price")
            # several different amounts for "all" = prix-fixe pricing ("2 courses £30 / 3 courses £36"): the notes
            # stay menu-level extras and no single one is the item's price; nothing to review
        # item-level extras: unknown/unfit fields, printed extras, markers
        for k2, v in leftovers:
            val = v if isinstance(v, str) else ", ".join(v)
            db.insert(con, "extra", capture_id=cap, observation_id=oid, key=kb.slug(k2) or "field", label_verbatim=k2,
                      value_verbatim=val)
        for x in it.get("extra") or []:
            db.insert(con, "extra", capture_id=cap, observation_id=oid, key=kb.slug(x.get("label") or "") or "extra",
                      label_verbatim=x.get("label"), value_verbatim=x["value"])
        for mk in it.get("markers") or []:
            db.insert(con, "extra", capture_id=cap, observation_id=oid, key="marker", value_verbatim=mk)
    log(f"  capture {cap}: menu {menu_id} ({via}) {kind} {title or ''} — {n_obs} items"
        + (f", {n_review} need review" if n_review else ""))
    return cap
