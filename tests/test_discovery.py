from datetime import datetime
from pathlib import Path

import pytest

from novel_review import cli, discovery
from novel_review.discovery import freewebnovel, novelcool, novelfull, readnovelfull
from novel_review.state import State

FX = Path(__file__).parent / "fixtures" / "discovery"


def read(name):
    return (FX / name).read_text(encoding="utf8")


def test_novelfull_listing():
    items = novelfull.parse_listing(read("novelfull_genre.html"), "https://novelfull.com")
    assert len(items) == 20
    assert items[0].url == "https://novelfull.com/complete-martial-arts-attributes.html"
    assert items[0].latest_chapter == 5044 and items[0].author


def test_novelfull_novel():
    c = novelfull.parse_novel(read("novelfull_novel.html"), "https://novelfull.com/x.html")
    assert c.title == "The Divine Urban Physician" and c.author == "The Wind Laughs"
    assert c.genres == ["Action", "Fantasy", "Slice of Life"]
    assert (c.rating, c.votes, c.rating_scale) == (8.8, 1479, 10)
    assert c.status == "ongoing" and c.synopsis and c.chapters


def test_readnovelfull_listing():
    items = readnovelfull.parse_listing(read("readnovelfull_genre.html"), "https://readnovelfull.com")
    assert len(items) == 20          # the sidebar's lists are not novels of this listing
    assert items[0].url.startswith("https://readnovelfull.com/") and items[0].latest_chapter
    assert items[0].author


def test_readnovelfull_novel():
    c = readnovelfull.parse_novel(read("readnovelfull_novel.html"), "https://readnovelfull.com/x.html")
    assert c.title == "World Defying Dan God" and c.author == "Ji Xiao Zei, Solitary Little Thief"
    assert c.genres[:2] == ["Fantasy", "Comedy"] and c.status == "ongoing"
    assert (c.rating, c.votes, c.rating_scale) == (8.7, 9470, 10)
    assert c.chapters == 3820 and c.synopsis and "Wddg" in c.alt_names


def test_readnovelfull_listing_url_for_a_category_without_genres():
    assert readnovelfull.listing_url("https://r.com", "most-popular", 1) == \
        "https://r.com/novel-list/most-popular-novel?page=1"


def test_novelcool_listing_url_for_a_category_without_genres():
    assert novelcool.listing_url("https://n.com", "most-popular", 2) == "https://n.com/category/popular_2.html"


def test_readnovelfull_listing_url():
    assert readnovelfull.listing_url("https://r.com", "Martial Arts", 2) == "https://r.com/genres/martial+arts?page=2"
    assert readnovelfull.listing_url("https://r.com", "completed-novel", 1) == "https://r.com/novel-list/completed-novel?page=1"


def test_novelcool_listing_keeps_only_novels():
    html = read("novelcool_genre.html")
    items = novelcool.parse_listing(html, "https://www.novelcool.com")
    badges = [b.get_text(strip=True) for b in novelcool.BeautifulSoup(html, "lxml").select(".book-type")]
    assert 0 < len(items) == badges.count("Novel") < len(badges)    # manga share the /novel/ urls
    assert all(i.url.startswith("https://www.novelcool.com/novel/") and i.title for i in items)


def test_novelcool_novel():
    c = novelcool.parse_novel(read("novelcool_novel.html"), "https://www.novelcool.com/novel/Shadow-Slave.html")
    assert c.title == "Shadow Slave" and c.author == "Guiltythree"
    assert c.genres == ["Fantasy", "Action", "Adventure", "Romance"] and c.status == "ongoing"
    assert (c.rating, c.votes, c.rating_scale) == (4.9, 1240, 5)
    assert c.chapters == 2500 and c.last_update == datetime(2025, 7, 30)
    assert c.synopsis == ""                      # the site shows "N/A" when it has none


def test_novelcool_tags_are_kept_apart_from_genres():
    html = """<h1 class="bookinfo-title">T</h1><div class="bookinfo-category-list">
      <div class="bk-cate-item bk-cate-type1"><a href="/category/updated.html">Ongoing</a></div>
      <div class="bk-cate-item"><a href="/category/Fantasy.html">Fantasy</a></div>
      <div class="bk-cate-item"><a href="/category/Cheat+Systems.html">Cheat Systems</a></div>
      <div class="bk-cate-item"><a href="/category/Dungeons.html">Dungeons</a></div>
      <div class="bk-cate-item"><a href="/category/Completed.html">Completed</a></div></div>"""
    c = novelcool.parse_novel(html, "https://www.novelcool.com/novel/T.html")
    assert c.genres == ["Fantasy"] and c.tags == ["Cheat Systems", "Dungeons"] and c.status == "ongoing"


def test_novelcool_listing_url():
    assert novelcool.listing_url("https://n.com", "popular", 1) == "https://n.com/category/popular.html"
    assert novelcool.listing_url("https://n.com", "Fantasy", 3) == "https://n.com/category/Fantasy_3.html"
    assert novelcool.listing_url("https://n.com", "Slice of Life", 2) == "https://n.com/category/Slice%20of%20Life_2.html"
    with pytest.raises(ValueError):          # unknown names would return a generic list
        novelcool.listing_url("https://n.com", "Modern Life", 1)


def test_freewebnovel_listing():
    items = freewebnovel.parse_listing(read("freewebnovel_genre.html"), "https://freewebnovel.com")
    assert len(items) == 20
    assert items[0].rating == 4.0 and "Fantasy" in items[0].genres and items[0].chapters == 226
    assert items[0].origin == "English Novel"


def test_freewebnovel_novel():
    c = freewebnovel.parse_novel(read("freewebnovel_novel.html"), "https://freewebnovel.com/novel/i-am-zeus")
    assert c.title == "I Am Zeus" and c.author == "Chaosgod24"
    assert "Fantasy" in c.genres and c.status == "ongoing"
    assert (c.rating, c.votes, c.rating_scale) == (4.3, 15, 5)
    assert c.synopsis.startswith("A man from modern Earth")


class FakeScraper:
    """Serves fixtures: listing pages get the genre fixture, any novel page the novel fixture."""
    def __init__(self, listing, novel):
        self.listing, self.novel, self.fetched = listing, novel, []

    def get_soup(self, url):
        self.fetched.append(url)
        return read(self.listing if ("genre" in url or "sort" in url) else self.novel)


def test_discover_yields_candidates_from_both_layouts():
    for adapter, host, listing, novel in [
        ("novelfull", "novelfull.com", "novelfull_genre.html", "novelfull_novel.html"),
        ("freewebnovel", "freewebnovel.com", "freewebnovel_genre.html", "freewebnovel_novel.html"),
    ]:
        fake = FakeScraper(listing, novel)
        got = list(discovery.discover(host, adapter, ["Fantasy"], limit=3, scraper=fake))
        assert len(got) == 3 and all(c.rating and c.genres for c in got)
        assert len(fake.fetched) == 4  # 1 listing + 3 novel pages (limit stops early)


def test_cli_add_known_layout_stores_novel(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "make_scraper", lambda base: FakeScraper("", "novelfull_novel.html"))
    db = tmp_path / "t.db"
    cfg = tmp_path / "c.yaml"
    cfg.write_text("categories:\n  fantasy: {genres: [Fantasy]}\nsites:\n  novelfull.com: {adapter: novelfull}\n")
    assert cli.main(["--config", str(cfg), "--db", str(db), "add", "https://novelfull.com/the-divine-urban-physician.html"]) == 0
    with State(db) as s:
        rows = s.all_novels()
    assert len(rows) == 1 and rows[0]["title"] == "The Divine Urban Physician"


def test_freewebnovel_novel_update_date():
    c = freewebnovel.parse_novel(read("freewebnovel_novel.html"), "https://freewebnovel.com/novel/i-am-zeus")
    assert c.last_update == datetime(2026, 12, 18, 8, 19, 52)
    assert novelfull.parse_novel(read("novelfull_novel.html"), "https://novelfull.com/x.html").last_update is None


def test_limit_applies_per_genre():
    fake = FakeScraper("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy", "Xianxia"], limit=2, scraper=fake))
    assert len(got) == 4 and len([u for u in fake.fetched if "genre" in u]) == 2


def test_skipped_urls_are_not_fetched_and_do_not_count():
    fake = FakeScraper("novelfull_genre.html", "novelfull_novel.html")
    first_two = {i.url for i in novelfull.parse_listing(read("novelfull_genre.html"),
                                                        "https://novelfull.com")[:2]}
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=3, scraper=fake,
                                  skip=lambda u: u in first_two))
    assert len(got) == 3 and not first_two & set(fake.fetched)


def test_start_page_and_empty_listing_ends_the_genre():
    class Scraper(FakeScraper):
        def get_soup(self, url):
            self.fetched.append(url)
            return read(self.novel) if "page=1" in url or "page=2" not in url else "<html></html>"

    fake = Scraper("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], pages=5, limit=1,
                                  scraper=fake, start_page=2))
    assert got == [] and fake.fetched == ["https://novelfull.com/genre/Fantasy?page=2"]


def test_a_novel_listed_under_two_genres_is_fetched_once():
    fake = FakeScraper("novelfull_genre.html", "novelfull_novel.html")   # both genres list the same novels
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy", "Xianxia"], limit=2, scraper=fake))
    novel_pages = [u for u in fake.fetched if "genre" not in u]
    assert len(got) == 4 and len(novel_pages) == 2 == len(set(novel_pages))
    assert [c.url for c in got[2:]] == [c.url for c in got[:2]]          # the second genre still yields them


@pytest.mark.parametrize("page", ["boom", "<html><body>blocked</body></html>"])   # fails, or has no title
def test_a_bad_novel_page_is_not_fetched_again_for_another_genre(page):
    class Scraper(FakeScraper):
        def get_soup(self, url):
            self.fetched.append(url)
            if "genre" in url:
                return read(self.listing)
            if page == "boom":
                raise RuntimeError("timeout")
            return page

    fake = Scraper("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy", "Xianxia"], scraper=fake))
    novel_pages = [u for u in fake.fetched if "genre" not in u]
    assert got == [] and novel_pages and len(novel_pages) == len(set(novel_pages))


def test_rate_limit_spaces_the_page_fetches(monkeypatch):
    now, sleeps = [100.0], []
    monkeypatch.setattr(discovery, "_monotonic", lambda: now[0])
    monkeypatch.setattr(discovery, "_sleep", lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    class Slow(FakeScraper):
        def get_soup(self, url):
            now[0] += 0.5                   # each fetch takes half a second
            return super().get_soup(url)

    fake = Slow("novelfull_genre.html", "novelfull_novel.html")
    got = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=2, scraper=fake,
                                  rate_limit=0.5))
    # 0.5 requests/s: fetches start 2 s apart, the time a fetch took counts; the first does not wait
    assert len(got) == 2 and len(fake.fetched) == 3 and sleeps == [1.5, 1.5]
    sleeps.clear()
    list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=2, scraper=fake))
    assert sleeps == []                 # no rate limit: no waiting


def test_a_shared_memo_fetches_nothing_twice_across_calls():
    fake = FakeScraper("novelfull_genre.html", "novelfull_novel.html")
    memo = discovery.Memo()
    first = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=2, scraper=fake,
                                    memo=memo))
    fetched = len(fake.fetched)
    second = list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=2, scraper=fake,
                                     memo=memo))                    # another category, same listing
    assert [c.url for c in second] == [c.url for c in first] and len(fake.fetched) == fetched
    list(discovery.discover("novelfull.com", "novelfull", ["Fantasy"], limit=2, scraper=fake))
    assert len(fake.fetched) > fetched                              # without a memo each call starts fresh


def test_a_shared_memo_keeps_the_rate_limit_across_calls(monkeypatch):
    now, sleeps = [100.0], []
    monkeypatch.setattr(discovery, "_monotonic", lambda: now[0])
    monkeypatch.setattr(discovery, "_sleep", lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    fake = FakeScraper("novelfull_genre.html", "novelfull_novel.html")
    memo = discovery.Memo()
    for genre in ("Fantasy", "Sci-fi"):             # two calls, each fetching only its listing page
        list(discovery.discover("novelfull.com", "novelfull", [genre], limit=1, scraper=fake,
                                rate_limit=0.5, memo=memo, skip=lambda url: True))
    assert sleeps == [2.0]                          # the second call's first fetch waited for the clock
