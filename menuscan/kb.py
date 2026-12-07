"""Knowledge base: canonical entities, aliases (the resolution cache), sourced edges."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

SEED = Path(__file__).resolve().parent / "seed" / "kb_seed.txt"

# Which entity kinds a mention may resolve to, by context.
INGREDIENT_KINDS = ("ingredient", "product", "brand", "drink")
KIND_PRIORITY = {"product": 0, "brand": 1, "ingredient": 2, "drink": 3, "technique": 4, "course": 5, "dish": 6,
                 "descriptor": 7, "place": 8, "variety": 9, "producer": 10, "style": 11}


def norm(s: str | None) -> str:
    """Fold case, diacritics, apostrophes and punctuation: "Peychaud's" -> "peychauds", "Wray & Nephew" -> "wray and nephew"."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[’'`´ʼ]", "", s)
    s = re.sub(r"[\W_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def slug(s: str) -> str:
    return norm(s).replace(" ", "-") or "x"


# ───────────────────────── entities ─────────────────────────

def get(con, entity_id: int):
    return con.execute("SELECT * FROM entity WHERE id = ?", (entity_id,)).fetchone()


def find(con, kind: str, name: str):
    r = con.execute("SELECT * FROM entity WHERE kind = ? AND slug = ?", (kind, slug(name))).fetchone()
    if r:
        return r
    return con.execute(
        "SELECT e.* FROM entity_alias a JOIN entity e ON e.id = a.entity_id WHERE a.alias_norm = ? AND e.kind = ? "
        "ORDER BY a.conf DESC LIMIT 1", (norm(name), kind)).fetchone()


def create(con, kind: str, name: str, *, status: str = "ok", detail: dict | None = None,
           alias_method: str = "seed", source: str | None = None) -> int:
    cur = con.execute(
        "INSERT INTO entity(kind, name, slug, status, detail) VALUES (?,?,?,?,?)",
        (kind, name, slug(name), status, json.dumps(detail, ensure_ascii=False) if detail else None))
    eid = cur.lastrowid
    add_alias(con, eid, name, alias_method, source=source)
    return eid


def ensure(con, kind: str, name: str, *, status: str = "stub", method: str = "menu",
           source: str | None = None) -> tuple[int, bool]:
    """Find by kind + name/alias, else create (as a stub by default). Returns (id, created)."""
    r = find(con, kind, name)
    if r:
        return r["id"], False
    return create(con, kind, name, status=status, alias_method=method, source=source), True


def add_alias(con, entity_id: int, alias: str, method: str, *, source: str | None = None, conf: float = 1.0) -> None:
    n = norm(alias)
    if not n:
        return
    con.execute(
        "INSERT INTO entity_alias(entity_id, alias, alias_norm, method, source, conf) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(alias_norm, entity_id) DO UPDATE SET conf = MAX(conf, excluded.conf)",
        (entity_id, alias, n, method, source, conf))


def add_rel(con, subject_id: int, predicate: str, object_id: int, method: str, conf: float,
            source: str | None = None) -> None:
    if subject_id == object_id:
        return
    con.execute(
        "INSERT INTO entity_rel(subject_id, predicate, object_id, method, source, conf) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(subject_id, predicate, object_id) DO UPDATE SET "
        "method = CASE WHEN excluded.conf > entity_rel.conf THEN excluded.method ELSE entity_rel.method END, "
        "source = CASE WHEN excluded.conf > entity_rel.conf THEN excluded.source ELSE entity_rel.source END, "
        "conf = MAX(entity_rel.conf, excluded.conf)",
        (subject_id, predicate, object_id, method, source, conf))


def lookup(con, text: str, kinds: tuple[str, ...] | None = None, min_conf: float = 0.0) -> list:
    """Entities whose alias equals the normalized text, best first."""
    n = norm(text)
    if not n:
        return []
    q = ("SELECT e.*, a.conf AS alias_conf, a.method AS alias_method FROM entity_alias a "
         "JOIN entity e ON e.id = a.entity_id WHERE a.alias_norm = ? AND a.conf >= ? AND e.status <> 'ignored'")
    args: list = [n, min_conf]
    if kinds:
        q += f" AND e.kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    res = con.execute(q, args).fetchall()
    return sorted(res, key=lambda r: (-r["alias_conf"], KIND_PRIORITY.get(r["kind"], 99), r["status"] != "ok"))


def best(con, text: str, kinds: tuple[str, ...] | None = None):
    r = lookup(con, text, kinds)
    return r[0] if r else None


def ancestors(con, entity_id: int) -> list:
    return con.execute(
        "SELECT e.*, u.depth FROM entity_up u JOIN entity e ON e.id = u.ancestor_id "
        "WHERE u.entity_id = ? AND u.depth > 0 ORDER BY u.depth", (entity_id,)).fetchall()


def is_categorised(con, entity_id: int) -> bool:
    return bool(con.execute("SELECT 1 FROM entity_rel WHERE subject_id = ? AND predicate = 'is_a' LIMIT 1",
                            (entity_id,)).fetchone())


def mark_tried(con, entity_id: int, method: str) -> None:
    r = get(con, entity_id)
    tried = json.loads(r["tried"] or "[]")
    if method not in tried:
        tried.append(method)
        con.execute("UPDATE entity SET tried = ? WHERE id = ?", (json.dumps(tried), entity_id))


def merge_entity(con, keep_id: int, drop_id: int) -> None:
    """Fold drop into keep and repoint every reference."""
    if keep_id == drop_id:
        return
    for table, col in (("component", "entity_id"), ("component", "brand_id"), ("prep", "technique_id"),
                       ("obs_entity", "entity_id"), ("section", "entity_id")):
        con.execute(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (keep_id, drop_id))
    for r in con.execute("SELECT * FROM entity_rel WHERE subject_id = ? OR object_id = ?", (drop_id, drop_id)).fetchall():
        s = keep_id if r["subject_id"] == drop_id else r["subject_id"]
        o = keep_id if r["object_id"] == drop_id else r["object_id"]
        if s != o:
            add_rel(con, s, r["predicate"], o, r["method"], r["conf"], r["source"])
    con.execute("DELETE FROM entity_rel WHERE subject_id = ? OR object_id = ?", (drop_id, drop_id))
    for a in con.execute("SELECT * FROM entity_alias WHERE entity_id = ?", (drop_id,)).fetchall():
        add_alias(con, keep_id, a["alias"], "user" if a["method"] == "seed" else a["method"], source=a["source"],
                  conf=a["conf"])  # a merge is a user decision: seed re-syncs must not undo it
    con.execute("DELETE FROM entity WHERE id = ?", (drop_id,))


# ───────────────────────── seed ─────────────────────────

def _parse_seed(text: str):
    kind = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("@"):
            kind = raw[1:].strip()
            continue
        indent = (len(raw) - len(raw.lstrip(" "))) // 2
        body = raw.strip()
        names_part, _, parents_part = body.partition("=")
        names = [n.strip() for n in names_part.split("|") if n.strip()]
        parents = [p.strip() for p in parents_part.split(";") if p.strip()]
        yield kind, indent, names, parents


def load_seed(con, path: Path = SEED) -> int:
    lines = list(_parse_seed(path.read_text()))
    # First drop seed aliases the seed no longer lists, so a removed alias cannot capture a new seed name
    # (a bare "rosé" would make the new flower "rose" resolve to rosé wine). Learned aliases are untouched.
    allowed = {(kind, norm(names[0]), norm(a)) for kind, _, names, _ in lines for a in names}
    for r in con.execute("""SELECT a.id, e.kind, e.name, a.alias_norm FROM entity_alias a JOIN entity e ON e.id = a.entity_id
                            WHERE a.method = 'seed'""").fetchall():
        if (r["kind"], norm(r["name"]), r["alias_norm"]) not in allowed:
            con.execute("DELETE FROM entity_alias WHERE id = ?", (r["id"],))
    stack: list[int] = []
    pending: list[tuple[int, list[str]]] = []
    n = 0
    for kind, indent, names, parents in lines:
        eid, created = ensure(con, kind, names[0], status="ok", method="seed")
        n += created
        if not created:
            con.execute("UPDATE entity SET status = 'ok' WHERE id = ?", (eid,))
        for a in names[1:]:
            add_alias(con, eid, a, "seed")
        if kind not in ("brand", "product"):
            stack = stack[:indent]
            if indent > 0 and stack:
                add_rel(con, eid, "is_a", stack[-1], "seed", 0.95)
            stack.append(eid)
        if parents:
            pending.append((eid, parents))
    for eid, parents in pending:
        for p in parents:
            target = best(con, p, ("ingredient", "technique", "course", "dish", "descriptor", "drink"))
            if target is None:
                raise ValueError(f"seed parent not found: {p!r}")
            add_rel(con, eid, "is_a", target["id"], "seed", 0.95)
    return n
