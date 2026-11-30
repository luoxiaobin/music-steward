"""What a plan covers is chosen and counted, never taken from where the window happens to be (review, 2026-11-30:
arriving from an Overview link, "Scope: (whole root)" took every accepted album of the collection folder)."""
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from music_steward.apply import plan
from music_steward.server import App, make_handler

from .conftest import needs_ffmpeg
from .test_apply import accepted  # noqa: F401  (fixture)
from .test_server import login, req

pytestmark = needs_ffmpeg


def _serve(con, lib):
    app = App(con.execute("PRAGMA database_list").fetchone()[2], [str(lib)])
    ref = {"port": 0}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app, ref))
    ref["port"] = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return app, ref["port"], httpd


def test_the_count_shown_is_what_the_plan_takes(accepted, con):  # noqa: F811
    lib, dest = accepted
    uid = con.execute("SELECT id FROM unit").fetchone()[0]
    folder = con.execute("SELECT folder FROM unit").fetchone()[0]
    assert plan.count(con, 1) == {"albums": 1, "files": 2, "left_out": 0}
    assert plan.count(con, 1, folder)["albums"] == 1 and plan.count(con, 1, "elsewhere")["albums"] == 0
    assert plan.count(con, 1, "", [uid + 1])["albums"] == 0
    con.execute("UPDATE decision SET stale_reason='audio changed'")
    con.commit()
    assert plan.count(con, 1) == {"albums": 0, "files": 0, "left_out": 1}


def test_the_api_needs_a_scope_and_the_confirmed_count(accepted, con):  # noqa: F811
    lib, dest = accepted
    uid = con.execute("SELECT id FROM unit").fetchone()[0]
    app, port, httpd = _serve(con, lib)
    try:
        ck = login(app, port)

        def post(**body):
            return json.loads(req(port, "/api/plan", cookie=ck, method="POST", headers={"X-MLT": "1"},
                                  body=json.dumps({"root": str(lib), "dest": str(dest), **body}))[2])
        assert "say what the plan covers" in post(path="")["error"]                 # never inferred
        assert "choose a folder" in post(scope="folder", path="")["error"]
        assert "no albums are selected" in post(scope="selected", unit_ids=[])["error"]
        assert "changed since the count was shown" in post(scope="collection", expect_albums=5)["error"]
        r = post(scope="selected", unit_ids=[uid], expect_albums=1)
        assert {i["unit_id"] for i in plan.load(con, r["plan_id"])["items"]} == {uid}
        counts = json.loads(req(port, f"/api/plan_scope?root_id=1&path=&ids={uid}", cookie=ck)[2])
        assert counts["collection"]["albums"] == 1 and counts["folder"] is None and counts["selected"]["albums"] == 1
        assert req(port, "/api/plan_scope?root_id=9", cookie=ck)[0] == 404
    finally:
        httpd.shutdown()


def _js(name):
    return (Path(__file__).resolve().parents[1] / "music_steward/web" / name).read_text(encoding="utf-8")


def test_the_plan_screen_asks_and_never_says_root():
    js = _js("plan.js")
    body = js[js.index("async function renderPlanBuilder("):js.index("function tagDiff(")]
    assert 'S.path || "(whole root)"' not in body and "`Scope: ${" not in body
    assert 'id: "buildPlanBtn", disabled: true' in body and "expect_albums: choice.n" in body
    assert "scope: choice.scope" in body


def test_the_details_pane_is_cleared_when_the_context_changes():
    """Overview → Needs review showed 16 albums beside the details of an unrelated track."""
    js = _js("app.js")
    go = js[js.index("const go = async g => {"):js.index("const line = ln =>")]
    assert go.count("clearDetails()") == 2
    start = js.index('document.querySelectorAll("[data-view]").forEach(b =>')
    view = js[start:js.index("}));", start)]
    assert "clearDetails()" in view
    assert "S.unitFilter = e.target.value; clearDetails();" in js
