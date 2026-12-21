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


def test_detail_page_has_the_inbox_buttons_and_returns_to_itself(env):
    with State(env.db) as st:
        nid, _f = env.inbox_book(st, title="Detail Tale")
    env.post("/shelves/create", name="Fav")
    page = env.client.get(f"/novel/{nid}").text
    for value in ("accept", "read", "open", "discard"):
        assert f'name="action" value="{value}"' in page
    assert f"/novel/{nid}/reject" in page and f'name="next" value="/novel/{nid}"' in page
    with State(env.db) as st:
        sid = st.shelves()[0]["id"]
    r = env.post("/inbox/action", action="accept", id=nid, shelf=sid, next=f"/novel/{nid}")
    assert r.url.path == f"/novel/{nid}" and "On shelves:" in r.text and "Fav" in r.text
    r = env.post("/inbox/action", action="read", id=nid, next=f"/novel/{nid}")
    assert r.url.path == f"/novel/{nid}" and 'value="unread"' in r.text
    r = env.client.post("/inbox/action", content=f"action=read&id={nid}&next=/novel/x",
                        headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert r.headers["location"].startswith("/inbox")


def test_batch_bar_shows_only_the_chosen_languages_batches(env):
    with State(env.db) as st:
        en, _ = env.inbox_book(st, title="English Tale")
        ru = st.add_novel(url="https://author.today/work/1", site="author.today", title="Русская книга")
        st.set_state(ru, "inbox")
        b_en = st.add_batch("en", "legacy", "legacy")
        b_ru = st.add_batch("ru", "legacy", "legacy")
        st.set_novel_batch(en, b_en)
        st.set_novel_batch(ru, b_ru)
    both = env.client.get("/inbox").text
    assert "en: legacy (1)" in both and "ru: legacy (1)" in both
    only_en = env.client.get("/inbox?lang=en").text
    assert "legacy (1)" in only_en and "ru: legacy" not in only_en and f"batch={b_ru}" not in only_en
    only_ru = env.client.get("/inbox?lang=ru").text
    assert f"batch={b_en}" not in only_ru and "English Tale" not in only_ru


def test_detail_page_shows_the_cover_of_a_downloaded_book(env):
    with State(env.db) as st:
        nid, _ = env.inbox_book(st, title="Covered")
        cand = st.add_novel(url="https://x.com/9", site="x.com", title="No File")
    assert f'src="/cover/{nid}"' in env.client.get(f"/novel/{nid}").text
    assert "/cover/" not in env.client.get(f"/novel/{cand}").text


def test_detail_page_offers_already_read_for_book_without_file(env):
    with State(env.db) as st:
        nid = st.add_novel(url="https://author.today/work/42", site="author.today", title="Manual Tale")
        st.set_state(nid, "approved", "AI 7.5")
        st.set_stage(nid, "manual", "hold", "no complete work")
        st.add_score(nid, "haiku", {}, 7.5, "good pacing")
    page = env.client.get(f"/novel/{nid}").text
    assert 'value="read"' in page and "Already read" in page
    r = env.post(f"/novel/{nid}/action", action="read")
    assert r.url.path == f"/novel/{nid}"
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "read"
        assert [d["decision"] for d in st.decisions(nid)] == ["read"]
        assert st.decisions(nid)[0]["ai_total"] == 7.5
    assert "Manual Tale" in env.client.get("/read").text
    assert "Manual Tale" not in env.client.get("/manual").text


def test_detail_page_imports_epub_and_fb2_into_inbox(env, tmp_path):
    from novel_review import fb2

    with State(env.db) as st:
        nid = st.add_novel(url="https://author.today/work/77", site="author.today",
                           title="Imported Tale", author="Author One")
        st.set_state(nid, "approved", "AI 8.0")
        st.set_stage(nid, "manual", "hold", "no free copy")
    page = env.client.get(f"/novel/{nid}").text
    assert f'action="/novel/{nid}/import"' in page and 'type="file"' in page

    # Invalid file is rejected cleanly with an error message shown on the page.
    bad = env.client.post(f"/novel/{nid}/import", files={"file": ("notes.txt", b"not a book", "text/plain")})
    assert "choose a valid .epub, .fb2, or .fb2.zip file" in bad.text

    # Valid EPUB moves to inbox, clears manual hold, and hides the import form.
    epub_path = tmp_path / "sample.epub"
    fb2.build_epub("Imported Tale", "Author One", [("Ch 1", "Hello world.")], epub_path)
    r = env.client.post(f"/novel/{nid}/import",
                        files={"file": ("sample.epub", epub_path.read_bytes(), "application/epub+zip")})
    assert "imported to inbox" in r.text and f'action="/novel/{nid}/import"' not in r.text
    with State(env.db) as st:
        n = st.get_novel(nid)
        assert n["state"] == "inbox" and n["file_path"] and st.get_stage(nid, "manual") is None
        assert (env.lib / "ru" / "_inbox" / "added by hand" / "Imported Tale - Author One.epub").is_file()

    # Valid FB2 is converted to EPUB and imported into the inbox.
    with State(env.db) as st:
        nid2 = st.add_novel(url="https://author.today/work/78", site="author.today",
                            title="FB2 Tale", author="Author Two")
        st.set_state(nid2, "approved", "AI 7.8")
        st.set_stage(nid2, "manual", "hold", "no free copy")
    fb2_bytes = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        '<description><title-info><book-title>FB2 Tale</book-title><lang>ru</lang>'
        '<author><first-name>Author</first-name><last-name>Two</last-name></author>'
        '</title-info></description>'
        '<body><section><title><p>Глава 1</p></title><p>Текст первой главы.</p></section></body>'
        '</FictionBook>'
    ).encode()
    r2 = env.client.post(f"/novel/{nid2}/import",
                         files={"file": ("book.fb2", fb2_bytes, "application/octet-stream")})
    assert "imported to inbox" in r2.text
    with State(env.db) as st:
        n2 = st.get_novel(nid2)
        assert n2["state"] == "inbox" and n2["file_path"] and st.get_stage(nid2, "manual") is None
        assert n2["file_path"].endswith(".epub")


def test_detail_page_import_batch_dropdown_and_validation(env, tmp_path):
    from novel_review import fb2

    with State(env.db) as st:
        b_ru_1 = st.add_batch("ru", "Batch One", "2026-12-20 RU batch one")
        b_ru_2 = st.add_batch("ru", "Batch Two", "2026-12-21 RU batch two")
        b_en = st.add_batch("en", "EN Only", "2026-12-21 EN batch")
        nid = st.add_novel(url="https://author.today/work/101", site="author.today",
                           title="Manual Choice", author="Writer")
        st.set_state(nid, "approved", "AI 8.2")
        st.set_stage(nid, "manual", "hold", "paid")
        st.set_novel_batch(nid, b_ru_1)

    page = env.client.get(f"/novel/{nid}").text
    assert "/static/batch_picker.js" in page
    assert "data-batch-picker" in page and 'name="batch_id"' in page
    assert "2026-12-20 RU batch one" in page and "2026-12-21 RU batch two" in page
    assert "added by hand" in page
    assert "2026-12-21 EN batch" not in page
    assert f'<option value="{b_ru_1}" selected>' in page

    # Invalid file does NOT mutate the book's batch_id or create 'added by hand'.
    bad_file = env.client.post(
        f"/novel/{nid}/import",
        data={"batch_id": "hand"},
        files={"file": ("notes.txt", b"not a book", "text/plain")},
    )
    assert "choose a valid .epub, .fb2, or .fb2.zip file" in bad_file.text
    with State(env.db) as st:
        assert st.get_novel(nid)["batch_id"] == b_ru_1
        assert st.find_batch("ru", "added by hand") is None

    # Wrong-language or unknown batch is rejected.
    epub_path = tmp_path / "choice.epub"
    fb2.build_epub("Manual Choice", "Writer", [("Ch 1", "Body")], epub_path)
    wrong = env.client.post(
        f"/novel/{nid}/import",
        data={"batch_id": str(b_en)},
        files={"file": ("choice.epub", epub_path.read_bytes(), "application/epub+zip")},
    )
    assert "choose a valid batch for this book" in wrong.text
    missing = env.client.post(
        f"/novel/{nid}/import",
        data={"batch_id": "99999"},
        files={"file": ("choice.epub", epub_path.read_bytes(), "application/epub+zip")},
    )
    assert "choose a valid batch for this book" in missing.text
    with State(env.db) as st:
        assert st.get_novel(nid)["file_path"] is None and st.get_novel(nid)["batch_id"] == b_ru_1

    # Selecting b_ru_2 saves the file into b_ru_2's folder and updates batch_id.
    ok = env.client.post(
        f"/novel/{nid}/import",
        data={"batch_id": str(b_ru_2)},
        files={"file": ("choice.epub", epub_path.read_bytes(), "application/epub+zip")},
    )
    assert "imported to inbox (2026-12-21 RU batch two)" in ok.text
    with State(env.db) as st:
        n = st.get_novel(nid)
        assert n["batch_id"] == b_ru_2 and n["state"] == "inbox"
        assert (env.lib / "ru" / "_inbox" / "2026-12-21 RU batch two" / "Manual Choice - Writer.epub").is_file()

    # Selecting 'hand' saves into 'added by hand' even if the book previously had another batch.
    with State(env.db) as st:
        nid2 = st.add_novel(url="https://author.today/work/102", site="author.today",
                            title="Hand Choice", author="Writer")
        st.set_state(nid2, "approved", "AI 8.0")
        st.set_novel_batch(nid2, b_ru_1)
    ok_hand = env.client.post(
        f"/novel/{nid2}/import",
        data={"batch_id": "hand"},
        files={"file": ("choice.epub", epub_path.read_bytes(), "application/epub+zip")},
    )
    assert "imported to inbox (added by hand)" in ok_hand.text
    with State(env.db) as st:
        n2 = st.get_novel(nid2)
        hand = st.find_batch("ru", "added by hand")
        assert hand is not None and n2["batch_id"] == hand["id"]
        assert (env.lib / "ru" / "_inbox" / "added by hand" / "Hand Choice - Writer.epub").is_file()
