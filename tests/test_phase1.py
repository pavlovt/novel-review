from datetime import datetime, timedelta, timezone

import pytest
import yaml

from novel_review.config import ConfigError, load_config, parse_config
from novel_review.dedup import (
    check_duplicate,
    normalize_url,
    pick_balanced,
    pick_preferred,
    title_key,
)
from novel_review.filters import (
    Candidate,
    bayesian_rating,
    stage1,
    stage2_keywords,
    uncovered_labels,
)
from novel_review.runner import spread_copies
from novel_review.sources_index import SourceIndex
from novel_review.state import State

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


@pytest.fixture
def cfg(tmp_path):
    c = load_config("config.yaml")
    c.filters.max_months_since_update = 12   # the staleness tests must not depend on the user's setting
    c.exclude.genres = ["Harem", "Smut", "Yaoi", "Shounen Ai"]   # nor the exclusions or the comedy bar
    c.filters.min_rating_by_genre = {"Comedy": 8.5}
    return c


def _raw():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def cand(**kw):
    base = {"url": "https://novelfull.com/a-novel.html", "title": "A Novel", "author": "Bob",
                "genres": ["Fantasy"], "chapters": 300, "status": "completed", "rating": 8.8, "votes": 184,
                "synopsis": "A tale of magic."}
    base.update(kw)
    return Candidate(**base)


# config ---------------------------------------------------------------
def test_sample_config_loads(cfg):
    assert list(cfg.categories)[:3] == ["apocalypse", "fantasy", "sci-fi"]
    assert {"romance", "horror", "xianxia", "martial-arts"} <= set(cfg.categories)
    assert cfg.sites["novelfull.com"].preferred == 1
    assert cfg.sites["readnovelfull.com"].adapter == "readnovelfull"
    assert cfg.dedup.ask_from == 80


def test_config_errors_are_collected():
    raw = _raw()
    raw["review"]["reject_at"] = 9
    raw["dedup"]["ask_from"] = 99
    raw["default_quota"]["nope"] = 2
    raw["exclude"]["title_regex"] = ["("]
    raw["categories"]["empty"] = {}
    with pytest.raises(ConfigError) as e:
        parse_config(raw)
    msg = str(e.value)
    for part in ("reject_at", "ask_from", "nope", "title_regex", "categories.empty"):
        assert part in msg


def test_config_rejects_unknown_key():
    raw = _raw()
    raw["filters"]["min_chapter"] = 5
    with pytest.raises(ConfigError, match="unknown key"):
        parse_config(raw)


def test_weights_that_add_up_to_zero_are_rejected():
    from novel_review.ai_review import CRITERIA
    raw = _raw()
    raw["review"]["weights"] = {k: 0 for k in CRITERIA}
    with pytest.raises(ConfigError, match="add up to more than 0"):
        parse_config(raw)
    raw["review"]["weights"] = {k: 0 for k in CRITERIA[1:]}          # the first one counts 1
    parse_config(raw)


@pytest.mark.parametrize("bad", ["3000", None, True, -1, 1.5])
def test_max_queued_chapters_must_be_a_non_negative_integer(bad):
    raw = _raw()
    raw["download"]["max_queued_chapters_per_site"] = bad
    with pytest.raises(ConfigError, match="max_queued_chapters_per_site"):
        parse_config(raw)


def test_add_categories_keeps_cyrillic_labels(tmp_path):
    from novel_review.config import add_categories
    p = tmp_path / "c.yaml"
    p.write_text("categories:\n  fantasy:\n    genres: [Fantasy]\n", encoding="utf-8")
    assert add_categories(p, ["Боевое Фэнтези", "Фэнтези!!", "!!!"]) == ["боевое-фэнтези", "фэнтези"]
    cats = load_config(p).categories
    assert cats["боевое-фэнтези"].genres == ["Боевое Фэнтези"]
    assert add_categories(p, ["боевое фэнтези"]) == []


# filters --------------------------------------------------------------
def test_bayesian_one_vote_does_not_beat_many():
    one = bayesian_rating(5.0, 1, 5, 7.0, 50)       # 5/5 -> 10/10 from one vote
    many = bayesian_rating(8.8, 184, 10, 7.0, 50)
    assert one < 7.1 < many
    assert many == pytest.approx((184 * 8.8 + 50 * 7) / 234)


def test_stage1_passes_good(cfg):
    r = stage1(cand(), cfg, now=NOW)
    assert r.passed and r.categories == ["fantasy"] and r.bayesian > 8


@pytest.mark.parametrize("kw,needle", [
    ({"genres": ["Adult"], "synopsis": "x"}, "no category"),
    ({"genres": ["Fantasy", "Harem"]}, "excluded genre"),
    ({"chapters": 10}, "chapters"),
    ({"status": "hiatus"}, "status"),
    ({"status": "ongoing", "last_update": NOW - timedelta(days=500)}, "not updated"),
    ({"has_mtl": True}, "machine"),
    ({"rating": 2.0, "votes": 20, "rating_scale": 5}, "Bayesian"),
    ({"rating": 6.0, "votes": 500}, "Bayesian"),
])
def test_stage1_rejects(cfg, kw, needle):
    r = stage1(cand(**kw), cfg, now=NOW)
    assert not r.passed and any(needle in x for x in r.reasons)


def test_stage1_unknown_values_pass(cfg):
    assert stage1(cand(rating=None, votes=None, chapters=None, status=None), cfg, now=NOW).passed


def test_stage1_category_by_keyword_whole_word(cfg):
    c = cand(genres=[], synopsis="After the doomsday, he survives.")
    assert stage1(c, cfg, now=NOW).categories == ["apocalypse"]
    assert not stage1(cand(genres=[], synopsis="A workspace drama."), cfg, now=NOW).passed


def test_stage1_author_url_title_exclusions(cfg):
    cfg.exclude.authors = ["bob"]
    cfg.exclude.urls = ["http://www.novelfull.com/a-novel.html/"]
    cfg.exclude.title_regex = [r"^a "]
    r = stage1(cand(), cfg, now=NOW)
    assert len(r.reasons) == 3


def test_stage2_keywords(cfg):
    cfg.exclude.keywords = ["Villainess"]
    assert not stage2_keywords(cand(synopsis="Reborn as a villainess"), cfg).passed
    assert stage2_keywords(cand(), cfg).passed


# dedup ----------------------------------------------------------------
def test_normalize_url():
    assert (normalize_url("HTTPS://www.NovelFull.com/x/?utm_source=a&page=2#top")
            == "novelfull.com/x?page=2")
    assert normalize_url("http://novelfull.com/x/") == normalize_url("https://www.novelfull.com/x")


def test_title_key_ignores_punctuation_articles_case():
    assert title_key("The Dragon's Throne!", "Li Wei") == title_key("dragons throne", "li wei")


def test_same_novel_two_sites_slightly_different_titles(cfg):
    a = cand(url="https://novelfull.com/beginning-after-the-end.html",
             title="The Beginning After The End", author="TurtleMe")
    b = cand(url="https://freewebnovel.com/novel/beginning-after-end",
             title="Beginning After the End (Web Novel)", author="Turtle Me")
    v = check_duplicate(b, [a], cfg.dedup)
    assert v.kind == "duplicate" and v.match is a


def test_same_url_and_alt_names(cfg):
    a = cand(alt_names=["Shen Yin Wang Zuo"], title="Throne of Seal")
    b = cand(url="https://other.com/n", title="Shen Yin Wang Zuo", author="Bob")
    assert check_duplicate(b, [a], cfg.dedup).kind == "duplicate"
    assert check_duplicate(cand(url="http://www.novelfull.com/a-novel.html/"), [a],
                           cfg.dedup).reason == "same URL"


def test_placeholder_alt_names_are_not_a_match(cfg):
    # novelfull shows "N/A" when a novel has no alternative name; two such books are not twins
    a = cand(title="This Game Is Too Realistic", author="Morning Star LL",
             url="https://novelfull.com/this-game-is-too-realistic.html", alt_names=["N/A"])
    b = cand(title="Lich for Hire", author="Someone Else", synopsis="A different tale entirely.",
             url="https://novelfull.com/lich-for-hire.html", alt_names=["N/A"])
    assert check_duplicate(b, [a], cfg.dedup).kind == "new"


def test_uncertain_and_user_decision(cfg):
    a = cand(title="Eternal Dawn Online", author="Alice", url="https://a.com/1")
    b = cand(title="Eternal Dawn Online", author="Someone Else", url="https://b.com/1")
    v = check_duplicate(b, [a], cfg.dedup)
    assert v.kind == "uncertain"
    key = frozenset((normalize_url(a.url), normalize_url(b.url)))
    assert check_duplicate(b, [a], cfg.dedup, {key: False}).kind == "new"
    assert check_duplicate(b, [a], cfg.dedup, {key: True}).kind == "duplicate"


def test_missing_author_is_uncertain_and_unrelated_is_new(cfg):
    a = cand(title="Eternal Dawn Online", author="Alice", url="https://a.com/1")
    assert check_duplicate(cand(title="Eternal Dawn Online", author=None, url="https://b.com/2",
                                synopsis="Other."),
                           [a], cfg.dedup).kind == "uncertain"
    assert check_duplicate(cand(title="Sword Saint", author="Zed", url="https://b.com/3",
                                synopsis="Other."),
                           [a], cfg.dedup).kind == "new"


def test_pick_preferred(cfg):
    nf = cand(url="https://novelfull.com/x", chapters=100)
    fw = cand(url="https://freewebnovel.com/x", chapters=900)
    other1 = cand(url="https://zzz.com/x", chapters=100)
    other2 = cand(url="https://yyy.com/x", chapters=200)
    assert pick_preferred(fw, nf, cfg.sites) is nf
    assert pick_preferred(other1, other2, cfg.sites) is other2


def test_uncovered_labels_lists_what_no_category_or_exclude_covers(cfg):
    a = cand(genres=["Fantasy", "Harem", "Wuxia"], tags=["Dungeons", "Cheat Systems"], url="https://a.com/1")
    b = cand(genres=["Fantasy", "Adult", ""], tags=["cheat systems"], url="https://b.com/2")
    got = uncovered_labels([a, b], cfg)
    assert [(e["kind"], e["label"], e["novels"]) for e in got] == [
        ("tag", "Cheat Systems", 2), ("genre", "Adult", 1), ("tag", "Dungeons", 1)]
    assert got[0]["sites"] == {"a.com", "b.com"}


def test_add_categories_keeps_comments_and_line_endings(tmp_path):
    from novel_review.config import add_categories
    text = ("categories:\r\n  fantasy:\r\n    genres: [Fantasy]   # kept\r\n\r\n"
            "exclude:\r\n  genres: [Harem]\r\n")
    p = tmp_path / "c.yaml"
    p.write_bytes(text.encode())
    assert add_categories(p, ["Cheat Systems", "fantasy", "Dungeons", "Cheat Systems"]) == ["cheat-systems", "dungeons"]
    out = p.read_bytes().decode()
    assert "# kept" in out and "\n" not in out.replace("\r\n", "")          # still CRLF throughout
    assert out.index("dungeons:") < out.index("exclude:")
    cfg = load_config(p)
    assert cfg.categories["cheat-systems"].genres == ["Cheat Systems"]
    assert add_categories(p, ["Dungeons"]) == []                              # nothing new, nothing written


def test_labels_add_makes_categories_of_new_genres_and_tags(tmp_path):
    import shutil

    from novel_review import cli
    shutil.copy("config.yaml", tmp_path / "c.yaml")
    db = tmp_path / "s.db"
    with State(db) as st:
        st.add_novel(url="https://a.com/1", site="a.com", title="One", author="A",
                     genres=["Fantasy", "Adult", "Steampunk"], tags=["Dungeons", "Gore"])
    assert cli.main(["--config", str(tmp_path / "c.yaml"), "--db", str(db), "labels", "--add"]) == 0
    cats = load_config(tmp_path / "c.yaml").categories
    assert {"steampunk", "dungeons"} <= set(cats)
    assert "adult" not in cats and "gore" not in cats                      # explicit labels stay out


def test_pick_balanced_takes_the_site_with_fewer_books(cfg):
    nf = cand(url="https://novelfull.com/x", chapters=100)
    fw = cand(url="https://freewebnovel.com/x", chapters=100)
    assert pick_balanced(nf, fw, {"novelfull.com": 5, "freewebnovel.com": 2}, cfg.sites) is fw
    assert pick_balanced(nf, fw, {"novelfull.com": 1, "freewebnovel.com": 2}, cfg.sites) is nf
    assert pick_balanced(nf, fw, {}, cfg.sites) is nf                # equal load: `preferred` rank
    short = cand(url="https://freewebnovel.com/y", chapters=50)      # a cut-off copy never wins
    assert pick_balanced(nf, short, {"novelfull.com": 9}, cfg.sites) is nf


def test_spread_copies_keeps_one_copy_per_novel_and_evens_out_sites(cfg):
    def copies(title, author):
        return [(cand(url=f"https://{h}/{title}", title=title, author=author, chapters=100), None)
                for h in ("novelfull.com", "freewebnovel.com")]
    items = [x for t, a in [("Sword Saint One", "Ann"), ("Eternal Dawn Online", "Bea"),
                            ("Crimson Gate Chronicle", "Cy"), ("Silent Tide Rising", "Di")]
             for x in copies(t, a)]
    load = {}
    kept = spread_copies(items, cfg, {}, load)
    assert len(kept) == 4
    assert load == {"novelfull.com": 2, "freewebnovel.com": 2}


def test_spread_copies_leaves_different_novels_alone(cfg):
    a = (cand(url="https://novelfull.com/a", title="Sword Saint", author="Zed"), None)
    b = (cand(url="https://novelfull.com/b", title="Moon Harbor", author="Yan"), None)
    assert spread_copies([a, b], cfg, {}, {}) == [a, b]


# sources index --------------------------------------------------------
INDEX = {"crawlers": {
    "sources/en/n/novelfull.py": {"base_urls": ["https://novelfull.com/"], "language": "en",
                                  "can_search": True, "has_mtl": False,
                                  "request_rate_limit": 2, "is_disabled": False},
    "sources/en/m/mtl.py": {"base_urls": ["https://www.mtlsite.com/"], "language": "en",
                            "has_mtl": True},
    "sources/zh/d.py": {"base_urls": ["https://dead.cn/"], "language": "zh",
                        "can_search": True, "is_disabled": True},
}}


def test_sources_index():
    idx = SourceIndex.from_data(INDEX)
    assert idx.can_download("https://www.novelfull.com/x.html")
    assert idx.has_mtl("https://mtlsite.com/n/1") and not idx.has_mtl("https://novelfull.com/")
    assert not idx.can_download("https://dead.cn/x") and not idx.can_download("https://nope.org")
    assert [s.base_urls[0] for s in idx.searchable()] == ["https://novelfull.com/"]
    assert idx.find("https://novelfull.com/").request_rate_limit == 2
    assert SourceIndex.from_data(list(INDEX["crawlers"].values())).sources[0].can_search


# state ----------------------------------------------------------------
def test_state_roundtrip(tmp_path):
    with State(tmp_path / "s.db") as st:
        assert st.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        a = st.add_novel(url="novelfull.com/a", site="novelfull.com", title="A", genres=["Fantasy"])
        assert st.add_novel(url="novelfull.com/a", site="x", title="A2") == a
        b = st.add_novel(url="freewebnovel.com/a", site="freewebnovel.com", title="A")
        assert st.get_novel(a)["genres"] == ["Fantasy"]
        st.set_stage(a, "stage1", "pass", "ok", {"k": 1})
        st.set_stage(a, "stage1", "reject", "later")
        assert st.get_stage(a, "stage1")["verdict"] == "reject"
        st.add_score(a, "haiku", {"prose": 8}, 7.5, "good")
        assert st.get_scores(a)[0]["criteria"] == {"prose": 8}

        run = st.start_run({"fantasy": 2})
        st.add_to_quota(run, "fantasy")
        assert st.quota_status(run) == {"fantasy": (1, 2)}
        st.finish_run(run, "done", "found 1 of 2")
        assert st.get_run(run)["status"] == "done"

        shelf = st.add_shelf("Favourites")
        st.set_state(a, "shelved", shelf_id=shelf)
        with pytest.raises(ValueError):
            st.delete_shelf(shelf)
        st.set_state(a, "discarded")
        st.add_decision(a, "discard", ai_total=7.5)
        assert st.decisions(a)[0]["decision"] == "discard"

        st.link_duplicates(b, a, "possible", 85)
        assert st.get_link(a, b) == "possible" and st.decided_pairs() == {}
        st.link_duplicates(a, b, "same")
        assert st.decided_pairs() == {frozenset(("novelfull.com/a", "freewebnovel.com/a")): True}
        st.set_state(a, "inbox", file_path="x.epub")
        assert Candidate.from_row(st.get_novel(a)).title == "A"
        st.delete_shelf(shelf)


def test_comedy_needs_a_higher_rating(cfg):
    ok = stage1(cand(genres=["Fantasy", "Comedy"], rating=9.3, votes=2000), cfg, now=NOW)
    assert ok.passed
    meh = stage1(cand(genres=["Fantasy", "Comedy"], rating=8.2, votes=2000), cfg, now=NOW)
    assert not meh.passed and any("Comedy needs a rating" in w for w in meh.reasons)
    unrated = stage1(cand(genres=["Fantasy", "comedy"], rating=None, votes=None), cfg, now=NOW)
    assert any("no rating" in w for w in unrated.reasons)
    # a non-comedy with the same 8.2 rating is unaffected
    assert stage1(cand(rating=8.2, votes=2000), cfg, now=NOW).passed


def test_a_genres_own_minimum_can_be_lower_than_the_general_one(cfg):
    cfg.filters.min_rating_by_genre = {"Comedy": 6.0}
    ok = stage1(cand(genres=["Fantasy", "Comedy"], rating=6.8, votes=2000), cfg, now=NOW)
    assert ok.passed                     # 6.8 is under the general 7.0 but over the comedy minimum
    low = stage1(cand(genres=["Fantasy", "Comedy"], rating=5.4, votes=2000), cfg, now=NOW)
    assert not low.passed and any("Comedy needs a rating of 6.0" in w for w in low.reasons)
    # other genres still use the general minimum
    assert not stage1(cand(rating=6.8, votes=2000), cfg, now=NOW).passed


def _discover_env(tmp_path, monkeypatch):
    import shutil

    from novel_review import cli
    shutil.copy("config.yaml", tmp_path / "c.yaml")
    monkeypatch.setattr(cli.discovery, "discover",
                        lambda *a, **kw: iter([cand(site="novelfull.com", genres=["Fantasy", "Steampunk"])]))
    first = next(iter(load_config(tmp_path / "c.yaml").categories))
    return cli, ["--config", str(tmp_path / "c.yaml"), "--db", str(tmp_path / "s.db"),
                 "discover", "--category", first, "--site", "novelfull.com"]


def test_discover_leaves_the_config_alone_without_add(tmp_path, monkeypatch, capsys):
    cli, argv = _discover_env(tmp_path, monkeypatch)
    before = (tmp_path / "c.yaml").read_bytes()
    assert cli.main(argv) == 0
    assert (tmp_path / "c.yaml").read_bytes() == before
    assert "--add" in capsys.readouterr().out


def test_discover_add_adds_new_genres(tmp_path, monkeypatch):
    cli, argv = _discover_env(tmp_path, monkeypatch)
    assert cli.main([*argv, "--add"]) == 0
    assert "steampunk" in load_config(tmp_path / "c.yaml").categories


def test_review_with_an_unknown_category_says_so(tmp_path, capsys):
    from novel_review import cli
    rc = cli.main(["--config", "config.yaml", "--db", str(tmp_path / "s.db"),
                   "review", "https://novelfull.com/x.html", "--category", "nope"])
    assert rc == 2 and "unknown category 'nope'; known:" in capsys.readouterr().out
