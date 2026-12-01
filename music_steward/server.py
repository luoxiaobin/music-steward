"""Local web UI server (stdlib only).

Security model (from the architecture assessment):
  * binds 127.0.0.1 on a random free port
  * a one-time token in the launch URL is exchanged for an HttpOnly, SameSite=Strict
    cookie; every API call needs that cookie
  * requests whose Host header is not 127.0.0.1/localhost:<port> are rejected
    (blocks DNS rebinding)
  * only files that are in the inventory AND inside a configured root are ever served
  * read-only on the collection; the only thing it can start is a (read-only) scan
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import audit, db
from .paths import nfc
from .scanner import RootUnavailable, scan

WEB = Path(__file__).parent / "web"
AUDIO_MIME = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".m4a": "audio/mp4",
              ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg"}
BROWSER_PLAYABLE = set(AUDIO_MIME)


class App:
    def __init__(self, db_path: str, roots: list[str], dest: str | None = None):
        self.dest = os.path.abspath(os.path.expanduser(dest)) if dest else None
        self.db_path = db_path
        # every collection folder the database knows and shows, plus the ones given: --root adds, it never hides
        # one (ADR 0004 §5); giving the path of a hidden one shows it again (§13)
        from . import collection
        given = [nfc(os.path.abspath(os.path.expanduser(r))) for r in roots]
        con = db.connect(db_path)
        for g in given:
            if collection.is_hidden(con, g):
                con.execute("UPDATE root SET hidden=NULL WHERE path=?", (g,))
        con.commit()
        known = collection.shown_paths(con)
        con.close()
        self.roots = known + [r for r in given if r not in known]
        self.token = secrets.token_urlsafe(24)
        self.session = secrets.token_urlsafe(32)
        self.scan_state = {"running": False}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._summary_cache: dict = {}
        con = db.connect(db_path)
        con.close()

    def con(self):
        return db.connect(self.db_path)

    # ---- data -------------------------------------------------------------
    def roots_info(self, con):
        from . import collection
        out = []
        for r in self.roots:
            row = con.execute("SELECT id FROM root WHERE path=?", (nfc(r),)).fetchone()
            last = None
            if row:
                s = con.execute("SELECT * FROM scan WHERE root_id=? ORDER BY id DESC LIMIT 1",
                                (row["id"],)).fetchone()
                last = dict(s) if s else None
            ok = collection.connected(r)
            out.append({"path": r, "root_id": row["id"] if row else None,
                        "available": ok, "last_scan": last,
                        "suggestion": collection.suggestion(con, row["id"]) if row and not ok else None})
        return out

    # ---- collection folders (ADR 0004) -------------------------------------------------------------------
    def collections(self, con) -> list[dict]:
        from . import collection
        return [collection.describe(con, r["id"]) for r in con.execute("SELECT id FROM root ORDER BY id")]

    def change_path(self, con, body) -> dict:
        """Change path: under the job lock, so no scan, copy or retire can start while it happens."""
        from . import collection
        rid = _int(body.get("root_id"))
        with self._lock:
            try:
                old = con.execute("SELECT path FROM root WHERE id=?", (rid,)).fetchone()
                r = collection.set_path(con, rid, str(body.get("path", "")), self.scan_state)
            except collection.CollectionError as e:
                return {"error": str(e)}
            self.roots = [r["path"] if p == old["path"] else p for p in self.roots]
            self._summary_cache = {}
        return r

    def add_collection(self, con, body) -> dict:
        """Add: registers only -- reads nothing, writes nothing there, does not scan (ADR 0004 §4)."""
        from . import collection
        with self._lock:
            try:
                r = collection.add(con, str(body.get("path", "")))
            except collection.CollectionError as e:
                return {"error": str(e)}
            self._refresh_roots(con)
        return r

    def hide_collection(self, con, body) -> dict:
        """Hide or show: under the job lock, so nothing starts on the folder while it changes (ADR 0004 §13)."""
        from . import collection
        with self._lock:
            try:
                r = collection.set_hidden(con, _int(body.get("root_id")), body.get("hidden") is True, self.scan_state)
            except collection.CollectionError as e:
                return {"error": str(e)}
            self._refresh_roots(con)
        return r

    def remove_not_found(self, con, body) -> dict:
        """Remove… the records of not-found albums, the owner's explicit choice. Under the job lock, so no
        recognition or scan can change what "not found" means while it happens. Needs the explicit list of albums
        the confirmation named: never "everything not found"."""
        from . import notfound
        ids = body.get("unit_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) for i in ids):
            return {"error": "name the albums to remove"}
        if body.get("confirm") is not True:
            return {"error": "removing needs the confirmation from the dialog"}
        with self._lock:
            try:
                r = notfound.remove(con, _int(body.get("root_id")), ids, self.scan_state)
            except notfound.RemoveError as e:
                return {"error": str(e)}
            self._summary_cache = {}
        return r

    def _refresh_roots(self, con) -> None:
        """The folders shown: every one the database shows, plus --root folders not registered yet (first scan)."""
        from . import collection
        self.roots = collection.shown_paths(con) + [
            p for p in self.roots if not con.execute("SELECT 1 FROM root WHERE path=?", (p,)).fetchone()]
        self._summary_cache = {}

    def _job_root(self, con, kind: str, n: int) -> str | None:
        """The collection folder a job by id works on (a plan, a copy run, a batch of parked originals)."""
        if kind == "apply":
            q, arg = "SELECT r.path FROM plan p JOIN root r ON r.id=p.root_id WHERE p.id=?", n
        elif kind in ("resume", "retry", "retire", "retire_resume"):
            q, arg = ("SELECT r.path FROM run JOIN plan p ON p.id=run.plan_id JOIN root r ON r.id=p.root_id "
                      "WHERE run.id=?"), n
        elif kind in ("restore", "archive", "delete"):
            q, arg = "SELECT r.path FROM retire_batch b JOIN root r ON r.id=b.root_id WHERE b.id=?", n
        elif kind == "recognize_unit":
            q, arg = "SELECT r.path FROM unit u JOIN root r ON r.id=u.root_id WHERE u.id=?", n
        else:
            return None
        row = con.execute(q, (arg,)).fetchone()
        return row["path"] if row else None

    def summary(self, con, root_id):
        key = (root_id, con.execute("SELECT max(id) FROM scan").fetchone()[0],
               con.execute("SELECT count(*) FROM file WHERE file_sha256 IS NOT NULL").fetchone()[0])
        if key not in self._summary_cache:
            self._summary_cache = {key: audit.summary(con, root_id)}
        return self._summary_cache[key]

    def folders(self, con, root_id, path):
        """Immediate sub-folders of `path` with recursive audio counts."""
        prefix = f"{path}/" if path else ""
        counts: dict[str, int] = {}
        q = ("SELECT relpath FROM file WHERE root_id=? AND removed_at IS NULL AND kind='audio'"
             + (" AND relpath >= ? AND relpath < ?" if prefix else ""))
        args = (root_id, prefix, prefix + "￿") if prefix else (root_id,)
        direct = 0
        for (rel,) in con.execute(q, args):
            rest = rel[len(prefix):]
            if "/" in rest:
                d = rest.split("/", 1)[0]
                counts[d] = counts.get(d, 0) + 1
            else:
                direct += 1
        hashed = con.execute(
            "SELECT count(*) FROM file WHERE root_id=? AND removed_at IS NULL AND kind='audio' "
            "AND file_sha256 IS NOT NULL" + (" AND relpath >= ? AND relpath < ?" if prefix else ""),
            args).fetchone()[0]
        return {"path": path, "direct_audio": direct, "audio": direct + sum(counts.values()),
                "hashed": hashed,
                "folders": [{"name": k, "path": prefix + k, "audio": v}
                            for k, v in sorted(counts.items())]}

    def files(self, con, root_id, path, flt, limit=2000, q: str = ""):
        prefix = f"{path}/" if path else ""
        rows = con.execute(
            "SELECT id, relpath, kind, ext, size, codec, container, duration, bit_rate, "
            "bit_rate_estimated, sample_rate, bits_per_sample, probe_status, tags_json, "
            "tag_issues_json, file_sha256, audio_hash FROM file WHERE root_id=? AND removed_at IS NULL "
            "AND kind='audio'" + (" AND relpath >= ? AND relpath < ?" if prefix else "") +
            " ORDER BY relpath", (root_id, prefix, prefix + "￿") if prefix else (root_id,)).fetchall()
        if flt:
            keep = {r["relpath"] for r in self._filter_rows(con, flt, root_id)}
            rows = [r for r in rows if r["relpath"] in keep]
        if q:   # "Filter this list": title / artist / album (repaired) and file name
            from .search import _tags, matcher
            hit = matcher(q)
            rows = [r for r in rows if hit(*(lambda t: (t.get("title"), t.get("artist"), t.get("album")))(_tags(r)),
                                           r["relpath"].rsplit("/", 1)[-1])]
        total = len(rows)
        out = []
        for r in rows[:limit]:
            t = json.loads(r["tags_json"] or "{}")
            issues = json.loads(r["tag_issues_json"] or "[]")
            fixed = {i["field"]: i.get("proposal") for i in issues if i.get("proposal")}
            out.append({
                "id": r["id"], "relpath": r["relpath"], "ext": r["ext"], "size": r["size"],
                "codec": r["codec"], "container": r["container"], "duration": r["duration"],
                "bit_rate": r["bit_rate"], "bit_rate_estimated": bool(r["bit_rate_estimated"]),
                "sample_rate": r["sample_rate"], "bits": r["bits_per_sample"],
                "unreadable": r["probe_status"] == "error",
                "title": t.get("title"), "artist": t.get("artist"), "album": t.get("album"),
                "albumartist": t.get("albumartist"), "track": t.get("track"), "date": t.get("date"),
                "fixed": fixed, "garbled": bool(issues),
                "hashed": bool(r["file_sha256"]),
            })
        return {"total": total, "shown": len(out), "files": out}

    def _filter_rows(self, con, flt, root_id):
        rows = audit.run(con, flt, root_id)
        if flt in ("exact_duplicates", "same_audio"):
            return [{"relpath": f} for g in rows for f in g["files"]]
        return rows

    def file_detail(self, con, fid):
        r = con.execute("SELECT f.*, r.path AS root FROM file f JOIN root r ON r.id=f.root_id "
                        "WHERE f.id=?", (fid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["tags"] = json.loads(d.pop("tags_json") or "{}")
        d["issues"] = json.loads(d.pop("tag_issues_json") or "[]")
        folder = os.path.dirname(d["relpath"])
        stem = os.path.splitext(os.path.basename(d["relpath"]))[0]
        prefix = f"{folder}/" if folder else ""
        side = con.execute(
            "SELECT relpath, kind FROM file WHERE root_id=? AND removed_at IS NULL AND kind IN "
            "('cue','lrc','image') AND relpath >= ? AND relpath < ?",
            (d["root_id"], prefix, prefix + "￿")).fetchall()
        d["side_files"] = [{"relpath": s["relpath"], "kind": s["kind"],
                            "matches_track": os.path.splitext(os.path.basename(s["relpath"]))[0] == stem}
                           for s in side if "/" not in s["relpath"][len(prefix):]]
        d["same_audio"] = [x["relpath"] for x in con.execute(
            "SELECT relpath FROM file WHERE audio_hash=? AND id<>? AND removed_at IS NULL",
            (d["audio_hash"], fid))] if d["audio_hash"] else []
        d["playable"] = d["ext"] in BROWSER_PLAYABLE and d["probe_status"] == "ok"
        d.pop("root")
        return d

    def preview_path(self, con, fid, start=None, dur=None) -> str | None:
        """A playable MP3 of an audio file (or of one cue track inside it) -- for formats the
        browser cannot play, and for tracks inside a cue image."""
        from . import preview
        r = con.execute("SELECT f.fs_relpath, f.kind, f.audio_offset, r.path AS root FROM file f JOIN root r "
                        "ON r.id=f.root_id WHERE f.id=? AND f.removed_at IS NULL", (fid,)).fetchone()
        if not r or r["kind"] != "audio":
            return None
        return str(preview.make(os.path.join(r["root"], r["fs_relpath"]), start, dur, r["audio_offset"] or 0))

    def audio_path(self, con, fid) -> str | None:
        r = con.execute("SELECT f.fs_relpath, f.ext, f.kind, r.path AS root FROM file f JOIN root r "
                        "ON r.id=f.root_id WHERE f.id=? AND f.removed_at IS NULL", (fid,)).fetchone()
        if not r or r["kind"] != "audio" or r["ext"] not in BROWSER_PLAYABLE:
            return None
        p = os.path.realpath(os.path.join(r["root"], r["fs_relpath"]))
        if not any(p.startswith(os.path.realpath(root) + os.sep) for root in self.roots):
            return None
        return p

    def start_job(self, kind: str, root: str, path: str = "", extra: dict | None = None) -> dict:
        """Background scan or hash of a root or one of its sub-folders. One job at a time."""
        if kind in ("apply", "undo", "resume", "retry", "retire", "retire_resume", "restore", "archive", "delete", "recognize_unit"):
            root = root or self.roots[0]
            if not str(path).isdigit():
                return {"error": "bad id"}
        root = nfc(os.path.abspath(root))
        if root not in self.roots:
            return {"error": "not a configured root"}
        if kind in ("apply", "undo", "resume", "retry", "retire", "retire_resume", "restore", "archive", "delete", "recognize_unit"):
            pass
        elif path and (".." in path.split("/") or path.startswith("/")):
            return {"error": "bad path"}
        target = os.path.join(root, str(path)) if path else root
        if kind not in ("apply", "undo", "resume", "retry", "retire", "retire_resume", "restore", "archive", "delete", "recognize_unit") and not os.path.realpath(target).startswith(os.path.realpath(root)):
            return {"error": "bad path"}
        if kind != "undo":          # undo only touches the destination; everything else reads the collection folder
            from . import collection
            con = self.con()
            try:
                where = self._job_root(con, kind, int(path)) if str(path).isdigit() and kind not in (
                    "scan", "hash", "recognize") else root
                hidden = bool(where) and collection.is_hidden(con, where)
            finally:
                con.close()
            if hidden:                  # Hide = stop showing and scanning; Undo (destination only) still works
                return {"error": collection.MESSAGES["is_hidden"]}
            if where and not collection.connected(where):
                return {"error": collection.MESSAGES["not_connected"], "not_connected": where}
        with self._lock:
            if self.scan_state.get("running"):
                return {"error": f"a {self.scan_state.get('kind')} is already running"}
            self.scan_state = {"running": True, "kind": kind, "root": root, "path": path,
                               "done": 0, "total": None, "started": time.time()}
            self._stop = threading.Event()   # Stop button: recognition stops after the current album

        def prog(done, total):
            self.scan_state.update(done=done, total=total)

        def work():
            con = self.con()
            try:
                if kind == "scan":
                    r = scan(con, target, progress=prog)
                    res = {"status": r.status, **r.counts, "abort_reason": r.abort_reason}
                elif kind in ("apply", "undo", "resume", "retry"):
                    from .apply import runner
                    n = int(path)
                    res = {"status": "complete", **(runner.apply(con, n, progress=prog, stop=self._stop) if kind == "apply"
                                                    else runner.undo(con, n) if kind == "undo"
                                                    else runner.resume(con, n, progress=prog, stop=self._stop,
                                                                       retry_failed=kind == "retry"))}
                    if kind in ("apply", "resume", "retry") and self._stop.is_set():
                        left = (res.get("states") or {}).get("intent", 0)
                        res.update(status="stopped", abort_reason=f"stopped by you; {left} files not copied yet "
                                                                 "(Resume continues the run)")
                    if res.get("error"):
                        res["status"], res["abort_reason"] = "error", res["error"]
                elif kind in ("retire", "retire_resume", "restore", "archive", "delete"):
                    from . import retire
                    n = int(path)
                    ex = extra or {}
                    try:
                        r = (retire.retire(con, n, progress=prog, stop=self._stop) if kind == "retire"
                             else retire.resume(con, n, progress=prog, stop=self._stop) if kind == "retire_resume"
                             else retire.archive(con, n, ex.get("target"), progress=prog, stop=self._stop) if kind == "archive"
                             else retire.delete(con, n, ex.get("typed", ""), ex.get("acks"), progress=prog, stop=self._stop)
                             if kind == "delete" else retire.restore(con, n))
                        res = {"status": "complete", **r}
                        if self._stop.is_set() and kind not in ("restore",):
                            res.update(status="stopped", abort_reason="stopped by you (run it again to continue)")
                    except retire.RetireError as e:
                        res = {"status": "error", "abort_reason": str(e)}
                elif kind == "recognize_unit":
                    from .recognize import queue
                    res = {"status": "complete", **queue.run(self.db_path, [int(path)], progress=prog)}
                elif kind == "covers":
                    from . import covers
                    rid = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()["id"]
                    res = {"status": "complete", **covers.fetch(con, rid, progress=prog, stop=self._stop)}
                    if self._stop.is_set():
                        res.update(status="stopped", abort_reason="stopped by you (Fetch covers continues)")
                elif kind == "recognize":
                    from .recognize import queue, units
                    rid = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()["id"]
                    sub = nfc(path)
                    q = units.enqueue(con, rid, units.plan_units(con, rid, sub), scope=sub)
                    ids = queue.pending(con, rid, sub)
                    res = {"status": "complete", **q, **queue.run(self.db_path, ids, progress=prog, stop=self._stop)}
                    if self._stop.is_set():
                        left = len(queue.pending(con, rid, sub))
                        res.update(status="stopped", abort_reason=f"stopped by you; {left} albums still queued "
                                                                 f"(Recognize folder continues them)")
                else:
                    from . import hashpass
                    rid = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()["id"]
                    res = {"status": "complete", **hashpass.run(con, rid, subpath=nfc(path), progress=prog)}
                if kind in ("apply", "undo", "resume", "retry", "retire", "retire_resume", "restore", "archive", "delete"):
                    from . import history
                    history.after_job(con, kind, int(path), res)
                self.scan_state.update(running=False, result=res, finished=time.time())
            except RootUnavailable as e:
                self.scan_state.update(running=False, result={"status": "aborted", "abort_reason": str(e)})
            except Exception as e:  # pragma: no cover
                self.scan_state.update(running=False, result={"status": "error", "abort_reason": repr(e)})
            finally:
                con.close()
        threading.Thread(target=work, daemon=True).start()
        return {"started": True}

    def settings_view(self, con) -> dict:
        from . import settings
        from . import __version__
        return {"version": __version__, "settings": settings.all_values(con), "collections": self.collections(con),
                "retire_roots": [{"id": r["id"], "path": r["path"], "allowed": settings.retire_allowed(con, r["id"])}
                                 for r in con.execute("SELECT id, path FROM root WHERE hidden IS NULL OR hidden=0 ORDER BY id")],
                "status": {"acoustid": bool(os.environ.get("ACOUSTID_API_KEY")),
                           "discogs": bool(os.environ.get("DISCOGS_TOKEN"))}}

    def save_settings(self, con, body) -> dict:
        from . import settings
        try:
            settings.save(con, body.get("settings") or {})
            for rid, allowed in (body.get("retire_roots") or {}).items():       # per collection folder (ADR 0003)
                if not con.execute("SELECT 1 FROM root WHERE id=?", (int(rid),)).fetchone():
                    raise settings.SettingsError(f"unknown collection folder {rid}")
                settings.set_retire_allowed(con, int(rid), bool(allowed))
        except (settings.SettingsError, ValueError) as e:
            return {"error": str(e)}
        if (body.get("settings") or {}).get("dest"):
            from .apply.plan import PlanError, check_destination
            try:
                check_destination(con, Path(settings.get(con, "dest")))
            except PlanError as e:
                return {"error": str(e)}
        return self.settings_view(con)

    def stop_job(self) -> dict:
        if not self.scan_state.get("running") or self.scan_state.get("kind") not in ("recognize", "apply", "resume", "retry", "retire", "retire_resume",
                                                                              "archive", "delete"):
            return {"error": "only a running recognition or apply can be stopped"}
        self._stop.set()
        return {"stopping": True}

    def make_plan(self, con, body) -> dict:
        from .apply import plan
        root = os.path.abspath(body.get("root", ""))
        if root not in self.roots:
            return {"error": "not a configured root"}
        from . import settings
        dest = (body.get("dest") or settings.get(con, "dest") or self.dest or "").strip()
        if not dest:
            return {"error": "choose a destination folder first"}
        from . import folders
        chk = folders.check_folder(con, dest, "destination")
        if chk["level"] == "error" and chk["code"] != "overlaps":      # an overlap keeps the plan's own message
            return {"error": folders.explain(chk)}
        dest = chk.get("resolved") or dest
        row = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()
        try:
            path, ids = self._plan_scope(body)
            # the owner confirmed a number of albums on screen: if the albums changed meanwhile, show the new number
            if body.get("expect_albums") is not None and \
                    plan.count(con, row["id"], path, ids)["albums"] != _int(body.get("expect_albums")):
                return {"error": "the accepted albums in this scope changed since the count was shown; check it again"}
            pid = plan.build(con, os.path.expanduser(dest), row["id"], path, ids)
        except plan.PlanError as e:
            return {"error": str(e)}
        return {"plan_id": pid}

    @staticmethod
    def _plan_scope(body) -> tuple[str, list | None]:
        """What a plan covers is always said, never taken from where the window happens to be: the whole collection
        folder, one folder in it, or the albums ticked in the list (review, 2026-11-30)."""
        from .apply import plan
        scope = body.get("scope")
        if scope == "collection":
            return "", None
        if scope == "folder":
            path = nfc(body.get("path", ""))
            if not path:
                raise plan.PlanError("choose a folder for the plan, or the whole collection folder")
            return path, None
        if scope == "selected":
            ids = [i for i in (_int(x) for x in body.get("unit_ids") or []) if i]
            if not ids:
                raise plan.PlanError("no albums are selected")
            return "", ids
        raise plan.PlanError("say what the plan covers: the whole collection folder, a folder, or the selected albums")

    def plan_scope_counts(self, con, root_id: int, path: str, ids: list[int]) -> dict:
        from .apply import plan
        out = {"collection": plan.count(con, root_id)}
        out["folder"] = plan.count(con, root_id, path) if path else None
        out["selected"] = plan.count(con, root_id, "", ids) if ids else None
        from . import covers
        out["covers"] = len(covers.wanted(con, root_id))        # albums a Fetch covers would look for
        return out

    def plan_view(self, con, plan_id) -> dict | None:
        from .apply import plan
        if not con.execute("SELECT 1 FROM plan WHERE id=?", (plan_id,)).fetchone():
            return None
        p = plan.load(con, plan_id)
        for it in p["items"]:
            f = con.execute("SELECT tags_json, tag_issues_json, relpath FROM file WHERE id=?", (it["file_id"],)).fetchone()
            it["current_tags"] = json.loads(f["tags_json"] or "{}") if f else {}
            it["src_rel"] = f["relpath"] if f else it["src"]
            if it["kind"] == "cover":           # fetched, not one of the collection's files
                it["src_rel"] = f"cover from {(it.get('tags') or {}).get('cover_source') or 'the catalogue'}"
                it["current_tags"] = {}
        probe_dir = Path(p["dest_root"])
        while not probe_dir.exists() and probe_dir != probe_dir.parent:
            probe_dir = probe_dir.parent
        try:
            import shutil
            p["dest_free"] = shutil.disk_usage(probe_dir).free
        except OSError:
            p["dest_free"] = None
        for r in p["runs"]:
            r["summary"] = json.loads(r.pop("summary_json") or "{}")
        from . import retire, settings as _st
        p["retire_allowed"] = _st.retire_allowed(con, p["root_id"])
        p["originals"] = retire.batches(con, [r["id"] for r in p["runs"]])
        return p

    def originals_view(self, con, root_id: int) -> dict:
        """The Originals page: runs whose copies are made and verified (their originals can be set aside), and the
        originals already set aside, for one collection folder. A later step, apart from organizing (review,
        2026-11-30): the ordinary journey ends at a verified organized copy."""
        from . import retire, settings as _st
        runs = []
        for r in con.execute("SELECT r.*, p.dest_root FROM run r JOIN plan p ON p.id=r.plan_id WHERE p.root_id=? "
                             "ORDER BY r.id DESC", (root_id,)):
            r = dict(r)
            r["summary"] = json.loads(r.pop("summary_json") or "{}")
            st = r["summary"].get("states") or {}
            r["verified"] = bool(not r["undone_at"] and r["finished_at"] and (st.get("committed") or st.get("already_existed")))
            runs.append(r)
        batches = retire.batches(con, [r["id"] for r in runs])
        return {"retire_allowed": _st.retire_allowed(con, root_id), "runs": [r for r in runs if r["verified"]],
                "batches": batches, "available": bool(batches or any(r["verified"] for r in runs))}

    def search_again(self, con, body) -> dict:
        from .recognize import search as srch
        uid = _int(body.get("unit_id"))
        u = con.execute("SELECT * FROM unit WHERE id=?", (uid,)).fetchone()
        if not u:
            return {"error": "no such album"}
        try:
            s = srch.parse(u["kind"], body.get("artist", ""), body.get("name", ""), body.get("link", ""))
        except srch.SearchError as e:
            return {"error": str(e)}
        con.execute("UPDATE unit SET search_json=?, status='queued' WHERE id=?", (json.dumps(s, ensure_ascii=False), uid))
        con.commit()
        root = con.execute("SELECT path FROM root WHERE id=?", (u["root_id"],)).fetchone()["path"]
        return self.start_job("recognize_unit", root, str(uid))

    def use_local(self, con, body) -> dict:
        """Add (or rebuild) the album's Local candidate: its own cue sheet, tags or folder name."""
        from .recognize import local
        uid = _int(body.get("unit_id"))
        if not uid or not con.execute("SELECT 1 FROM unit WHERE id=?", (uid,)).fetchone():
            return {"error": "no such album"}
        try:
            cid = local.add(con, uid)
        except (OSError, ValueError) as e:
            con.rollback()
            return {"error": f"could not read the album's own info: {e}"}
        con.commit()
        return {"candidate_id": cid}

    def edit_fields(self, con, body) -> dict:
        uid = _int(body.get("unit_id"))
        d = con.execute("SELECT * FROM decision WHERE unit_id=? AND action='accept'", (uid,)).fetchone()
        if not d:
            return {"error": "accept a release first, then edit its fields"}
        ov = body.get("overrides") or {}
        clean = {}
        for k in ("album", "albumartist"):
            if isinstance(ov.get(k), str) and ov[k].strip():
                clean[k] = ov[k].strip()
        if str(ov.get("year", "")).strip():
            if not str(ov["year"]).strip().isdigit() or not 1000 <= int(ov["year"]) <= 2999:
                return {"error": "year must be a 4-digit number"}
            clean["year"] = int(ov["year"])
        for k in ("disc", "discs"):
            v = str(ov.get(k, "")).strip()
            if v:
                if not v.isdigit() or not 1 <= int(v) <= 99:
                    return {"error": "disc numbers must be between 1 and 99"}
                clean[k] = int(v)
        if clean.get("disc") and clean.get("discs") and clean["discs"] < clean["disc"]:
            return {"error": f"disc {clean['disc']} cannot be part of a {clean['discs']}-disc set"}
        cue_nos = {r[0] for r in con.execute("SELECT cue_track FROM cand_cue_track WHERE candidate_id=?",
                                             (d["candidate_id"],))}
        cue_titles = {str(int(k)): v.strip() for k, v in (ov.get("cue_titles") or {}).items()
                      if str(k).isdigit() and int(k) in cue_nos and isinstance(v, str) and v.strip()}
        if cue_titles:
            clean["cue_titles"] = cue_titles
        # per-track artist (a duet, a compilation): kept as typed, like every edit
        cue_artists = {str(int(k)): v.strip() for k, v in (ov.get("cue_artists") or {}).items()
                       if str(k).isdigit() and int(k) in cue_nos and isinstance(v, str) and v.strip()}
        if cue_artists:
            clean["cue_artists"] = cue_artists
        ids = set(json.loads(con.execute("SELECT file_ids FROM unit WHERE id=?", (uid,)).fetchone()[0]))
        titles = {str(int(k)): v.strip() for k, v in (ov.get("titles") or {}).items()
                  if str(k).isdigit() and int(k) in ids and isinstance(v, str) and v.strip()}
        if titles:
            clean["titles"] = titles
        artists = {str(int(k)): v.strip() for k, v in (ov.get("artists") or {}).items()
                   if str(k).isdigit() and int(k) in ids and isinstance(v, str) and v.strip()}
        if artists:
            clean["artists"] = artists
        con.execute("UPDATE decision SET overrides_json=? WHERE unit_id=?",
                    (json.dumps(clean, ensure_ascii=False) if clean else None, uid))
        con.commit()
        return {"ok": True, "overrides": clean}

    def bulk_accept(self, con, body) -> dict:
        """Accept the top candidate of every undecided album in a folder whose status is one
        of the given confidences (only 'ready' and 'likely' are allowed)."""
        from .recognize import results
        from .recognize.results import release_key
        wanted = set(body.get("confidences") or [])
        if not wanted or not wanted <= {"ready", "likely"}:
            return {"error": "bulk accept is only for Ready and Likely albums"}
        root = os.path.abspath(body.get("root", ""))
        if root not in self.roots:
            return {"error": "not a configured root"}
        rid = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()["id"]
        n = 0
        only = {_int(i) for i in body["only_ids"]} if body.get("only_ids") is not None else None
        for u in results.units(con, rid, nfc(body.get("path", ""))):
            if only is not None and u["id"] not in only:
                continue    # a filtered list: act only on the albums the user sees
            if u["decision"] is None and u["confidence"] in wanted and u["top"] and u["presence"] == "here":
                cid = u["top"]["id"]
                con.execute("INSERT OR REPLACE INTO decision(unit_id, action, candidate_id, decided_at, release_key) "
                            "VALUES(?, 'accept', ?, ?, ?)", (u["id"], cid, time.time(), release_key(con, cid)))
                n += 1
        con.commit()
        return {"accepted": n}

    BULK_LOCAL = {"no_match", "weak"}
    BULK_SKIP = {"no_match", "weak", "needs_review"}

    def bulk(self, con, body) -> dict:
        """Actions on many albums at once.

        Folder-wide (no `unit_ids`): only UNDECIDED albums are touched (decisions already made are
        never changed):
          local         add own info (cue sheet / tags / names) to No match + Weak albums
          accept_local  accept the own info of albums that have it
          skip          skip albums whose status is in `confidences` (No match / Weak / Needs review)
        Selected (`unit_ids`, chosen by the user in the table): the action applies to exactly
        those albums, replacing an earlier decision:
          accept_top    accept the best online candidate
          own_info      add own info if needed and accept it
          skip          skip
          clear         remove the decision"""
        from .recognize import local, results
        from .recognize.results import release_key
        action = body.get("action")
        root = os.path.abspath(body.get("root", ""))
        if root not in self.roots:
            return {"error": "not a configured root"}
        rid = con.execute("SELECT id FROM root WHERE path=?", (nfc(root),)).fetchone()["id"]
        now = time.time()
        done, failed = 0, []
        if body.get("unit_ids") is not None:
            if action not in ("accept_top", "own_info", "skip", "clear"):
                return {"error": "unknown action for selected albums"}
            ids = {_int(i) for i in body["unit_ids"]} - {None}
            for u in results.units(con, rid, nfc(body.get("path", ""))):
                if u["id"] not in ids:
                    continue
                if action == "clear":
                    con.execute("DELETE FROM decision WHERE unit_id=?", (u["id"],))
                elif action == "skip":
                    con.execute("INSERT OR REPLACE INTO decision(unit_id, action, candidate_id, decided_at) "
                                "VALUES(?, 'skip', NULL, ?)", (u["id"], now))
                elif action == "accept_top":
                    if not u["top"]:
                        failed.append(f"{u['label']}: no online candidate")
                        continue
                    if (u.get("evidence") or {}).get("different_album"):
                        failed.append(f"{u['label']}: the top match looks like a different album; open it to decide")
                        continue
                    con.execute("INSERT OR REPLACE INTO decision(unit_id, action, candidate_id, decided_at, release_key) "
                                "VALUES(?, 'accept', ?, ?, ?)", (u["id"], u["top"]["id"], now, release_key(con, u["top"]["id"])))
                elif action == "own_info":
                    if u["status"] != "done":
                        failed.append(f"{u['label']}: not recognized yet")
                        continue
                    try:
                        cid = u["local"]["id"] if u["local"] else local.add(con, u["id"])
                    except (OSError, ValueError) as e:
                        failed.append(f"{u['label']}: {e}")
                        continue
                    con.execute("INSERT OR REPLACE INTO decision(unit_id, action, candidate_id, decided_at, release_key) "
                                "VALUES(?, 'accept', ?, ?, 'local')", (u["id"], cid, now))
                con.execute("UPDATE unit SET notice=NULL WHERE id=?", (u["id"],))
                done += 1
            con.commit()
            return {"done": done, "failed": failed[:20], "n_failed": len(failed)}
        wanted = set(body.get("confidences") or [])
        if action == "skip" and (not wanted or not wanted <= self.BULK_SKIP):
            return {"error": "bulk skip is only for No match, Weak and Needs review albums"}
        if action not in ("local", "accept_local", "skip"):
            return {"error": "unknown bulk action"}
        only = {_int(i) for i in body["only_ids"]} if body.get("only_ids") is not None else None
        for u in results.units(con, rid, nfc(body.get("path", ""))):
            if u["decision"] is not None or u["status"] != "done":
                continue
            if u["presence"] != "here":     # files not found (or set aside): a folder-wide action leaves it as it was
                continue
            if only is not None and u["id"] not in only:
                continue    # a filtered list: act only on the albums the user sees
            if action == "local" and u["confidence"] in self.BULK_LOCAL and not u["local"]:
                try:
                    local.add(con, u["id"])
                    done += 1
                except (OSError, ValueError) as e:
                    failed.append(f"{u['label']}: {e}")
            elif action == "accept_local" and u["local"]:
                con.execute("INSERT INTO decision(unit_id, action, candidate_id, decided_at, release_key) "
                            "VALUES(?, 'accept', ?, ?, 'local')", (u["id"], u["local"]["id"], now))
                con.execute("UPDATE unit SET notice=NULL WHERE id=?", (u["id"],))
                done += 1
            elif action == "skip" and u["confidence"] in wanted:
                con.execute("INSERT INTO decision(unit_id, action, candidate_id, decided_at) "
                            "VALUES(?, 'skip', NULL, ?)", (u["id"], now))
                done += 1
        con.commit()
        return {"done": done, "failed": failed[:20], "n_failed": len(failed)}

    def decide(self, con, body) -> dict:
        """Save a review decision immediately (Accept a candidate, or Skip)."""
        uid, action = _int(body.get("unit_id")), body.get("action")
        if action not in ("accept", "skip", "clear") or not uid:
            return {"error": "bad decision"}
        if action == "clear":
            con.execute("DELETE FROM decision WHERE unit_id=?", (uid,))
        else:
            cid = _int(body.get("candidate_id")) if action == "accept" else None
            if action == "accept" and not con.execute(
                    "SELECT 1 FROM candidate WHERE id=? AND unit_id=?", (cid, uid)).fetchone():
                return {"error": "candidate does not belong to this album"}
            if action == "accept" and body.get("confirm_different") is not True:
                why = self._different_album(con, uid, cid)
                if why:     # the trial's lesson: never accepted with one key press; the window asks, then sends it again
                    return {"error": "this looks like a different album", "confirm": "different_album", "why": why}
            from .recognize.results import release_key
            key = release_key(con, cid) if action == "accept" else None
            prev = con.execute("SELECT candidate_id, overrides_json FROM decision WHERE unit_id=?", (uid,)).fetchone()
            keep = prev["overrides_json"] if prev and action == "accept" and prev["candidate_id"] == cid else None
            con.execute("INSERT OR REPLACE INTO decision(unit_id, action, candidate_id, decided_at, release_key, "
                        "overrides_json) VALUES(?,?,?,?,?,?)", (uid, action, cid, time.time(), key, keep))
            con.execute("UPDATE unit SET notice=NULL WHERE id=?", (uid,))
        con.commit()
        return {"ok": True}

    def _different_album(self, con, uid: int, cid: int) -> dict | None:
        """Why this candidate looks like another album, or None. Own info is never "different"."""
        from .recognize import results
        d = results.unit_detail(con, uid)
        c = next((c for c in (d or {}).get("candidates", []) if c["id"] == cid), None)
        if not c or c.get("source") == "Local" or not c["evidence"]["different_album"]:
            return None
        return {"album": c.get("album"), "artist": c.get("artist"), "label": d["label"], "folder": d["folder"],
                "artist_check": c["evidence"]["artist"], "numbers_differ": c["evidence"]["numbers_differ"]}

    def start_scan(self, root: str, path: str = "") -> dict:  # kept for callers/tests
        return self.start_job("scan", root, path)


def make_handler(app: App, port_ref: dict):
    class H(BaseHTTPRequestHandler):
        server_version = "MusicSteward"

        def log_message(self, fmt, *args):  # quiet
            pass

        # ---- guards ---------------------------------------------------
        def _host_ok(self):
            host = self.headers.get("Host", "")
            return host in (f"127.0.0.1:{port_ref['port']}", f"localhost:{port_ref['port']}")

        def _authed(self):
            cookie = self.headers.get("Cookie", "")
            return re.search(r"(?:^|;\s*)mlt_session=" + re.escape(app.session) + r"(?:;|$)", cookie)

        def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode())

        # ---- routes ---------------------------------------------------
        def do_GET(self):
            if not self._host_ok():
                return self._send(HTTPStatus.FORBIDDEN, b"bad host")
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/" and q.get("token") is not None:
                if not secrets.compare_digest(q["token"], app.token):
                    return self._send(HTTPStatus.FORBIDDEN, b"bad token")
                return self._send(HTTPStatus.SEE_OTHER, b"", headers={
                    "Location": "/",
                    "Set-Cookie": f"mlt_session={app.session}; HttpOnly; SameSite=Strict; Path=/"})
            if not self._authed():
                return self._send(HTTPStatus.UNAUTHORIZED,
                                  b"Open the URL printed by `music-steward serve`.", "text/plain")
            if u.path in ("/", "/index.html"):
                return self._static("index.html")
            if u.path.startswith("/static/"):
                return self._static(u.path[len("/static/"):])
            con = app.con()
            try:
                if u.path == "/api/state":
                    roots = app.roots_info(con)
                    shown = [r["root_id"] for r in roots if r["root_id"]]
                    rid = _int(q.get("root_id"))
                    if rid not in shown:            # a hidden (or unknown) folder is not shown: the first one instead
                        rid = shown[0] if shown else None
                    from . import settings as _st
                    from .environment import ffmpeg_found
                    return self._json({"roots": roots, "root_id": rid, "dest": _st.get(con, "dest") or app.dest,
                                       "ffmpeg": ffmpeg_found(),
                                       "summary": app.summary(con, rid) if rid else None,
                                       "scan": app.scan_state})
                if u.path == "/api/job":                                    # the running job only: cheap, polled
                    return self._json({"scan": app.scan_state})
                if u.path == "/api/settings":
                    return self._json(app.settings_view(con))
                if u.path == "/api/history":                                # one readable list; changes nothing
                    from . import history
                    return self._json(history.lines(con, _int(q.get("root_id")), _int(q.get("unit_id"))))
                if u.path in ("/api/archive_plan", "/api/delete_plan"):    # previews: change nothing
                    from . import retire
                    try:
                        return self._json(retire.archive_preview(con, _int(q.get("batch")), q.get("target", ""))
                                          if u.path == "/api/archive_plan" else retire.delete_preview(con, _int(q.get("batch"))))
                    except retire.RetireError as e:
                        return self._json({"error": str(e)})
                if u.path == "/api/collection_check":                       # Change path, the dry run: changes nothing
                    from . import collection
                    try:
                        return self._json(collection.check(con, _int(q.get("root_id")), q.get("path", ""), app.scan_state))
                    except collection.CollectionError as e:
                        return self._json({"error": str(e)})
                if u.path == "/api/collection_add_check":                   # Add, the dry run: changes nothing
                    from . import collection
                    return self._json(collection.check_add(con, q.get("path", "")))
                if u.path == "/api/report":                                 # the overview: changes nothing
                    from . import report
                    rid = _int(q.get("root_id"))
                    if not con.execute("SELECT 1 FROM root WHERE id=?", (rid,)).fetchone():
                        return self._json({"error": "no such collection folder"}, 404)
                    return self._json(report.overview(con, rid, app.summary(con, rid)))
                if u.path == "/api/not_found":                              # what Remove… would remove: changes nothing
                    from . import notfound
                    return self._json(notfound.removable(con, _int(q.get("root_id")), q.get("path", "")))
                if u.path == "/api/check_folder":                           # changes nothing
                    from . import folders
                    return self._json(folders.check_folder(con, q.get("path", ""), q.get("purpose", "destination")))
                if u.path == "/api/retire_plan":          # the dry run: changes nothing
                    from . import retire
                    try:
                        return self._json(retire.dry_run(con, _int(q.get("run"))))
                    except retire.RetireError as e:
                        return self._json({"error": str(e)})
                m = re.fullmatch(r"/api/i18n/([A-Za-z-]{2,10})", u.path)
                if m:
                    from . import i18n
                    lang = {k.lower(): k for k in i18n.LANGUAGES}.get(m.group(1).lower())
                    return self._json(i18n.dictionary(lang) if lang else {}) if lang else self._json({}, 404)
                if u.path == "/api/search":
                    from . import search as srch_index
                    return self._json(srch_index.query(con, q.get("q", "")[:100], _int(q.get("root_id"))))
                if u.path == "/api/folders":
                    return self._json(app.folders(con, _int(q["root_id"]), q.get("path", "")))
                if u.path == "/api/files":
                    flt = q.get("filter") or None
                    if flt and flt not in audit.FILTERS:
                        return self._json({"error": "unknown filter"}, 400)
                    return self._json(app.files(con, _int(q["root_id"]), q.get("path", ""), flt, q=q.get("q", "")[:100]))
                if u.path == "/api/units":
                    from .recognize import results
                    us = results.units(con, _int(q["root_id"]), q.get("path", ""))
                    from . import trial as _trial
                    in_trial = _trial.unit_ids()
                    for x in us:
                        x["trial"] = x["id"] in in_trial         # the album list's "Trial set" filter
                    if q.get("q"):   # "Filter this list": the album, its folder, matched and own names
                        from .search import matcher
                        hit = matcher(q["q"][:100])
                        us = [x for x in us if hit(x["label"], x["folder"].rsplit("/", 1)[-1],
                                                   *((x["top"] or {}).get(k) for k in ("album", "artist")),
                                                   *((x.get("local") or {}).get(k) for k in ("album", "artist")))]
                    return self._json(us)
                if u.path == "/api/originals":
                    rid = _int(q.get("root_id"))
                    if not rid or not con.execute("SELECT 1 FROM root WHERE id=?", (rid,)).fetchone():
                        return self._json({"error": "not found"}, 404)
                    return self._json(app.originals_view(con, rid))
                if u.path == "/api/plan_scope":
                    rid = _int(q.get("root_id"))
                    if not rid or not con.execute("SELECT 1 FROM root WHERE id=?", (rid,)).fetchone():
                        return self._json({"error": "not found"}, 404)
                    ids = [i for i in (_int(x) for x in (q.get("ids") or "").split(",") if x) if i]
                    return self._json(app.plan_scope_counts(con, rid, nfc(q.get("path", "")), ids))
                if u.path == "/api/plans":
                    return self._json([dict(r) for r in con.execute(
                        "SELECT id, created_at, dest_root, scope, summary_json FROM plan ORDER BY id DESC LIMIT 20")])
                m = re.fullmatch(r"/api/plan/(\d+)", u.path)
                if m:
                    d = app.plan_view(con, int(m.group(1)))
                    return self._json(d) if d else self._json({"error": "not found"}, 404)
                m = re.fullmatch(r"/api/unit/(\d+)", u.path)
                if m:
                    from .recognize import results
                    from . import history
                    from .recognize.units import gone_units
                    d = results.unit_detail(con, int(m.group(1)))
                    if d:
                        d["history"] = history.lines(con, unit_id=int(m.group(1)), limit=20)
                        d["presence"] = gone_units(con, d["root_id"]).get(d["id"], "here")   # here | retired | not_found
                    return self._json(d) if d else self._json({"error": "not found"}, 404)
                m = re.fullmatch(r"/api/file/(\d+)", u.path)
                if m:
                    d = app.file_detail(con, int(m.group(1)))
                    return self._json(d) if d else self._json({"error": "not found"}, 404)
                m = re.fullmatch(r"/api/preview/(\d+)", u.path)
                if m:
                    try:
                        start = float(q["start"]) if q.get("start") else None
                        dur = float(q["dur"]) if q.get("dur") else None
                    except ValueError:
                        return self._json({"error": "bad start/dur"}, 400)
                    try:
                        p = app.preview_path(con, int(m.group(1)), start, dur)
                    except Exception as e:  # noqa: BLE001 -- conversion failed: say why, no traceback
                        return self._json({"error": f"preview failed: {e}"}, 500)
                    if not p:
                        return self._send(HTTPStatus.NOT_FOUND, b"")
                    return self._range(p)
                m = re.fullmatch(r"/api/audio/(\d+)", u.path)
                if m:
                    p = app.audio_path(con, int(m.group(1)))
                    if not p:
                        return self._send(HTTPStatus.NOT_FOUND, b"")
                    return self._range(p)
                return self._json({"error": "no such endpoint"}, 404)
            finally:
                con.close()

        def do_POST(self):
            if not self._host_ok() or not self._authed():
                return self._send(HTTPStatus.FORBIDDEN, b"")
            if self.headers.get("X-MLT") != "1":  # simple CSRF guard on top of SameSite
                return self._send(HTTPStatus.FORBIDDEN, b"")
            u = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if u.path == "/api/plan":
                con = app.con()
                try:
                    return self._json(app.make_plan(con, body))
                finally:
                    con.close()
            if u.path in ("/api/apply", "/api/undo", "/api/resume", "/api/retry"):
                kind = u.path.rsplit("/", 1)[1]
                return self._json(app.start_job(kind, "", str(body.get("id", ""))))
            if u.path == "/api/covers":       # reads only the database; writes only to the app's own covers folder
                return self._json(app.start_job("covers", str(body.get("root", ""))))
            if u.path in ("/api/archive", "/api/delete"):
                kind = u.path.rsplit("/", 1)[1]
                extra = ({"target": str(body.get("target", ""))} if kind == "archive" else
                         {"typed": str(body.get("typed", "")),
                          "acks": {"no_backup": body.get("ack_no_backup") is True, "checked": body.get("ack_checked") is True}})
                return self._json(app.start_job(kind, "", str(body.get("id", "")), extra))
            if u.path in ("/api/retire", "/api/retire_resume", "/api/restore"):
                kind = u.path.rsplit("/", 1)[1]
                if kind == "retire" and body.get("ack") is not True:
                    return self._json({"error": "retiring needs the confirmation (the tick) from the dialog"})
                return self._json(app.start_job(kind, "", str(body.get("id", ""))))
            if u.path in ("/api/bulk_accept", "/api/bulk"):
                con = app.con()
                try:
                    return self._json(app.bulk_accept(con, body) if u.path == "/api/bulk_accept"
                                      else app.bulk(con, body))
                finally:
                    con.close()
            if u.path in ("/api/search", "/api/edit", "/api/local"):
                con = app.con()
                try:
                    return self._json(app.search_again(con, body) if u.path == "/api/search"
                                      else app.use_local(con, body) if u.path == "/api/local"
                                      else app.edit_fields(con, body))
                finally:
                    con.close()
            if u.path == "/api/decision":
                con = app.con()
                try:
                    return self._json(app.decide(con, body))
                finally:
                    con.close()
            if u.path == "/api/settings":
                con = app.con()
                try:
                    return self._json(app.save_settings(con, body))
                finally:
                    con.close()
            if u.path == "/api/remove_not_found":
                con = app.con()
                try:
                    return self._json(app.remove_not_found(con, body))
                finally:
                    con.close()
            if u.path in ("/api/collection_add", "/api/collection_hidden"):
                con = app.con()
                try:
                    return self._json(app.add_collection(con, body) if u.path == "/api/collection_add"
                                      else app.hide_collection(con, body))
                finally:
                    con.close()
            if u.path == "/api/collection_path":
                con = app.con()
                try:
                    return self._json(app.change_path(con, body))
                finally:
                    con.close()
            if u.path == "/api/stop":
                return self._json(app.stop_job())
            if u.path in ("/api/scan", "/api/hash", "/api/recognize"):
                kind = u.path.rsplit("/", 1)[1]
                return self._json(app.start_job(kind, body.get("root", ""), body.get("path", "")))
            return self._json({"error": "no such endpoint"}, 404)

        def _static(self, name):
            p = (WEB / name).resolve()
            if not str(p).startswith(str(WEB.resolve())) or not p.is_file():
                return self._send(HTTPStatus.NOT_FOUND, b"")
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, p.read_bytes(), ctype, headers={
                "Content-Security-Policy": "default-src 'self'; media-src 'self'; img-src 'self' data:; "
                                           "style-src 'self' 'unsafe-inline'; "
                                           "script-src 'self'; frame-ancestors 'none'"})

        def _range(self, path):
            size = os.path.getsize(path)
            ctype = AUDIO_MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            code = 200
            if rng:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
                if not m:
                    return self._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"")
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                # exactly the bytes asked for: Apple's media engine (the Mac window) asks for a whole 25 MB FLAC at
                # once and stalled silently when it got an 8 MB piece; it is sent in 64 KB chunks either way
                end = min(end, size - 1)
                if start > end:
                    return self._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"")
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(path, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    left -= len(chunk)

    return H


def _int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def serve(db_path: str, roots: list[str], port: int = 0, open_browser: bool = True, dest: str | None = None):
    from . import single
    me = single.acquire(db_path)
    if me is None:          # one window or server per database (see single.py)
        single.ask_to_show(db_path)
        raise SystemExit("Music Steward is already open on this database (a window or another `serve`).")
    try:
        return _serve(db_path, roots, port, open_browser, dest)
    finally:
        me.close()


def _serve(db_path: str, roots: list[str], port: int, open_browser: bool, dest: str | None):
    app = App(db_path, roots, dest)
    port_ref = {"port": port}
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, port_ref))
    port_ref["port"] = httpd.server_address[1]
    url = f"http://127.0.0.1:{port_ref['port']}/?token={app.token}"
    print(f"Music Steward is running at:\n  {url}\n(Ctrl-C to stop)", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return app, httpd
