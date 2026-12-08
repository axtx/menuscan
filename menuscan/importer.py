"""`menuscan import`: pasted text, a URL, or structured JSON from another agent.

Text and web pages go through the normal pipeline (triage + extraction on the text rung, Sonnet text-only as
fallback). Structured JSON skips OCR, triage and extraction and enters at persist, so it gets the same item
identity, change tracking, normalization and KB resolution as photos. Accepted JSON (see skills/menuscan/IMPORT_FORMAT.md):

{"venue": {"name": "...", "city": "...", "currency": "USD"},
 "menus": [{"kind": "cocktail", "title": null, "observed_at": "2026-03-14", "document_date": null,
            "coverage": "full", "source_url": null,
            "menu_text": [{"kind": "intro", "text": "..."}, {"kind": "price_note", "text": "22 per cocktail", "price": "22", "applies_to": "all"}],
            "items": [{"name": "...", "section": null, "type": "cocktail", "prices": [{"text": "19", "label": null}],
                       "ingredients_text": "...", "description": null, "fields": {}, "notes": [], "extra": [], "markers": []}]}]}
"""
from __future__ import annotations

import hashlib
import html.parser
import ipaddress
import json
import os
import plistlib
import re
import socket
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import db, extract, manage, merge, pipeline, venue

MENU_KINDS = {"cocktail", "food", "wine", "coffee", "beer", "spirits", "tea", "dessert", "mixed", "other"}
ITEM_TYPES = {"cocktail", "food", "wine", "coffee", "beer", "spirit", "tea", "other"}


class _Text(html.parser.HTMLParser):
    BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "section", "article", "dt", "dd"}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "header"):
            self.skip += 1
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "header") and self.skip:
            self.skip -= 1
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(s: str) -> str:
    p = _Text()
    p.feed(s)
    lines = [re.sub(r"\s+", " ", l).strip() for l in "".join(p.out).splitlines()]
    return "\n".join(l for l in lines if l)


MENU_WORDS = re.compile(r"menu|carta|karte|drinks?|cocktail|wine|vino|food|brunch|lunch|dinner|dessert|beer|coffee|"
                        r"spirits|happy.?hour|tasting", re.I)
LINK_IMG = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif", ".avif")
FETCH_MAX = 40 << 20
UA = "menuscan/0.2 (menu reader)"


class _Links(html.parser.HTMLParser):
    """href/src of links, images and embeds, with the link text or alt text as the label."""

    def __init__(self):
        super().__init__()
        self.links: list[list[str]] = []
        self._a: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self._a = [a["href"], a.get("title") or a.get("aria-label") or ""]
            self.links.append(self._a)
        elif tag == "img":
            src = a.get("src") or a.get("data-src") or (a.get("srcset") or "").split(" ")[0]
            if src:
                self.links.append([src, a.get("alt") or ""])
        elif tag in ("iframe", "embed", "object") and (a.get("src") or a.get("data")):
            self.links.append([a.get("src") or a.get("data"), ""])

    def handle_data(self, data):
        if self._a is not None:
            self._a[1] += " " + data

    def handle_endtag(self, tag):
        if tag == "a":
            self._a = None


def menu_links(base: str, page: str, limit: int = 8) -> list[str]:
    """PDFs and images a page links to whose address or label says menu / drinks / wine ... (PDFs first)."""
    p = _Links()
    p.feed(page)
    rank: dict[str, int] = {}
    for href, label in p.links:
        u = urllib.parse.urldefrag(urllib.parse.urljoin(base, href.strip()))[0]
        parts = urllib.parse.urlsplit(u)
        if parts.scheme not in ("http", "https"):
            continue
        path = urllib.parse.unquote(parts.path).lower()
        if not MENU_WORDS.search(path + " " + label):
            continue
        r = 0 if path.endswith(".pdf") else 1 if path.endswith(LINK_IMG) else None
        if r is not None:
            rank[u] = min(r, rank.get(u, 9))
    return sorted(rank, key=lambda u: rank[u])[:limit]


def _check_public_url(url: str) -> None:
    """Validate http(s) scheme and refuse loopback/private/link-local targets (SSRF guard)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"only http(s) URLs are fetched: {url[:80]}")
    if os.environ.get("MENUSCAN_ALLOW_PRIVATE_URLS") == "1":
        return
    host = parts.hostname
    if not host:
        raise ValueError(f"missing host in URL: {url[:80]}")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"could not resolve host {host}: {e}") from None
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError(f"refusing to fetch non-public address ({host})")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> tuple[bytes, str]:
    """http(s) only (never file:// or private/loopback IPs, including redirects), at most 40 MB."""
    _check_public_url(url)
    opener = urllib.request.build_opener(_SafeRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with opener.open(req, timeout=30) as r:
        try:
            clen = int(r.headers.get("Content-Length") or 0)
        except ValueError:
            clen = 0
        if clen > FETCH_MAX:
            raise ValueError("larger than 40 MB")
        body = r.read(FETCH_MAX + 1)
        if len(body) > FETCH_MAX:
            raise ValueError("larger than 40 MB")
        return body, r.headers.get("Content-Type", "")


def save_download(body: bytes, ctype: str, url: str) -> Path:
    """Keep the URL's file name (dates in it still count), in a folder per content hash."""
    digest = hashlib.sha256(body).hexdigest()[:16]
    name = urllib.parse.unquote(Path(urllib.parse.urlsplit(url).path).name) or "page"
    stem = re.sub(r"[^\w.&()+ -]+", "_", Path(name).stem)[:90].strip(" .") or "download"
    if "pdf" in ctype or body[:5] == b"%PDF-":
        ext = ".pdf"
    elif ctype.startswith("image/"):
        raw_sub = ctype.split("/", 1)[1].split(";", 1)[0].strip().lower()
        raw_sub = raw_sub.replace("jpeg", "jpg").replace("svg+xml", "svg")
        clean_sub = re.sub(r"[^a-z0-9]+", "", raw_sub)[:10]
        ext = f".{clean_sub}" if clean_sub else ".bin"
    else:
        ext = Path(name).suffix.lower() if Path(name).suffix.lower() in LINK_IMG else ".bin"
    d = imports_dir() / "url" / digest
    d.mkdir(parents=True, exist_ok=True)
    f = d / (stem + ext)
    if not f.exists():
        f.write_bytes(body)
    return f


def imports_dir() -> Path:
    d = db.data_dir() / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def import_path(con, path: str, *, venue_name=None, date=None, url=None, web: bool = True, max_web=None, log=print) -> dict:
    cap = {"web": web, "max_web": max_web}
    if re.match(r"^https?://", path):
        return import_url(path, venue_name=venue_name, date=date, log=log, **cap)
    if path == "-":
        text = sys.stdin.read()
        f = imports_dir() / f"pasted-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        f.write_text(text)
        return _ingest_file(f, venue_name, date, url, log, cap)
    p = Path(path)
    if (urls := url_list(p)) is not None:
        runs = [import_url(u, venue_name=venue_name, date=date, log=log, **cap) for u in urls]
        return {"urls": urls, "runs": runs, "model_calls": sum(r.get("model_calls", 0) for r in runs)}
    if p.suffix.lower() == ".json":
        data = json.loads(p.read_text())
        if venue_name:
            data.setdefault("venue", {})["name"] = venue_name
        return import_structured(con, data, origin=p, log=log, **cap)
    return _ingest_file(p, venue_name, date, url, log, cap)


def _ingest_file(f: Path, venue_name, date, url, log, cap: dict) -> dict:
    return pipeline.ingest([str(f)], venue_name=venue_name, log=log, observed=date, source_url=url, **cap)


def import_url(url: str, *, venue_name=None, date=None, web: bool = True, max_web=None, follow: bool = True,
               max_links: int = 8, log=print) -> dict:
    """A PDF or image URL is read as that file. A web page is read as text, plus the menu PDFs / images it links
    to (`follow`, at most `max_links`), all in one run so they land in one visit."""
    body, ctype = fetch(url)
    files, linked, failed = [], {}, []
    if "pdf" in ctype or body[:5] == b"%PDF-" or ctype.startswith("image/"):
        files.append(save_download(body, ctype, url))
    else:
        raw = body.decode("utf-8", errors="replace")
        is_html = "html" in ctype or "<html" in raw[:2000].lower()
        text = html_to_text(raw) if is_html else raw
        if len(text.strip()) >= 40:
            d = imports_dir() / "url" / hashlib.sha256(body).hexdigest()[:16]
            d.mkdir(parents=True, exist_ok=True)
            parts = urllib.parse.urlsplit(url)
            stem = re.sub(r"[^\w.&()+ -]+", "_", Path(urllib.parse.unquote(parts.path)).stem or parts.hostname or "page")
            f = d / (stem[:90] + ".txt")
            f.write_text(text)
            files.append(f)
        for link in (menu_links(url, raw, max_links) if is_html and follow else []):
            try:
                b, ct = fetch(link)
                f = save_download(b, ct, link)
                if f.suffix in (".pdf", *LINK_IMG):
                    files.append(f)
                    linked[hashlib.sha256(b).hexdigest()] = link
            except Exception as e:  # noqa: BLE001 - one bad link must not stop the page
                failed.append({"url": link, "why": str(e)[:160]})
                log(f"  - could not fetch {link}: {e}")
    if not files:
        return {"error": "nothing readable at this URL (no menu text, and no linked menu PDF or image)", "url": url,
                "failed_links": failed}
    s = pipeline.ingest([str(f) for f in files], venue_name=venue_name, log=log,
                        observed=date or time.strftime("%Y-%m-%d"), source_url=url, observed_source="download",
                        web=web, max_web=max_web, one_visit=True)
    con = db.connect()
    for digest, link in linked.items():
        con.execute("UPDATE asset SET source_url = ? WHERE sha256 = ?", (link, digest))
    con.close()
    if linked:
        s["linked_files"] = list(linked.values())
    if failed:
        s["failed_links"] = failed
    return s


def url_list(p: Path) -> list[str] | None:
    """A .txt/.md file holding only links, or a macOS .webloc: the URLs to import."""
    if p.suffix.lower() == ".webloc":
        return [plistlib.loads(p.read_bytes())["URL"]]
    if p.suffix.lower() in (".txt", ".md") and p.stat().st_size < 200_000:
        lines = [l.strip() for l in p.read_text(errors="replace").splitlines() if l.strip()]
        if lines and all(re.fullmatch(r"<?https?://\S+>?", l) for l in lines):
            return [l.strip("<>") for l in lines]
    return None


NOTE_ALIASES = ("tasting_notes", "flavor_notes", "flavour_notes", "cupping_notes", "notes")


def _lines_for_menu(menu: dict) -> tuple[list[str], dict]:
    """Lay the structured menu out as text lines and build the extraction result that cites them."""
    lines: list[str] = []
    res = {"items": [], "sections": [], "menu_text": [], "ignored_lines": []}

    def add(t: str) -> int:
        lines.append(t)
        return len(lines)

    if menu.get("title"):
        res["menu_text"].append({"kind": "title", "lines": [add(menu["title"])]})
    for mt in menu.get("menu_text") or []:
        if mt.get("text"):
            res["menu_text"].append({"kind": mt.get("kind") or "note", "lines": [add(mt["text"])],
                                     "price": mt.get("price"), "applies_to": mt.get("applies_to")})
    cur = None
    for it in menu.get("items") or []:
        if not it.get("name"):
            continue
        sec = it.get("section")
        if sec and sec != cur:
            res["sections"].append({"name": sec, "line": add(sec)})
            cur = sec
        ls = [add(it["name"])]
        name_line = ls[0]
        prices = [p if isinstance(p, dict) else {"text": str(p), "label": None} for p in it.get("prices") or []]
        if prices:
            ls.append(add(" / ".join(((p.get("label") + " ") if p.get("label") else "") + p["text"] for p in prices)))
        for k in ("ingredients_text", "description"):
            if it.get(k):
                ls.append(add(it[k]))
        fields = {k: v for k, v in (it.get("fields") or {}).items() if v not in (None, "", [])}
        notes = [str(n) for n in it.get("notes") or [] if n]
        for k in NOTE_ALIASES:  # other agents often put tasting notes in a field
            if k in fields:
                v = fields.pop(k)
                notes += [x.strip() for x in (v if isinstance(v, list) else re.split(r"[,;|]", str(v))) if str(x).strip()]
        for k, v in fields.items():
            ls.append(add(", ".join(map(str, v)) if isinstance(v, list) else str(v)))
        if notes:
            ls.append(add(", ".join(notes)))
        for x in it.get("extra") or []:
            ls.append(add(((x.get("label") + ": ") if x.get("label") else "") + x["value"]))
        res["items"].append({"lines": ls, "name": it["name"], "name_line": name_line,
                             "type": it.get("type") if it.get("type") in ITEM_TYPES else "other",
                             "section": sec, "prices": prices, "ingredients_text": it.get("ingredients_text"),
                             "description": it.get("description"),
                             "fields": {k: (v if isinstance(v, list) else str(v)) for k, v in fields.items()},
                             "notes": notes, "extra": it.get("extra") or [],
                             "markers": it.get("markers") or [], "cut": False})
    return lines, res


def import_structured(con, data: dict, *, origin: Path | None = None, web: bool = True, max_web=None, log=print) -> dict:
    with db.write_lock():
        return _import_structured_locked(con, data, origin=origin, web=web, max_web=max_web, log=log)


def _import_structured_locked(con, data: dict, *, origin: Path | None = None, web: bool = True, max_web=None, log=print) -> dict:
    ven = data.get("venue") or {}
    run_id = pipeline.start_run(con, "import", str(origin) if origin else "json")
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False)
    visit = None
    captures = []
    ver = extract.version()
    for k, menu in enumerate(data.get("menus") or [], 1):
        kind = menu.get("kind") if menu.get("kind") in MENU_KINDS else "other"
        digest = hashlib.sha256((raw + f"#{k}").encode()).hexdigest()
        if db.val(con, "SELECT id FROM asset WHERE sha256 = ?", digest):
            log(f"  menu {k}: already imported")
            continue
        lines, res = _lines_for_menu(menu)
        store = imports_dir() / f"structured-{digest[:16]}.json"
        store.write_text(json.dumps({"venue": ven, "menu": menu}, ensure_ascii=False, indent=1))
        with db.tx(con):
            if visit is None:
                visit = db.insert(con, "visit", started_at=menu.get("observed_at"), source_dir=str(origin or "import"),
                                  label=None, triage={"menus": [], "venue": {"name": ven.get("name"),
                                                                             "evidence": "printed" if ven.get("name") else "none",
                                                                             "place": ven.get("city"),
                                                                             "currency": ven.get("currency")}})
            tri = json.loads(db.val(con, "SELECT triage FROM visit WHERE id = ?", visit))
            ref = f"m{len(tri['menus']) + 1}"
            tri["menus"].append({"menu_ref": ref, "kind": kind, "title": menu.get("title"),
                                 "coverage": menu.get("coverage") or "unknown", "edition_date": menu.get("document_date")})
            db.update(con, "visit", visit, triage=tri)
            aid = db.insert(con, "asset", visit_id=visit, kind="structured", path=db.rel(store),
                            orig_path=str(origin) if origin else None, orig_name=(origin.name if origin else "import.json"),
                            sha256=digest, source_url=menu.get("source_url"), taken_at=menu.get("observed_at"),
                            taken_at_source="user" if menu.get("observed_at") else None,
                            document_date=menu.get("document_date"), document_date_source="user" if menu.get("document_date") else None,
                            role="menu")
            types = [i["type"] for i in res["items"]] or ["other"]
            pid = db.insert(con, "page", asset_id=aid, page_no=1, text_source="structured", engine="import", role="menu",
                            triage={"menu_ref": ref, "role": "menu", "item_type": max(set(types), key=types.count)})
            for n, t in enumerate(lines, 1):
                db.insert(con, "line", page_id=pid, line_no=n, text=t, conf=1.0)
            con.execute("INSERT OR REPLACE INTO page_extract(page_id, menu_ref, item_type, rung, model, ok, problems, result, version) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (pid, ref, types[0], "import", None, 1, "[]",
                                                       json.dumps(res, ensure_ascii=False), ver))
    if visit is None:
        return {"run_id": run_id, "imported": 0}
    with db.tx(con):
        venue.assign(con, [visit], flag=ven.get("name"), log=log, lookup=False)
    tri = json.loads(db.val(con, "SELECT triage FROM visit WHERE id = ?", visit))
    taken: set[int] = set()
    for m in tri["menus"]:
        if db.val(con, "SELECT id FROM capture WHERE visit_id = ? AND ref = ?", visit, m["menu_ref"]):
            continue
        with db.tx(con):
            cap = merge.persist_capture(con, visit, m["menu_ref"], taken_menus=taken, log=log)
        if cap:
            captures.append(cap)
    with db.tx(con):
        manage.cleanup(con)
    summary = pipeline.post_persist(con, captures, run_id=run_id, web=web, max_web=max_web, log=log)
    summary["capture_ids"] = captures
    pipeline.finish_run(con, run_id, "ok", summary)
    return summary
