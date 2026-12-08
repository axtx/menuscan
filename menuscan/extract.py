"""Per-page item extraction with a deterministic validator and a mechanical escalation ladder:

    text  : Haiku/low, numbered OCR lines + positions only
    image : Haiku/low, + the page image (may propose OCR line fixes)
    sonnet: Sonnet/low, + image + the problems the earlier rungs left
    -> needs_review if still failing (best attempt kept)
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import unicodedata

from . import db, llm, ocr
from .seed import registry

LADDER = [("text", "haiku", "low", False), ("image", "haiku", "low", True), ("sonnet", "sonnet", "medium", True)]
QUOTES = str.maketrans({"‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "‹": "'", "›": "'", "`": "'", "´": "'",
                        "“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "–": "-", "—": "-", "−": "-", "‐": "-",
                        "­": "", " ": " ", " ": " "})
ITEM_STRINGS = ("name", "ingredients_text", "description")
VALIDATOR_REV = "9"


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode())
    return h.hexdigest()[:12]


def prompt_version() -> str:
    return _hash(llm.load_prompt("extract"), json.dumps(llm.load_schema("extract"), sort_keys=True))


def version() -> str:
    """Stored on page_extract. Another prompt/schema -> the stored result is treated as missing (re-extract);
    only another validator revision -> the stored result is re-validated first and kept if it passes."""
    return f"{prompt_version()}.v{VALIDATOR_REV}"


def same_prompt(stored: str | None) -> bool:
    if not stored:
        return False
    if stored.startswith(prompt_version() + "."):
        return True
    legacy = (llm.load_prompt("extract"), json.dumps(llm.load_schema("extract"), sort_keys=True))
    return stored in {_hash(*legacy, rev) for rev in ("1", "2", "3", "4")}  # before the prompt.vREV format


def fold(s: str | None) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(QUOTES).casefold()
    return re.sub(r"\s+", " ", s).strip()


def contains(hay: str, needle: str) -> bool:
    if not needle or not needle.strip():
        return True
    h, n = fold(hay), fold(needle)
    if n in h:
        return True
    squash = lambda x: re.sub(r"[\s\-]", "", x)
    return squash(n) in squash(h)


PRICEISH = re.compile(r"^[\$€£¥฿]?\d+([.,/]\d+)*[kK]?$|^(mp|sgd|usd|thb|idr|hkd|rm|rp)$", re.I)
PAGE_NO_LINE = re.compile(r"^(?:page|pg\.?|p\.?)?\s*[-–—·•|]?\s*(\d{1,4})\s*[-–—·•|]?$", re.I)
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
DATE_BIT = re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:,?\s+\d{{4}})?(?![\w])"
                      rf"|\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?(?![\w])"
                      rf"|\b{_MONTH}\s+\d{{4}}(?![\w])", re.I)
YEAR = re.compile(r"\b(?:18|19|20)\d{2}\b")
CURRENCY = re.compile(r"[$€£¥₩฿]|\b(?:USD|SGD|THB|IDR|HKD|Rp|RM|Tk)\b")


def unattached_price_text(t: str) -> bool:
    """A line with words and a trailing price that should belong to an item. Dates ("1 Jun 2031 - 31 Aug 2031",
    "until 31 March"), page-number lines ("Page 12") and short lines ending in a year ("Est. 1923") end in a
    number too, but are not prices. A longer line keeps its year as a possible price (yen without the sign)."""
    if PAGE_NO_LINE.match(t.strip()):
        return False
    t = DATE_BIT.sub(" ", t)
    if not CURRENCY.search(t) and ocr.letters(t) < 8:
        t = YEAR.sub(" ", t)
    return ocr.letters(t) >= 3 and bool(ocr.PRICE_RE.search(t))


def page_number_lines(lines: list[dict], printed_page_no) -> set[int]:
    """Lines that hold only the page's printed page number (from triage): "55", "- 55 -", "p. 55"."""
    want = re.sub(r"\D", "", str(printed_page_no or "")).lstrip("0")
    if not want:
        return set()
    out = set()
    for l in lines:
        m = PAGE_NO_LINE.match((l.get("fix") or l["text"]).strip())
        if m and m.group(1).lstrip("0") == want:
            out.add(l["line_no"])
    return out


def in_margin(line: dict) -> bool:
    """In the top 8% or bottom 10% of the page, where page numbers sit. False without a box."""
    y, h = line.get("y"), line.get("h")
    return y is not None and h is not None and (y < 0.08 or y + h > 0.90)


def hidden_page_numbers(lines: list[dict], printed_page_no) -> set[int]:
    """Page-number lines left out of the extraction task: they hold only the printed page number and every such
    line sits in the top or bottom margin. If the same number also stands alone mid-page, triage may have taken a
    price for the page number (seen: 19, 21, 23, 25 on a booklet), so nothing is hidden and the validator decides."""
    by_no = {l["line_no"]: l for l in lines}
    found = page_number_lines(lines, printed_page_no)
    return found if found and all(in_margin(by_no[n]) for n in found) else set()


def apart(line: dict, others: list[dict], line_h: float | None) -> bool:
    """True if `line` sits well away from all of `others` (more than 1.5 line heights above or below every one).
    Without boxes there is no way to tell, so it counts as apart."""
    if line.get("y") is None or line.get("h") is None or not line_h or not others:
        return True
    if any(o.get("y") is None or o.get("h") is None for o in others):
        return True
    gap = min(max(o["y"] - (line["y"] + line["h"]), line["y"] - (o["y"] + o["h"])) for o in others)
    return gap > 1.5 * line_h


def _strip_tail_price(t: str) -> str:
    w = t.split()
    while w and PRICEISH.match(w[-1].strip("*†")):
        w.pop()
    return " ".join(w)


LEADER = re.compile(r"\s*(?:[.…·•_]\s?){2,}\s*(?:(?:HK\$|S\$|A\$|NT\$|NZ\$|C\$|Rp|RM|[$€£¥₩฿])?\s*\d+(?:[.,]\d+)?[kK]?(?![\w]))?\s*")


def strip_leaders(t: str) -> str:
    """Dot leaders and the price after them: "Pizza Bianca With Fennel Sausage ..... 21" -> "Pizza Bianca With Fennel Sausage"."""
    return LEADER.sub(" ", t).strip()


def contains_lines(texts: list[str], needle: str) -> bool:
    """needle is a span of the lines in order, allowing (a) a trailing price on a line inside the span
    ("Aberlour A'Bunadh 16/30" + "Cask Strength"), (b) up to two whole lines skipped inside the span
    (an ingredient list that wraps around the name line in a two-column photo) and (c) dot leaders with
    their price inside the span ("Pizza Bianca With Fennel Sausage ..... 21" + "And Stracciatella")."""
    from itertools import combinations
    if contains(" ".join(texts), needle):
        return True
    stripped = [strip_leaders(_strip_tail_price(t)) for t in texts]
    n = len(stripped)
    for k in range(0, min(2, max(0, n - 1)) + 1):
        for drop in combinations(range(n), k):
            if contains(" ".join(t for i, t in enumerate(stripped) if i not in drop), needle):
                return True
    return False


def _sub_word(line: str, old: str, new: str) -> str:
    return re.sub(r"(?<!\S)" + re.escape(old) + r"(?!\S)", lambda _m: new, line, count=1)


def _split_word(w: str) -> tuple[str, str, str]:
    m = re.match(r"^(\W*)(.*?)(\W*)$", w)
    return m.group(1), m.group(2), m.group(3)


def near_fix(words: list[tuple[str, int]], needle: str) -> list[tuple[int, str, str]] | None:
    """OCR-style near match: `needle` equals a window of the cited words except for a few words that each look
    like a misread of the printed word ("calvadcs" -> "calvados", "Iime" -> "lime"). Returns the word
    substitutions [(line_no, ocr_word, read_word)] (empty = exact), or None if it is not such a match."""
    nw = needle.split()
    if not nw or len(nw) > len(words):
        return None
    allowed = max(1, len(nw) // 4)
    best = None
    for i in range(len(words) - len(nw) + 1):
        subs = []
        for (w, ln), t in zip(words[i:i + len(nw)], nw):
            (pw, cw, sw), (_, ct, _) = _split_word(w), _split_word(t)
            if fold(cw) == fold(ct):
                continue
            if difflib.SequenceMatcher(None, fold(cw), fold(ct)).ratio() < 0.6 or len(subs) >= allowed:
                subs = None
                break
            subs.append((ln, w, pw + ct + sw))
        if subs is not None and (best is None or len(subs) < len(best)):
            best = subs
            if not subs:
                break
    return best


def start_rung_for(con, page_id: int) -> str:
    """Photo pages whose OCR is weak or likely has joined multi-column lines start on the image rung: the text
    rung happily copies OCR misreads ("Iime", "Ium") and still validates. Measured in Phase 0: Vision line
    confidence is quantized (0.3 / 0.5 / 1.0); clean photos average >= 0.85, chalkboards and dim shots 0.63-0.69."""
    page = db.one(con, "SELECT text_source, image_path, role FROM page WHERE id = ?", page_id)
    if not page or page["text_source"] != "vision_ocr" or not page["image_path"]:
        return "text"
    if page["role"] in ("section_title", "cover"):
        return "image"  # display type: OCR reads "Elegant" as "Flegant" at full confidence
    r = db.one(con, "SELECT avg(conf) AS c, avg(conf < 0.5) AS low, count(*) AS n FROM line WHERE page_id = ?", page_id)
    if r["n"] and (r["c"] < 0.8 or r["low"] > 0.25):
        return "image"
    # Wide OCR boxes carrying multiple price-like tokens usually mean Vision joined two columns into one line.
    wide = db.rows(con, "SELECT text FROM line WHERE page_id = ? AND w > 0.72", page_id)
    joined = sum(1 for row in wide if len(re.findall(r"(?:^|\s)[$€£¥฿]?\d{1,4}(?:[.,]\d{1,2})?(?=\s|$)", row["text"])) >= 2)
    if joined >= 2:
        return "image"
    return "text"


def page_lines(con, page_id: int) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM line WHERE page_id = ? ORDER BY line_no", (page_id,))]


def allowed_fields_text(con, item_type: str) -> str:
    sp = registry.specs(con, item_type)
    parts = []
    for k, s in sp.items():
        if s["filled_by"] != "extract":
            continue
        t = s["json_type"]
        tag = " [array]" if t == "array" else (" [number]" if t in ("integer", "real") else (" [printed words]" if t == "boolean" else ""))
        parts.append(f"{k}{tag}")
    return ", ".join(parts) or "(none: use extra for anything special)"


# Per-type guidance added to the task (not the system prompt, so other types' cached answers stay valid).
TYPE_HINTS = {
    "wine": ("Wine names usually join grape, cuvée, producer, appellation and country in one line, e.g. "
             "\"Sancerre Domaine Arnaud, France\" or \"Sauvignon Blanc Valle Alto Reserva, Chile\". Keep the "
             "full printed line as `name`, and also copy each part into its field: appellation \"Sancerre\", "
             "producer \"Domaine Arnaud\", country \"France\"; grapes [\"Sauvignon Blanc\"], wine "
             "\"Valle Alto Reserva\"; vintage when a year is printed. Glass and bottle prices are separate prices "
             "with their printed labels."),
    "food": ("Food dish names often wrap onto a second line before the price or description (e.g. \"Roast Chicken "
             "Cacciatore\" / \"With Olives & Rosemary\"). Keep the full dish name in `name` when the continuation "
             "is part of the title; put separate ingredient lists in `ingredients_text` and prose in `description`."),
    "coffee": ("For coffee, extract printed origin_country, region, farm, producer, variety [array], process, "
               "altitude_masl, roast and roaster into `fields`, and tasting/flavor notes into `notes`."),
    "spirit": ("For spirits poured neat or by the bottle, keep age statements and expression names in `name` "
               "(e.g. \"Yamazaki 12 Year\"). Multiple pour prices (e.g. \"1oz / 2oz\" or \"18/34\") are separate "
               "entries in `prices` with their printed labels if shown."),
}


def build_task(con, ctx: dict, lines: list[dict], *, image: str | None, problems: list[str] | None) -> str:
    t = []
    t.append(f"Venue: {ctx.get('venue') or 'unknown'}. Menu: {ctx.get('menu_kind', 'unknown')}"
             + (f" titled {ctx['title']!r}" if ctx.get("title") else "") + ".")
    t.append(f"This is page {ctx.get('page_index', 1)} of {ctx.get('page_count', 1)} of this menu (file: {ctx.get('file')}).")
    it = ctx.get("item_type", "other")
    t.append(f"Main item type on this page: {it}. Allowed fields for {it}: {allowed_fields_text(con, it)}.")
    if it in TYPE_HINTS:
        t.append(TYPE_HINTS[it])
    if it != "cocktail" and ctx.get("menu_kind") in ("cocktail", "mixed"):
        t.append(f"Allowed fields for cocktail: {allowed_fields_text(con, 'cocktail')}.")
    t.append(f"Section heading carried over from the previous page: {ctx['carried_section']!r}." if ctx.get("carried_section")
             else "No section heading is carried over from a previous page.")
    if ctx.get("price_note"):
        t.append(f"A menu-wide price note is already known: {ctx['price_note']!r}.")
    if image:
        t.append(f"First read the page image at {image} and use it to resolve layout and misread text.")
    if problems:
        t.append("A previous attempt on this page had these problems. Fix them in your answer:")
        t += [f"- {p}" for p in problems[:25]]
    t.append("")
    t.append("Lines:")
    # the page number in the margin is left out, so it can never become a price; the validator counts it as read
    hidden = hidden_page_numbers(lines, ctx.get("printed_page_no"))
    t.append(ocr.render_for_model([l for l in lines if l["line_no"] not in hidden], use_fix=False))
    return "\n".join(t)


def name_span(line: str, name: str | None) -> tuple[int, int] | None:
    """Where an item's name (or its first words, when the name wraps to the next line) sits in a line."""
    hay, words = fold(line), fold(name).split()
    for k in range(len(words), 0, -1):
        part = " ".join(words[:k])
        if len(part) < min(8, len(fold(name))):
            break
        at = hay.find(part)
        if at >= 0:
            return at, at + len(part)
    return None


def shares_line(line: str, name_a: str | None, name_b: str | None) -> bool:
    """Two items may cite one line when OCR joined two columns into it ("Garlic Bread & Herb Oil .... 14
    Mussels With Fennel Broth ... 22"): both names must be in the line, in separate places."""
    a, b = name_span(line, name_a), name_span(line, name_b)
    return bool(a and b and (a[1] <= b[0] or b[1] <= a[0]))


def validate(res: dict, lines: list[dict], ctx: dict, *, allow_fixes: bool) -> list[str]:
    """Deterministic checks. Returns problems (empty = accepted).
    allow_fixes: the model saw the image of an OCR'd page, so it may correct misreads (explicit line_fixes on any
    line; implicit single-word corrections only on lines Vision was unsure of, conf < 1.0)."""
    probs: list[str] = []
    by_no = {l["line_no"]: l for l in lines}
    fixes = {}
    for f in res.get("line_fixes") or []:
        if f.get("line") in by_no:
            if not allow_fixes:
                probs.append(f"line_fixes are only allowed when the image is provided (L{f['line']})")
                continue
            old, new = by_no[f["line"]]["text"], f.get("text") or ""
            if difflib.SequenceMatcher(None, fold(old), fold(new)).ratio() < 0.5:
                probs.append(f"L{f['line']}: fix rewrites the line instead of correcting OCR")
                continue
            fixes[f["line"]] = new
    text_of = lambda n: fixes.get(n, by_no[n]["text"]) if n in by_no else ""

    implicit: list[tuple[int, str, str]] = []

    def check(label, what, v, ls) -> bool:
        """True if v is a span of lines ls (after fixes). With the image, accept OCR-style word corrections
        and record them as implicit line fixes."""
        if contains_lines([text_of(n) for n in sorted(ls)], v):
            return True
        if allow_fixes:
            words = [(w, n) for n in sorted(ls) for w in text_of(n).split()]
            subs = near_fix(words, v)
            if subs and all((by_no[ln].get("conf") or 0) < 1.0 for ln, _, _ in subs):
                for ln, old, new in subs:
                    fixes[ln] = _sub_word(text_of(ln), old, new)
                    implicit.append((ln, old, new))
                return True
        probs.append(f"{label}: {what} {v[:60]!r} is not copied exactly from its lines")
        return False

    used: dict[int, int] = {}
    items = res.get("items") or []
    note_prices = {fold(m.get("price")) for m in res.get("menu_text") or [] if m.get("kind") == "price_note" and m.get("price")}
    if ctx.get("price_note"):
        note_prices.add(fold(ctx["price_note"]))
    price_note = bool(note_prices)
    page_no_lines = page_number_lines(lines, ctx.get("printed_page_no"))
    heights = sorted(l["h"] for l in lines if l.get("h"))
    line_h = heights[len(heights) // 2] if heights else None
    for i, it in enumerate(items):
        label = f"item {i + 1} {it.get('name', '')!r}"
        ls = it.get("lines") or []
        bad = [n for n in ls if n not in by_no]
        if bad:
            probs.append(f"{label}: cites lines that do not exist: {bad}")
        ls = [n for n in ls if n in by_no]
        if not ls:
            probs.append(f"{label}: no lines cited")
            continue
        # a booklet's page number in the margin is not the nearest drink's price ("55" on page 55); a bare price
        # printed on its own line right next to the item is kept
        for n in ls:
            if n in page_no_lines and apart(by_no[n], [by_no[k] for k in ls if k not in page_no_lines], line_h):
                probs.append(f"{label}: L{n} {text_of(n)!r} is the page's printed page number, not part of the item "
                             f"or its price; leave it out of the item and list it in ignored_lines")
        for n in ls:
            if n in used and used[n] != i and not shares_line(text_of(n), items[used[n]].get("name"), it.get("name")):
                probs.append(f"{label}: L{n} is also used by item {used[n] + 1}")
            used[n] = i
        if not (it.get("name") or "").strip():
            probs.append(f"{label}: empty name")
        for k in ITEM_STRINGS:
            v = it.get(k)
            if v:
                check(label, k, v, ls)
        joined = " ".join(text_of(n) for n in sorted(ls))
        if it.get("name_line") not in ls:
            probs.append(f"{label}: name_line L{it.get('name_line')} is not among its lines")
        for p in it.get("prices") or []:
            if not contains(joined, p.get("text", "")) and fold(p.get("text")) not in note_prices:
                probs.append(f"{label}: price {p.get('text')!r} not found in its lines")
        for k, v in (it.get("fields") or {}).items():
            for s in (v if isinstance(v, list) else [v]):
                if isinstance(s, str) and s and k not in ("non_alcoholic",):
                    check(label, f"field {k}=", s, ls)
        for s in (it.get("notes") or []):
            if s:
                check(label, "note", s, ls)
        for x in (it.get("extra") or []):
            if x.get("value"):
                check(label, "extra value", x["value"], ls)
        if not it.get("prices") and not price_note:
            inside = fold(" ".join(it.get(k) or "" for k in ("name", "ingredients_text", "description")))
            # a number that belongs to a printed ingredient ("PISCO 100", "PATRÓN 100") is not a price
            tail = [n for n in ls if ocr.PRICE_RE.search(text_of(n)) and fold(text_of(n)) not in inside]
            if tail:
                probs.append(f"{label}: L{tail[0]} ends in what looks like a price but the item has no prices")
            # a dot leader leads to a price; none read means OCR probably garbled it ("Tortelli..... or Swcet")
            led = [n for n in ls if re.search(r"(?:[.…·]\s?){4,}", text_of(n))]
            if led and not tail:
                probs.append(f"{label}: L{led[0]} has a dot leader but no price was read; check the image for "
                             f"the price and fix the line if OCR misread it")
    for s in res.get("sections") or []:
        if s.get("line") not in by_no or not contains_lines(
                [text_of(n) for n in (s["line"], s["line"] + 1) if n in by_no], s.get("name", "")):
            probs.append(f"section {s.get('name')!r} not found on L{s.get('line')}")
    accounted = set(used)
    accounted |= {s.get("line") for s in res.get("sections") or []}
    hidden = hidden_page_numbers(lines, ctx.get("printed_page_no"))
    accounted |= hidden  # left out of the task as the page number
    for m in res.get("menu_text") or []:
        accounted |= set(m.get("lines") or [])
        if m.get("kind") == "price_note" and m.get("price"):
            ls = [n for n in m.get("lines") or [] if n in by_no]
            joined = " ".join(text_of(n) for n in ls)
            first = (m.get("lines") or ["?"])[0]
            # a bare price can head a section ("Hot Infusions" then "4.5") or the whole menu ("£31"); only a plain
            # integer for the whole menu that sits in the margin (or has no box) looks like a page number
            menu_wide = str(m.get("applies_to") or "all").strip().lower() == "all"
            if not contains(joined, m["price"]):
                probs.append(f"price_note price {m['price']!r} not found on its lines")
            elif set(ls) & hidden or (menu_wide and set(ls) & page_no_lines):
                probs.append(f"price_note on L{first} is the page's printed page number, not a price note")
            elif (menu_wide and re.fullmatch(r"\d{1,3}", joined.strip())
                  and all(by_no[n].get("y") is None or in_margin(by_no[n]) for n in ls)):
                probs.append(f"price_note on L{first} is a bare number for the whole menu in the page margin "
                             f"(page number?), not a price note")
    ignored = set(res.get("ignored_lines") or [])
    accounted |= ignored
    content = [l for l in lines if ocr.letters(l["text"]) >= 2 or any(ch.isdigit() for ch in l["text"])]
    missing = [l["line_no"] for l in content if l["line_no"] not in accounted]
    if len(missing) > max(1, int(0.1 * len(content))):
        probs.append(f"lines not accounted for: {', '.join('L%d' % n for n in missing[:20])}")
    for n in sorted(ignored | set(missing)):
        if n in by_no and n not in used and unattached_price_text(text_of(n)):
            probs.append(f"L{n} {text_of(n)[:40]!r} looks like part of an item (text + price) but is not in one")
    if not items and ctx.get("role") == "menu" and len(content) >= 6:
        probs.append("no items extracted from a page that looks like a menu")
    res["_fixes"] = fixes
    res["_implicit_fixes"] = implicit
    return probs


def extract_page(con, page_id: int, ctx: dict, *, run_id=None, dry_run: bool = False, force: bool = False,
                 start_rung: str | None = None, max_rung: str | None = None, log=print) -> dict:
    """Run the ladder for one page; store the best attempt in page_extract and return it."""
    ver = version()
    lines = page_lines(con, page_id)
    page = db.one(con, "SELECT * FROM page WHERE id = ?", page_id)
    ocr_page = page["text_source"] == "vision_ocr"
    if not force:
        r = db.one(con, "SELECT * FROM page_extract WHERE page_id = ?", page_id)
        if r and r["result"] and r["version"] == ver:
            return json.loads(r["result"])
        if r and r["result"] and same_prompt(r["version"]):
            # only the validator changed: re-check the stored answer; keep it unless it now fails
            res = json.loads(r["result"])
            with_image = next((x[3] for x in LADDER if x[0] == r["rung"]), False)
            probs = validate(res, lines, ctx, allow_fixes=with_image and ocr_page)
            if not probs or (r["rung"] == "import" and not json.loads(r["problems"] or "[]")):
                with db.tx(con):
                    con.execute("UPDATE page_extract SET version = ?, ok = 1, problems = '[]', result = ? WHERE page_id = ?",
                                (ver, json.dumps(res, ensure_ascii=False), page_id))
                return res
    image = str(db.abspath(page["image_path"])) if page["image_path"] else None
    # no image (pasted text, URL text): Haiku on the text, then Sonnet on the text
    rungs = LADDER if image else [LADDER[0], ("sonnet", "sonnet", "medium", False)]
    names = [r[0] for r in rungs]
    if start_rung is None:
        start_rung = start_rung_for(con, page_id)
    if start_rung in names:
        rungs = rungs[names.index(start_rung):]
    if max_rung in names:
        rungs = rungs[:[r[0] for r in rungs].index(max_rung) + 1]
    best = None
    problems: list[str] | None = None
    schema = llm.load_schema("extract")
    system = llm.load_prompt("extract")
    for rung, model, effort, with_image in rungs:
        task = build_task(con, ctx, lines, image=image if with_image else None, problems=problems)
        cache_task = build_task(con, ctx, lines, image="<page_image>" if with_image else None, problems=problems)
        try:
            res = llm.call("extract", task, system=system, schema=schema, model=model, effort=effort,
                           tools=("Read",) if with_image else (), images=(image,) if with_image else (),
                           con=con, run_id=run_id, subject=f"page {page_id}", rung=rung, dry_run=dry_run,
                           cache_task=cache_task)
        except llm.RateLimited:
            raise
        except llm.DryRun as e:
            # stop at the first call that would cost, and store nothing: a half-finished ladder saved under the
            # current version would make the next real run take the page as done
            log(f"    page {page_id} {rung}: {e}")
            return best["result"] if best else {}
        except llm.LLMError as e:
            log(f"    page {page_id} {rung}: {e}")
            problems = (problems or []) + [f"previous attempt failed: {str(e)[:120]}"]
            continue
        probs = validate(res, lines, ctx, allow_fixes=with_image and ocr_page)
        attempt = {"rung": rung, "model": model, "result": res, "problems": probs}
        if best is None or len(probs) <= len(best["problems"]):
            best = attempt
        if not probs:
            break
        problems = probs
    if best is None:
        best = {"rung": rungs[-1][0] if rungs else None, "model": None, "result": None, "problems": ["all rungs failed"]}
    ok = 0 if best["problems"] else 1
    with db.tx(con):
        con.execute(
            "INSERT OR REPLACE INTO page_extract(page_id, menu_ref, item_type, rung, model, ok, problems, result, version) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (page_id, ctx.get("menu_ref"), ctx.get("item_type"), best["rung"], best["model"], ok,
             json.dumps(best["problems"], ensure_ascii=False),
             json.dumps(best["result"], ensure_ascii=False) if best["result"] is not None else None, ver))
    return best["result"] or {}
