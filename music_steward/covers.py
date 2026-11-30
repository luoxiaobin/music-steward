"""Front covers for accepted albums that have no image of their own.

The first end-to-end trial on a real collection copied no covers at all: none of its album folders had an image
under a recognised name, and no file carried an embedded picture, so the phone showed blank squares. Two sources fill
the gap, in this order:

1. the album folder's own image whatever its name (chosen by apply/plan.py: `own_cover`);
2. a front cover fetched here from the release the album was accepted as -- Cover Art Archive for a MusicBrainz
   release, the album picture for a Deezer one (Discogs needs a token for images; own info has no release).

Fetching is its own job (Fetch covers), never part of building a plan or applying it: a plan stays offline and quick,
and the copy protocol is unchanged. Covers are stored in the app's own folder (~/.music-steward/covers), never in a
collection folder; a plan built afterwards takes them like any side file (kind "cover"), and Undo removes the copy.
A release with no cover is remembered for 30 days so it is not asked again on every plan.

Privacy: the requests carry only the release id and a generic User-Agent.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.request
from pathlib import Path

SOURCES = ("MusicBrainz", "Deezer")
MAX_BYTES = 15 * 1024 * 1024
NONE_DAYS = 30
PAUSE = 0.4                       # seconds between releases: polite to both services
_UA = "MusicSteward (+https://github.com/luoxiaobin/music-steward)"


def cover_dir() -> Path:
    if os.environ.get("MLT_COVER_DIR"):
        return Path(os.environ["MLT_COVER_DIR"])
    from .db import APP_DIR
    return APP_DIR / "covers"


def _key(source: str, album_id: str) -> str:
    safe = "".join(ch for ch in str(album_id) if ch.isalnum() or ch in "-_")[:80]
    return f"{source.lower()}-{safe}"


def path_for(source: str | None, album_id: str | None) -> Path | None:
    """The fetched cover of this release, if there is one."""
    if source not in SOURCES or not album_id:
        return None
    for ext in (".jpg", ".png"):
        p = cover_dir() / (_key(source, album_id) + ext)
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


def _known_missing(source: str, album_id: str) -> bool:
    p = cover_dir() / (_key(source, album_id) + ".none")
    return p.is_file() and time.time() - p.stat().st_mtime < NONE_DAYS * 86400


def _get(url: str, timeout: float = 20) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "image/*, application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:     # follows the archive's redirects
            data = r.read(MAX_BYTES + 1)
    except Exception:       # noqa: BLE001 -- 404, a network error, a timeout: no cover from here
        return None
    return data if len(data) <= MAX_BYTES else None


def _image_ext(data: bytes | None) -> str | None:
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    return None


def _download(source: str, album_id: str) -> bytes | None:
    if source == "MusicBrainz":
        return _get(f"https://coverartarchive.org/release/{album_id}/front-500")
    if source == "Deezer":
        meta = _get(f"https://api.deezer.com/album/{album_id}")
        try:
            url = json.loads(meta or b"{}").get("cover_xl")
        except ValueError:
            url = None
        return _get(url) if url else None
    return None


def store(source: str, album_id: str, data: bytes) -> Path:
    """Write the cover atomically into the app's folder (a crash leaves no half image under the final name)."""
    ext = _image_ext(data)
    if ext is None:
        raise ValueError("not a JPEG or PNG image")
    d = cover_dir()
    d.mkdir(parents=True, exist_ok=True)
    final = d / (_key(source, album_id) + ext)
    tmp = d / f".{final.name}.{os.getpid()}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, final)
    return final


def has_own_image(con: sqlite3.Connection, root_id: int, unit: sqlite3.Row | dict) -> bool:
    """Any image in the folders of the album's files (the plan picks which one)."""
    ids = json.loads(unit["file_ids"])
    folders = {r[0].rsplit("/", 1)[0] if "/" in r[0] else "" for r in con.execute(
        f"SELECT relpath FROM file WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else set()
    for folder in folders:
        prefix = f"{folder}/" if folder else ""
        for (rel,) in con.execute("SELECT relpath FROM file WHERE root_id=? AND removed_at IS NULL AND kind='image' "
                                  "AND relpath >= ? AND relpath < ?", (root_id, prefix, prefix + "￿")):
            if "/" not in rel[len(prefix):]:
                return True
    return False


def wanted(con: sqlite3.Connection, root_id: int, unit_ids=None) -> list[dict]:
    """Accepted albums with no image of their own, whose release can have a cover not fetched yet."""
    q = ("SELECT u.id, u.label, u.kind, u.file_ids, c.source, c.album_id FROM unit u JOIN decision d ON d.unit_id=u.id "
         "JOIN candidate c ON c.id=d.candidate_id WHERE d.action='accept' AND u.root_id=? AND u.kind IN ('album','cue')")
    args: tuple = (root_id,)
    if unit_ids is not None:
        ids = sorted({int(i) for i in unit_ids}) or [-1]
        q += f" AND u.id IN ({','.join('?' * len(ids))})"
        args += tuple(ids)
    out = []
    for u in con.execute(q, args):
        if u["source"] not in SOURCES or not u["album_id"] or path_for(u["source"], u["album_id"]):
            continue
        if _known_missing(u["source"], u["album_id"]) or has_own_image(con, root_id, u):
            continue
        out.append({"unit_id": u["id"], "label": u["label"], "source": u["source"], "album_id": u["album_id"]})
    return out


def fetch(con: sqlite3.Connection, root_id: int, unit_ids=None, progress=None, stop=None) -> dict:
    todo = wanted(con, root_id, unit_ids)
    got = none = 0
    seen: dict[tuple, bool] = {}
    for i, w in enumerate(todo):
        if stop is not None and stop.is_set():
            break
        rel = (w["source"], w["album_id"])
        if rel not in seen:                      # two albums accepted as one release: asked once
            data = _download(*rel)
            if _image_ext(data):
                store(*rel, data)
                seen[rel] = True
            else:
                d = cover_dir()
                d.mkdir(parents=True, exist_ok=True)
                (d / (_key(*rel) + ".none")).touch()
                seen[rel] = False
            time.sleep(PAUSE)
        got += seen[rel]
        none += not seen[rel]
        if progress:
            progress(i + 1, len(todo))
    return {"albums": len(todo), "fetched": got, "no_cover": none}
