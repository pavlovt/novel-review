"""Discovery adapters, one per site layout (PLAN §2a). Parsers are pure; fetching goes through
lncrawl-scraper so requests get its pacing and Retry-After handling."""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from .. import engine
from ..filters import Candidate
from ..site_health import FAILURES, is_certificate_error, is_not_found, plain
from . import (
    authortoday,
    fanfics,
    fb2top,
    ficbook,
    flibusta,
    freewebnovel,
    litmarket,
    litnet,
    lixnov,
    madara,
    novelcool,
    novelfull,
    readnovelfull,
)

log = logging.getLogger(__name__)
_monotonic, _sleep = time.monotonic, time.sleep   # the pacing clock (tests replace these)


@dataclass
class Layout:
    name: str
    parse_listing: object   # (html, base_url) -> list[ListItem]
    parse_novel: object     # (html, url) -> Candidate
    listing_url: object     # (base_url, genre_or_sort, page) -> str
    search: object = None   # (scraper, base_url, title) -> html of the site's own search
    genres: frozenset[str] | None = None   # the Russian genre names it has, casefolded; None: any name is tried
    only_genres: bool = False   # the site has no other list than those in `genres`: any other name is passed over


def _searching(path: str, **field):
    """A site search at `path`; `field` names the query (get) or the form field (post)."""
    (how, name), = field.items()

    def run(scraper, base: str, title: str) -> str:
        if how == "post":
            return str(scraper.post_soup(base + path, data={name: title, "keyword": title}))
        return str(scraper.get_soup(f"{base}{path}?{name}={quote(title)}"))
    return run


LAYOUTS = {
    "novelfull": Layout("novelfull", novelfull.parse_listing, novelfull.parse_novel,
                        novelfull.listing_url, _searching("/search", get="keyword")),
    # novelfull.net, novgo.net: novelfull's addresses with freewebnovel's pages
    "novelfullnet": Layout("novelfullnet", freewebnovel.parse_listing, freewebnovel.parse_novel,
                           novelfull.listing_url, _searching("/search", get="keyword")),
    "madara": Layout("madara", madara.parse_listing, madara.parse_novel, madara.listing_url,
                     lambda scraper, base, title: str(scraper.get_soup(madara.search_url(base, title)))),
    "freewebnovel": Layout("freewebnovel", freewebnovel.parse_listing, freewebnovel.parse_novel,
                           freewebnovel.listing_url, _searching("/search", post="searchkey")),
    "readnovelfull": Layout("readnovelfull", readnovelfull.parse_listing, readnovelfull.parse_novel,
                            readnovelfull.listing_url, _searching("/novel-list/search", get="keyword")),
    "novelcool": Layout("novelcool", novelcool.parse_listing, novelcool.parse_novel,
                        novelcool.listing_url),
    "authortoday": Layout("authortoday", authortoday.parse_listing, authortoday.parse_novel,
                          authortoday.listing_url, genres=frozenset(authortoday._BY_CASE)),
    "litmarket": Layout("litmarket", litmarket.parse_listing, litmarket.parse_novel,
                        litmarket.listing_url, genres=frozenset(litmarket._BY_CASE)),
    "litnet": Layout("litnet", litnet.parse_listing, litnet.parse_novel,
                     litnet.listing_url, genres=frozenset(litnet._BY_CASE)),
    "fanfics": Layout("fanfics", fanfics.parse_listing, fanfics.parse_novel,
                      fanfics.listing_url, genres=frozenset(fanfics._BY_CASE)),
    "ficbook": Layout("ficbook", ficbook.parse_listing, ficbook.parse_novel,
                      ficbook.listing_url),
    "fb2top": Layout("fb2top", fb2top.parse_listing, fb2top.parse_novel,
                     fb2top.listing_url, genres=frozenset(fb2top._BY_CASE)),
    "flibusta": Layout("flibusta", flibusta.parse_listing, flibusta.parse_novel,
                       flibusta.listing_url, genres=frozenset(flibusta._BY_CASE)),
    "lixnov": Layout("lixnov", lixnov.parse_listing, lixnov.parse_novel, lixnov.listing_url,
                     lambda scraper, base, title: str(scraper.get_soup(lixnov.search_url(base, title))),
                     genres=lixnov.KNOWN, only_genres=True),
}


# sites that answer only under www. (the name without it does not resolve); the app itself
# names every site without www.
WWW_ONLY = frozenset({"lixnov.com"})


def base_url(site: str) -> str:
    """The address the pages of a site (a host such as novelfull.com) are fetched from."""
    return f"https://www.{site}" if site in WWW_ONLY else f"https://{site}"


def _call_with_free(fn, *args, free_only: bool = False):
    if "free_only" in inspect.signature(fn).parameters:
        return fn(*args, free_only=free_only)
    return fn(*args)


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def make_scraper(base_url: str):
    from scraper import Scraper
    return Scraper(origin=base_url)


class Memo:
    """What one site's fetches of a run remember between `discover` calls: the novel pages and
    listing pages already fetched (so a book listed under several categories, or a page that
    failed, is not fetched again) and when the last page went out (so the site's rate limit
    holds across calls, not just inside one). Give the same Memo to every call for a site."""

    def __init__(self) -> None:
        self.novels: dict[str, Candidate | None] = {}   # novel page url -> its candidate, None if it failed
        self.listings: dict[str, str] = {}               # listing page url -> its html
        self.last: float | None = None                   # when the previous page fetch started
        self.dead = ""                                   # why no page of the site can be fetched at all
        self.failures: list[str] = []                    # listings that failed, in plain words
        self.outages: list[str] = []                     # why, for those the site did not answer properly since one was read
        self.read = False                                # a listing page was fetched and read
        self.tries = FAILURES                            # so many failures in a row end a `discover` call


def discover(site: str, adapter: str, genres: list[str], pages: int = 1,
             limit: int | None = None, scraper=None, start_page: int = 1,
             skip: Callable[[str], bool] | None = None, free_only: bool = False,
             rate_limit: float | None = None, memo: Memo | None = None) -> Iterator[Candidate]:
    """Yield full candidates for the novels in the given genre listings.
    `site` is a host such as novelfull.com. Listing order is kept (best first). Per genre it
    reads `pages` listing pages from `start_page` and yields at most `limit` novels. A novel
    whose url `skip` accepts is passed over without fetching its page and does not count toward
    the limit; a listing page with no novels, or one that fails, ends that genre; a novel page
    that fails or has no title is passed over. A novel page is fetched once per `memo` (one per
    call when none is given), however many genres or categories list it (a failed one is not
    tried again), and so is a listing page that two genres share (an adapter may map several
    genres to one listing). With `rate_limit` (requests per second, as in the site config) two
    page fetches are at least 1/rate_limit seconds apart, also across calls sharing a `memo`."""
    layout = LAYOUTS[adapter]
    base = base_url(site)
    scraper = scraper or make_scraper(base)
    gap = 1 / rate_limit if rate_limit else 0.0
    memo = memo or Memo()
    novels, listings = memo.novels, memo.listings

    def get(url: str):
        if gap and memo.last is not None:
            wait = memo.last + gap - _monotonic()
            if wait > 0:
                _sleep(wait)
        memo.last = _monotonic()
        return scraper.get_soup(url)

    for genre in genres or ["most-popular"]:
        if memo.dead:
            return
        if layout.genres is not None and not genre.isascii() and genre.casefold() not in layout.genres:
            continue        # a genre of another site: this one has no such list to read
        if layout.only_genres and genre.casefold() not in layout.genres:
            continue
        n = 0
        for page in range(start_page, start_page + pages):
            def read(genre=genre, page=page):
                url = _call_with_free(layout.listing_url, base, genre, page, free_only=free_only)
                html = listings[url] if url in listings else str(get(url))
                return url, html, _call_with_free(layout.parse_listing, html, base, free_only=free_only)

            try:
                url, html, items = engine.when_there_is_memory(
                    read, f"{site}: the list '{genre}' (page {page}) could not be read")
                if url not in listings:   # kept once it could be read: an "overloaded" page is asked for again
                    listings[url] = html
                    memo.read = True
                    memo.outages.clear()
                    memo.tries = FAILURES
            except engine.CannotStart:   # this computer's trouble, not the site's
                raise
            except Exception as e:  # noqa: BLE001 - a bad listing ends this genre, not the site
                if page > 1 and is_not_found(e):   # how some sites say that the list has ended
                    log.info("%s: listing %r ends before page %s", site, genre, page)
                    break
                log.warning("%s: listing %r page %s failed: %s", site, genre, page, e)
                memo.failures.append(f"the list '{genre}' (page {page}) could not be read: {plain(e)}")
                if is_certificate_error(e):
                    memo.dead = plain(e)
                elif not is_not_found(e):
                    memo.outages.append(str(e) or type(e).__name__)
                    if len(memo.outages) >= memo.tries:   # the other genres would only cost more tries
                        return
                break
            if not items:
                break
            for item in items:
                if skip and skip(item.url):
                    continue
                # a layout whose listing already holds the whole card needs no novel page
                novel = getattr(item, "candidate", None)
                if novel is None:
                    if item.url in novels:   # listed under an earlier genre too: not fetched again
                        novel = novels[item.url]
                        if novel is None:
                            continue
                    else:
                        try:
                            novel = engine.when_there_is_memory(
                                lambda url=item.url: layout.parse_novel(str(get(url)), url),
                                f"{item.url} could not be read")
                        except engine.CannotStart:
                            raise
                        except Exception as e:  # noqa: BLE001 - one bad page must not end the listing
                            log.warning("%s: novel page failed: %s", item.url, e)
                            novels[item.url] = None
                            continue
                        if novel.status is None:   # a site may name the status on its listing cards only
                            novel.status = getattr(item, "status", None)
                        novels[item.url] = novel if novel.title else None
                if not novel.title:  # a block or error page, not a novel
                    log.warning("%s: page has no title, ignored", item.url)
                    continue
                yield novel
                n += 1
                if limit and n >= limit:
                    break
            if limit and n >= limit:
                break


def fetch_novel(url: str, adapter: str, scraper=None) -> Candidate:
    """Metadata for one URL whose layout we know (used by `add URL`)."""
    from urllib.parse import urlsplit
    scraper = scraper or make_scraper(f"{urlsplit(url).scheme}://{urlsplit(url).netloc}")
    return LAYOUTS[adapter].parse_novel(str(scraper.get_soup(url)), url)


def search(site: str, adapter: str, title: str, scraper=None) -> list:
    """What the site's own search finds for a title (ListItems with url and title); [] when the
    layout has no search."""
    layout, base = LAYOUTS[adapter], base_url(site)
    if layout.search is None:
        return []
    return layout.parse_listing(layout.search(scraper or make_scraper(base), base, title), base)


__all__ = ["LAYOUTS", "Memo", "base_url", "discover", "fetch_novel", "quote", "search", "urljoin"]
