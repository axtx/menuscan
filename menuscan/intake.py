"""Intake: hash, archive, convert, read metadata and dates, split PDFs, OCR every page. Free (no model calls)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import db, ocr, vision

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff", ".gif", ".bmp", ".avif"}
TEXT_EXT = {".txt", ".md", ".csv", ".tsv"}
DOC_EXT = {".docx", ".doc", ".rtf", ".rtfd", ".odt", ".html", ".htm", ".webarchive", ".wordml"}  # macOS textutil -> text
ARCHIVE_EXT = {".zip"}
EXPORT_FIRST = {".pages", ".numbers", ".key", ".xlsx", ".xls", ".pptx", ".ppt", ".psd", ".ai", ".sketch"}
MAGIC = [(b"%PDF-", ".pdf"), (b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif")]
ZIP_MAX_FILES, ZIP_MAX_BYTES = 2000, 1 << 30
SKIP = {".ds_store"}
ORIGIN: dict[Path, Path] = {}  # converted / sniffed copy -> the file the user gave (its name and folder are recorded)
DISPLAY_MAX = 2400          # long side of the derived JPEG used for display and the model's image rung

# Filename timestamps. Whitespace is normalised first (macOS puts U+202F before AM/PM).
FN_PATTERNS = [
    (re.compile(r"(?:Screen ?[Ss]hot|Screenshot|Bildschirmfoto|Capture d.écran)\D*(\d{4})-(\d{2})-(\d{2})\D+(\d{1,2})\.(\d{2})\.(\d{2})\s*([AP]M)?", re.I), "screenshot"),
    (re.compile(r"(?:IMG|PXL|VID|Photo)[_-]?(\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})", re.I), "camera"),
    (re.compile(r"WhatsApp Image (\d{4})-(\d{2})-(\d{2}) at (\d{1,2})\.(\d{2})\.(\d{2})\s*([AP]M)?", re.I), "whatsapp"),
]
DOC_DATE = re.compile(r"(?<!\d)(20\d{2})[._-](0[1-9]|1[0-2])[._-](0[1-9]|[12]\d|3[01])(?!\d)")



FRAGMENT = re.compile(r"(?<![\w])(?:[b-hj-wzB-HJ-WZ]|\d)(?![\w])")  # lone letters (not a/i/x/y) or lone digits


def split_joins(layer: str, ocr: str) -> int:
    """OCR words that the text layer has only as 2-3 consecutive fragments ("s callops", "wit h", "3 2")."""
    lt = re.findall(r"[a-z0-9]+", layer.lower())
    have = set(lt)
    joined = {"".join(lt[i:i + n]) for n in (2, 3) for i in range(len(lt) - n + 1)
              if min(len(p) for p in lt[i:i + n]) <= 2}
    words = set(re.findall(r"[a-z0-9]+", ocr.lower()))
    return sum(1 for w in words if len(w) >= 2 and w not in have and w in joined)


def layer_is_broken(layer_lines: list[dict], render) -> bool:
    """Some PDFs carry a text layer that differs from what is printed: letter-spaced words, digits split
    ("Negr oni", "wit h", "3 2"), columns interleaved. Only when the layer shows fragments, OCR the render
    (free, local) and count words the layer has only in pieces; >= 3 (and >= 2% of words) -> use the OCR."""
    text = "\n".join(l["text"] for l in layer_lines)
    if len(FRAGMENT.findall(text)) < 3:
        return False
    ocr_text = "\n".join(l["text"] for l in vision.ocr(render)["lines"])
    j = split_joins(text, ocr_text)
    return j >= 3 and j >= 0.02 * len(set(re.findall(r"[a-z0-9]+", ocr_text.lower())))

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_ws(s: str) -> str:
    return re.sub(r"[\s   ]+", " ", s)


def filename_datetime(name: str) -> str | None:
    n = norm_ws(name)
    for rx, _ in FN_PATTERNS:
        m = rx.search(n)
        if not m:
            continue
        g = m.groups()
        y, mo, d, hh, mi, ss = map(int, g[:6])
        ampm = g[6] if len(g) > 6 else None
        if ampm:
            if ampm.upper() == "PM" and hh < 12:
                hh += 12
            if ampm.upper() == "AM" and hh == 12:
                hh = 0
        try:
            return dt.datetime(y, mo, d, hh, mi, ss).isoformat()
        except ValueError:
            return None
    return None


def filename_document_date(name: str) -> str | None:
    if filename_datetime(name):
        return None
    m = DOC_DATE.search(norm_ws(name))
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def xattr_plist(path: Path, attr: str):
    try:
        r = subprocess.run(["xattr", "-px", f"com.apple.metadata:{attr}", str(path.resolve())], capture_output=True, text=True)
        if r.returncode != 0:
            return None
        return plistlib.loads(bytes.fromhex(re.sub(r"\s", "", r.stdout)))
    except Exception:
        return None


def exif_datetime(m: dict) -> tuple[str | None, str | None]:
    ex = m.get("exif") or {}
    raw = ex.get("DateTimeOriginal") or ex.get("DateTimeDigitized") or (m.get("tiff") or {}).get("DateTime")
    if not raw:
        return None, None
    try:
        t = dt.datetime.strptime(raw.strip(), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None, None
    return t.isoformat(), ex.get("OffsetTimeOriginal") or ex.get("OffsetTime")


def gps(m: dict) -> tuple[float | None, float | None]:
    g = m.get("gps") or {}
    lat, lon = g.get("Latitude"), g.get("Longitude")
    if lat is None or lon is None:
        return None, None
    if (g.get("LatitudeRef") or "N").upper().startswith("S"):
        lat = -abs(lat)
    if (g.get("LongitudeRef") or "E").upper().startswith("W"):
        lon = -abs(lon)
    return round(lat, 6), round(lon, 6)


def classify(path: Path, m: dict | None) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in TEXT_EXT:
        return "text"
    if ext == ".json":
        return "structured"
    name = norm_ws(path.name).lower()
    if name.startswith(("screenshot", "screen shot", "simulator screen shot")):
        return "screenshot"
    if m and (m.get("png") or {}).get("Description", "").lower().startswith("screenshot"):
        return "screenshot"
    exif = (m or {}).get("exif") or {}
    if "UserComment" in exif and str(exif["UserComment"]).lower().startswith("screenshot"):
        return "screenshot"
    return "photo"


def _work_dir(path: Path, kind: str) -> Path:
    d = db.data_dir() / "imports" / kind / sha256(path)[:16]
    d.mkdir(parents=True, exist_ok=True)
    return d


def convert_document(path: Path) -> Path:
    """Word / RTF / ODT / HTML / web archive -> plain text with macOS textutil. Keeps the stem (dates in the
    name still count) and the file time."""
    out = _work_dir(path, "converted") / (path.stem + ".txt")
    if not out.exists():
        r = subprocess.run(["textutil", "-convert", "txt", "-output", str(out), str(path.resolve())],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0 or not out.exists():
            raise ValueError(f"could not convert {path.suffix} to text ({(r.stderr or '').strip()[:120]})")
        st = path.stat()
        os.utime(out, (st.st_atime, st.st_mtime))
    return out


def unzip(path: Path) -> Path:
    """Extract an archive once (by content). Guards: no paths outside the folder, at most 2000 files / 1 GB."""
    d = _work_dir(path, "unzipped")
    if any(d.iterdir()):
        return d
    with zipfile.ZipFile(path) as z:
        infos = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")
                 and not any(part.startswith(".") for part in Path(i.filename).parts)]
        if len(infos) > ZIP_MAX_FILES or sum(i.file_size for i in infos) > ZIP_MAX_BYTES:
            raise ValueError("archive too large (more than 2000 files or 1 GB)")
        root = d.resolve()
        written = 0
        try:
            for i in infos:
                target = (d / i.filename).resolve()
                if root not in target.parents:
                    continue  # "../" entries
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(i) as src, open(target, "wb") as dst:
                    while chunk := src.read(1 << 20):
                        written += len(chunk)
                        if written > ZIP_MAX_BYTES:
                            raise ValueError("archive too large (decompressed bytes exceed 1 GB)")
                        dst.write(chunk)
                try:
                    t = time.mktime(i.date_time + (0, 0, -1))
                    os.utime(target, (t, t))
                except (OverflowError, ValueError):
                    pass
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
    return d


def sniff(path: Path) -> str | None:
    """Extension from the first bytes, for downloads saved without one."""
    with open(path, "rb") as f:
        head = f.read(16)
    for magic, ext in MAGIC:
        if head.startswith(magic):
            return ext
    if head[4:8] == b"ftyp":
        return ".heic" if head[8:12] in (b"heic", b"heix", b"mif1", b"msf1") else ".avif" if head[8:12] == b"avif" else None
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def expand(paths, skipped: list | None = None, _depth: int = 0) -> list[Path]:
    """Every readable input under `paths`: documents converted to text, archives unpacked, files without an
    extension sniffed. Anything else goes to `skipped` with the reason, never silently dropped."""
    skipped = skipped if skipped is not None else []
    out: list[Path] = []
    for f in collect(paths):
        ext = f.suffix.lower()
        try:
            if ext in IMAGE_EXT or ext in TEXT_EXT or ext in (".pdf", ".json"):
                out.append(f)
            elif ext in DOC_EXT:
                out.append(conv := convert_document(f))
                ORIGIN[conv] = f
            elif ext in ARCHIVE_EXT and _depth < 2:
                out += expand([unzip(f)], skipped, _depth + 1)
            elif ext in EXPORT_FIRST:
                skipped.append({"file": f.name, "why": f"{ext} is not read directly: export it as PDF"})
            elif (real := sniff(f)):
                copy = _work_dir(f, "sniffed") / (f.name + real)
                if not copy.exists():
                    shutil.copy2(f, copy)
                out.append(copy)
                ORIGIN[copy] = f
            else:
                skipped.append({"file": f.name, "why": f"unsupported format {ext or '(no extension)'}"})
        except (ValueError, OSError, zipfile.BadZipFile, subprocess.TimeoutExpired) as e:
            skipped.append({"file": f.name, "why": str(e)[:200]})
    return out


def collect(paths) -> list[Path]:
    out = []
    for p in map(Path, paths):
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and not f.name.startswith(".") and f.name.lower() not in SKIP:
                    out.append(f)
        elif p.is_file():
            out.append(p)
    return out


def _ocr_image(src: Path, out_jpg: Path) -> dict:
    """Upright display JPEG + OCR at full resolution (retry rotations when almost nothing is read)."""
    conv = vision.convert(src, out_jpg, max_px=DISPLAY_MAX, quality=0.85)
    res = vision.ocr(src)
    if ocr.letters(" ".join(l["text"] for l in res["lines"])) < 25:
        alt = vision.ocr(src, try_rotations=True)
        if alt["rotation"] != "up" and len(alt["lines"]) > len(res["lines"]):
            res = alt
            turns = {"right": 1, "down": 2, "left": 3}[alt["rotation"]]
            conv = vision.convert(src, out_jpg, max_px=DISPLAY_MAX, quality=0.85, rotate=turns)
    return {"image": conv, "ocr": res}


def _add_page(con, asset_id: int, pg: dict) -> int:
    pid = db.insert(con, "page", asset_id=asset_id, page_no=pg["page_no"],
                    image_path=db.rel(pg["image"]) if pg.get("image") else None, width_px=pg.get("w"),
                    height_px=pg.get("h"), text_source=pg["text_source"], engine=pg.get("engine"),
                    rotation=pg.get("rotation"))
    for l in ocr.order_lines(pg["lines"]):
        db.insert(con, "line", page_id=pid, line_no=l["line_no"], text=l["text"], x=l.get("x"), y=l.get("y"),
                  w=l.get("w"), h=l.get("h"), conf=l.get("conf"), block=l.get("block"))
    return pid


def prepare(path: Path) -> dict:
    """All slow, side-effect-free-for-the-DB work for one file: archive, convert, OCR, metadata."""
    digest = sha256(path)
    ext = path.suffix.lower()
    store = db.data_dir() / "assets" / digest[:2] / f"{digest}{ext}"
    store.parent.mkdir(parents=True, exist_ok=True)
    if not store.exists():
        shutil.copy2(path, store)
    derived = db.data_dir() / "derived" / digest[:16]
    derived.mkdir(parents=True, exist_ok=True)

    st = path.stat()
    birth = dt.datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime)).replace(microsecond=0).isoformat()
    where = xattr_plist(path, "kMDItemWhereFroms")
    source_url = where[0] if isinstance(where, list) and where else None
    m = vision.meta(path) if ext in IMAGE_EXT else None
    kind = classify(path, m)

    taken_at, taken_src, offset = None, None, None
    lat = lon = None
    if m:
        taken_at, offset = exif_datetime(m)
        taken_src = "exif" if taken_at else None
        lat, lon = gps(m)
    if not taken_at and (fn := filename_datetime(path.name)):
        taken_at, taken_src = fn, "filename"
    if not taken_at:
        taken_at, taken_src = birth, ("download" if source_url else "file_mtime")
    doc_date = filename_document_date(path.name)
    doc_src = "filename" if doc_date else None
    meta = {"exif_offset": offset, "bytes": st.st_size, "file_birth": birth}
    if m:
        tiff = m.get("tiff") or {}
        meta.update({"width": m.get("width"), "height": m.get("height"), "orientation": m.get("orientation"),
                     "camera": " ".join(x for x in [tiff.get("Make"), tiff.get("Model")] if x) or None})

    pages = []
    if kind in ("photo", "screenshot"):
        out = derived / "p1.jpg"
        r = _ocr_image(store, out)
        o = r["ocr"]
        pages.append({"page_no": 1, "image": out, "w": r["image"]["width"], "h": r["image"]["height"],
                      "text_source": "vision_ocr", "engine": o["engine"],
                      "rotation": None if o["rotation"] == "up" else o["rotation"], "lines": o["lines"]})
    elif kind == "pdf":
        info = vision.pdfinfo(store)
        attrs = info.get("attributes") or {}
        if not doc_date and attrs.get("CreationDate"):
            doc_date, doc_src = attrs["CreationDate"][:10], "pdf_meta"
        meta["pdf"] = {"pages": info["page_count"], "attributes": attrs}

        def one(pg):
            n = pg["page"]
            out = derived / f"p{n}.jpg"
            img = vision.pdfrender(store, n, out, max_px=DISPLAY_MAX)
            t = vision.pdftext(store, n) if pg["text_chars"] >= 15 else None
            if t and not layer_is_broken(t["lines"], out):
                src, eng, lines = "pdf_text", "pdfkit", t["lines"]
            else:
                o = vision.ocr(out)
                src, eng, lines = "vision_ocr", o["engine"], o["lines"]
            return {"page_no": n, "image": out, "w": img["width"], "h": img["height"], "text_source": src,
                    "engine": eng, "lines": lines}

        with ThreadPoolExecutor(max_workers=4) as ex:
            pages = list(ex.map(one, info["pages"]))
    elif kind == "text":
        # long pasted menus are split into pages of <= 70 lines at blank lines, so one call stays small
        chunks, cur = [], []
        for raw in path.read_text(errors="replace").splitlines():
            if not raw.strip() and len(cur) >= 50:
                chunks.append(cur)
                cur = []
            elif raw.strip():
                cur.append(raw)
                if len(cur) >= 70:
                    chunks.append(cur)
                    cur = []
        if cur:
            chunks.append(cur)
        for n, ch in enumerate(chunks or [[]], 1):
            pages.append({"page_no": n, "text_source": "pasted", "engine": "text", "lines": ocr.text_lines("\n".join(ch))})
    return {"digest": digest, "store": store, "kind": kind, "path": path, "source_url": source_url,
            "taken_at": taken_at, "taken_src": taken_src, "doc_date": doc_date, "doc_src": doc_src,
            "lat": lat, "lon": lon, "meta": meta, "pages": pages}


def write(con, prep: dict) -> int:
    with db.tx(con):
        aid = db.insert(con, "asset", kind=prep["kind"], path=db.rel(prep["store"]),
                        orig_path=str(ORIGIN.get(prep["path"], prep["path"]).resolve()),
                        orig_name=norm_ws(ORIGIN.get(prep["path"], prep["path"]).name),
                        sha256=prep["digest"], source_url=prep["source_url"], taken_at=prep["taken_at"],
                        taken_at_source=prep["taken_src"], document_date=prep["doc_date"],
                        document_date_source=prep["doc_src"], lat=prep["lat"], lon=prep["lon"], meta=prep["meta"])
        for pg in prep["pages"]:
            _add_page(con, aid, pg)
    return aid


def intake(con, paths, *, log=print, workers: int = 3, skipped: list | None = None) -> list[tuple[int, bool]]:
    """Returns [(asset_id, created)] in input order. Already-known files (same hash) are skipped; unreadable
    formats are listed in `skipped`."""
    skipped = skipped if skipped is not None else []
    files = expand(paths, skipped)
    for s in skipped:
        log(f"  - skipped {s['file']}: {s['why']}")
    known = {}
    todo = []
    for f in files:
        h = sha256(f)
        aid = db.val(con, "SELECT id FROM asset WHERE sha256 = ?", h)
        if aid:
            known[f] = aid
        else:
            todo.append(f)
    results = dict((f, (aid, False)) for f, aid in known.items())
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for f, prep in zip(todo, ex.map(prepare, todo)):
            aid = db.val(con, "SELECT id FROM asset WHERE sha256 = ?", prep["digest"])  # same file twice in input
            if aid:
                results[f] = (aid, False)
                continue
            aid = write(con, prep)
            results[f] = (aid, True)
            log(f"  + {prep['kind']:10} {f.name[:56]:56} {len(prep['pages'])}p  ({prep['taken_src']} {prep['taken_at']})")
    return [results[f] for f in files]
