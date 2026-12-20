"""The 'Already read' list: books you have read and will not read again."""
import pytest

from novel_review import library, runner
from novel_review.config import load_config
from novel_review.library import LibraryError
from novel_review.state import State
from novel_review.web.insight_screens import ai_vs_you
from tests.test_web_phase5 import Env


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_mark_read_moves_the_file_keeps_the_book_known_and_can_be_undone(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    st = State(tmp_path / "s.db")
    nid = st.add_novel(url="https://x.com/1", site="x.com", title="Loved It")
    st.add_score(nid, "haiku", {}, 8.1, "great")
    f = library.inbox_dir(cfg) / "b.epub"
    f.write_bytes(b"epub")
    st.set_state(nid, "inbox", file_path=str(f))
    target = library.mark_read(st, cfg, nid)
    assert target == library.read_dir(cfg) / "b.epub" and target.is_file() and not f.exists()
    assert st.get_novel(nid)["state"] == "read"
    assert [d["decision"] for d in st.decisions(nid)] == ["read"]
    assert "read" in runner._TAKEN                                  # never reviewed or downloaded again
    assert [p["kept"] for p in ai_vs_you(st, 7.0)["points"]] == [True]
    assert nid in [n["id"] for n in st.known_for_dedup(nid + 1)]   # a copy elsewhere is a duplicate
    library.undo_read(st, cfg, nid)
    assert st.get_novel(nid)["state"] == "inbox"
    assert (library.inbox_dir(cfg, "en", library.HAND_BATCH) / "b.epub").is_file()   # no run found it


def test_a_shelved_book_can_be_marked_read_but_a_candidate_cannot(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    st = State(tmp_path / "s.db")
    sid = st.add_shelf("Fav")
    nid = st.add_novel(url="https://x.com/1", site="x.com", title="On A Shelf")
    f = library.inbox_dir(cfg) / "b.epub"
    f.write_bytes(b"epub")
    st.set_state(nid, "inbox", file_path=str(f))
    library.accept(st, cfg, nid, sid)
    library.mark_read(st, cfg, nid)
    assert st.get_novel(nid)["state"] == "read"
    st.delete_shelf(sid)                                            # the shelf is empty again
    cand = st.add_novel(url="https://x.com/2", site="x.com", title="Not Downloaded")
    with pytest.raises(LibraryError, match="only books in the inbox or on a shelf"):
        library.mark_read(st, cfg, cand)
    with pytest.raises(LibraryError, match="not on the read list"):
        library.undo_read(st, cfg, cand)


def test_inbox_button_read_page_and_undo(env):
    with State(env.db) as st:
        nid, f = env.inbox_book(st, title="Finished Tale")
    assert 'value="read"' in env.client.get("/inbox").text
    assert "No books yet" in env.client.get("/read").text
    r = env.post("/inbox/action", action="read", id=nid, next="/read")
    assert "marked as read: 1 done" in r.text and "Finished Tale" in r.text and "Already read (1)" in r.text
    assert (env.lib / "en" / "_read" / "book1.epub").is_file() and not f.exists()
    assert "Finished Tale" not in env.client.get("/inbox").text.split("Discarded")[0]
    r = env.post("/inbox/action", action="unread", id=nid, next="/read")
    assert "taken off the read list: 1 done" in r.text and "No books yet" in r.text
    assert (env.lib / "en" / "_inbox" / "added by hand" / "book1.epub").is_file()


def test_shelf_page_offers_already_read(env):
    with State(env.db) as st:
        nid, _ = env.inbox_book(st, title="Shelf Tale")
    env.post("/shelves/create", name="Fav")
    with State(env.db) as st:
        sid = st.shelves()[0]["id"]
    env.post("/inbox/action", action="accept", id=nid, shelf=sid)
    shelves = env.client.get("/shelves").text
    assert "Shelf Tale" in shelves and 'value="read"' in shelves
    r = env.post("/inbox/action", action="read", id=nid, next="/shelves")
    assert "marked as read" in r.text and "Shelf Tale" not in r.text.split("Fav")[1]
    assert "Shelf Tale" in env.client.get("/read").text


def test_next_page_is_limited_to_our_own_pages(env):
    with State(env.db) as st:
        nid, _ = env.inbox_book(st)
    r = env.client.post("/inbox/action", content=f"action=read&id={nid}&next=https://evil.example/",
                        headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/inbox")
