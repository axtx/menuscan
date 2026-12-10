"""Wrapper around the menuscan-vision helper (Apple Vision / ImageIO / PDFKit / MapKit), built from
tools/vision/main.swift on first use into <data dir>/bin, so an installed copy never writes into its own folder."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import db
from .db import ROOT

SRC = ROOT / "tools" / "vision" / "main.swift"
_lock = threading.Lock()
_bin: Path | None = None


def ensure_built() -> Path:
    """Build when missing or when main.swift changed (by content: a plugin update gives every file a new mtime)."""
    global _bin
    with _lock:
        out = db.data_dir() / "bin" / "menuscan-vision"
        if _bin == out:
            return out
        if sys.platform != "darwin":
            raise RuntimeError("menuscan needs macOS: OCR, PDF rendering and place lookups use Apple frameworks")
        digest = hashlib.sha256(SRC.read_bytes()).hexdigest()
        stamp = out.with_suffix(".sha256")
        if not (out.exists() and stamp.exists() and stamp.read_text().strip() == digest):
            if not shutil.which("swiftc"):
                raise RuntimeError("swiftc not found: install the Xcode Command Line Tools (xcode-select --install)")
            out.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["swiftc", "-O", "-swift-version", "5", str(SRC), "-o", str(out)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"building menuscan-vision failed:\n{r.stderr[-2000:]}")
            stamp.write_text(digest)
        _bin = out
        return out


def run(*args: str, timeout: int = 300) -> dict:
    exe = ensure_built()
    r = subprocess.run([str(exe), *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"menuscan-vision {args[0]} failed: {r.stderr.strip()[-500:]}")
    return json.loads(r.stdout)


def meta(path) -> dict:
    return run("meta", path)


def convert(src, out, max_px: int | None = None, quality: float = 0.85, rotate: int | None = None) -> dict:
    a = ["convert", src, out, "--quality", str(quality)]
    if max_px:
        a += ["--max", str(max_px)]
    if rotate:
        a += ["--rotate", str(rotate)]
    return run(*a)


def custom_words_file() -> Path | None:
    """Build and cache a Vision customWords list from kb_seed.txt (brands, spirits, ingredients, dishes,
    techniques) so Apple Vision stops misreading menu vocabulary like Calvados, Daiquiri, Mezcal, Amaro."""
    from . import kb
    if not kb.SEED.exists():
        return None
    raw = kb.SEED.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    out = db.data_dir() / "bin" / f"custom-words-{digest}.txt"
    if out.exists():
        return out
    words: set[str] = set()
    for _, _, names, _ in kb._parse_seed(raw.decode("utf-8", errors="replace")):
        for name in names:
            clean = name.strip()
            if len(clean) >= 4:
                words.add(clean)
            for tok in clean.split():
                if len(tok) >= 4 and any(ch.isalpha() for ch in tok):
                    words.add(tok)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(sorted(words)) + "\n", encoding="utf-8")
    return out


def ocr(path, *, try_rotations: bool = False, rotate: str | None = None, correct: bool = True,
        custom_words: bool = True) -> dict:
    a = ["ocr", path]
    if try_rotations:
        a.append("--try-rotations")
    if rotate:
        a += ["--rotate", rotate]
    if not correct:
        a.append("--no-correct")
    if custom_words:
        cw = custom_words_file()
        if cw:
            a += ["--custom-words", str(cw)]
    return run(*a, timeout=600)


def pdfinfo(path) -> dict:
    return run("pdfinfo", path)


def pdftext(path, page: int) -> dict:
    return run("pdftext", path, str(page))


def pdfrender(path, page: int, out, max_px: int = 2400) -> dict:
    return run("pdfrender", path, str(page), out, "--max", str(max_px))


def scene(path) -> dict:
    """Feature print (base64 float32) + mean colour of the image border and of the whole image. Local, free."""
    return run("scene", path, timeout=120)


def places(lat: float, lon: float, radius_m: int) -> dict:
    """Apple Maps points of interest near a coordinate: {"ok": true, "places": [...]} or {"ok": false, "error"}.
    Sends the coordinate to Apple; callers decide whether that is allowed."""
    try:
        return run("places", f"{lat:.6f}", f"{lon:.6f}", str(int(radius_m)), timeout=60)
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as e:
        return {"ok": False, "error": str(e)[:300]}


def locality(lat: float, lon: float) -> dict:
    """Apple reverse geocoding: {"ok": true, "found": bool, "locality", "sub_locality", "admin_area",
    "sub_admin_area", "country", "country_code"} or {"ok": false, "error"}. Sends the coordinate to Apple."""
    try:
        return run("locality", f"{lat:.3f}", f"{lon:.3f}", timeout=60)
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as e:
        return {"ok": False, "error": str(e)[:300]}
