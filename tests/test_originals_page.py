"""Setting originals aside, archiving and deleting are a later step on their own page, apart from organizing (review,
2026-11-30: they widened the product from "make a safe organized copy" to "remove the originals" and weakened the
first trust message). The checks of ADR 0003 are unchanged; only where the actions are offered moves."""
from pathlib import Path

from music_steward import report, retire
from music_steward.server import App

from .conftest import needs_ffmpeg
from .test_apply import accepted  # noqa: F401  (fixture)
from .test_retire import applied  # noqa: F401  (fixture)

WEB = Path(__file__).resolve().parents[1] / "music_steward/web"


def _app(con, lib):
    return App(con.execute("PRAGMA database_list").fetchone()[2], [str(lib)])


@needs_ffmpeg
def test_nothing_to_offer_before_a_copy_is_verified(accepted, con):  # noqa: F811
    lib, dest = accepted
    o = _app(con, lib).originals_view(con, 1)
    assert o == {"retire_allowed": False, "runs": [], "batches": [], "available": False}


@needs_ffmpeg
def test_a_verified_copy_then_originals_set_aside(applied, con):  # noqa: F811
    lib, dest, run = applied
    app = _app(con, lib)
    o = app.originals_view(con, 1)
    assert o["available"] and o["retire_allowed"] and [r["id"] for r in o["runs"]] == [run]
    assert o["runs"][0]["dest_root"] and o["runs"][0]["plan_id"]
    retire.retire(con, run)
    o = app.originals_view(con, 1)
    assert len(o["batches"]) == 1 and o["batches"][0]["moved"] == 4 and o["batches"][0]["run_id"] == run
    parked = next(ln for s in report.overview(con, 1)["sections"] for ln in s["lines"] if ln["key"] == "parked")
    assert parked["go"] == {"originals": True}                            # the Overview leads to the Originals page


def _js(name):
    return (WEB / name).read_text(encoding="utf-8")


def test_the_plan_page_offers_no_originals_actions():
    js = _js("plan.js")
    plan_page = js[js.index("async function renderPlan(id)"):js.index("// ---- apply progress")]
    assert "retireDialog(" not in plan_page and "deleteDialog(" not in plan_page and "originalsCard(" not in plan_page
    assert '"Originals →"' in plan_page and "Copied and verified" in plan_page


def test_delete_sits_under_free_up_space_on_the_originals_page():
    js = _js("plan.js")
    page = js[js.index("async function renderOriginals()"):]
    card = js[js.index("function originalsCard("):js.index("async function openOriginals()")]
    assert "deleteDialog(" not in card                                  # set-aside list: restore and archive only
    free = page[page.index('"Free up space (advanced)"'):]
    assert page.count("deleteDialog(") == 1 and "deleteDialog(" in free
    assert page.index('h("details", { class: "card" }') < page.index('"Free up space (advanced)"')  # collapsed


def test_the_header_button_appears_only_when_there_is_something_to_do():
    html = _js("index.html")
    assert 'id="originalsBtn" hidden' in html
    assert "!o.available" in _js("app.js")
