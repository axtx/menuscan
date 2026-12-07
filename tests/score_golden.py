"""Score extraction against hand-checked golden menus (tests/fixtures/golden.json).

    python3 tests/score_golden.py        # per-menu table + totals; exit 1 if recall < 95% or anything is invented

Metrics per menu: item recall, exact names (case-insensitive; the short name or the full printed name), prices
(the printed amount, or no item price where none is printed), printed-ingredient recall (each listed ingredient
found in the item's verbatim text), and invented items (extracted items matching no golden item).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from menuscan import db, extract, merge  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/golden.json"
if not FIXTURE.exists():  # hand-checked items from your own sample menus; not shipped
    sys.exit(f"no {FIXTURE.relative_to(ROOT)}: write one for your own samples (see docs/HOW_IT_WORKS.md, Testing)")
GOLD = json.loads(FIXTURE.read_text())
RECALL_TARGET = 0.95


def norm(s: str | None) -> str:
    s = extract.fold(s).replace('"', "").replace("'", "")
    s = re.sub(r"[\[\]().,;:]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def captures_for(con, menu: dict) -> list[int]:
    ids = [r[0] for r in con.execute(
        """SELECT DISTINCT cp.capture_id FROM capture_page cp JOIN page p ON p.id = cp.page_id
           JOIN asset a ON a.id = p.asset_id WHERE a.orig_name = ?""", (menu["file"],))]
    if menu.get("title"):
        ids = [c for c in ids if menu["title"].lower() in (db.val(con, "SELECT title FROM capture WHERE id = ?", c) or "").lower()]
    return ids


def amount(text: str | None):
    return merge.parse_price(text)["amount_x100"] if text else None


def score(con, menu: dict) -> dict:
    caps = captures_for(con, menu)
    marks = ",".join("?" * len(caps)) or "NULL"
    obs = [dict(r) for r in con.execute(
        f"SELECT id, name_verbatim, text_verbatim FROM observation WHERE capture_id IN ({marks})", caps)]
    for o in obs:
        o["prices"] = {r[0] for r in con.execute(
            "SELECT amount_x100 FROM price WHERE observation_id = ? AND scope = 'item' AND amount_x100 IS NOT NULL", (o["id"],))}
    pairs = []
    for gi, (name, _, printed, _) in enumerate(menu["items"]):
        for o in obs:
            n = norm(o["name_verbatim"])
            targets = [norm(name)] + ([norm(printed)] if printed else [])
            sc = max(merge.similar(n, t) for t in targets)
            if any(t.startswith(n) and len(n) >= 0.5 * len(norm(name)) for t in targets) or \
                    any(n.startswith(t) for t in targets):
                sc = max(sc, 0.9)
            if sc >= 0.8:
                pairs.append((sc, gi, o["id"]))
    match, taken = {}, set()
    for sc, gi, oid in sorted(pairs, reverse=True):
        if gi not in match and oid not in taken:
            match[gi] = oid
            taken.add(oid)
    by_id = {o["id"]: o for o in obs}
    out = {"id": menu["id"], "captures": caps, "golden": len(menu["items"]), "found": len(match),
           "exact": 0, "price_ok": 0, "ingr_total": 0, "ingr_found": 0, "misses": [], "wrong": []}
    for gi, (name, price, printed, ingredients) in enumerate(menu["items"]):
        if gi not in match:
            out["misses"].append(name)
            out["ingr_total"] += len(ingredients)
            continue
        o = by_id[match[gi]]
        if norm(o["name_verbatim"]) in {norm(name), norm(printed)}:
            out["exact"] += 1
        else:
            out["wrong"].append(f"name {o['name_verbatim']!r} (golden {name!r})")
        want = amount(price)
        if (want is None and not o["prices"]) or (want is not None and want in o["prices"]):
            out["price_ok"] += 1
        else:
            out["wrong"].append(f"price of {name!r}: {sorted(o['prices'])} (golden {price!r})")
        text = norm(o["text_verbatim"])
        for ing in ingredients:
            out["ingr_total"] += 1
            if norm(ing) in text or norm(ing).replace(" ", "") in text.replace(" ", ""):
                out["ingr_found"] += 1
            else:
                out["wrong"].append(f"ingredient {ing!r} not in {name!r}")
    out["invented"] = [o["name_verbatim"] for o in obs if o["id"] not in taken]
    return out


def main() -> int:
    con = db.connect(init=False)
    rows = [score(con, m) for m in GOLD["menus"]]
    print(f"{'menu':30} {'recall':>8} {'names':>7} {'prices':>7} {'ingred.':>8} {'invented':>8}")
    for r in rows:
        f = max(1, r["found"])
        print(f"{r['id']:30} {r['found']:>3}/{r['golden']:<4} {r['exact'] / f:>6.0%} {r['price_ok'] / f:>7.0%} "
              f"{r['ingr_found']:>3}/{r['ingr_total']:<4} {len(r['invented']):>6}")
        for w in r["misses"]:
            print(f"    MISSED   {w}")
        for w in r["invented"]:
            print(f"    INVENTED {w}")
        for w in r["wrong"]:
            print(f"    -        {w}")
    g = sum(r["golden"] for r in rows)
    found = sum(r["found"] for r in rows)
    exact = sum(r["exact"] for r in rows)
    price = sum(r["price_ok"] for r in rows)
    it, iff = sum(r["ingr_total"] for r in rows), sum(r["ingr_found"] for r in rows)
    inv = sum(len(r["invented"]) for r in rows)
    print(f"\nTOTAL recall {found}/{g} = {found / g:.1%} | exact names {exact / max(1, found):.1%} | prices "
          f"{price / max(1, found):.1%} | ingredients {iff}/{it} = {iff / max(1, it):.1%} | invented {inv}")
    ok = found / g >= RECALL_TARGET and inv == 0
    print("PASS" if ok else f"FAIL (targets: recall >= {RECALL_TARGET:.0%}, invented = 0)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
