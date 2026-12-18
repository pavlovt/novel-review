import sqlite3
from datetime import datetime

from novel_review import adding
from novel_review import state as state_mod
from novel_review.dedup import fetch_url
from novel_review.filters import Candidate
from novel_review.state import State


def cand(**kw):
    f = {"url": "https://www.novelfull.com/x.html/", "title": "X", "chapters": 100,
         "status": "ongoing", "last_update": datetime(2026, 12, 1, 8, 0, 0), "has_mtl": True}
    return Candidate(**{**f, **kw})


def test_fresh_database_is_versioned_and_reopens(tmp_path):
    State(tmp_path / "t.db").close()
    with State(tmp_path / "t.db") as st:
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(state_mod.MIGRATIONS)
        cols = {r["name"] for r in st.db.execute("PRAGMA table_info(novels)")}
    assert {"has_mtl", "source_url"} <= cols


def test_old_database_is_upgraded_in_place(tmp_path):
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript(state_mod.SCHEMA)          # the unversioned layout, no new columns
    raw.execute("INSERT INTO novels (url, site, title, created, updated) "
                "VALUES ('a.com/x', 'a.com', 'Old', 't', 't')")
    raw.commit()
    raw.close()
    with State(tmp_path / "old.db") as st:
        row = st.get_novel(1)
    assert row["title"] == "Old" and row["has_mtl"] is False and row["source_url"] is None


def test_store_keeps_date_mtl_flag_and_original_url(tmp_path):
    with State(tmp_path / "t.db") as st:
        nid = adding.store(st, cand())
        row = st.get_novel(nid)
    assert row["url"] == "novelfull.com/x.html" and row["source_url"] == "https://www.novelfull.com/x.html/"
    assert row["has_mtl"] is True and row["last_update"] == "2026-12-01T08:00:00"
    back = Candidate.from_row(row)
    assert back.last_update == datetime(2026, 12, 1, 8, 0, 0) and back.has_mtl is True


def test_rediscovered_candidate_is_refreshed_but_decided_novel_is_not(tmp_path):
    with State(tmp_path / "t.db") as st:
        nid = adding.store(st, cand(has_mtl=False, last_update=None, chapters=10))
        adding.store(st, cand(chapters=200))
        row = st.get_novel(nid)
        assert row["chapters"] == 200 and row["has_mtl"] is True and row["last_update"]
        st.set_state(nid, "rejected", "no")
        adding.store(st, cand(chapters=999, has_mtl=False))
        row = st.get_novel(nid)
    assert row["chapters"] == 200 and row["has_mtl"] is True and row["state"] == "rejected"


def test_fetch_url_prefers_the_original_and_falls_back_to_https():
    assert fetch_url({"url": "a.com/x", "source_url": "http://www.a.com/x"}) == "http://www.a.com/x"
    assert fetch_url({"url": "a.com/x", "source_url": None}) == "https://a.com/x"
    assert fetch_url({"url": "file:///c:/b.epub"}) == "file:///c:/b.epub"
