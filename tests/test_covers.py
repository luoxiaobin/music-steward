"""Covers: the album folder's own image whatever its name, else a front cover fetched (as its own job) from the
release the album was accepted as. The first trial on a real collection copied no covers at all."""
import json
import threading

import pytest

from music_steward import covers, retire, settings
from music_steward.apply import plan, runner
from music_steward.apply.plan import own_cover

from .conftest import needs_ffmpeg
from .test_apply import accepted  # noqa: F401  (fixture)

JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def test_which_image_is_the_cover():
    assert own_cover(["a/封面.jpg", "a/back.jpg", "a/cd.jpg"]) == "a/封面.jpg"
    assert own_cover(["a/scan01.JPG"]) == "a/scan01.JPG"                   # the only image
    assert own_cover(["a/1.jpg", "a/2.jpg"]) is None                       # can't tell: none
    assert own_cover(["a/x-cover.png", "a/y-cover.jpg"]) is None
    assert own_cover(["a/booklet.pdf"]) is None


@pytest.fixture
def cover_dir(tmp_path, monkeypatch):
    d = tmp_path / "covers"
    monkeypatch.setenv("MLT_COVER_DIR", str(d))
    monkeypatch.setattr(covers, "PAUSE", 0)
    return d


def _no_image(con, lib):
    """The accepted album of test_apply, without its cover.jpg (as in the trial: no image of its own)."""
    for (rel,) in con.execute("SELECT relpath FROM file WHERE kind='image'").fetchall():
        (lib / rel).unlink()
    con.execute("DELETE FROM file WHERE kind='image'")
    con.commit()


@needs_ffmpeg
def test_an_oddly_named_image_is_copied_as_cover(accepted, con):  # noqa: F811
    lib, dest = accepted
    (lib / "Ò¹º½" / "cover.jpg").rename(lib / "Ò¹º½" / "封面.jpg")
    con.execute("UPDATE file SET relpath=replace(relpath,'cover.jpg','封面.jpg'), "
                "fs_relpath=replace(fs_relpath,'cover.jpg','封面.jpg') WHERE kind='image'")
    con.commit()
    p = plan.load(con, plan.build(con, str(dest), 1))
    imgs = [i for i in p["items"] if i["kind"] == "image"]
    assert len(imgs) == 1 and imgs[0]["dest_rel"].endswith("/cover.jpg") and imgs[0]["status"] == "ok"


@needs_ffmpeg
def test_fetch_then_plan_then_copy_then_undo(accepted, con, cover_dir, monkeypatch):  # noqa: F811
    lib, dest = accepted
    _no_image(con, lib)
    asked = []
    monkeypatch.setattr(covers, "_get", lambda url, timeout=20: asked.append(url) or JPEG)
    assert [w["source"] for w in covers.wanted(con, 1)] == ["MusicBrainz"]
    assert covers.fetch(con, 1) == {"albums": 1, "fetched": 1, "no_cover": 0}
    assert asked == ["https://coverartarchive.org/release/alb-1/front-500"]   # the release id, nothing else
    assert covers.wanted(con, 1) == []                                         # not asked again
    p = plan.load(con, plan.build(con, str(dest), 1))
    cov = [i for i in p["items"] if i["kind"] == "cover"]
    assert len(cov) == 1 and cov[0]["dest_rel"].endswith("/cover.jpg") and cov[0]["status"] == "ok"
    res = runner.apply(con, p["id"], journal_root=dest.parent / "j")
    copied = dest / cov[0]["dest_rel"]
    assert copied.read_bytes() == JPEG and res["states"].get("committed", 0) >= 3
    # Retire never treats a fetched cover as one of the originals
    settings.set_retire_allowed(con, 1, True)
    r = retire.retire(con, res["run"])
    assert (cover_dir / "musicbrainz-alb-1.jpg").exists() and r
    runner.undo(con, res["run"])
    assert not copied.exists()


def test_a_release_without_cover_is_remembered(accepted, con, cover_dir, monkeypatch):  # noqa: F811
    lib, dest = accepted
    _no_image(con, lib)
    monkeypatch.setattr(covers, "_get", lambda url, timeout=20: b"<html>not found</html>")
    assert covers.fetch(con, 1) == {"albums": 1, "fetched": 0, "no_cover": 1}
    assert covers.wanted(con, 1) == []                                         # for 30 days
    assert not any(p.suffix in (".jpg", ".png") for p in cover_dir.iterdir())


def test_deezer_and_what_is_never_fetched(con, cover_dir, monkeypatch):
    from .test_review_safety import _album, _cand
    con.execute("INSERT INTO root(path, added_at) VALUES('/music', 0)")
    dz = _album(con, "Pop/Band - Album", 4, artist="Band")
    cid = _cand(con, dz, "Album", "Band", source="Deezer")
    own = _album(con, "Pop/Band - Own", 4, artist="Band")
    lid = _cand(con, own, "Own", "Band", source="Local")
    for u, c in ((dz, cid), (own, lid)):
        con.execute("INSERT INTO decision(unit_id, action, candidate_id, decided_at) VALUES(?, 'accept', ?, 0)", (u, c))
    con.commit()
    calls = []

    def fake(url, timeout=20):
        calls.append(url)
        return json.dumps({"cover_xl": "https://cdn.example/x.png"}).encode() if "api.deezer.com" in url else PNG
    monkeypatch.setattr(covers, "_get", fake)
    assert [w["unit_id"] for w in covers.wanted(con, 1)] == [dz]               # own info has no release
    covers.fetch(con, 1)
    assert calls == [f"https://api.deezer.com/album/alb-{dz}-0", "https://cdn.example/x.png"]
    assert covers.path_for("Deezer", f"alb-{dz}-0").suffix == ".png"


def test_a_stopped_fetch_keeps_what_it_has(con, cover_dir, monkeypatch):
    from .test_review_safety import _album, _cand
    con.execute("INSERT INTO root(path, added_at) VALUES('/music', 0)")
    for i in range(3):
        u = _album(con, f"Pop/A{i}", 4, artist="Band")
        c = _cand(con, u, f"A{i}", "Band")
        con.execute("INSERT INTO decision(unit_id, action, candidate_id, decided_at) VALUES(?, 'accept', ?, 0)", (u, c))
    con.commit()
    stop = threading.Event()
    monkeypatch.setattr(covers, "_get", lambda url, timeout=20: (stop.set(), JPEG)[1])
    assert covers.fetch(con, 1, stop=stop)["fetched"] == 1
    assert len(covers.wanted(con, 1)) == 2                                     # the rest next time
