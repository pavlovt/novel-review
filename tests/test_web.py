import pytest
from fastapi.testclient import TestClient

from novel_review.state import State
from novel_review.web import create_app


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        a = st.add_novel(url="https://a.com/x", site="a.com", title="Alpha <b>Tale</b>",
                         synopsis="A story", genres=["fantasy"])
        st.add_novel(url="https://b.com/y", site="b.com", title="Beta")
        st.set_stage(a, "stage1", "pass", "rating ok")
        st.add_score(a, "haiku", {"prose": 7}, 7.5, "solid prose")
    return TestClient(create_app(db, tmp_path / "config.yaml"))


def test_list_and_filters(client):
    r = client.get("/candidates")
    assert "Beta" in r.text and "stage1: pass (rating ok)" in r.text
    assert "<b>Tale</b>" not in r.text and "&lt;b&gt;Tale" in r.text  # escaped
    assert "Beta" not in client.get("/candidates", params={"site": "a.com"}).text
    assert "Alpha" not in client.get("/candidates", params={"q": "bet"}).text
    assert "Alpha" not in client.get("/candidates", params={"state": "rejected"}).text


def test_detail_shows_scores(client):
    r = client.get("/novel/1")
    assert "haiku" in r.text and "7.5" in r.text and "prose: 7" in r.text and "solid prose" in r.text
    assert client.get("/novel/99").status_code == 404


def test_approve_reject_rereview(client):
    for action, state in [("approve", "approved"), ("reject", "rejected"), ("re-review", "candidate")]:
        r = client.post("/novel/1/action", content=f"action={action}",
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 303
        assert f'state-{state}' in client.get("/novel/1").text
    decisions = [d["decision"] for d in State(client.app.state.db_path).decisions(1)]
    assert decisions == ["approve", "reject"]
    assert client.post("/novel/1/action", content="action=bogus").status_code == 400


FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("state", ["inbox", "shelved", "discarded"])
def test_books_with_a_file_cannot_be_approved_rejected_or_rereviewed(client, tmp_path, state):
    with State(client.app.state.db_path) as st:
        st.set_state(1, state, file_path=str(tmp_path / "a.epub"))
    page = client.get("/novel/1").text
    for action, label in [("approve", "Approve"), ("reject", "Reject"), ("re-review", "Re-review")]:
        assert f">{label}</button>" not in page
        r = client.post("/novel/1/action", content=f"action={action}", headers=FORM)
        assert r.status_code == 400
    with State(client.app.state.db_path) as st:
        assert st.get_novel(1)["state"] == state and st.decisions(1) == []


def test_only_actions_that_change_something_are_offered(client):
    def offered():
        page = client.get("/novel/2").text
        return [label for label in ("Approve", "Reject", "Re-review", "Download now")
                if f">{label}</button>" in page]

    assert offered() == ["Approve", "Reject", "Download now"]          # candidate
    with State(client.app.state.db_path) as st:
        st.set_state(2, "rejected")
    assert offered() == ["Approve", "Re-review", "Download now"]      # you may still take a rejected book
    assert client.post("/novel/2/action", content="action=reject", headers=FORM).status_code == 400
    with State(client.app.state.db_path) as st:
        st.set_state(2, "approved")
    assert offered() == ["Reject", "Re-review", "Download now"]


def test_a_rejected_duplicate_links_to_the_original_book(client):
    with State(client.app.state.db_path) as st:
        st.set_state(2, "rejected", "duplicate of #1: same title and author")
    page = client.get("/novel/2").text
    assert '<a href="/novel/1">#1 Alpha &lt;b&gt;Tale&lt;/b&gt;</a> (a.com): same title and author' in page
    assert 'class="back' in client.get("/novel/1").text
    with State(client.app.state.db_path) as st:      # an original no longer stored: plain text
        st.set_state(2, "rejected", "duplicate of #99: same title and author")
    page = client.get("/novel/2").text
    assert "duplicate of #99: same title and author" in page and "/novel/99" not in page


def test_sample_chapters_are_shown_as_paragraphs(client):
    with State(client.app.state.db_path) as st:
        st.save_samples(2, [(1, "Start", "First <i>line</i>.\n\n  Second line.\n")])
        st.set_state(2, "rejected", "weak prose")
    page = client.get("/novel/2").text
    assert "<p>First &lt;i&gt;line&lt;/i&gt;.</p><p>Second line.</p></div>" in page


def test_confirming_a_rejection_marks_it_as_your_own(client):
    db = client.app.state.db_path
    with State(db) as st:
        st.set_state(1, "rejected", "stage5: weak prose")
        st.set_state(2, "rejected", "stage1: too short")
        before = st.get_novel(1)
    assert ">Confirm rejection</button>" in client.get("/novel/1").text
    assert client.post("/novel/1/action", content="action=confirm", headers=FORM).status_code == 200
    with State(db) as st:
        after = st.get_novel(1)
        # still a rejected book, for the same reason, in the run that rejected it
        assert {**after, "confirmed": None} == before and after["confirmed"]
        assert st.decisions(1)[-1]["decision"] == "reject" and st.decisions(1)[-1]["ai_total"] == 7.5
    page = client.get("/novel/1").text
    assert "confirmed rejected</span>" in page and "weak prose" in page
    assert ">Confirm rejection</button>" not in page and ">Approve</button>" in page
    assert client.post("/novel/1/action", content="action=confirm", headers=FORM).status_code == 400

    def listed(state):
        text = client.get("/candidates", params={"state": state}).text
        return [t for t in ("Alpha", "Beta") if t in text]
    assert listed("rejected") == ["Alpha", "Beta"]
    assert listed("rejected-confirmed") == ["Alpha"]
    assert listed("rejected-unconfirmed") == ["Beta"]

    client.post("/novel/1/action", content="action=re-review", headers=FORM)
    with State(db) as st:       # rejected again by a later review: yours to look at anew
        st.set_state(1, "rejected", "stage5: weak prose")
        assert st.get_novel(1)["confirmed"] is None


def test_a_book_you_reject_yourself_needs_no_confirming(client):
    assert ">Confirm rejection</button>" not in client.get("/novel/2").text      # not rejected
    assert client.post("/novel/2/action", content="action=confirm", headers=FORM).status_code == 400
    client.post("/novel/2/action", content="action=reject", headers=FORM)
    page = client.get("/novel/2").text
    assert "confirmed rejected</span>" in page and ">Confirm rejection</button>" not in page


def test_books_rejected_by_hand_before_the_upgrade_count_as_confirmed(tmp_path):
    with State(tmp_path / "t.db") as st:
        for i, reason in enumerate(["reject by user", "stage1: too short"]):
            st.set_state(st.add_novel(url=f"https://a.com/{i}", site="a.com", title=str(i)), "rejected", reason)
        st.db.executescript("ALTER TABLE novels DROP COLUMN confirmed;"
                            " ALTER TABLE novels DROP COLUMN run_id;"
                            " ALTER TABLE run_quotas DROP COLUMN shared;"
                            " DROP TABLE cycle_parts; ALTER TABLE novels DROP COLUMN cycle; ALTER TABLE novels DROP COLUMN cycle_url; ALTER TABLE novels DROP COLUMN seen_run; PRAGMA user_version=10;")
    with State(tmp_path / "t.db") as st:
        assert [bool(n["confirmed"]) for n in st.all_novels()] == [True, False]


def test_the_list_shows_what_you_approved_yourself_also_after_the_download(client):
    db = client.app.state.db_path
    with State(db) as st:
        st.set_state(1, "approved", "AI 7.5 (haiku)")     # the program's own approval
    client.post("/novel/2/action", content="action=approve", headers=FORM)
    assert client.get("/candidates").text.count("confirmed approved</span>") == 1
    with State(db) as st:
        st.set_state(1, "inbox", file_path="a.epub")
        st.set_state(2, "inbox", file_path="b.epub")
    page = client.get("/candidates", params={"state": "approved-confirmed"}).text
    assert "Beta" in page and "Alpha" not in page
    assert ">inbox</span>" in page and "confirmed approved</span>" in page
    with State(db) as st:
        st.set_state(2, "discarded")
        assert st.get_novel(2)["confirmed"] is None


def test_the_list_shows_the_rating_between_state_and_why(client):
    with State(client.app.state.db_path) as st:
        st.add_novel(url="https://c.com/z", site="c.com", title="Gamma", rating=4.5, rating_scale=5.0, votes=110)
    page = client.get("/candidates").text
    assert "<th>State</th><th>Rating</th><th>Why</th>" in page
    assert '<td class="rating">4.5 / 5<br><small class="muted">110 votes</small></td>' in page
    assert page.count('<td class="rating">&ndash;</td>') == 2       # the site gave no rating


def test_a_rejected_duplicate_names_the_run_of_the_original(client):
    with State(client.app.state.db_path) as st:
        batch = st.add_batch("en", "", "2026-12-20 1")
        st.assign_batch(1, batch)
        st.set_state(2, "rejected", "duplicate of #1: same title and author")
    page = client.get("/novel/2").text
    assert f'(a.com, run <a href="/batches?open={batch}">2026-12-20 1</a>): same title and author' in page
