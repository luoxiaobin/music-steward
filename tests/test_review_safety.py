"""Safer review: a candidate whose title and artist (or volume number) are another album's is flagged, never Likely,
never accepted in bulk, and accepted alone only after an explicit confirmation. The first trial on a real collection
accepted 8 of 19 albums under another album's name and kept them through a second review. (Names here are made up.)"""
import json

import pytest

from music_steward.recognize import results
from music_steward.server import App

from .test_trial import _album


def _cand(con, uid, album, artist, *, distance=0.12, fp=0, rank=0, source="MusicBrainz"):
    n = len(json.loads(con.execute("SELECT file_ids FROM unit WHERE id=?", (uid,)).fetchone()[0]))
    cid = con.execute("INSERT INTO candidate(unit_id, rank, source, album_id, album, artist, year, mediums, distance, "
                      "fingerprint_agrees, n_mapped) VALUES(?,?,?,?,?,?,2001,1,?,?,?)",
                      (uid, rank, source, f"alb-{uid}-{rank}", album, artist, distance, fp, n)).lastrowid
    con.execute("UPDATE unit SET status='done' WHERE id=?", (uid,))
    con.commit()
    return cid


@pytest.fixture
def music(con):
    con.execute("INSERT INTO root(path, added_at) VALUES('/music', 0)")
    con.commit()
    return con


def _unit(con, uid):
    return next(u for u in results.units(con, 1) if u["id"] == uid)


def test_another_artist_and_another_title_is_a_different_album(music):
    uid = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    _cand(music, uid, "Lontano da qui", "Ape")
    u = _unit(music, uid)
    assert u["evidence"]["artist"] == "differs" and u["evidence"]["different_album"]
    assert u["confidence"] == "no_match"                     # was Likely: close on paper, every track mapped


def test_the_audio_confirming_it_wins_over_the_names(music):
    uid = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    _cand(music, uid, "Lontano da qui", "Ape", distance=0.05, fp=6)
    assert _unit(music, uid)["confidence"] == "ready"


@pytest.mark.parametrize("ours, theirs", [("關正傑", "关正杰"), ("Beyoncé", "Beyonce"), ("歌手甲 & 歌手乙", "歌手乙")])
def test_one_script_no_accents_and_each_singer_count_as_the_same_artist(music, ours, theirs):
    uid = _album(music, "Pop/Some Album", 8, artist=ours)
    _cand(music, uid, "Another Name Entirely", theirs)
    u = _unit(music, uid)
    assert u["evidence"]["artist"] == "agrees" and not u["evidence"]["different_album"]
    assert u["confidence"] == "likely"


def test_various_artists_agree_with_a_compilation(music):
    uid = _album(music, "合辑/金曲精选", 10, artists=["歌手甲", "歌手乙", "歌手丙", "歌手丁"])
    _cand(music, uid, "Hits of the Year", "Various Artists")
    assert _unit(music, uid)["evidence"]["artist"] == "agrees"
    uid2 = _album(music, "合辑/群星 - 老歌", 10, artist="群星")
    _cand(music, uid2, "Old Songs", "群星")
    assert _unit(music, uid2)["evidence"]["artist"] == "agrees"


def test_nothing_to_compare_with_is_not_a_warning(music):
    uid = _album(music, "unknown/folder", 6, artist="")
    _cand(music, uid, "Whatever", "Somebody")
    u = _unit(music, uid)
    assert u["evidence"]["artist"] == "unknown" and not u["evidence"]["different_album"]


def test_another_volume_of_the_same_series_is_a_different_album(music):
    uid = _album(music, "发烧/测试天碟5ape", 8, artist="群星", label="测试天碟5")
    _cand(music, uid, "测试天碟4", "群星")
    u = _unit(music, uid)
    assert u["evidence"]["numbers_differ"] and u["evidence"]["different_album"] and u["confidence"] == "no_match"
    assert results._volume_numbers("精选.cd2") == {"2"} and results._volume_numbers("Greatest Hits CD2") == {"2"}
    assert results._volume_numbers("Live 1994") == set()     # a year is not a volume


def test_garbled_artist_tags_are_compared_repaired(music):
    uid = _album(music, "mp3/x", 6, artist="ºìÏßÅ®",
                 issues=[{"field": "artist", "proposal": "红线女"}])
    _cand(music, uid, "Lontano da qui", "红线女")
    assert _unit(music, uid)["evidence"]["artist"] == "agrees"


def test_own_info_is_never_a_different_album(music):
    uid = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    cid = _cand(music, uid, "Totally Else", "Nobody", source="Local")
    d = results.unit_detail(music, uid)
    assert not next(c for c in d["candidates"] if c["id"] == cid)["evidence"]["different_album"]


@pytest.fixture
def app(music, tmp_path):
    return App(music.execute("PRAGMA database_list").fetchone()[2], ["/music"])


def test_accepting_one_asks_first_then_accepts(music, app):
    uid = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    cid = _cand(music, uid, "Lontano da qui", "Ape")
    r = app.decide(music, {"unit_id": uid, "action": "accept", "candidate_id": cid})
    assert r["confirm"] == "different_album" and r["why"]["artist"] == "Ape" and r["why"]["label"] == "粤剧选段"
    assert music.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 0
    assert app.decide(music, {"unit_id": uid, "action": "accept", "candidate_id": cid, "confirm_different": True}) \
        == {"ok": True}
    u = _unit(music, uid)
    assert u["decision"]["source"] == "MusicBrainz" and u["decision"]["album"] == "Lontano da qui"


def test_a_right_match_is_accepted_without_a_question(music, app):
    uid = _album(music, "Pop/Phil Collins - Hits", 8, artist="Phil Collins")
    cid = _cand(music, uid, "Hits", "Phil Collins")
    assert app.decide(music, {"unit_id": uid, "action": "accept", "candidate_id": cid}) == {"ok": True}


def test_bulk_actions_leave_a_different_album_to_the_owner(music, app):
    bad = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    _cand(music, bad, "Lontano da qui", "Ape", distance=0.05)
    good = _album(music, "Pop/Phil Collins - Hits", 8, artist="Phil Collins")
    _cand(music, good, "Hits", "Phil Collins", distance=0.05)
    assert app.bulk_accept(music, {"root": "/music", "confidences": ["ready", "likely"]}) == {"accepted": 1}
    assert {r[0] for r in music.execute("SELECT unit_id FROM decision")} == {good}
    music.execute("DELETE FROM decision")
    music.commit()
    r = app.bulk(music, {"root": "/music", "action": "accept_top", "unit_ids": [bad, good]})
    assert r["done"] == 1 and "different album" in r["failed"][0]
    assert {r[0] for r in music.execute("SELECT unit_id FROM decision")} == {good}


def test_a_latin_name_must_be_a_whole_word_of_the_folder(music):
    """The trial's opera was accepted as an album by "Ape": "ape" is inside the folder name "Ape.Flac"."""
    uid = _album(music, "Ape.Flac/粤剧-选段", 4, artist="红线女", label="粤剧-选段")
    _cand(music, uid, "Lontano da qui", "Ape")
    assert _unit(music, uid)["evidence"]["different_album"]
    for folder, tag in (("Rock/Ape - Live", ""), ("Ape.Flac/Live", "Ape")):
        ok = _album(music, folder, 6, artist=tag)
        _cand(music, ok, "Live in Town", "Ape")
        assert _unit(music, ok)["evidence"]["artist"] == ("agrees" if tag else "unknown")   # a band called Ape
    ok = _album(music, "Rock/Phil Collins - Hits", 6, artist="")
    _cand(music, ok, "Hits", "Phil Collins")
    assert _unit(music, ok)["evidence"]["artist"] == "agrees"
    assert results._volume_numbers("舞台5CD之五") == {"5"} and results._volume_numbers("第十集") == {"10"}


def test_trial_show_says_what_the_checks_think_of_each_decision(music, tmp_path, monkeypatch, capsys):
    from music_steward import cli, trial
    monkeypatch.setattr(trial, "path", lambda: tmp_path / "trial.json")
    bad = _album(music, "戏曲/粤剧选段", 6, artist="红线女")
    cid = _cand(music, bad, "Lontano da qui", "Ape")
    vol = _album(music, "合辑/舞台5CD之五", 6, artist="歌手甲", label="舞台5CD之五")
    lid = _cand(music, vol, "舞台5CD之二", "歌手甲", source="Local", rank=1)
    for u, c in ((bad, cid), (vol, lid)):
        music.execute("INSERT INTO decision(unit_id, action, candidate_id, decided_at) VALUES(?, 'accept', ?, 0)", (u, c))
    music.commit()
    trial.save(1, [{"category": "garbled", "unit_ids": [bad], "folder": "f", "label": "l", "n": 6},
                   {"category": "surround", "unit_ids": [vol], "folder": "g", "label": "m", "n": 6}])
    cli.main(["--db", music.execute("PRAGMA database_list").fetchone()[2], "trial", "show"])
    out = capsys.readouterr().out
    assert "⚠ different album: another artist, another title" in out
    assert "⚠ own info names another volume than the folder" in out


def test_the_folders_volume_wins_over_the_tags(music):
    """Own info from tags named disc 2 in a folder of disc 5; the tags' label hid it from the check."""
    uid = _album(music, "合辑/舞台5CD之五岁月", 4, artist="歌手甲", label="舞台5CD之二时光")
    _cand(music, uid, "舞台5CD之二时光", "歌手甲", source="Local")
    d = results.unit_detail(music, uid)
    assert d["candidates"][0]["evidence"]["numbers_differ"]


def test_a_variant_character_is_the_same_singer(music):
    uid = _album(music, "Pop/叶倩文 - 珍重", 10, artist="叶倩文")
    _cand(music, uid, "珍重", "葉蒨文")
    assert _unit(music, uid)["evidence"]["artist"] == "agrees"
    other = _album(music, "Pop/关正杰 - 精选", 10, artist="关正杰")
    _cand(music, other, "精选", "關淑怡")
    ev = _unit(music, other)["evidence"]
    assert ev["artist"] == "differs" and ev["our_artists"] == ["关正杰"]


def test_the_album_screen_warns_about_another_artist():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "music_steward/web/app.js").read_text(encoding="utf-8")
    assert 'ev.artist === "differs") parts.splice(1, 0, h("div", { class: "banner warnbanner" }' in js
    assert 'data(ev.our_artists.join(", "))' in js


def test_a_track_that_will_not_play_falls_back_to_the_mp3_preview():
    """The desktop window played nothing for a FLAC track and said nothing (checked in Chromium: a refused file and a
    file that never answers both end up playing the converted MP3)."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "music_steward/web/app.js").read_text(encoding="utf-8")
    body = js[js.index("const failed = (why, src)"):js.index("const rows = chosen.tracks.map")]
    assert 'src.replace("/api/audio/", "/api/preview/")' in body and "player.readyState < 3" in body
    import re
    assert not re.search(r"\.play\(\)[^\n]*?\.catch\(\(\) => \{\}\)", body)   # a play refusal is never swallowed silently


def test_a_converted_preview_is_never_cut_short_and_says_why_it_failed():
    """APE tracks are converted by FFmpeg; on a NAS that can take longer than 8 s. Only a file sent as it is gets the
    8-second fallback, and a failed conversion shows the server's reason instead of "media error 4"."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "music_steward/web/app.js").read_text(encoding="utf-8")
    body = js[js.index("const failed = (why, src)"):js.index("const rows = chosen.tracks.map")]
    assert 'if (direct) setTimeout(' in body and '"no answer"' in body.split("if (direct) setTimeout(")[1].split("\n")[0]
    assert 'src.startsWith("/api/preview/")) fetch(src' in body and "could not be played: ${j.error}" in body
