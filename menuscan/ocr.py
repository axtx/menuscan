"""Turn raw OCR / text-layer lines into numbered lines in reading order.

Reading order uses a recursive XY-cut: split the page at the widest clean whitespace gap
(between columns, or between rows of a grid), so each column / menu cell stays contiguous
and lines from side-by-side columns are never interleaved.
"""
from __future__ import annotations

import re
import statistics

PRICE_RE = re.compile(r"(?:^|[\s/|])(?:[$€£¥₩฿]|USD|SGD|THB|IDR|Rp)?\s?\d{1,4}(?:[.,]\d{1,3})?(?:\s?(?:k|K|THB|\+\+))?\s*$")


def letters(s: str) -> int:
    return sum(ch.isalpha() for ch in s)


def _gaps(items, axis: str, min_gap: float):
    """Whitespace gaps along an axis that no item straddles. Returns [(gap_size, cut_pos)]."""
    if axis == "x":
        spans = sorted((it["x"], it["x"] + it["w"]) for it in items)
    else:
        spans = sorted((it["y"], it["y"] + it["h"]) for it in items)
    gaps = []
    cur_end = spans[0][1]
    for a, b in spans[1:]:
        if a - cur_end >= min_gap:
            gaps.append((a - cur_end, (a + cur_end) / 2))
        cur_end = max(cur_end, b)
    return gaps


def _is_price_column(left: list[dict], right: list[dict], med_h: float) -> bool:
    """True when `right` is a narrow column of right-aligned prices for `left` rather than a second text column.
    Splitting it with an X-cut would separate every item name from its price."""
    if not left or not right:
        return False
    price_like = sum(1 for r in right if PRICE_RE.search(r["text"]) and letters(r["text"]) <= 4)
    if price_like < max(1, int(0.6 * len(right))):
        return False
    ly = [l["y"] + l["h"] / 2 for l in left]
    aligned = sum(1 for r in right if any(abs((r["y"] + r["h"] / 2) - y) <= max(0.012, med_h * 0.85) for y in ly))
    return aligned >= max(1, int(0.5 * len(right)))


def xycut(items, depth: int = 0, block: list | None = None):
    """Return items in reading order, each tagged with a block id."""
    block = block if block is not None else [0]
    if len(items) <= 1 or depth > 40:
        for it in sorted(items, key=lambda i: (i["y"], i["x"])):
            it["block"] = block[0]
        block[0] += 1
        return sorted(items, key=lambda i: (i["y"], i["x"]))
    hs = [it["h"] for it in items if it["h"] > 0] or [0.01]
    med_h = statistics.median(hs)
    xg = _gaps(items, "x", max(0.015, med_h * 0.8))
    yg = _gaps(items, "y", max(0.004, med_h * 0.45))
    best_x = max(xg, default=None)
    best_y = max(yg, default=None)
    # Prefer a column split when it is clearly wide; otherwise split rows.
    use_x = best_x is not None and (best_y is None or best_x[0] >= best_y[0] * 1.2 or best_x[0] > 0.04)
    if use_x:
        cut = best_x[1]
        left = [i for i in items if i["x"] + i["w"] / 2 < cut]
        right = [i for i in items if i["x"] + i["w"] / 2 >= cut]
        if left and right and not _is_price_column(left, right, med_h):
            return xycut(left, depth + 1, block) + xycut(right, depth + 1, block)
    if best_y is not None:
        cut = best_y[1]
        top = [i for i in items if i["y"] + i["h"] / 2 < cut]
        bottom = [i for i in items if i["y"] + i["h"] / 2 >= cut]
        if top and bottom:
            # Rows: split further only at the widest gap; recursion handles the rest.
            return xycut(top, depth + 1, block) + xycut(bottom, depth + 1, block)
    out = sorted(items, key=lambda i: (round(i["y"] / max(med_h, 1e-3)), i["x"]))
    for it in out:
        it["block"] = block[0]
    block[0] += 1
    return out


def order_lines(raw_lines: list[dict]) -> list[dict]:
    """Clean, order and number lines. Input dicts have text, conf, x, y, w, h (boxes may be None)."""
    lines = []
    for ln in raw_lines:
        t = (ln.get("text") or "").replace(" ", " ").strip()
        if not t:
            continue
        lines.append({**ln, "text": t})
    boxed = [l for l in lines if l.get("x") is not None]
    if len(boxed) == len(lines) and lines:
        for l in lines:
            l["x"] = max(0.0, l["x"])
            l["y"] = max(0.0, l["y"])
        ordered = xycut(lines)
    else:
        ordered = lines
        for i, l in enumerate(ordered):
            l["block"] = 0
    for i, l in enumerate(ordered, 1):
        l["line_no"] = i
    return ordered


def text_lines(text: str) -> list[dict]:
    """Pasted text -> lines without boxes."""
    return order_lines([{"text": t, "conf": 1.0, "x": None, "y": None, "w": None, "h": None}
                        for t in text.splitlines() if t.strip()])


def stats(lines: list[dict]) -> dict:
    n_letters = sum(letters(l["text"]) for l in lines)
    confs = [l.get("conf") or 0 for l in lines]
    return {"lines": len(lines), "letters": n_letters,
            "mean_conf": round(sum(confs) / len(confs), 3) if confs else 0,
            "low_conf_lines": sum(1 for c in confs if c < 0.6),
            "price_lines": sum(1 for l in lines if PRICE_RE.search(l["text"]))}


def render_for_model(lines: list[dict], *, with_pos: bool = True, use_fix: bool = False) -> str:
    """Compact numbered listing given to the extraction model.
    use_fix=False (default) keeps the immutable OCR text so cache keys stay stable across re-runs."""
    out = []
    prev_block = None
    for l in lines:
        if l.get("block") != prev_block and prev_block is not None:
            out.append("")
        prev_block = l.get("block")
        t = (l.get("fix") or l["text"]) if use_fix else l["text"]
        if with_pos and l.get("x") is not None:
            flag = " ?" if (l.get("conf") or 1) < 0.6 else ""
            out.append(f"L{l['line_no']} [x{round(l['x'] * 100)} y{round(l['y'] * 100)} h{round(l['h'] * 1000)}{flag}] {t}")
        else:
            out.append(f"L{l['line_no']} {t}")
    return "\n".join(out)
