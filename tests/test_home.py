"""The app opens on the Overview ("what to do next"), and Ready is accepted apart from Likely (review, 2026-11-30:
Ready is confirmed by the audio, Likely is not -- the first trial accepted Likely albums under another album's name)."""
import json
from pathlib import Path

from music_steward import report
from music_steward.server import App

from .test_review_safety import _album, _cand

JS = (Path(__file__).resolve().parents[1] / "music_steward/web/app.js").read_text(encoding="utf-8")


def _two(con):
    con.execute("INSERT INTO root(path, added_at) VALUES('/music', 0)")
    sure = _album(con, "Pop/Band - Sure", 6, artist="Band")
    _cand(con, sure, "Sure", "Band", distance=0.05, fp=6)
    close = _album(con, "Pop/Band - Close", 6, artist="Band")
    _cand(con, close, "Close", "Band", distance=0.1)
    return sure, close


def test_the_overview_counts_and_offers_them_apart(con):
    _two(con)
    o = report.overview(con, 1)
    nxt = {ln["key"]: ln for ln in o["next"]}
    assert nxt["ready"]["n"] == 1 and nxt["ready"]["go"] == {"albums": "ready"}
    assert nxt["likely"]["n"] == 1 and nxt["likely"]["go"] == {"albums": "likely"}
    keys = [ln["key"] for ln in o["next"]]
    assert keys.index("ready") + 1 == keys.index("likely")                    # Ready first: the safest step
    assert "ready_likely" not in json.dumps(o)


def test_accept_all_ready_leaves_likely_alone(con):
    sure, close = _two(con)
    app = App(con.execute("PRAGMA database_list").fetchone()[2], ["/music"])
    assert app.bulk_accept(con, {"root": "/music", "confidences": ["ready"]}) == {"accepted": 1}
    assert {r[0] for r in con.execute("SELECT unit_id FROM decision")} == {sure}
    assert app.bulk_accept(con, {"root": "/music", "confidences": ["likely"], "only_ids": [close]}) == {"accepted": 1}


def test_the_window_sends_ready_alone_and_likely_only_from_its_list():
    assert "Ready + Likely" not in JS and 'confidences: ["ready", "likely"]' not in JS
    assert 'confidences: ["ready"],' in JS
    likely = JS[JS.index("const likelyShown ="):JS.index("const titleDiffers =")]
    assert 'confidences: ["likely"]' in likely and "only_ids: likelyShown.map(u => u.id)" in likely
    assert 'f === "likely"' in likely                                    # only from the Likely list


def test_the_app_opens_on_the_overview_and_the_workspace_is_one_click_away():
    start = JS[JS.index("(async () => {\n  try { const st = await api(\"/api/settings\")"):]
    assert "if (S.rootId) await openOverview();" in start[:400]
    home = JS[JS.index("async function openOverview("):JS.index('document.getElementById("overviewBtn")')]
    assert 'showPage("home")' in home and '"Folders and albums →"' in home
    views = JS[JS.index('document.querySelectorAll("[data-view]").forEach(b =>'):]
    assert views.index('showPage("review")') < views.index("}));")         # Folders / Albums bring the workspace back
