"""Changes between captures of the same menu."""
from __future__ import annotations

import difflib

TEXT_SAME = 0.96  # text keys this similar differ only by OCR noise (a dropped comma, one misread letter)

CHANGES_SQL = """
WITH a AS (SELECT * FROM observation WHERE capture_id = :old),
     b AS (SELECT * FROM observation WHERE capture_id = :new)
SELECT CASE (SELECT coverage FROM capture WHERE id = :new) WHEN 'full' THEN 'removed' ELSE 'not_seen' END AS change,
       i.id AS item_id, i.name AS item, NULL AS what, a.text_verbatim AS old, NULL AS new
  FROM a JOIN item i ON i.id = a.item_id WHERE NOT EXISTS (SELECT 1 FROM b WHERE b.item_id = a.item_id)
UNION ALL
SELECT 'added', i.id, i.name, NULL, NULL, b.text_verbatim
  FROM b JOIN item i ON i.id = b.item_id WHERE NOT EXISTS (SELECT 1 FROM a WHERE a.item_id = b.item_id)
UNION ALL
SELECT 'price', i.id, i.name, s.serve, pa.price_verbatim, pb.price_verbatim
  FROM a JOIN b ON b.item_id = a.item_id JOIN item i ON i.id = a.item_id
  JOIN (SELECT DISTINCT o.item_id, p.serve FROM price p JOIN observation o ON o.id = p.observation_id
         WHERE o.capture_id IN (:old, :new)) s ON s.item_id = a.item_id
  LEFT JOIN price pa ON pa.observation_id = a.id AND pa.serve = s.serve
  LEFT JOIN price pb ON pb.observation_id = b.id AND pb.serve = s.serve
 WHERE pa.amount_x100 IS NOT pb.amount_x100 OR pa.kind IS NOT pb.kind
    OR pa.currency IS NOT pb.currency OR pa.volume_ml IS NOT pb.volume_ml
UNION ALL
SELECT 'text', i.id, i.name, NULL, a.text_verbatim, b.text_verbatim
  FROM a JOIN b ON b.item_id = a.item_id JOIN item i ON i.id = a.item_id WHERE a.text_key <> b.text_key
"""

ORDER = {"added": 0, "removed": 1, "not_seen": 2, "price": 3, "text": 4}


def changes(con, old_capture: int, new_capture: int) -> list[dict]:
    rows = [dict(r) for r in con.execute(CHANGES_SQL, {"old": old_capture, "new": new_capture})]
    keys = {r["item_id"]: (r["a"], r["b"]) for r in con.execute(
        """SELECT a.item_id, a.text_key AS a, b.text_key AS b FROM observation a JOIN observation b ON b.item_id = a.item_id
           WHERE a.capture_id = ? AND b.capture_id = ?""", (old_capture, new_capture))}
    out = []
    for r in rows:
        if r["change"] == "text" and r["item_id"] in keys:
            a, b = keys[r["item_id"]]
            sim = difflib.SequenceMatcher(None, a, b).ratio()
            if sim >= TEXT_SAME:
                continue
            r["similarity"] = round(sim, 3)
        out.append(r)
    return sorted(out, key=lambda r: (ORDER.get(r["change"], 9), r["item"]))


def captures_in_order(con, menu_id: int) -> list:
    return con.execute("SELECT * FROM capture WHERE menu_id = ? ORDER BY sort_key, id", (menu_id,)).fetchall()


def menu_history(con, menu_id: int) -> list[dict]:
    """Consecutive-capture change lists for a menu, oldest first."""
    caps = captures_in_order(con, menu_id)
    out = []
    for prev, cur in zip(caps, caps[1:]):
        out.append({"from": dict(prev), "to": dict(cur), "changes": changes(con, prev["id"], cur["id"])})
    return out
