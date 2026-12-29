"""The live view of a run: accepted and rejected books with scores, and download progress."""
import sqlite3

from fastapi.testclient import TestClient

from novel_review import progress
from novel_review.state import State
from novel_review.web.app import create_app


def lncrawl_db(path, url, done, total):
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE novels (id TEXT, url TEXT); "
                     "CREATE TABLE chapters (id INTEGER, novel_id TEXT, is_done INTEGER);")
    db.execute("INSERT INTO novels VALUES ('n1', ?)", (url,))
    db.executemany("INSERT INTO chapters VALUES (?, 'n1', ?)", [(i, int(i < done)) for i in range(total)])
    db.commit()
    db.close()
    return path


def novel(st, title, site="novelfull.com", chapters=200):
    return st.add_novel(url=f"https://{site}/{title.lower().replace(' ', '-')}", site=site, title=title,
                        chapters=chapters)


def two_books(tmp_path):
    st = State(tmp_path / "s.db")
    st.start_run({"fantasy": 3})
    good, bad = novel(st, "Good Book"), novel(st, "Bad Book")
    st.add_score(good, "claude-haiku-5-5", {}, 6.3, "solid")
    st.set_state(good, "approved", "AI 6.3")
    st.add_score(bad, "claude-haiku-5-5", {}, 2.5, "weak prose")
    st.set_stage(bad, "stage5", "reject", "AI 2.5 below 4.0")
    st.set_state(bad, "rejected", "AI 2.5 below 4.0")
    return st, good, bad


def test_snapshot_lists_accepted_and_rejected_with_scores_and_progress(tmp_path):
    st, good, _bad = two_books(tmp_path)
    url = st.get_novel(good)["url"]
    snap = progress.snapshot(st, lncrawl_db=lncrawl_db(tmp_path / "l.db", url, 50, 200))
    [a], [r] = snap["accepted"], snap["rejected"]
    assert (a["title"], a["score"], a["progress"]["pct"]) == ("Good Book", 6.3, 25.0)
    assert (a["progress"]["done"], a["progress"]["total"]) == (50, 200)
    assert (r["title"], r["score"], r["stage"], r["reason"]) == ("Bad Book", 2.5, "stage5", "AI 2.5 below 4.0")
    text = progress.format_report(snap)
    assert "25.0% done, 75.0% left" in text and "score 6.30" in text
    assert "REJECTED" in text and "stage5: AI 2.5 below 4.0" in text and "1 accepted, 1 rejected" in text
    st.close()


def test_speed_and_time_left_come_from_two_snapshots(tmp_path):
    st, good, _ = two_books(tmp_path)
    url = st.get_novel(good)["url"]
    before = progress.snapshot(st, lncrawl_db=lncrawl_db(tmp_path / "a.db", url, 50, 200))
    after = progress.snapshot(st, lncrawl_db=lncrawl_db(tmp_path / "b.db", url, 110, 200))
    assert "0.3 ch/s, about 4m to go" in progress.format_report(after, before, elapsed=180)
    st.close()


def test_without_lncrawl_the_book_is_waiting_not_a_crash(tmp_path):
    st, _good, _ = two_books(tmp_path)
    snap = progress.snapshot(st, lncrawl_db=tmp_path / "missing.db")
    assert snap["accepted"][0]["progress"] == {"done": 0, "total": 200, "started": False, "pct": 0.0}
    assert progress.chapter_progress(["x"], tmp_path / "missing.db") == {}
    st.close()


def test_a_finished_book_is_shown_as_in_the_inbox(tmp_path):
    st, good, _ = two_books(tmp_path)
    st.set_state(good, "inbox", "AI 6.3")
    assert "in your inbox" in progress.format_report(progress.snapshot(st))
    st.close()


def test_dashboard_shows_the_live_state(tmp_path):
    st, _good, _ = two_books(tmp_path)
    st.close()
    c = TestClient(create_app(tmp_path / "s.db", tmp_path / "config.yaml"))
    page = c.get("/dashboard").text
    assert "Current run" in page and "Good Book" in page and "Bad Book" in page and "6.30" in page
    assert "solid" in page and "weak prose" in page
    assert "AI 2.5 below 4.0" in page and "stage5" in page
    assert "Waiting" in page


def test_books_approved_by_an_earlier_run_are_not_counted_as_reviewed_now(tmp_path):
    st = State(tmp_path / "s.db")
    old = novel(st, "Left Over")
    st.set_state(old, "approved", "AI 5.0")
    st.db.execute("UPDATE novels SET updated='2020-01-01T00:00:00+00:00' WHERE id=?", (old,))
    st.db.commit()
    st.start_run({"fantasy": 3})
    new = novel(st, "Fresh Pick")
    st.set_state(new, "approved", "AI 6.0")
    snap = progress.snapshot(st)
    assert snap["reviewed"] == 1 and {a["title"]: a["carried"] for a in snap["accepted"]} == {
        "Left Over": True, "Fresh Pick": False}
    text = progress.format_report(snap)
    assert "reviewed 1: 1 accepted, 0 rejected | plus 1 approved earlier and still waiting" in text
    assert "Left Over [novelfull.com] no score - waiting to download (approved earlier)" in text
    st.close()


def test_a_finished_run_does_not_list_books_changed_after_it_ended(tmp_path):
    st = State(tmp_path / "s.db")
    rid = st.start_run({"fantasy": 3})
    during, later = novel(st, "During Run"), novel(st, "After Run")
    st.set_state(during, "rejected", "weak")
    st.set_state(later, "rejected", "weak")
    st.finish_run(rid, "done")
    finished = st.get_run(rid)["finished"]
    st.db.execute("UPDATE novels SET updated=? WHERE id=?", ("2020-01-01T00:00:00+00:00", during))
    st.db.execute("UPDATE runs SET started='2019-01-01T00:00:00+00:00' WHERE id=?", (rid,))
    st.db.execute("UPDATE novels SET updated=? WHERE id=?", ("2999-01-01T00:00:00+00:00", later))
    st.db.commit()
    assert finished < "2999"
    assert [r["title"] for r in progress.snapshot(st)["rejected"]] == ["During Run"]
    st.db.execute("UPDATE runs SET finished=NULL, status='running' WHERE id=?", (rid,))
    st.db.commit()
    assert {r["title"] for r in progress.snapshot(st)["rejected"]} == {"During Run", "After Run"}
    st.close()


def test_a_book_approved_after_a_run_ended_is_not_its_accept(tmp_path):
    st = State(tmp_path / "s.db")
    rid = st.start_run({"fantasy": 3})
    during, later = novel(st, "During Run"), novel(st, "Approved Later")
    st.set_state(during, "approved", "AI 8")
    st.finish_run(rid, "done")
    st.db.execute("UPDATE runs SET started='2019-01-01T00:00:00+00:00' WHERE id=?", (rid,))
    st.db.execute("UPDATE novels SET updated='2020-01-01T00:00:00+00:00' WHERE id=?", (during,))
    st.db.execute("UPDATE novels SET updated='2999-01-01T00:00:00+00:00' WHERE id=?", (later,))
    st.set_state(later, "approved", "approve by user")
    st.db.execute("UPDATE novels SET updated='2999-01-01T00:00:00+00:00' WHERE id=?", (later,))
    st.db.commit()
    snap = progress.snapshot(st)
    assert [a["title"] for a in snap["accepted"]] == ["During Run"] and snap["reviewed"] == 1
    st.close()


def test_the_dashboard_uses_the_batch_language_of_a_book(tmp_path):
    from novel_review import library
    st = State(tmp_path / "s.db")
    rid = st.start_run({"fantasy": 3})
    imported = st.add_novel(url="file:///D:/old/a.epub", site="local", title="Дракон Севера", author="Пётр")
    st.set_state(imported, "inbox", "imported")
    english = st.add_novel(url="file:///D:/old/b.epub", site="local", title="Dragon of the North", author="Ann")
    st.set_state(english, "inbox", "imported")
    assert library.book_language(st, st.get_novel(imported)) == "ru"
    titles = [a["title"] for a in progress.snapshot(st, rid)["accepted"]]
    assert titles == ["Dragon of the North"]        # the English run does not list the Russian import
    st.close()


def test_runs_side_by_side_do_not_list_each_others_books(tmp_path):
    with State(tmp_path / "s.db") as st:
        runs = {}
        for name in ("A", "B"):
            batch = st.add_batch("en", name, f"2026-12-29 {name}")
            runs[name] = (st.start_run({"fantasy": 3}, batch), batch)
        for name, (_, batch) in runs.items():
            for state in ("rejected", "approved"):
                nid = novel(st, f"{state} of {name}")
                st.assign_batch(nid, batch)
                st.set_state(nid, state, "x")
        asked = novel(st, "put back into B")     # found by run A, and you asked run B for it
        st.assign_batch(asked, runs["A"][1])
        st.set_state(asked, "approved", "x")
        st.put_in_run(asked, runs["B"][0])
        earlier = novel(st, "approved long ago")   # of no run that is going: every run may download it
        st.set_state(earlier, "approved", "x")
        for name, (rid, _) in runs.items():
            snap = progress.snapshot(st, rid)
            titles = {b["title"] for b in [*snap["accepted"], *snap["rejected"]]}
            assert titles == {f"rejected of {name}", f"approved of {name}", "approved long ago",
                              *(["put back into B"] if name == "B" else [])}


def test_a_book_is_listed_by_the_run_that_took_it_up_whatever_its_folder(tmp_path):
    with State(tmp_path / "s.db") as st:
        old = st.add_batch("en", "Old", "2026-12-01 Old")
        a = st.start_run({"fantasy": 3}, st.add_batch("en", "A", "2026-12-29 A"))
        b = st.start_run({"fantasy": 3}, st.add_batch("en", "B", "2026-12-29 B"))
        nid = novel(st, "found earlier, rejected by B")    # it keeps the folder of the run that found it
        st.assign_batch(nid, old)
        st.seen_by_run(nid, b)
        st.set_state(nid, "rejected", "x")
        assert st.get_novel(nid)["seen_run"] == b          # a rejection does not clear it
        listed = {rid: [x["title"] for x in progress.snapshot(st, rid)["rejected"]] for rid in (a, b)}
        assert listed == {a: [], b: ["found earlier, rejected by B"]}

