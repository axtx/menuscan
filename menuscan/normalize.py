"""Normalization: printed item text -> components (brand kept apart from the generic ingredient), techniques
(preps) with the materials they use, riffs on classics, and entity links for typed fields.

- Text only (Haiku/low, no tools), items batched per call; batch text carries no ids so the cache key depends
  only on content.
- Every component / cue / material must be a span of the item's printed text; anything else is dropped.
- An observation whose text is unchanged from an earlier, already normalized sighting of the same item copies
  that composition instead of calling the model (`normalize_from`).
- Deterministic links (no model): section headings -> courses, typed fields (origin, producer, variety, process,
  flavor tags ...) -> KB entities, spirit-list items -> product entities.
New KB terms are created as stubs; `resolve` categorises them later.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from . import db, kb, llm
from .extract import fold
from .seed import registry

BATCH = 10
STUB_KINDS = ("ingredient", "product", "brand", "drink", "technique", "dish")
SPAN_KINDS = {"place", "producer", "variety", "style"}  # names: nothing to resolve, created as ok


def find_span(hay: str, needle: str) -> tuple[int, int] | None:
    words = [re.escape(w) for w in (needle or "").split()]
    if not words or not hay:
        return None
    m = re.search(r"[\s\-]*".join(words), hay, re.I)
    if not m:
        h2 = hay.translate(str.maketrans({"’": "'", "‘": "'"}))
        m = re.search(r"[\s\-]*".join(re.escape(w) for w in needle.translate(str.maketrans({"’": "'", "‘": "'"})).split()), h2, re.I)
    return (m.start(), m.end()) if m else None


def payload(o) -> dict:
    ex = json.loads(o["extract"] or "{}")
    return {"name": ex.get("name") or o["name_verbatim"], "ingredients": ex.get("ingredients_text"),
            "description": ex.get("description"), "notes": ex.get("notes") or [], "fields": ex.get("fields") or {}}


def item_text(p: dict) -> str:
    return " | ".join(x for x in [p["name"], p["ingredients"], p["description"], "; ".join(p["notes"])] if x)


def needs_model(o, p: dict) -> bool:
    if o["item_type"] in ("wine", "beer", "spirit"):
        return bool(p["ingredients"])  # bottles: the name is the product; only listed ingredients need splitting
    return bool(p["ingredients"] or p["description"] or p["notes"] or o["item_type"] == "food")


def build_task(batch: list[tuple]) -> str:
    out = [f"{len(batch)} item(s)."]
    for k, (o, p) in enumerate(batch, 1):
        out.append(f"--- ref i{k} | type: {o['item_type']}" + (f" | section: {o['section']}" if o["section"] else ""))
        out.append(f"name: {p['name']}")
        if p["ingredients"]:
            out.append(f"ingredients: {p['ingredients']}")
        if p["description"]:
            out.append(f"description: {p['description']}")
        if p["notes"]:
            out.append("notes: " + "; ".join(p["notes"]))
    return "\n".join(out)


# ───────────────────────── KB helpers ─────────────────────────
def link(con, text: str | None, kinds: tuple[str, ...], create_kind: str | None = None) -> tuple[int | None, str]:
    """Resolve a surface form to an entity id via the alias cache; create a stub if allowed. -> (id, via)"""
    if not text or not kb.norm(text):
        return None, ""
    hit = kb.best(con, text, kinds)
    if hit:
        return hit["id"], "cache"
    if not create_kind:
        return None, ""
    eid, _ = kb.ensure(con, create_kind, text.strip(), status="stub" if create_kind in STUB_KINDS else "ok", method="menu")
    return eid, "model"


WINE_COLOR = [  # (words, color); section heading first, then the wine's own name for style words only
    (("sparkling", "champagne", "prosecco", "cava", "cremant", "crémant", "franciacorta", "bubbles", "fizz", "pet nat",
      "pét-nat", "espumante", "spumante", "sekt"), "sparkling"),
    (("fortified", "port", "sherry", "madeira", "marsala", "fino", "oloroso", "amontillado"), "fortified"),
    (("dessert", "sweet", "sauternes", "tokaji", "ice wine", "late harvest"), "dessert"),
    (("rose", "rosé", "rosado", "rosato"), "rosé"),
    (("orange", "skin contact", "amber"), "orange"),
    (("red", "reds", "rouge", "rosso", "tinto"), "red"),
    (("white", "whites", "blanc", "bianco", "blanco"), "white"),
]


def wine_color(section: str | None, name: str | None) -> str | None:
    """Deterministic wine colour/style from the printed section heading ("Red", "Sparkling", "After Dinner" ->
    nothing), else style words in the name (Prosecco, Port). Never guesses from grapes."""
    def words(t):
        return f" {kb.norm(t)} " if t else ""
    sec = words(section)
    for keys, color in WINE_COLOR:
        if any(f" {kb.norm(k)} " in sec for k in keys):
            return color
    nm = words(name)
    for keys, color in WINE_COLOR[:3]:
        if any(f" {kb.norm(k)} " in nm for k in keys):
            return color
    return None


def link_fields(con, o) -> None:
    """Typed fields with an entity_kind -> obs_entity; section heading -> course; wine colour from its heading."""
    specs = registry.specs(con, o["item_type"])
    detail = json.loads(o["detail"] or "{}")
    if o["item_type"] == "wine" and "color" in specs and not detail.get("color"):
        color = wine_color(o["section"] if "section" in o.keys() else None, o["name_verbatim"])
        if color:
            detail["color"] = color
            con.execute("UPDATE observation SET detail = ? WHERE id = ?", (json.dumps(detail, ensure_ascii=False), o["id"]))
    keys = list(specs) + ["product"]
    con.execute("DELETE FROM obs_entity WHERE observation_id = ? AND key IN (%s)" % ",".join("?" * len(keys)), (o["id"], *keys))
    for key, val in detail.items():
        sp = specs.get(key)
        if not sp or not sp["entity_kind"]:
            continue
        kind = sp["entity_kind"]
        for v in (val if isinstance(val, list) else [val]):
            if not isinstance(v, str) or not v.strip():
                continue
            kinds = (kind,) if kind != "technique" else ("technique",)
            eid, via = link(con, v, kinds, kind)
            if eid:
                db.insert(con, "obs_entity", observation_id=o["id"], key=key, value=v, entity_id=eid, link_via=via or "cache")
    if o["item_type"] == "spirit":
        eid, via = link(con, o["name_verbatim"], ("product", "brand"), "product")
        if eid:
            db.insert(con, "obs_entity", observation_id=o["id"], key="product", value=o["name_verbatim"], entity_id=eid,
                      link_via=via or "cache")


def link_sections(con, capture_id: int) -> None:
    for s in db.rows(con, "SELECT * FROM section WHERE capture_id = ? AND entity_id IS NULL", capture_id):
        hit = kb.best(con, s["name_verbatim"], ("course",))
        if hit:
            con.execute("UPDATE section SET entity_id = ?, link_via = 'cache', link_conf = 1.0 WHERE id = ?", (hit["id"], s["id"]))


# ───────────────────────── apply ─────────────────────────
def clear(con, oid: int) -> None:
    con.execute("DELETE FROM component WHERE observation_id = ? AND prep_id IS NOT NULL", (oid,))
    con.execute("DELETE FROM prep WHERE observation_id = ?", (oid,))
    con.execute("DELETE FROM component WHERE observation_id = ?", (oid,))
    con.execute("DELETE FROM obs_entity WHERE observation_id = ? AND key IN ('riff_on','dish')", (oid,))


def apply(con, o, p: dict, r: dict) -> dict:
    """Write one item's normalization. Returns counts (kept / dropped)."""
    oid = o["id"]
    clear(con, oid)
    text = item_text(p)
    tv = o["text_verbatim"]
    kept = dropped = 0
    seq = 0

    def add_prep(pr, component_id, scope_text):
        tid, _ = link(con, pr["technique"], ("technique",), "technique")
        cue = pr.get("cue") if pr.get("cue") and fold(pr["cue"]) in fold(scope_text) else None
        basis = pr["basis"] if cue or pr["basis"] == "inferred" else "inferred"
        return db.insert(con, "prep", observation_id=oid, component_id=component_id, technique_id=tid, text_verbatim=cue,
                         basis=basis, house_made=None if pr.get("house_made") is None else int(bool(pr["house_made"])),
                         method="model", conf=0.85 if cue else 0.6)

    for c in r.get("components") or []:
        ct = (c.get("text") or "").strip()
        if not ct or fold(ct) not in fold(text):
            dropped += 1
            continue
        seq += 1
        brand_id, via = None, ""
        if c.get("brand") and fold(c["brand"]) in fold(ct):
            brand_id, via = link(con, c["brand"], ("product", "brand"), c.get("brand_kind") or "product")
        gen_id, basis = None, None
        g = c.get("generic")
        if c["role"] == "note":
            gen_id, via2 = link(con, ct, ("descriptor", "ingredient"), "descriptor")
            basis = "printed"
        elif g:
            printed = fold(g) in fold(ct)
            brand_known = brand_id and kb.is_categorised(con, brand_id)
            if printed or not brand_known:  # the KB answer (with provenance) wins over a per-mention guess
                gen_id, via2 = link(con, g, ("ingredient",), "ingredient")
                basis = "printed" if printed else "inferred"
        span = find_span(tv, ct)
        cid = db.insert(con, "component", observation_id=oid, seq=seq, role=c["role"], text_verbatim=ct,
                        char_start=span[0] if span else None, char_end=span[1] if span else None,
                        entity_id=gen_id, entity_basis=basis if gen_id else None, brand_id=brand_id,
                        qualifier=c.get("qualifier") if c.get("qualifier") and fold(c["qualifier"]) in fold(ct) else None,
                        link_via="cache" if (via == "cache" or not via) else "model", link_conf=0.9)
        kept += 1
        for pr in c.get("preps") or []:
            pid = add_prep(pr, cid, ct)
            for k, m in enumerate(pr.get("materials") or [], 1):
                if not m or fold(m) not in fold(ct):
                    continue
                mid, _ = link(con, m, ("ingredient", "descriptor"), "ingredient")
                db.insert(con, "component", observation_id=oid, prep_id=pid, seq=k, role="ingredient", text_verbatim=m,
                          entity_id=mid, entity_basis="printed", link_via="model", link_conf=0.85)
    for pr in r.get("item_preps") or []:
        add_prep(pr, None, text)
    if r.get("riff_on"):
        cue = r.get("riff_cue") if r.get("riff_cue") and fold(r["riff_cue"]) in fold(text) else None
        if cue or fold(r["riff_on"]) in fold(text):
            eid, _ = link(con, r["riff_on"], ("drink",), "drink")
            db.insert(con, "obs_entity", observation_id=oid, key="riff_on", value=cue or r["riff_on"], entity_id=eid,
                      link_via="model", link_conf=0.85)
    if r.get("dish") and o["item_type"] == "food" and fold(r["dish"]) in fold(text):
        eid, via = link(con, r["dish"], ("dish", "ingredient", "course"), "dish")
        db.insert(con, "obs_entity", observation_id=oid, key="dish", value=r["dish"], entity_id=eid,
                  link_via=via or "model", link_conf=0.85)
    con.execute("UPDATE observation SET normalized_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'), normalize_from = NULL "
                "WHERE id = ?", (oid,))
    return {"kept": kept, "dropped": dropped}


def copy_from(con, src: int, dst) -> None:
    clear(con, dst["id"])
    cmap, pmap = {}, {}
    for c in db.rows(con, "SELECT * FROM component WHERE observation_id = ? AND prep_id IS NULL ORDER BY seq", src):
        d = {k: c[k] for k in c.keys() if k not in ("id", "observation_id")}
        span = find_span(dst["text_verbatim"], c["text_verbatim"])
        d.update(char_start=span[0] if span else None, char_end=span[1] if span else None)
        cmap[c["id"]] = db.insert(con, "component", observation_id=dst["id"], **d)
    for p in db.rows(con, "SELECT * FROM prep WHERE observation_id = ?", src):
        d = {k: p[k] for k in p.keys() if k not in ("id", "observation_id", "component_id")}
        pmap[p["id"]] = db.insert(con, "prep", observation_id=dst["id"], component_id=cmap.get(p["component_id"]), **d)
    for c in db.rows(con, "SELECT * FROM component WHERE observation_id = ? AND prep_id IS NOT NULL", src):
        d = {k: c[k] for k in c.keys() if k not in ("id", "observation_id", "prep_id")}
        db.insert(con, "component", observation_id=dst["id"], prep_id=pmap.get(c["prep_id"]), **d)
    for e in db.rows(con, "SELECT * FROM obs_entity WHERE observation_id = ? AND key IN ('riff_on','dish')", src):
        db.insert(con, "obs_entity", observation_id=dst["id"], key=e["key"], value=e["value"], entity_id=e["entity_id"],
                  link_via=e["link_via"], link_conf=e["link_conf"])
    con.execute("UPDATE observation SET normalized_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'), normalize_from = ? WHERE id = ?",
                (src, dst["id"]))


def _call(task: str, run_id, dry_run: bool) -> dict:
    con = db.connect(init=False)
    try:
        return llm.call("normalize", task, system=llm.load_prompt("normalize"), schema=llm.load_schema("normalize"),
                        model="haiku", effort="low", con=con, run_id=run_id, subject="batch", rung="text", dry_run=dry_run)
    finally:
        con.close()


def normalize_captures(con, capture_ids: list[int], *, run_id=None, dry_run: bool = False, force: bool = False,
                       log=print, workers: int = 4) -> dict:
    if not capture_ids:
        return {}
    marks = ",".join("?" * len(capture_ids))
    obs = db.rows(con, f"""SELECT o.*, i.item_type, s.name_verbatim AS section FROM observation o
                           JOIN item i ON i.id = o.item_id LEFT JOIN section s ON s.id = o.section_id
                           WHERE o.capture_id IN ({marks}) {'' if force else 'AND o.normalized_at IS NULL'}
                           ORDER BY o.capture_id, o.seq""", *capture_ids)
    stats = {"observations": len(obs), "copied": 0, "model_items": 0, "no_text": 0, "dropped_spans": 0}
    if dry_run:
        todo_n = sum(1 for o in obs if needs_model(o, payload(o)))
        stats.update(dry_run=True, would_model_items=todo_n, would_batches=(todo_n + BATCH - 1) // BATCH)
        log(f"  normalize dry-run: {todo_n} observation(s) in {stats['would_batches']} batch(es)")
        return stats
    with db.tx(con):
        for cid in capture_ids:
            link_sections(con, cid)
        for o in obs:
            link_fields(con, o)
    todo = []
    later: list[tuple] = []  # same item, same text as another observation in this run: copy after the model call
    rep: dict[tuple, object] = {}
    with db.tx(con):
        for o in obs:
            p = payload(o)
            key = (o["item_id"], o["text_key"])
            if key in rep:
                later.append((rep[key], o))
                continue
            src = db.val(con, """SELECT o2.id FROM observation o2 JOIN capture c2 ON c2.id = o2.capture_id
                                 WHERE o2.item_id = ? AND o2.text_key = ? AND o2.id <> ? AND o2.normalized_at IS NOT NULL
                                   AND o2.normalize_from IS NULL ORDER BY c2.sort_key LIMIT 1""",
                         o["item_id"], o["text_key"], o["id"])
            if not src:  # identical printed name + text + type anywhere (a re-filed visit, a sister venue): same answer
                src = db.val(con, """SELECT o2.id FROM observation o2 JOIN item i2 ON i2.id = o2.item_id
                                     JOIN capture c2 ON c2.id = o2.capture_id
                                     WHERE o2.text_key = ? AND COALESCE(o2.name_verbatim, '') = COALESCE(?, '')
                                       AND i2.item_type = ? AND o2.id <> ? AND o2.normalized_at IS NOT NULL
                                       AND o2.normalize_from IS NULL ORDER BY c2.sort_key LIMIT 1""",
                             o["text_key"], o["name_verbatim"], o["item_type"], o["id"])
            if src and not force:
                copy_from(con, src, o)
                stats["copied"] += 1
            elif needs_model(o, p):
                todo.append((o, p))
                rep[key] = o
            else:
                con.execute("UPDATE observation SET normalized_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?", (o["id"],))
                stats["no_text"] += 1
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [(b, ex.submit(_call, build_task(b), run_id, dry_run)) for b in batches]
        for b, f in futs:
            try:
                res = f.result()
            except llm.RateLimited:
                raise
            except llm.LLMError as e:
                log(f"  normalize batch failed: {e}")
                continue
            by_ref = {r["ref"].strip(): r for r in res.get("items") or []}
            with db.tx(con):
                for k, (o, p) in enumerate(b, 1):
                    r = by_ref.get(f"i{k}")
                    if r is None:
                        continue
                    c = apply(con, o, p, r)
                    stats["model_items"] += 1
                    stats["dropped_spans"] += c["dropped"]
    with db.tx(con):
        for src, dst in later:
            if db.val(con, "SELECT normalized_at FROM observation WHERE id = ?", src["id"]):
                copy_from(con, src["id"], dst)
                stats["copied"] += 1
    with db.tx(con):
        con.execute(f"UPDATE capture SET status = 'normalized' WHERE id IN ({marks}) AND NOT EXISTS "
                    f"(SELECT 1 FROM observation o WHERE o.capture_id = capture.id AND o.normalized_at IS NULL)", capture_ids)
    log(f"  normalized {stats['observations']} observations: {stats['model_items']} by model in {len(batches)} call(s), "
        f"{stats['copied']} copied from an identical earlier sighting, {stats['no_text']} without text to split"
        + (f", {stats['dropped_spans']} non-printed spans dropped" if stats["dropped_spans"] else ""))
    return stats
