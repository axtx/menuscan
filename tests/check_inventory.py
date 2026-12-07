"""End-to-end check of data/menus.db against tests/fixtures/inventory.json (ground truth recorded in Phase 0).

    python3 tests/check_inventory.py          # prints PASS/FAIL per expectation, exit 1 on any FAIL
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from menuscan import db, diff, kb  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/inventory.json"
if not FIXTURE.exists():  # ground truth for your own sample photos; not shipped (it describes personal files)
    sys.exit(f"no {FIXTURE.relative_to(ROOT)}: write one for your own samples (see docs/HOW_IT_WORKS.md, Testing)")
INV = json.loads(FIXTURE.read_text())
results: list[tuple[bool, str]] = []


def check(ok: bool, what: str) -> None:
    results.append((bool(ok), what))


def asset(con, name: str):
    return db.one(con, "SELECT * FROM asset WHERE orig_name = ?", name) or \
        db.one(con, "SELECT * FROM asset WHERE orig_name LIKE ?", name.split(".")[0] + "%")


def venue_of(con, a) -> str | None:
    if not a or not a["visit_id"]:
        return None
    return db.val(con, "SELECT v.name FROM visit vi JOIN venue v ON v.id = vi.venue_id WHERE vi.id = ?", a["visit_id"])


def via_of(con, a) -> str | None:
    return a and a["visit_id"] and db.val(con, "SELECT venue_via FROM visit WHERE id = ?", a["visit_id"])


def main() -> int:
    con = db.connect()
    files = {k: v for k, v in INV["files"].items() if not k.startswith("_")}
    for name, f in files.items():
        a = asset(con, name)
        check(a is not None, f"{name}: ingested")
        if not a:
            continue
        if f.get("is_menu"):
            check(a["role"] == "menu", f"{name}: classified as menu (got {a['role']})")
        if "venue" in f:
            got = venue_of(con, a)
            if f["venue"]:
                check(got and kb.norm(got) == kb.norm(f["venue"]), f"{name}: venue {f['venue']!r} (got {got!r})")
            elif via_of(con, a) == "user" and f.get("venue_user"):  # the user answered `menuscan places`
                check(got and kb.norm(got) == kb.norm(f["venue_user"]),
                      f"{name}: venue {f['venue_user']!r} from the user's answer (got {got!r})")
            else:  # nothing printed names it: the pipeline must not decide by itself
                vrow = db.one(con, "SELECT v.* FROM visit vi JOIN venue v ON v.id = vi.venue_id WHERE vi.id = ?", a["visit_id"])
                check(vrow is not None and (vrow["needs_review"] or vrow["slug"].startswith("unknown")),
                      f"{name}: venue not asserted -> unknown/flagged until the user answers (got {got!r})")
        if f.get("observed_at"):
            check((a["taken_at"] or "")[:16] == f["observed_at"][:16], f"{name}: observed_at {f['observed_at']} (got {a['taken_at']})")
        if f.get("document_date"):
            check(a["document_date"] == f["document_date"], f"{name}: document_date {f['document_date']} (got {a['document_date']})")
        if f.get("menu_kind"):
            kinds = {r[0] for r in con.execute(
                "SELECT DISTINCT m.kind FROM capture_page cp JOIN capture c ON c.id = cp.capture_id JOIN menu m ON m.id = c.menu_id "
                "JOIN page p ON p.id = cp.page_id WHERE p.asset_id = ?", (a["id"],))}
            check(f["menu_kind"] in kinds, f"{name}: menu kind {f['menu_kind']} (got {sorted(kinds)})")
        if f.get("currency"):
            cur = db.val(con, "SELECT v.currency FROM visit vi JOIN venue v ON v.id = vi.venue_id WHERE vi.id = ?", a["visit_id"])
            cur2 = db.val(con, "SELECT group_concat(DISTINCT p.currency) FROM price p JOIN cite ci ON ci.observation_id = p.observation_id "
                               "JOIN line l ON l.id = ci.line_id JOIN page pg ON pg.id = l.page_id WHERE pg.asset_id = ?", a["id"])
            check(f["currency"] in (cur or "", cur2 or ""), f"{name}: currency {f['currency']} (venue {cur}, printed {cur2})")
        if f.get("kind") == "pdf" and f.get("menus"):
            kinds = sorted(r[0] for r in con.execute(
                "SELECT DISTINCT m.kind FROM capture c JOIN menu m ON m.id = c.menu_id WHERE c.visit_id = ?", (a["visit_id"],)))
            check(kinds == sorted(f["menus"]), f"{name}: menus {sorted(f['menus'])} (got {kinds})")
            cov = {r[0] for r in con.execute("SELECT DISTINCT coverage FROM capture WHERE visit_id = ?", (a["visit_id"],))}
            check(cov == {f["coverage"]}, f"{name}: coverage {f['coverage']} (got {cov})")

    exp = INV["expectations"]
    for grp in exp["photo_groups"]:
        vids = {(asset(con, n + ".HEIC") or {"visit_id": None})["visit_id"] for n in grp}
        check(len(vids) == 1 and None not in vids, f"group {grp[0]}..{grp[-1]} is one visit (got {vids})")
    for a_name, b_name in exp["duplicates"]:
        a, b = asset(con, a_name + ".HEIC"), asset(con, b_name + ".HEIC")
        check(a and b and (b["duplicate_of"] == a["id"] or a["duplicate_of"] == b["id"]), f"{b_name} marked duplicate of {a_name}")

    def group_venue(gname: str):
        names = [n for n, f in files.items() if f.get("group") == gname]
        return {venue_of(con, asset(con, n)) for n in names}
    for g1, g2 in exp["same_venue"]:
        v1, v2 = group_venue(g1), group_venue(g2)
        check(len(v1 | v2) == 1 and None not in v1, f"{g1} and {g2} share a venue (got {v1} / {v2})")
    for g1, g2 in exp["not_same_venue"]:  # never joined by the pipeline alone; the user's answer may join them
        v1, v2 = group_venue(g1), group_venue(g2)
        by_user = {via_of(con, asset(con, n)) for n, f in files.items() if f.get("group") == g2} == {"user"}
        check(by_user or not (v1 & v2), f"{g1} and {g2} not joined without the user (got {v1} / {v2})")

    h = exp.get("history")  # one menu's change list between its first two captures (e.g. a dated PDF -> photos)
    if h:
        v = db.one(con, "SELECT * FROM venue WHERE slug = ?", kb.slug(h["venue"]))
        menu = v and db.one(con, "SELECT * FROM menu WHERE venue_id = ? AND kind = ? ORDER BY id LIMIT 1", v["id"], h["kind"])
        hist = diff.menu_history(con, menu["id"]) if menu else []
        label = f"{h['venue']} {h['kind']} menu"
        check(len(hist) >= 1, f"{label} has >= 2 captures (got {len(hist) + 1 if menu else 0})")
        if hist:
            ch = hist[0]["changes"]
            by = lambda kind: {kb.norm(c["item"]) for c in ch if c["change"] == kind}
            if h.get("first_document_date"):
                check(hist[0]["from"]["document_date"] == h["first_document_date"],
                      f"{label} history starts at {h['first_document_date']}")
            for name, old, new in h.get("price_changes", []):
                pc = next((c for c in ch if c["change"] == "price" and kb.norm(c["item"]) == name), None)
                check(pc and old in (pc["old"] or "") and new in (pc["new"] or ""),
                      f"{name} price {old} -> {new} (got {pc and (pc['old'], pc['new'])}; price changes: {sorted(by('price'))})")
            for name in h.get("text_changes", []):
                check(name in by("text"), f"{name} text change (text changes: {sorted(by('text'))})")
            check(not by("removed"), f"no 'removed' on a partial capture (got {sorted(by('removed'))})")
            check(len(by("not_seen")) > 0, f"unphotographed items are not_seen ({len(by('not_seen'))})")
            noise = by("text") - set(h.get("text_changes", []))
            check(len(noise) <= h.get("max_extra_text_changes", 2), f"few false text changes (extra: {sorted(noise)})")

    fails = [w for ok, w in results if not ok]
    for ok, w in results:
        print(("PASS " if ok else "FAIL ") + w)
    print(f"\n{len(results) - len(fails)}/{len(results)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
