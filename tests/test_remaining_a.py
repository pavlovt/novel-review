import os
from types import SimpleNamespace

import pytest

from novel_review import discovery, pipeline, runner
from novel_review.ai_review import Reviewer
from novel_review.config import load_config
from novel_review.dedup import normalize_url
from novel_review.heuristics import HeuristicsConfig
from novel_review.state import State
from tests.test_ai_review import FakeClient, review_result
from tests.test_discovery import FakeScraper
from tests.test_heuristics import good
from tests.test_runner import FakeReviewer, World, cand

CFG = load_config("config.yaml")
H = HeuristicsConfig(min_chars=300, min_total_chars=600)


class Flaky(FakeScraper):
    """The second novel page fails, the third is an empty (blocked) page."""
    def get_soup(self, url):
        self.fetched.append(url)
        if "genre" in url:
            return super().get_soup(url)
        n = len([u for u in self.fetched if "genre" not in u])
        if n == 2:
            raise RuntimeError("503")
        return "<html></html>" if n == 3 else super().get_soup(url)


def test_one_bad_novel_page_does_not_end_the_listing_and_blank_pages_are_dropped():
    fake = Flaky("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=5, scraper=fake))
    assert len(got) == 5 and all(c.title for c in got)


def test_a_failing_listing_page_ends_only_that_genre():
    class NoListing(FakeScraper):
        def get_soup(self, url):
            if "Xianxia" in url:
                raise RuntimeError("503")
            return super().get_soup(url)

    fake = NoListing("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Xianxia", "Fantasy"], limit=2, scraper=fake))
    assert len(got) == 2


def test_only_real_tracking_parameters_are_dropped_from_urls():
    url = "https://x.com/n?id=5&reference=a&sourceId=2&utm_x=1&ref=3&source=rss&fbclid=z&gclid=y"
    assert normalize_url(url) == "x.com/n?id=5&reference=a&sourceId=2"


def test_possible_duplicate_of_a_rejected_book_is_not_held(tmp_path):
    w = World(tmp_path, [cand("Silver Moon Cultivator", "Fantasy")])
    nid = w.state.add_novel(url="old.example/silver-moon", site="old.example",
                            title="Silver Moon Cultivator", author="Someone Else")
    w.state.set_state(nid, "rejected", "stage5: weak prose")
    rv = FakeReviewer()
    s = w.run({"fantasy": 1}, rv)
    assert rv.reviewed == ["Silver Moon Cultivator"] and s.held == 0 and not w.state.links("possible")
    w.state.close()


def test_site_means_need_enough_rated_novels(tmp_path):
    with State(tmp_path / "t.db") as st:
        for i in range(12):
            st.add_novel(url=f"a.com/{i}", site="a.com", title=f"T{i}", rating=2.5, votes=10, rating_scale=5)
        for i in range(3):
            st.add_novel(url=f"b.com/{i}", site="b.com", title=f"B{i}", rating=9, votes=10, rating_scale=10)
        st.add_novel(url="a.com/none", site="a.com", title="Unrated")
        assert st.site_means() == {"a.com": 5.0}              # 0-10 scale; b.com has too few


def test_stage1_uses_the_sites_own_mean(tmp_path):
    with State(tmp_path / "t.db") as st:
        for i in range(12):
            st.add_novel(url=f"novelfull.com/low{i}", site="novelfull.com", title=f"L{i}",
                         rating=5, votes=10, rating_scale=10)
        nid = st.add_novel(url="https://novelfull.com/x.html", site="novelfull.com", title="X",
                           genres=["Fantasy"], chapters=300, rating=8.0, votes=10, rating_scale=10,
                           status="ongoing")
        out = pipeline.review_novel(st, nid, "fantasy", CFG, Reviewer(FakeClient({}), CFG))
        assert out == "rejected" and "Bayesian" in st.get_novel(nid)["reason"]


def test_a_retried_novel_skips_the_synopsis_screen_it_already_passed(tmp_path):
    with State(tmp_path / "t.db") as st:
        nid = st.add_novel(url="https://novelfull.com/x.html", site="novelfull.com", title="X",
                           author="A", synopsis="s", genres=["Fantasy"], chapters=300, rating=8.8,
                           votes=500, rating_scale=10, status="ongoing")
        st.set_stage(nid, "stage2_ai", "pass", "fits", {"fits_category": True})
        client = FakeClient({"claude-haiku-5-5": [review_result(8)]})
        sample = lambda url, first, last: (None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))])
        out = pipeline.review_novel(st, nid, "fantasy", CFG, Reviewer(client, CFG), sample, H)
        assert out == "approved" and len(client.calls) == 1


def test_system_prompts_carry_no_cache_marker_they_are_too_short_to_cache():
    client = FakeClient({"claude-haiku-5-5": [review_result(8)]})
    Reviewer(client, CFG).review("T", "fantasy", ["ch"])
    assert client.calls[0]["system"] == [{"type": "text", "text": client.calls[0]["system"][0]["text"]}]


def test_interrupted_run_is_kept_paused_when_no_process_holds_the_lock(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path)
    with State(tmp_path / "t.db") as st:
        run_id = st.start_run({"fantasy": 1})
        lock = tmp_path / "_run.lock"
        lock.write_text(str(os.getpid()))                    # a live process holds it
        runner.recover_interrupted(st, cfg)
        assert st.get_run(run_id)["status"] == "running"
        lock.unlink()
        runner.recover_interrupted(st, cfg)
        assert st.get_run(run_id)["status"] == "paused"


@pytest.mark.parametrize("command", ["serve", "status"])
def test_serve_and_status_keep_interrupted_runs(tmp_path, monkeypatch, command):
    import uvicorn

    from novel_review import cli
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    db = tmp_path / "t.db"
    with State(db) as st:
        run_id = st.start_run({"fantasy": 1})
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    args = SimpleNamespace(db=str(db), config=str(tmp_path / "c.yaml"), host="127.0.0.1", port=1)
    getattr(cli, f"cmd_{command}")(args, cfg)
    with State(db) as st:
        assert st.get_run(run_id)["status"] == "paused"
