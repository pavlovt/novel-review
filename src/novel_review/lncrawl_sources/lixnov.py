# SPDX-License-Identifier: GPL-3.0-only
"""lixnov.com crawler for lightnovel-crawler (lncrawl).

This file is not part of the novel-review program: novel-review never imports it. It is a
plug-in for lncrawl, which is GPL-3.0, so this one file is under GPL-3.0 too. novel-review
copies it into lncrawl's user sources folder (see ``engine.install_crawlers``), and lncrawl
loads it from there.

The site lists every chapter of a book on one page (``/book/<id>/catalog.html``) and splits a
chapter over several pages (``?page=2`` ...). The site's own EPUB link needs an account and is
not used.
"""
import html
import logging
import re
from urllib.parse import urljoin, urlsplit

from lncrawl.core import Chapter, LegacyCrawler
from lncrawl.exceptions import LNException

logger = logging.getLogger(__name__)

ROOT = "https://www.lixnov.com"
MAX_PARTS = 40   # no chapter has this many pages: a guard against a page count read wrong


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def chapter_title(name: str) -> str:
    """"Chapter 1 — Chapter 1 - Start the Round" -> "Chapter 1 - Start the Round": the site
    puts its own number before a title that already has one."""
    left, sep, right = name.partition(" \u2014 ")
    return right.strip() if sep and right.strip().casefold().startswith(left.strip().casefold()) else name.strip()


def page_count(soup) -> int:
    """How many pages the chapter has, from its "Page 1 / 2" line (1 when there is none)."""
    m = re.search(r"Page\s+\d+\s*/\s*(\d+)", _text(soup.select_one(".chapter-page-status-line")))
    return max(1, min(int(m.group(1)), MAX_PARTS)) if m else 1


def paragraphs(soup) -> list:
    """The paragraphs of one page of a chapter."""
    box = soup.select_one(".chapter-text-box")
    if box is None:
        return []
    found = box.select(".xb-txt")
    if not found:   # the class names look generated: fall back to the innermost blocks of the text
        flow = box.select_one(".rd-flow") or box
        found = [d for d in flow.find_all(["div", "p"]) if not d.find(["div", "p"])]
    return [t for t in (_text(el) for el in found) if t]


class LixnovCrawler(LegacyCrawler):
    base_url = ["https://www.lixnov.com/", "https://lixnov.com/"]  # noqa: RUF012 - as lncrawl's crawlers do
    has_manga = False
    has_mtl = False

    def read_novel_info(self):
        m = re.search(r"/book/(\d+)", self.novel_url)
        if not m:
            raise LNException("No book number in the address")
        book = f"{ROOT}/book/{m.group(1)}"

        soup = self.get_soup(f"{book}/index.html")
        self.novel_title = _text(soup.select_one("h1.novel-title"))
        if not self.novel_title:
            raise LNException("No novel title")
        for li in soup.select(".nf-meta-compact li"):
            label = _text(li.find("span")).rstrip(":").casefold()
            if label == "author":
                self.novel_author = _text(li).split(":", 1)[-1].strip()
        cover = soup.select_one(".nf-left-rail img[src], .cover-book img[src]")
        if cover:
            self.novel_cover = urljoin(f"{book}/", cover["src"])
        self.novel_synopsis = _text(soup.select_one("#tab-desc .prose"))
        self.novel_tags = [_text(t) for t in soup.select(".nf-tags-footer .tag") if _text(t)]
        logger.info("Novel: %s by %s", self.novel_title, self.novel_author)

        soup = self.get_soup(f"{book}/catalog.html?sort=asc")
        seen = set()
        for a in soup.select("#catalog-grid li a[href]"):
            url = urljoin(f"{book}/", a["href"])
            if url in seen:
                continue
            seen.add(url)
            self.chapters.append(
                Chapter(
                    id=len(self.chapters) + 1,
                    url=url,
                    title=chapter_title(_text(a.select_one(".ci-name")) or _text(a)),
                )
            )
        if not self.chapters:
            raise LNException("No chapters on the chapter list page")

    def download_chapter_body(self, chapter):
        # always the www. address: the name without www. does not resolve
        url = ROOT + urlsplit(chapter["url"]).path
        soup = self.get_soup(url)
        texts = paragraphs(soup)
        if not texts:
            raise LNException("No chapter text on the page")
        for page in range(2, page_count(soup) + 1):
            texts += paragraphs(self.get_soup(f"{url}?page={page}"))
        return "".join(f"<p>{html.escape(t)}</p>" for t in texts)
