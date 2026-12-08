"""Resolve KB stubs (terms seen on menus that the KB cannot categorise yet), cheapest tier first:

    cache       alias lookup at normalize time (free; the term never becomes a stub)
    model       Haiku/low, no tools, 25 terms per call      -> edges method='model'
    web         Haiku/low + WebSearch, one term per call     -> edges method='web' with the source URL
    web_sonnet  Sonnet/low + WebSearch, for what Haiku missed (small cap per run)
    -> status 'not_found' once every tier was tried, so it is never retried automatically.

Only the term and one printed example go out; never venue location or GPS.
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from . import db, kb, llm

RESOLVE_KINDS = ("ingredient", "product", "brand", "drink", "technique", "dish")
CATEGORY_KINDS = ("ingredient", "technique", "drink", "dish", "course")
ACCEPT = 0.8
MODEL_BATCH = 25
DEFAULT_MAX_WEB = 40
MAX_SONNET = 5
DRINK_ROOTS = ("spirit", "liqueur", "wine", "rice wine", "beer", "cider", "mead", "bitters", "modifier")


def vocabulary(con) -> str:
    names = [r[0] for r in con.execute(
        """SELECT DISTINCT e.name FROM entity e JOIN entity_rel r ON r.object_id = e.id AND r.predicate = 'is_a'
           WHERE e.kind IN ('ingredient','drink','technique') AND e.status = 'ok' ORDER BY e.name""")]
    return ", ".join(names)


def build_task(terms: list, vocab: str, web: bool) -> str:
    out = [f"{len(terms)} term(s)."]
    if web:
        out.append("Use web search (at most 2 searches per term) to confirm what it is, and give source_url.")
    out.append(f"Category names already in the knowledge base: {vocab}")
    for k, t in enumerate(terms, 1):
        ex = (t["example"] or "").replace("\n", " ")[:120]
        out.append(f"--- ref t{k} | kind guess: {t['kind']} | term: {t['name']}" + (f" | printed as: {ex}" if ex else ""))
    return "\n".join(out)


def _call(task: str, model: str, tools: tuple, run_id, dry_run: bool, stage: str) -> dict:
    con = db.connect(init=False)
    try:
        return llm.call("resolve", task, system=llm.load_prompt("resolve"), schema=llm.load_schema("resolve"),
                        model=model, effort="low", tools=tools, con=con, run_id=run_id, subject=stage, rung=stage,
                        dry_run=dry_run)
    finally:
        con.close()


def _family_kind(kind: str) -> str:
    return {"drink": "drink", "technique": "technique", "dish": "dish"}.get(kind, "ingredient")


def apply(con, ent, r: dict, tier: str, model: str) -> bool:
    """Write edges for one accepted answer. Returns True if the term is now resolved."""
    kb.mark_tried(con, ent["id"], tier)
    if not r.get("known") or (r.get("confidence") or 0) < ACCEPT:
        return False
    url = (r.get("source_url") or "").strip() or None
    method = "web" if tier.startswith("web") and url else "model"
    source = url if method == "web" else model
    conf = round(min(0.99, float(r.get("confidence") or 0.8)), 2)
    eid = ent["id"]
    new_kind = r.get("kind")
    kind = new_kind if new_kind in RESOLVE_KINDS else ent["kind"]
    chain = [c.strip() for c in r.get("is_a") or [] if kb.norm(c) and kb.norm(c) != kb.norm(ent["name"])]
    idx = next((i for i, c in enumerate(chain) if kb.best(con, c, CATEGORY_KINDS)), None) if chain else None
    if chain and idx is None:
        return False  # nothing in the chain connects to the KB: don't mutate kind or grow a disconnected tree
    if not chain and kind not in ("brand",):
        return False  # only a multi-category brand may stay without a category
    # kind correction (a "product" that is really a brand, an "ingredient" that is a product ...)
    if new_kind in RESOLVE_KINDS and new_kind != ent["kind"]:
        try:
            con.execute("UPDATE entity SET kind = ? WHERE id = ?", (new_kind, eid))
        except sqlite3.IntegrityError:
            other = kb.find(con, new_kind, ent["name"])
            if other:
                kb.merge_entity(con, other["id"], eid)
                eid = other["id"]
    if r.get("canonical"):
        kb.add_alias(con, eid, r["canonical"], method, source=source, conf=conf)
    if chain and idx is not None:
        prev = eid
        for c in chain[:idx]:  # new, more specific categories under a known one
            cid, _ = kb.ensure(con, _family_kind(kind), c, status="ok", method=method, source=source)
            kb.add_rel(con, prev, "is_a", cid, method, conf, source)
            prev = cid
        kb.add_rel(con, prev, "is_a", kb.best(con, chain[idx], CATEGORY_KINDS)["id"], method, conf, source)
    if r.get("made_by") and kind == "product" and kb.norm(r["made_by"]) != kb.norm(ent["name"]):
        bid, _ = kb.ensure(con, "brand", r["made_by"].strip(), status="ok", method=method, source=source)
        kb.add_rel(con, eid, "made_by", bid, method, conf, source)
    detail = {"note": r.get("note"), "resolved_by": tier}
    con.execute("UPDATE entity SET status = 'ok', detail = ? WHERE id = ?", (json.dumps(detail, ensure_ascii=False), eid))
    return True


def by_name(con, ent) -> bool:
    """Free tier: a term whose printed name ends in a known category names it ("Espolòn Blanco Tequila" ->
    blanco tequila, "Hennessy VS Cognac" -> cognac, "Pistachio Orgeat" -> orgeat). Head-final only, and for
    products/brands only drink categories ("Empirical 'Cilantro'" is a spirit, not an herb)."""
    words = kb.norm(ent["name"]).split()
    if len(words) < 2:
        return False
    for n in (3, 2, 1):
        if len(words) <= n:
            continue
        cat = kb.best(con, " ".join(words[-n:]), ("ingredient",))
        if not cat or cat["id"] == ent["id"] or cat["status"] != "ok":
            continue
        if ent["kind"] in ("product", "brand"):
            roots = {kb.norm(a["name"]) for a in kb.ancestors(con, cat["id"])} | {kb.norm(cat["name"])}
            if not roots & set(DRINK_ROOTS):
                continue
        kb.add_rel(con, ent["id"], "is_a", cat["id"], "menu", 0.9, "printed in the name")
        if ent["kind"] == "brand":
            con.execute("UPDATE entity SET kind = 'product' WHERE id = ? AND NOT EXISTS "
                        "(SELECT 1 FROM entity e WHERE e.kind = 'product' AND e.slug = ?)", (ent["id"], ent["slug"]))
        con.execute("UPDATE entity SET status = 'ok', detail = ? WHERE id = ?",
                    (json.dumps({"resolved_by": "name"}), ent["id"]))
        kb.mark_tried(con, ent["id"], "name")
        return True
    if ent["kind"] in ("product", "brand") and by_brand(con, ent, words):
        return True
    kb.mark_tried(con, ent["id"], "name")
    return False


def by_brand(con, ent, words: list[str]) -> bool:
    """Free tier: a product printed after a known single-category brand ("Del Maguey Vida", "Fortaleza Reposado")
    is made by that brand and is what the brand denotes. Only brands categorised by the seed or a user count
    (a model may give a multi-category house one category); multi-category houses (no is_a) give nothing; a name
    that also names another drink category ("LEBLON CACHAÇA PISCO 100": two products on one OCR line) is skipped."""
    for n in range(len(words) - 1, 0, -1):
        b = kb.find(con, "brand", " ".join(words[:n]))
        if not b or b["id"] == ent["id"] or b["status"] != "ok":
            continue
        cats = [r[0] for r in con.execute("SELECT object_id FROM entity_rel WHERE subject_id = ? AND predicate = 'is_a' "
                                          "AND method IN ('seed','user')", (b["id"],))]
        if not cats:
            return False
        family = set(cats) | {a["id"] for c in cats for a in kb.ancestors(con, c)}
        rest = words[n:]
        for k in (2, 1):
            for i in range(len(rest) - k + 1):
                other = kb.best(con, " ".join(rest[i:i + k]), ("ingredient",))
                if other and other["status"] == "ok" and other["id"] not in family and \
                        {kb.norm(a["name"]) for a in kb.ancestors(con, other["id"])} & set(DRINK_ROOTS):
                    return False
        if ent["kind"] == "brand" and con.execute(
                "SELECT 1 FROM entity WHERE kind = 'product' AND slug = ?", (ent["slug"],)).fetchone():
            return False
        con.execute("UPDATE entity SET kind = 'product' WHERE id = ?", (ent["id"],))
        for c in cats:
            kb.add_rel(con, ent["id"], "is_a", c, "menu", 0.85, f"brand {b['name']} printed in the name")
        kb.add_rel(con, ent["id"], "made_by", b["id"], "menu", 0.9, "printed in the name")
        con.execute("UPDATE entity SET status = 'ok', detail = ? WHERE id = ?",
                    (json.dumps({"resolved_by": "brand"}), ent["id"]))
        kb.mark_tried(con, ent["id"], "name")
        return True
    return False


def queue(con, limit: int | None = None) -> list[dict]:
    rows = con.execute(
        f"SELECT * FROM v_resolve_queue WHERE kind IN ({','.join('?' * len(RESOLVE_KINDS))})", RESOLVE_KINDS).fetchall()
    out = [dict(r) | {"tried": json.loads(r["tried"] or "[]")} for r in rows]
    return out[:limit] if limit else out


def _run_tier(con, terms: list[dict], tier: str, model: str, tools: tuple, batch: int, *, run_id, dry_run, log,
              workers: int = 4) -> int:
    if not terms:
        return 0
    vocab = vocabulary(con)
    batches = [terms[i:i + batch] for i in range(0, len(terms), batch)]
    resolved = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [(b, ex.submit(_call, build_task(b, vocab, bool(tools)), model, tools, run_id, dry_run, tier)) for b in batches]
        for b, f in futs:
            try:
                res = f.result()
            except llm.RateLimited:
                raise
            except llm.LLMError as e:
                log(f"  resolve {tier} failed: {str(e)[:160]}")
                if dry_run:
                    return resolved
                continue
            by_ref = {x["ref"].strip(): x for x in res.get("terms") or []}
            with db.tx(con):
                for k, t in enumerate(b, 1):
                    if not kb.get(con, t["entity_id"]):
                        continue  # merged away by an earlier answer in this batch
                    ent = kb.get(con, t["entity_id"])
                    r = by_ref.get(f"t{k}") or {"known": False}
                    if apply(con, ent, r, tier, model):
                        resolved += 1
    return resolved


def resolve_queue(con, *, run_id=None, dry_run: bool = False, web: bool = True, max_web: int | None = None,
                  max_sonnet: int = MAX_SONNET,
                  limit: int | None = None, fresh_only: bool = False, retry: bool = False, log=print) -> dict:
    """fresh_only (ingest / import): only terms the model tier has not seen yet (new terms, or ones a rate limit
    cut off), so re-running the same command costs nothing once it has finished; the backlog (terms an earlier
    --no-web run or the web cap skipped) is worked through by `menuscan resolve`.
    retry: after the KB gained categories (a seed edit), give unresolved and not_found terms the free name tier
    and the cheap model tier again. Web tiers already tried are not repeated."""
    if retry and not dry_run:
        with db.tx(con):
            kinds = ",".join("?" * len(RESOLVE_KINDS))
            for r in con.execute(f"SELECT id, tried FROM entity WHERE status IN ('stub','not_found') AND kind IN ({kinds})",
                                 RESOLVE_KINDS).fetchall():
                tried = [t for t in json.loads(r["tried"] or "[]") if t not in ("name", "model")]
                con.execute("UPDATE entity SET status = 'stub', tried = ? WHERE id = ?", (json.dumps(tried), r["id"]))
    scope = {t["entity_id"] for t in queue(con) if "model" not in t["tried"]} if fresh_only else None

    def q(lim=limit):
        return [t for t in queue(con, lim) if scope is None or t["entity_id"] in scope]

    stats = {"queued": len(q()), "name": 0}
    if dry_run:
        todo_model = [t for t in q() if "model" not in t["tried"]]
        cap = max(0, DEFAULT_MAX_WEB if max_web is None else max_web) if web else 0
        todo_web = [t for t in q() if "web" not in t["tried"] and t["mentions"] > 0][:cap] if web else []
        stats.update(dry_run=True, would_model=len(todo_model), would_web=len(todo_web))
        log(f"  resolve dry-run: {len(todo_model)} term(s) for model tier, up to {len(todo_web)} for web")
        return stats
    with db.tx(con):
        for t in q():
            if "name" not in t["tried"] and t["kind"] in ("product", "brand", "ingredient"):
                stats["name"] += by_name(con, kb.get(con, t["entity_id"]))
    todo = [t for t in q() if "model" not in t["tried"]]
    stats["model"] = _run_tier(con, todo, "model", "haiku", (), MODEL_BATCH, run_id=run_id, dry_run=dry_run, log=log)
    if web:
        cap = max(0, DEFAULT_MAX_WEB if max_web is None else max_web)
        todo = [t for t in q() if "web" not in t["tried"] and t["mentions"] > 0][:cap]  # no paid lookup for unused terms
        stats["web"] = _run_tier(con, todo, "web", "haiku", ("WebSearch",), 1, run_id=run_id, dry_run=dry_run, log=log)
        rem = max(0, cap - len(todo))
        todo = sorted([t for t in q() if "web" in t["tried"] and "web_sonnet" not in t["tried"]
                       and t["mentions"] > 0], key=lambda t: -t["mentions"])[:min(max(0, max_sonnet), rem)]
        stats["web_sonnet"] = _run_tier(con, todo, "web_sonnet", "sonnet", ("WebSearch",), 1, run_id=run_id,
                                        dry_run=dry_run, log=log)
    with db.tx(con):  # also after a --no-web --retry: terms whose web tiers were already spent go back to not_found
        for t in queue(con):
            if {"model", "web", "web_sonnet"} <= set(t["tried"]) or ({"model", "web"} <= set(t["tried"]) and t["mentions"] == 0):
                con.execute("UPDATE entity SET status = 'not_found' WHERE id = ?", (t["entity_id"],))
    stats["still_unresolved"] = len(queue(con))
    backlog = sum(1 for t in queue(con) if not ({"model", "web"} <= set(t["tried"])))
    log(f"  resolved {stats['name']} from the printed name, {stats.get('model', 0)} by model knowledge, {stats.get('web', 0)} by web (Haiku), "
        f"{stats.get('web_sonnet', 0)} by web (Sonnet); {stats['still_unresolved']} left"
        + (f" ({backlog} not yet looked up on the web: `menuscan resolve --max-web N`)" if backlog and fresh_only else ""))
    return stats
