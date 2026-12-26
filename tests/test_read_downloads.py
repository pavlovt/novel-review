"""Read books without a file are downloaded to the read folder, and stay read."""
import threading
import zipfile

import pytest

from novel_review import library, read_downloads, runner, samlib
from novel_review.config import load_config
from novel_review.library import LibraryError
from novel_review.state import State
from tests.test_favorites import Env


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def finish(env):
    env.app.state.read_jobs.job.thread.join(10)
    assert not env.app.state.read_jobs.running()
    return env.app.state.read_jobs.job


def novel(env, nid):
    with State(env.db) as st:
        return st.get_novel(nid)


def test_marking_a_book_without_a_file_as_read_downloads_it_to_the_read_folder(env):
    nid, _ = env.book("Tale", in_file=None, state="approved", favorite=False)
    env.source.delivers["Tale"] = 10
    env.post(f"/novel/{nid}/action", action="read")
    assert finish(env).messages == [(True, "Tale: downloaded")]
    n = novel(env, nid)
    assert n["state"] == "read" and n["file_path"] == str(env.lib / "en" / "_read" / "Tale.epub")
    assert not list((env.lib / "en" / "_inbox").glob(".tmp-*"))
    assert not list(env.lib.glob("_run*.lock"))
    env.post("/inbox/action", action="favorite", id=nid, next="/read")
    with State(env.db) as st:
        assert st.favorite_ids() == {nid}


def test_the_button_downloads_every_read_book_without_a_file_and_one_failure_stops_nothing(env):
    bad, _ = env.book("Bad", in_file=None, state="read", favorite=False)      # delivers nothing: KeyError
    good, _ = env.book("Good", in_file=None, state="read", favorite=True)
    env.book("Has", state="read", favorite=False)
    env.source.delivers["Good"] = 10
    assert "Download the 2 without a file" in env.client.get("/read").text
    env.post("/read/download")
    job = finish(env)
    assert (job.done, job.total) == (2, 2) and sorted(ok for ok, _ in job.messages) == [False, True]
    assert novel(env, good)["file_path"] and not novel(env, bad)["file_path"]
    page = env.client.get("/read").text
    assert "Download the 1 without a file" in page and "Good: downloaded" in page
    with State(env.db) as st:
        assert st.get_stage(bad, "error")


def test_a_read_book_you_already_have_from_another_site_is_not_downloaded(env):
    env.book("Twin", favorite=False)
    with State(env.db) as st:
        st.db.execute("UPDATE novels SET author='Ann Author'")
        nid = st.add_novel(url="https://y.com/Twin", site="y.com", title="Twin", author="Ann Author")
        st.set_state(nid, "read")
        out = read_downloads.download_read(st, {"en": load_config(env.cfgp)}, nid,
                                           lambda *a, **k: pytest.fail("downloaded"))
    assert "already have it from x.com" in out


def test_a_run_in_progress_refuses_the_download_and_the_book_can_be_tried_again(env):
    nid, _ = env.book("Tale", in_file=None, state="read", favorite=False)
    env.source.delivers["Tale"] = 10
    lock = runner.lock_file(load_config(env.cfgp))
    runner._acquire(lock)
    env.post("/read/download", id=nid)
    assert "a run or another download is going" in finish(env).messages[0][1]
    assert lock.exists()
    lock.unlink()
    env.post("/read/download", id=nid)
    finish(env)
    assert novel(env, nid)["file_path"]


def test_progress_is_shown_and_a_book_added_meanwhile_joins_the_queue(env):
    a, _ = env.book("A", in_file=None, state="read", favorite=False)
    b, _ = env.book("B", in_file=None, state="approved", favorite=False)
    env.source.delivers.update(A=10, B=10)
    gate, started, real = threading.Event(), threading.Event(), env.source.download

    def slow(url, out_dir, **kw):
        started.set()
        assert gate.wait(10)
        return real(url, out_dir, **kw)

    jobs = env.app.state.read_jobs
    with State(env.db) as st:
        cfgs = {"en": load_config(env.cfgp)}
        jobs.add(env.db, cfgs, [a], slow)
        assert started.wait(10)
        assert jobs.waiting(a) and env.client.get("/run-active").json() == {"active": True}
        assert "Downloading read books" in env.client.get(f"/novel/{a}").text
        st.set_state(b, "read")
    jobs.add(env.db, cfgs, [a, b])
    assert "0 of 2 done" in env.client.get("/read/job").text
    gate.set()
    job = finish(env)
    assert job.done == job.total == 2 and novel(env, b)["file_path"]
    assert env.client.get("/read/job").headers["HX-Refresh"] == "true"


def test_no_free_copy_is_recorded_and_a_book_taken_off_the_list_is_not_filed(env):
    nid, _ = env.book("Tale", in_file=None, state="read", favorite=False)
    cfgs = {"en": load_config(env.cfgp)}

    def none_free(*a, **k):
        raise samlib.NoFreeCopy("paid only")

    with State(env.db) as st:
        with pytest.raises(samlib.NoFreeCopy):
            read_downloads.download_read(st, cfgs, nid, none_free)
        assert st.get_stage(nid, "manual")["reason"] == "paid only" and st.get_novel(nid)["state"] == "read"
        st.set_state(nid, "candidate")
        with pytest.raises(LibraryError, match="no longer"):
            library.add_read_file(st, cfgs["en"], nid, env.lib / "x.epub")
        local = st.add_novel(url="file:///x.epub", site="local", title="Local")
        st.set_state(local, "read")
        assert not read_downloads.can_download(st.get_novel(local))


def test_a_file_imported_for_a_read_book_keeps_it_read(env, tmp_path):
    nid, _ = env.book("Tale", in_file=None, state="read", favorite=False)
    with State(env.db) as st:
        st.set_stage(nid, "manual", "hold", "paid only")
    assert 'name="batch_id"' not in env.client.get(f"/novel/{nid}").text
    file = tmp_path / "mine.epub"
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
        z.writestr("c.opf", '<package xmlns="http://www.idpf.org/2007/opf"/>')
    r = env.client.post(f"/novel/{nid}/import", files={"file": ("mine.epub", file.read_bytes())})
    assert "imported to the read folder" in r.text
    n = novel(env, nid)
    assert n["state"] == "read" and n["file_path"] == str(env.lib / "en" / "_read" / "Tale.epub")
    with State(env.db) as st:
        assert st.get_stage(nid, "manual") is None
