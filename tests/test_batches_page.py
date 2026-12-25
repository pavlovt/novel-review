"""Tests for the /batches page, batch management, and ui.show_inbox header toggle."""
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import library
from novel_review.config import ConfigError, load_config, parse_config, update_ui_yaml
from novel_review.state import State
from novel_review.web.app import create_app
from novel_review.web.run_screens import _back, safe_next

H = {"content-type": "application/x-www-form-urlencoded"}


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.db = tmp_path / "t.db"
        self.lib = tmp_path / "lib"
        self.cfgp = tmp_path / "config.yaml"
        self.cfgp.write_text(
            yaml.safe_dump({
                "categories": {"fantasy": {"genres": ["fantasy"]}},
                "download": {"library_dir": str(self.lib)},
            }),
            encoding="utf-8",
        )
        (tmp_path / "config.ru.yaml").write_text(
            yaml.safe_dump({
                "language": "ru",
                "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
                "download": {"library_dir": str(self.lib)},
            }),
            encoding="utf-8",
        )
        self.opened: list[str] = []
        self.client = TestClient(
            create_app(self.db, self.cfgp, opener=self.opened.append),
            base_url="http://127.0.0.1:8000",
        )

    def post(self, path, follow_redirects=True, **data):
        return self.client.post(
            path,
            content=urlencode(data, doseq=True),
            headers=H,
            follow_redirects=follow_redirects,
        )

    def make_epub(self, lang: str, folder: str, name: str) -> Path:
        p = self.lib / lang / "_inbox" / folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"epub")
        return p


def test_ui_show_inbox_config_validation_and_yaml_update():
    base = {
        "categories": {"fantasy": {"genres": ["fantasy"]}},
    }
    assert parse_config(base).ui.show_inbox is False
    assert parse_config({**base, "ui": {"show_inbox": True}}).ui.show_inbox is True
    with pytest.raises(ConfigError, match="ui.show_inbox"):
        parse_config({**base, "ui": {"show_inbox": "yes"}})
    with pytest.raises(ConfigError, match="unknown key"):
        parse_config({**base, "ui": {"extra": True}})

    # Insert section when missing, preserve existing comment.
    raw_no_ui = "categories:\n  fantasy:\n    genres: [Fantasy]  # keep me\n"
    updated = update_ui_yaml(raw_no_ui, True)
    assert "# keep me" in updated
    assert yaml.safe_load(updated)["ui"] == {"show_inbox": True}

    # Update inline mapping.
    raw_inline = raw_no_ui + "ui: {show_inbox: false}  # ui comment\n"
    updated_inline = update_ui_yaml(raw_inline, True)
    assert "# ui comment" in updated_inline
    assert yaml.safe_load(updated_inline)["ui"] == {"show_inbox": True}

    # Update existing block line preserving inline comment.
    raw_block = raw_no_ui + "ui:\n  show_inbox: false  # toggle inbox\n"
    updated_block = update_ui_yaml(raw_block, True)
    assert "# toggle inbox" in updated_block
    assert yaml.safe_load(updated_block)["ui"] == {"show_inbox": True}
    updated_off = update_ui_yaml(updated_block, False)
    assert "# toggle inbox" in updated_off
    assert yaml.safe_load(updated_off)["ui"] == {"show_inbox": False}


def test_header_hides_inbox_by_default_and_config_toggles_it(tmp_path):
    env = Env(tmp_path)
    # Add a comment to config.yaml to verify update preserves it.
    env.cfgp.write_text(
        env.cfgp.read_text(encoding="utf-8") + "# important comment\n",
        encoding="utf-8",
    )
    home = env.client.get("/batches").text
    assert '<a href="/batches">Runs</a>' in home
    assert '<a href="/inbox">Inbox</a>' not in home
    # Direct access to /inbox still works.
    assert env.client.get("/inbox").status_code == 200

    # Turn Inbox link on via /config/ui.
    r = env.post("/config/ui", lang="en", show_inbox="1")
    assert r.status_code == 200
    assert "UI settings saved" in r.text
    assert '<a href="/inbox">Inbox</a>' in r.text
    assert "# important comment" in env.cfgp.read_text(encoding="utf-8")
    assert load_config(env.cfgp).ui.show_inbox is True

    # Turn it back off.
    r2 = env.post("/config/ui", lang="en")
    assert r2.status_code == 200
    assert '<a href="/inbox">Inbox</a>' not in r2.text
    assert load_config(env.cfgp).ui.show_inbox is False


def test_batches_page_folded_filtering_and_empty_state(tmp_path):
    env = Env(tmp_path)
    with State(env.db) as st:
        b_en_old = st.add_batch("en", "", "2026-12-01 old")
        b_en_empty = st.add_batch("en", "", "2026-12-02 empty")
        b_ru = st.add_batch("ru", "", "2026-12-03 ру")

        # Books in b_en_old: inbox, shelved (legacy), discarded, rejected, candidate, read, manual
        n_inbox = st.add_novel(url="https://x.com/1", site="x.com", title="InboxBook")
        f_inbox = env.make_epub("en", "2026-12-01 old", "inbox.epub")
        st.set_state(n_inbox, "inbox", file_path=str(f_inbox))
        st.set_novel_batch(n_inbox, b_en_old)
        st.add_score(n_inbox, "haiku", {}, 7.5, "good prose")

        n_shelved = st.add_novel(url="https://x.com/2", site="x.com", title="LegacyShelved")
        st.set_state(n_shelved, "shelved", file_path=str(env.make_epub("en", "2026-12-01 old", "leg.epub")))
        st.set_novel_batch(n_shelved, b_en_old)

        n_disc = st.add_novel(url="https://x.com/3", site="x.com", title="DiscardedBook")
        disc_path = env.lib / "en" / "_discarded" / "disc.epub"
        disc_path.parent.mkdir(parents=True, exist_ok=True)
        disc_path.write_bytes(b"epub")
        st.set_state(n_disc, "discarded", reason="boring", file_path=str(disc_path))
        st.set_novel_batch(n_disc, b_en_old)

        n_rej = st.add_novel(url="https://x.com/4", site="x.com", title="AiRejected")
        st.set_state(n_rej, "rejected", reason="too short")
        st.set_novel_batch(n_rej, b_en_old)
        st.add_score(n_rej, "haiku", {}, 3.2, "weak")

        n_cand = st.add_novel(url="https://x.com/5", site="x.com", title="CandidateBook")
        st.set_state(n_cand, "candidate")
        st.set_novel_batch(n_cand, b_en_old)

        n_appr = st.add_novel(url="https://x.com/6", site="x.com", title="QueuedApproved")
        st.set_state(n_appr, "approved")
        st.set_novel_batch(n_appr, b_en_old)

        n_read = st.add_novel(url="https://x.com/7", site="x.com", title="AlreadyReadBook")
        st.set_state(n_read, "read")
        st.set_novel_batch(n_read, b_en_old)

        n_manual = st.add_novel(url="https://x.com/8", site="x.com", title="ManualListBook")
        st.set_state(n_manual, "approved")
        st.set_stage(n_manual, "manual", "hold", "no free copy")
        st.set_novel_batch(n_manual, b_en_old)

        n_ru = st.add_novel(url="https://author.today/work/9", site="author.today", title="РусскаяКнига")
        st.set_state(n_ru, "rejected", reason="нет")
        st.set_novel_batch(n_ru, b_ru)

    page = env.client.get("/batches").text
    # Newest first
    assert page.index("2026-12-03 ру") < page.index("2026-12-02 empty") < page.index("2026-12-01 old")
    # Folded by default
    assert f'id="batch-{b_en_old}" open' not in page
    assert f'id="batch-{b_en_empty}" open' not in page
    assert f'id="batch-{b_ru}" open' not in page
    assert "No books" in page
    # Included books
    for title in ("InboxBook", "LegacyShelved", "DiscardedBook", "AiRejected", "CandidateBook", "QueuedApproved", "РусскаяКнига"):
        assert title in page
    # Excluded books
    assert "AlreadyReadBook" not in page
    assert "ManualListBook" not in page

    # Only requested batch is open
    opened = env.client.get(f"/batches?open={b_en_old}").text
    assert f'id="batch-{b_en_old}" open' in opened
    assert f'id="batch-{b_en_empty}" open' not in opened

    # Language filter
    en_only = env.client.get("/batches?lang=en").text
    assert "2026-12-01 old" in en_only and "2026-12-02 empty" in en_only
    assert "2026-12-03 ру" not in en_only
    ru_only = env.client.get("/batches?lang=ru").text
    assert "2026-12-03 ру" in ru_only
    assert "2026-12-01 old" not in ru_only


def test_inbox_and_detail_actions_redirect_back_to_batches(tmp_path):
    env = Env(tmp_path)
    cfg = load_config(env.cfgp)
    with State(env.db) as st:
        bid = library.create_batch(st, cfg, "Batch A", "en")
        n1 = st.add_novel(url="https://x.com/1", site="x.com", title="Book1")
        f1 = env.make_epub("en", "Batch A", "b1.epub")
        st.set_state(n1, "inbox", file_path=str(f1))
        st.set_novel_batch(n1, bid)

        n2 = st.add_novel(url="https://x.com/2", site="x.com", title="Book2")
        f2 = env.make_epub("en", "Batch A", "b2.epub")
        st.set_state(n2, "inbox", file_path=str(f2))
        st.set_novel_batch(n2, bid)

        n_rej = st.add_novel(url="https://x.com/3", site="x.com", title="RejBook")
        st.set_state(n_rej, "rejected", reason="ai low")
        st.set_novel_batch(n_rej, bid)

    back = f"/batches?lang=en&open={bid}"

    # Per-book add to favorites
    r = env.post("/inbox/action", follow_redirects=False, action="favorite", id=n1, next=back)
    assert r.status_code == 303
    assert r.headers["location"].startswith(back + "&msg=")

    # Per-book open
    r_open = env.post("/inbox/action", follow_redirects=False, action="open", id=n1, next=back)
    assert r_open.status_code == 303 and len(env.opened) == 1

    # Bulk discard (one of them is a favorite, so it was confirmed) -> undo
    r_disc = env.post("/inbox/action", action="discard", id=[n1, n2], next=back, drop_favorite="yes")
    assert r_disc.status_code == 200 and f'id="batch-{bid}" open' in r_disc.text
    with State(env.db) as st:
        assert st.get_novel(n1)["state"] == "discarded"
        assert st.get_novel(n2)["state"] == "discarded"
    env.post("/inbox/action", action="undo", id=n1, next=back)
    with State(env.db) as st:
        assert st.get_novel(n1)["state"] == "inbox"

    # Mark read -> disappears from /batches
    r_read = env.post("/inbox/action", action="read", id=n1, next=back)
    assert "Book1" not in r_read.text

    # AI-rejected book action redirects back to /batches
    r_app = env.post(f"/novel/{n_rej}/action", follow_redirects=False, action="approve", next=back)
    assert r_app.status_code == 303 and r_app.headers["location"] == back
    with State(env.db) as st:
        assert st.get_novel(n_rej)["state"] == "approved"


def test_safe_next_and_back_helpers():
    assert safe_next("/batches") == "/batches"
    assert safe_next("/batches?lang=ru&open=12") == "/batches?lang=ru&open=12"
    assert safe_next("/batches?lang=fr&open=abc&evil=1") == "/batches"
    assert safe_next("https://evil.example/batches", default="/batches") == "/batches"
    assert safe_next("//evil.example/batches", default="/inbox") == "/inbox"
    assert safe_next("/novel/42") == "/novel/42"
    assert safe_next("/novel/42?x=1", default="/inbox") == "/inbox"
    assert _back("/batches?lang=en&open=3", msg="ok").headers["location"] == "/batches?lang=en&open=3&msg=ok"
    assert _back("/batches", err="bad").headers["location"] == "/batches?err=bad"


def test_batch_management_create_rename_delete_move(tmp_path):
    env = Env(tmp_path)
    cfg = load_config(env.cfgp)

    # Create
    r = env.post("/batches/create", name="First Batch", lang="en")
    assert "run folder created" in r.text
    assert (env.lib / "en" / "_inbox" / "First Batch").is_dir()
    env.post("/batches/create", name="Second Batch", lang="en")
    env.post("/batches/create", name="Ru Batch", lang="ru")
    # Invalid / duplicate names rejected
    assert "not be empty" in env.post("/batches/create", name="_bad", lang="en").text
    assert "already exists" in env.post("/batches/create", name="First Batch", lang="en").text

    with State(env.db) as st:
        b1 = st.find_batch("en", "First Batch")["id"]
        b2 = st.find_batch("en", "Second Batch")["id"]
        b_ru = st.find_batch("ru", "Ru Batch")["id"]

        n1 = st.add_novel(url="https://x.com/1", site="x.com", title="MoveMe")
        f1 = env.make_epub("en", "First Batch", "m1.epub")
        st.set_state(n1, "inbox", file_path=str(f1))
        st.set_novel_batch(n1, b1)

        n_rej = st.add_novel(url="https://x.com/2", site="x.com", title="RejMove")
        st.set_state(n_rej, "rejected", reason="no")
        st.set_novel_batch(n_rej, b1)

        n_disc = st.add_novel(url="https://x.com/3", site="x.com", title="DiscMove")
        fd = env.lib / "en" / "_discarded" / "d1.epub"
        fd.parent.mkdir(parents=True, exist_ok=True)
        fd.write_bytes(b"epub")
        st.set_state(n_disc, "discarded", file_path=str(fd))
        st.set_novel_batch(n_disc, b1)

    # Rename batch updates folder and stored file_path
    r_ren = env.post(f"/batches/{b1}/rename", name="Renamed Batch", next=f"/batches?open={b1}")
    assert "run renamed" in r_ren.text
    assert not (env.lib / "en" / "_inbox" / "First Batch").exists()
    assert (env.lib / "en" / "_inbox" / "Renamed Batch" / "m1.epub").is_file()
    with State(env.db) as st:
        assert Path(st.get_novel(n1)["file_path"]) == env.lib / "en" / "_inbox" / "Renamed Batch" / "m1.epub"
        # Cannot delete non-empty batch
        with pytest.raises(library.LibraryError, match="not empty"):
            library.delete_batch(st, cfg, b1)

    # Cross-language move refused
    r_cross = env.post("/batches/move", id=n1, target_batch=b_ru, next=f"/batches?open={b1}")
    assert "is for ru books" in r_cross.text

    # Bulk move (inbox moves file on disk, rejected & discarded stay where they are)
    r_move = env.post("/batches/move", id=[n1, n_rej, n_disc], target_batch=b2, next=f"/batches?open={b1}")
    assert "moved to run: 3 done" in r_move.text
    assert (env.lib / "en" / "_inbox" / "Second Batch" / "m1.epub").is_file()
    assert (env.lib / "en" / "_discarded" / "d1.epub").is_file()
    with State(env.db) as st:
        assert st.get_novel(n1)["batch_id"] == b2
        assert st.get_novel(n_rej)["batch_id"] == b2
        assert st.get_novel(n_disc)["batch_id"] == b2
        assert Path(st.get_novel(n1)["file_path"]).parent == env.lib / "en" / "_inbox" / "Second Batch"
        assert Path(st.get_novel(n_disc)["file_path"]).parent == env.lib / "en" / "_discarded"

    # Finished run linked to empty batch gets unlinked and batch can be deleted
    with State(env.db) as st:
        run_id = st.start_run({"fantasy": 1}, b1)
        st.finish_run(run_id, "done")
    r_del = env.post(f"/batches/{b1}/delete", next=f"/batches?open={b1}")
    assert "run deleted" in r_del.text
    assert not (env.lib / "en" / "_inbox" / "Renamed Batch").exists()
    with State(env.db) as st:
        assert st.get_batch(b1) is None
        assert st.get_run(run_id)["batch_id"] is None

    # Active running run blocks deletion
    with State(env.db) as st:
        b_run = library.create_batch(st, cfg, "Active Run Batch", "en")
        st.start_run({"fantasy": 1}, b_run)
        with pytest.raises(library.LibraryError, match="currently using"):
            library.delete_batch(st, cfg, b_run)

    # Batch with only a read/manual book still cannot be deleted
    with State(env.db) as st:
        b_read = library.create_batch(st, cfg, "Only Read Batch", "en")
        nr = st.add_novel(url="https://x.com/99", site="x.com", title="ReadOnly")
        st.set_state(nr, "read")
        st.set_novel_batch(nr, b_read)
        with pytest.raises(library.LibraryError, match="not empty"):
            library.delete_batch(st, cfg, b_read)

    # Non-empty folder on disk blocks deletion
    with State(env.db) as st:
        b_stray = library.create_batch(st, cfg, "Stray File Batch", "en")
        (env.lib / "en" / "_inbox" / "Stray File Batch" / "stray.txt").write_text("hi")
        with pytest.raises(library.LibraryError, match="not empty"):
            library.delete_batch(st, cfg, b_stray)


def test_inbox_link_reparses_the_config_only_when_the_file_changes(tmp_path, monkeypatch):
    from novel_review.web import app as web_app
    cfgp = tmp_path / "config.yaml"

    def write(show: bool) -> None:
        cfgp.write_text(yaml.safe_dump({"categories": {"fantasy": {"genres": ["fantasy"]}},
                                        "ui": {"show_inbox": show}}), encoding="utf-8")

    parsed = []
    real = web_app.load_config
    monkeypatch.setattr(web_app, "load_config", lambda p: parsed.append(p) or real(p))
    client = TestClient(create_app(tmp_path / "t.db", cfgp))
    link = '<a href="/inbox">Inbox</a>'
    assert link not in client.get("/dashboard").text  # no config yet
    write(False)
    assert link not in client.get("/dashboard").text
    assert link not in client.get("/dashboard").text
    assert len(parsed) == 1
    write(True)
    assert link in client.get("/dashboard").text
    assert link in client.get("/dashboard").text
    assert len(parsed) == 2
    cfgp.write_text("categories: [", encoding="utf-8")
    assert link not in client.get("/dashboard").text
