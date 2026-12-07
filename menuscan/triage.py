"""Visit triage: which pages are menus, which menu each belongs to, menu kind/title/coverage, venue clues.
One cheap text-only call per visit."""
from __future__ import annotations

import json

from . import db, llm, ocr

MAX_LINES_PER_PAGE = 45
MAX_CHARS_PER_LINE = 110


def visit_pages(con, visit_id: int) -> list:
    return con.execute(
        """SELECT p.id AS page_id, p.page_no, p.role, a.id AS asset_id, a.orig_name, a.kind, a.taken_at,
                  a.duplicate_of, (SELECT count(*) FROM page p2 WHERE p2.asset_id = a.id) AS n_pages
           FROM asset a JOIN page p ON p.asset_id = a.id
           WHERE a.visit_id = ? ORDER BY a.taken_at, a.id, p.page_no""", (visit_id,)).fetchall()


def lines_of(con, page_id: int) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM line WHERE page_id = ? ORDER BY line_no", (page_id,))]


def build_task(con, visit, pages) -> str:
    parts = [f"Batch of {len(pages)} page(s) captured together."]
    if visit["label"]:
        parts.append(f"Folder name given by the user: {visit['label']!r}.")
    for p in pages:
        lines = lines_of(con, p["page_id"])
        head = f"=== P{p['page_id']} | file: {p['orig_name']} | {p['kind']}"
        if p["n_pages"] > 1:
            head += f" page {p['page_no']} of {p['n_pages']}"
        if p["duplicate_of"]:
            head += " | looks like a re-shot of an earlier photo"
        parts.append(head)
        if not lines:
            parts.append("(no text found)")
            continue
        shown = lines[:MAX_LINES_PER_PAGE]
        for l in shown:
            parts.append(f"L{l['line_no']} {l['text'][:MAX_CHARS_PER_LINE]}")
        if len(lines) > len(shown):
            parts.append(f"... {len(lines) - len(shown)} more lines")
    return "\n".join(parts)


def triage_visit(con, visit_id: int, *, run_id=None, dry_run: bool = False, force: bool = False) -> dict:
    visit = db.one(con, "SELECT * FROM visit WHERE id = ?", visit_id)
    if visit["triage"] and not force:
        return json.loads(visit["triage"])
    pages = visit_pages(con, visit_id)
    task = build_task(con, visit, pages)
    res = llm.call("triage", task, system=llm.load_prompt("triage"), schema=llm.load_schema("triage"),
                   model="haiku", effort="low", con=con, run_id=run_id, subject=f"visit {visit_id}",
                   rung="text", dry_run=dry_run)
    by_key = {f"P{p['page_id']}": p for p in pages}
    seen = set()
    with db.tx(con):
        for pr in res.get("pages", []):
            p = by_key.get(pr["page"].strip())
            if not p:
                continue
            seen.add(p["page_id"])
            con.execute("UPDATE page SET role = ?, triage = ? WHERE id = ?",
                        (pr["role"], json.dumps(pr, ensure_ascii=False), p["page_id"]))
        for p in pages:  # pages the model skipped: decide by text volume
            if p["page_id"] not in seen:
                n = ocr.letters(" ".join(l["text"] for l in lines_of(con, p["page_id"])))
                con.execute("UPDATE page SET role = ? WHERE id = ?", ("menu" if n > 40 else "blank", p["page_id"]))
        con.execute(
            """UPDATE asset SET role = CASE WHEN EXISTS (SELECT 1 FROM page p WHERE p.asset_id = asset.id
                   AND p.role IN ('menu','section_title','cover','intro')) THEN 'menu' ELSE 'non_menu' END
               WHERE visit_id = ?""", (visit_id,))
        con.execute("UPDATE visit SET triage = ? WHERE id = ?", (json.dumps(res, ensure_ascii=False), visit_id))
    return res
