"""Discovery adapters, one per site layout (PLAN §2a). Parsers are pure; fetching goes through
lncrawl-scraper so requests get its pacing and Retry-After handling."""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate
from . import (
    authortoday,
    fanfics,
    fb2top,
    ficbook,
    freewebnovel,
    litmarket,
    litnet,
    novelcool,
    novelfull,
    readnovelfull,
)

log = logging.getLogger(__name__)


@dataclass
class Layout:
    name: str
    parse_listing: object   # (html, base_url) -> list[ListItem]
    parse_novel: object     # (html, url) -> Candidate
    listing_url: object     # (base_url, genre_or_sort, page) -> str


LAYOUTS = {
    "novelfull": Layout("novelfull", novelfull.parse_listing, novelfull.parse_novel,
                        novelfull.listing_url),
    "freewebnovel": Layout("freewebnovel", freewebnovel.parse_listing, freewebnovel.parse_novel,
                           freewebnovel.listing_url),
    "readnovelfull": Layout("readnovelfull", readnovelfull.parse_listing, readnovelfull.parse_novel,
                            readnovelfull.listing_url),
    "novelcool": Layout("novelcool", novelcool.parse_listing, novelcool.parse_novel,
                        novelcool.listing_url),
    "authortoday": Layout("authortoday", authortoday.parse_listing, authortoday.parse_novel,
                          authortoday.listing_url),
    "litmarket": Layout("litmarket", litmarket.parse_listing, litmarket.parse_novel,
                        litmarket.listing_url),
    "litnet": Layout("litnet", litnet.parse_listing, litnet.parse_novel,
                     litnet.listing_url),
    "fanfics": Layout("fanfics", fanfics.parse_listing, fanfics.parse_novel,
                      fanfics.listing_url),
    "ficbook": Layout("ficbook", ficbook.parse_listing, ficbook.parse_novel,
                      ficbook.listing_url),
    "fb2top": Layout("fb2top", fb2top.parse_listing, fb2top.parse_novel,
                     fb2top.listing_url),
}


def _call_with_free(fn, *args, free_only: bool = False):
    if "free_only" in inspect.signature(fn).parameters:
        return fn(*args, free_only=free_only)
    return fn(*args)


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def make_scraper(base_url: str):
    from scraper import Scraper
    return Scraper(origin=base_url)


def discover(site: str, adapter: str, genres: list[str], pages: int = 1,
             limit: int | None = None, scraper=None, start_page: int = 1,
             skip: Callable[[str], bool] | None = None, free_only: bool = False) -> Iterator[Candidate]:
    """Yield full candidates for the novels in the given genre listings.
    `site` is a host such as novelfull.com. Listing order is kept (best first). Per genre it
    reads `pages` listing pages from `start_page` and yields at most `limit` novels. A novel
    whose url `skip` accepts is passed over without fetching its page and does not count toward
    the limit; a listing page with no novels, or one that fails, ends that genre; a novel page
    that fails or has no title is passed over."""
    layout = LAYOUTS[adapter]
    base = f"https://{site}"
    scraper = scraper or make_scraper(base)
    for genre in genres or ["most-popular"]:
        n = 0
        for page in range(start_page, start_page + pages):
            try:
                url = _call_with_free(layout.listing_url, base, genre, page, free_only=free_only)
                html = str(scraper.get_soup(url))
                items = _call_with_free(layout.parse_listing, html, base, free_only=free_only)
            except Exception as e:  # noqa: BLE001 - a bad listing ends this genre, not the site
                log.warning("%s: listing %r page %s failed: %s", site, genre, page, e)
                break
            if not items:
                break
            for item in items:
                if skip and skip(item.url):
                    continue
                try:
                    # a layout whose listing already holds the whole card needs no novel page
                    novel = getattr(item, "candidate", None) or layout.parse_novel(
                        str(scraper.get_soup(item.url)), item.url)
                except Exception as e:  # noqa: BLE001 - one bad page must not end the listing
                    log.warning("%s: novel page failed: %s", item.url, e)
                    continue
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


__all__ = ["LAYOUTS", "discover", "fetch_novel", "quote", "urljoin"]
