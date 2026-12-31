"""Direct downloads, native sampling, and cross-site free-copy fallbacks for Russian sources.

Sites covered alongside ``samlib.ru``:
- ``author.today``: free-book detection via its public API; free books download directly via
  ``lncrawl`` (or a direct file link if offered), paid books fall back across the free mirrors.
- ``litmarket.ru``: direct EPUB/FB2 first, else reader JSON API (``/reader/data`` +
  ``/reader/blocks``).
- ``litnet.com``: direct EPUB/FB2 first, else ``lncrawl`` / ``/ru/reader`` chapter pages (free
  books only).
- ``fanfics.me``: direct EPUB/FB2 first, else ``/read.php`` chapter pages (skips 18+ login gates).
- ``ficbook.net``: direct EPUB first, else part pages (skips Cloudflare security challenges).
- ``fb2.top``: direct EPUB (Samizdat) or FB2 converted to EPUB via ``fb2.fb2_to_epub`` (rejects
  LitRes trial excerpts and skips 503 cookie gates / 403 blocks cleanly).
- ``flibusta.site``: the book's FB2 file converted to EPUB, else the site's own EPUB (rejects
  LitRes excerpts; a book the site no longer offers as a file has no copy).

No anti-bot challenge, CAPTCHA, login wall, or HTTP 403 block is ever bypassed.

Errors: ``samlib.NoFreeCopy`` means the sites answered and there is no complete free copy (the
book goes on the manual list); a plain ``samlib.SamlibError`` is a failure worth another try
(HTTP 429/5xx, a timeout, no network), so the runner records an error and retries next run.

Every function that fetches takes ``get`` (an ``HttpGet``); left out, it is this module's
``http_get``, looked up when called, so tests replace that one function.
"""
from __future__ import annotations

import html as html_lib
import inspect
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from . import engine, fb2, samlib
from .dedup import fetch_url
from .discovery import fanfics, fb2top, ficbook, flibusta, litmarket, litnet
from .engine import Chapter, EngineError, NovelInfo
from .sources_index import host_of

log = logging.getLogger(__name__)

PAID_HOSTS = {"author.today"}
RU_DIRECT_HOSTS = {"litmarket.ru", "litnet.com", "fanfics.me", "ficbook.net", "fb2.top", "flibusta.site"}
RU_HOSTS = PAID_HOSTS | RU_DIRECT_HOSTS | {"samlib.ru"}

UA = samlib.UA
MIN_INTERVAL = 1.0
MAX_BYTES = fb2.MAX_BOOK_BYTES
MIN_CHAPTER_SHARE = 0.95   # a scraped book must hold this share of the chapters its site lists
TITLE_MIN_SAME = 60        # 0-100: a downloaded file whose own title is further off is another book
RETRY_WAIT = 5.0           # seconds before the one retry of a 429/503 that names no Retry-After
MAX_RETRY_WAIT = 60.0
FALLBACK_ORDER = ("samlib", "litmarket", "litnet", "fanfics", "ficbook", "fb2top")

_SKIP_DL_HOSTS = ("rustore.ru", "play.google.com", "apps.apple.com", "t.me", "telegram.me")
_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_DIRECT_EXT_RE = re.compile(r"\.(epub|fb2\.zip|fb2)(?:[?#]|$)", re.IGNORECASE)
_HOST_INTERVAL = {"samlib.ru": samlib.MIN_INTERVAL}   # samlib asks for 1.5 s between requests
_RETRY_STATUS = {408, 425, 429}                       # ... and every 5xx
_RATE_LOCK = threading.Lock()
_LAST_BY_HOST: dict[str, float] = {}
_SESSION_LOCAL = threading.local()
_sleep = time.sleep

# Signature of injectable HTTP getter: (url, headers=None, timeout=60) -> (status, headers, bytes)
HttpGet = Callable[..., tuple[int, dict[str, str], bytes]]


class BlockedError(samlib.NoFreeCopy):
    """A site returned an anti-bot challenge, cookie gate, 403 block, or login wall."""


class PermanentSampleError(EngineError):
    """A sample failed for a permanent reason (403/404/410, challenge, login gate, bad URL)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _make_session():
    try:
        from curl_cffi import requests as creq
        return creq.Session(impersonate="chrome")
    except ImportError:
        return None


def _get_session():
    sess = getattr(_SESSION_LOCAL, "session", None)
    if sess is None:
        sess = _make_session()
        _SESSION_LOCAL.session = sess
    return sess


def _pace(host: str) -> None:
    """Wait for this host's turn. The slot is taken under the lock and the wait happens outside
    it, so one host's wait never holds up a request to another."""
    interval = _HOST_INTERVAL.get(host, MIN_INTERVAL)
    with _RATE_LOCK:
        now = time.monotonic()
        slot = max(now, _LAST_BY_HOST.get(host, 0.0) + interval)
        _LAST_BY_HOST[host] = slot
    if slot > now:
        _sleep(slot - now)


def _too_big(url: str) -> samlib.NoFreeCopy:
    return samlib.NoFreeCopy(f"{url}: response is over {MAX_BYTES // (1024 * 1024)} MB")


def _capped(chunks, url: str) -> bytes:
    """Join streamed chunks, stopping (NoFreeCopy) as soon as they pass ``MAX_BYTES``."""
    buf = bytearray()
    for chunk in chunks:
        buf += chunk
        if len(buf) > MAX_BYTES:
            raise _too_big(url)
    return bytes(buf)


def _get_once(
    url: str,
    headers: dict,
    timeout: float,
    *,
    allow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    sess = _get_session()
    if sess is not None:
        r = sess.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=allow_redirects)
        try:
            hdrs = {str(k).lower(): str(v) for k, v in r.headers.items()}
            declared = hdrs.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BYTES:
                raise _too_big(url)
            return int(r.status_code), hdrs, _capped(r.iter_content(), url)
        finally:
            r.close()
    req = urllib.request.Request(url, headers=headers)
    open_fn = (
        urllib.request.build_opener(_NoRedirect()).open
        if not allow_redirects
        else urllib.request.urlopen
    )
    try:
        with open_fn(req, timeout=timeout) as r:
            status, hdrs = int(r.status), {str(k).lower(): str(v) for k, v in r.headers.items()}
            body = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        try:
            status = int(e.code)
            hdrs = {str(k).lower(): str(v) for k, v in e.headers.items()} if e.headers else {}
            body = e.read(MAX_BYTES + 1) if e.fp else b""
        finally:
            e.close()
    if len(body) > MAX_BYTES:
        raise _too_big(url)
    return status, hdrs, body


def _retry_after(headers: dict[str, str]) -> float:
    try:
        wait = float(headers.get("retry-after", ""))
    except ValueError:   # missing, or an HTTP date
        wait = RETRY_WAIT
    return min(max(wait, 0.0), MAX_RETRY_WAIT)


def http_get(
    url: str,
    headers: dict | None = None,
    timeout: float = 60,
    *,
    allow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    """Polite per-host GET returning ``(status_code, lowercased_headers, body_bytes)``.

    The body is streamed and refused (``NoFreeCopy``) once it passes ``MAX_BYTES``. A 429 or a
    503 (not a cookie gate) is tried once more after the wait the site asks for (Retry-After,
    at most a minute). A network failure raises ``samlib.SamlibError``.
    """
    host = host_of(url)
    req_headers = {"User-Agent": UA, **(headers or {})}
    for attempt in (1, 2):
        _pace(host)
        try:
            status, hdrs, body = _get_once(url, req_headers, timeout, allow_redirects=allow_redirects)
        except samlib.SamlibError:
            raise
        except Exception as e:  # timeouts, DNS, resets: worth a later retry
            raise samlib.SamlibError(f"{url}: {e}") from e
        if attempt == 2 or status not in (429, 503) or headers_is_challenge(status, hdrs, body):
            return status, hdrs, body
        _sleep(_retry_after(hdrs))


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name)).strip(" .")[:80].strip(" .") or "book"
    return f"_{cleaned}" if cleaned.split(".")[0].casefold() in _RESERVED else cleaned


def _out_file(out_dir: str | Path, author: str, title: str) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{_safe_name(author)} - {_safe_name(title)}" if author else _safe_name(title)
    if stem.split(".")[0].casefold() in _RESERVED:
        stem = "_" + stem
    return out / f"{stem}.epub"


def _check_access(status: int, headers: dict[str, str], body: bytes, site: str) -> None:
    """Raise ``BlockedError`` cleanly on Cloudflare challenges, 503 gates, or HTTP 403."""
    if headers.get("cf-mitigated", "").lower() == "challenge":
        raise BlockedError(f"{site} blocked by Cloudflare security challenge")
    if status == 403:
        raise BlockedError(f"{site} returned HTTP 403 Forbidden")
    head = body[:8192].decode("utf-8", "ignore")
    if status == 503 and fb2top.is_cookie_gate(head):
        raise BlockedError(f"{site} returned HTTP 503 JS cookie gate")
    if site == "ficbook.net" and ficbook.is_cloudflare_challenge(head):
        raise BlockedError(f"{site} blocked by Cloudflare security challenge")
    if site == "fb2.top" and fb2top.is_cookie_gate(head):
        raise BlockedError(f"{site} returned JS cookie gate")


def _status_error(site: str, status: int, what: str) -> samlib.SamlibError:
    """The error for an unusable HTTP status: 429, 408 and 5xx are worth another try next run
    (plain SamlibError); 404, 410 and the other refusals mean there is nothing to get."""
    cls = samlib.SamlibError if status in _RETRY_STATUS or status >= 500 else samlib.NoFreeCopy
    return cls(f"{site}: HTTP {status} for {what}")


def _fetch_text(url: str, site: str, get: HttpGet, headers: dict | None = None) -> str:
    status, hdrs, body = get(url, headers=headers)
    _check_access(status, hdrs, body, site)
    if status >= 400:
        raise _status_error(site, status, url)
    return body.decode("utf-8", "replace")


def _reg_domain(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def _download_link(link: str, page_url: str) -> str | None:
    """``link`` as it may be fetched, or None. Only http(s) links of the page's own site count
    (a link in an author's annotation to another site is not this book's file), never one to a
    loopback or private address; an http link on an https page is upgraded to https."""
    parts = urlsplit(link)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        if not ipaddress.ip_address(host).is_global:
            return None
    except ValueError:
        pass   # a name, not an address
    if _reg_domain(host.removeprefix("www.")) != _reg_domain(host_of(page_url)):
        return None
    if parts.scheme == "http" and urlsplit(page_url).scheme == "https":
        return urlunsplit(parts._replace(scheme="https"))
    return link


def _direct_download_urls(page_html: str, page_url: str) -> list[tuple[str, str]]:
    """Return ``(kind, absolute_url)`` pairs for direct ``epub``/``fb2`` links on ``page_html``.

    EPUB links come before FB2 links. App-store and LitRes preview links are ignored, and so
    is every link off the page's own site (see ``_download_link``).
    """
    soup = BeautifulSoup(page_html, "lxml")
    epubs: list[str] = []
    fb2s: list[str] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        raw = (a.get("href") or "").strip()
        if not raw or raw.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = _download_link(urljoin(page_url, raw), page_url)
        if abs_url is None:
            continue
        low = abs_url.casefold()
        host = host_of(abs_url)
        if host in _SKIP_DL_HOSTS or "download_litres" in low or "downloadfromlitres" in low:
            continue
        if abs_url in seen:
            continue
        m = _DIRECT_EXT_RE.search(low)
        kind = ""
        if m:
            ext = m.group(1)
            kind = "epub" if ext == "epub" else "fb2"
        elif "/fanfic_download/" in low and low.endswith("/epub"):
            kind = "epub"
        elif "/fanfic_download/" in low and "fb2" in low:
            kind = "fb2"
        elif re.search(r"[?&](?:format|fmt|type)=epub\b", low):
            kind = "epub"
        elif re.search(r"[?&](?:format|fmt|type)=fb2\b", low):
            kind = "fb2"
        if not kind:
            continue
        seen.add(abs_url)
        (epubs if kind == "epub" else fb2s).append(abs_url)
    return [("epub", u) for u in epubs] + [("fb2", u) for u in fb2s]


def _save_direct_bytes(
    kind: str,
    data: bytes,
    out_path: Path,
    *,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
) -> Path | None:
    """Keep a downloaded EPUB or FB2 (an FB2 is converted) when it is readable, has text, is
    the book called ``title`` (when both titles are known) and, when the book's length is
    known, holds most of it (else ``NoFreeCopy``). None for a file that is not the book."""
    if not data or len(data) > MAX_BYTES or kind not in ("epub", "fb2"):
        return None
    try:
        parsed = fb2.epub_stats(data) if kind == "epub" else fb2.parse_fb2(data)
    except fb2.TrialFragmentError:
        raise
    except fb2.Fb2Error:
        return None
    if not parsed["chapters"] or not parsed["text_length"]:
        return None
    if not _same_title(title, parsed["title"]):
        log.info("direct file %r is not the book %r; ignored", parsed["title"], title)
        return None
    if text_length and parsed["text_length"] < text_length * samlib.MIN_SIZE_SHARE:
        raise samlib.NoFreeCopy(f"{kind.upper()} file is shorter than the complete book")
    if kind == "epub":
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        return out_path
    return fb2.build_epub(
        parsed["title"] or title or "Untitled",
        parsed["author"] or author or "Unknown",
        parsed["chapters"],
        out_path,
        language=parsed["language"] or "ru",
        description=parsed["annotation"],
        cover=parsed["cover"],
        xhtml=True,
    )


def _save_direct_bytes_or_none(kind: str, data: bytes, out_path: Path, **kw) -> Path | None:
    """``_save_direct_bytes`` for a file tried before other options: an excerpt is just skipped."""
    try:
        return _save_direct_bytes(kind, data, out_path, **kw)
    except fb2.TrialFragmentError:
        return None


def _same_title(wanted: str, got: str) -> bool:
    """Whether a file's own title can be the book's (unknown on either side counts as yes)."""
    a, b = samlib._title_key(wanted), samlib._title_key(got)
    return not a or not b or fuzz.token_set_ratio(a, b) >= TITLE_MIN_SAME


def _check_complete(site: str, got: int, listed: int | None, url: str) -> None:
    """NoFreeCopy when far fewer chapters could be read than the site lists (locked or empty
    ones): a partial book is not a complete one. Nothing is checked when the count is unknown."""
    if listed and got < listed * MIN_CHAPTER_SHARE:
        raise samlib.NoFreeCopy(f"{site}: only {got} of the {listed} listed chapters could be read "
                                f"at {url} (the rest is locked or empty)")


def _accepts_kw(fn: Callable, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _fetch_direct_checked(
    dl_url: str,
    page_url: str,
    get: HttpGet,
    *,
    timeout: float = 60,
    max_redirects: int = 5,
) -> tuple[int, dict[str, str], bytes] | None:
    """Fetch ``dl_url`` following only redirects that stay on the page's own site and avoid
    private/loopback addresses or skipped hosts. Returns ``None`` if a redirect is refused or
    the redirect limit is exceeded."""
    extra = {"allow_redirects": False} if _accepts_kw(get, "allow_redirects") else {}
    cur_url = dl_url
    for _ in range(max_redirects + 1):
        status, hdrs, data = get(cur_url, headers={"Referer": page_url}, timeout=timeout, **extra)
        loc = (hdrs.get("location") or "").strip() if status in (301, 302, 303, 307, 308) else ""
        if not loc:
            return status, hdrs, data
        nxt = urljoin(cur_url, loc)
        checked = _download_link(nxt, page_url)
        low = checked.casefold() if checked else ""
        if (
            checked is None
            or host_of(checked) in _SKIP_DL_HOSTS
            or "download_litres" in low
            or "downloadfromlitres" in low
        ):
            log.info("refused direct download redirect from %s to %s", cur_url, nxt)
            return None
        cur_url = checked
    log.info("direct download exceeded %d redirects starting from %s", max_redirects, dl_url)
    return None


def _try_direct_file(
    page_html: str,
    page_url: str,
    out_path: Path,
    *,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    get: HttpGet | None = None,
) -> Path | None:
    """Try every direct ``.epub`` / ``.fb2`` link on ``page_html`` before chapter scraping."""
    get = get or http_get
    for kind, dl_url in _direct_download_urls(page_html, page_url):
        try:
            res = _fetch_direct_checked(dl_url, page_url, get, timeout=300)
        except samlib.SamlibError:
            continue
        if res is None:
            continue
        status, hdrs, data = res
        if status >= 400 or headers_is_challenge(status, hdrs, data):
            continue
        saved = _save_direct_bytes_or_none(kind, data, out_path, title=title, author=author,
                                           text_length=text_length)
        if saved is not None:
            return saved
    return None


def headers_is_challenge(status: int, headers: dict[str, str], body: bytes) -> bool:
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    return bool(status == 503 and fb2top.is_cookie_gate(body[:4096].decode("utf-8", "ignore")))


# --- author.today -----------------------------------------------------------------------------

def author_today_details(url: str, get: HttpGet | None = None) -> dict | None:
    """Fetch public work metadata from ``api.author.today/v1/work/{id}/details``.

    None when the API answers that there are no details; ``samlib.SamlibError`` when it could not
    be asked (network, block, rate limit, server error, unreadable reply): then nobody knows
    whether the work is free."""
    m = re.search(r"/work/(\d+)", url)
    if not m:
        return None
    getter = get or http_get
    status, _, data = getter(
        samlib.API_DETAILS.format(id=m.group(1)),
        headers={"Authorization": "Bearer guest"},
    )
    if status in (403, 429) or status >= 500:
        raise samlib.SamlibError(f"author.today details: HTTP {status}")
    if status != 200:
        return None
    try:
        parsed = json.loads(data)
    except (ValueError, TypeError) as e:
        raise samlib.SamlibError(f"author.today details: unreadable reply: {e}") from e
    return parsed if isinstance(parsed, dict) else None


def author_today_is_free(details: dict | None) -> bool:
    """True when ``details`` describes a full free work (every chapter available to guests)."""
    if not isinstance(details, dict):
        return False
    if details.get("promoFragment"):
        return False
    status = str(details.get("status") or "")
    price = details.get("price")
    if status != "Free" and price not in (None, 0, 0.0):
        return False
    chapters = details.get("chapters") or []
    return bool(chapters) and all(isinstance(c, dict) and c.get("isAvailable") for c in chapters)


# --- litmarket.ru -----------------------------------------------------------------------------

def _litmarket_slug(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    m = re.search(r"/(?:books|reader)/([^/?#]+)", path)
    return m.group(1) if m else ""


def _litmarket_blocks_to_chapters(blocks: list) -> list[tuple[str, str]]:
    chapters: list[tuple[str, str]] = []
    cur_title = ""
    cur_paras: list[str] = []
    for item in blocks:
        if not isinstance(item, dict):
            continue
        chunk = item.get("chunk") if isinstance(item.get("chunk"), dict) else item
        ctype = str(chunk.get("type") or "")
        mods = chunk.get("mods") or []
        text = "".join(str(m.get("text") or "") for m in mods if isinstance(m, dict)).strip()
        if not text:
            continue
        if ctype in ("chapter", "header-one", "header-two"):
            if cur_paras:
                chapters.append((cur_title or f"Глава {len(chapters) + 1}", "\n\n".join(cur_paras)))
                cur_paras = []
            cur_title = text
        else:
            cur_paras.append(text)
    if cur_paras:
        chapters.append((cur_title or f"Глава {len(chapters) + 1}", "\n\n".join(cur_paras)))
    return chapters


def _litmarket_reader_data(url: str, get: HttpGet, *, whole: bool = False) -> tuple[str, str, list[tuple[str, str]]]:
    """Title, author and chapters as the reader gives them. For a paid book those are only its free
    fragment, which `whole` refuses."""
    slug = _litmarket_slug(url)
    if not slug:
        raise samlib.NoFreeCopy(f"litmarket.ru: cannot parse book slug from {url}")
    reader_url = f"https://litmarket.ru/reader/{slug}"
    reader_html = _fetch_text(reader_url, "litmarket.ru", get)
    soup = BeautifulSoup(reader_html, "lxml")
    meta = soup.select_one("meta[name='csrf-token']")
    token = meta["content"] if meta and meta.get("content") else ""
    hdrs = {
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
        "Referer": reader_url,
    }
    if token:
        hdrs["X-CSRF-TOKEN"] = token
    status, rhdrs, dbytes = get(f"https://litmarket.ru/reader/data/{slug}", headers=hdrs)
    _check_access(status, rhdrs, dbytes, "litmarket.ru")
    if status != 200:
        raise _status_error("litmarket.ru", status, f"reader data of {slug}")
    try:
        rdata = json.loads(dbytes)
    except ValueError as e:
        raise samlib.NoFreeCopy(f"litmarket.ru: invalid reader data JSON for {slug}") from e
    book = rdata.get("book") if isinstance(rdata, dict) else None
    if not isinstance(book, dict):
        raise samlib.NoFreeCopy(f"litmarket.ru: missing book info for {slug}")
    price = book.get("price")
    if whole and isinstance(price, (int, float)) and price > 0 and not book.get("ebookIsBought"):
        raise samlib.NoFreeCopy(f"litmarket.ru: book is paid ({url})")
    ebook_id = book.get("ebookId") or book.get("ebook_id")
    if not ebook_id:
        raise samlib.NoFreeCopy(f"litmarket.ru: missing ebook id for {slug}")
    status, bhdrs, bbytes = get(f"https://litmarket.ru/reader/blocks/{ebook_id}", headers=hdrs)
    _check_access(status, bhdrs, bbytes, "litmarket.ru")
    if status != 200:
        raise _status_error("litmarket.ru", status, f"reader blocks of {ebook_id}")
    try:
        blocks = json.loads(bbytes)
    except ValueError as e:
        raise samlib.NoFreeCopy(f"litmarket.ru: invalid reader blocks JSON for {ebook_id}") from e
    chapters = _litmarket_blocks_to_chapters(blocks if isinstance(blocks, list) else [])
    if not chapters:
        raise samlib.NoFreeCopy(f"litmarket.ru: no readable chapters for {slug}")
    return str(book.get("bookName") or ""), str(book.get("authorNickname") or ""), chapters


def download_litmarket(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    get: HttpGet | None = None,
) -> Path:
    get = get or http_get
    book_html = _fetch_text(url, "litmarket.ru", get)
    cand = litmarket.parse_novel(book_html, url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")
    direct = _try_direct_file(book_html, url, out_path, title=book_title, author=book_author,
                              text_length=text_length, get=get)
    if direct is not None:
        return direct
    r_title, r_author, chapters = _litmarket_reader_data(url, get, whole=True)
    total_len = sum(len(body) for _, body in chapters)
    if text_length and total_len < text_length * samlib.MIN_SIZE_SHARE:
        raise samlib.NoFreeCopy(f"litmarket.ru: book text looks incomplete ({total_len} chars)")
    out_path = _out_file(out_dir, book_author or r_author, book_title or r_title or "book")
    return fb2.build_epub(book_title or r_title, book_author or r_author, chapters, out_path,
                          language="ru", description=cand.synopsis)


# --- litnet.com -------------------------------------------------------------------------------

def _litnet_slug(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    m = re.search(r"/ru/(?:book|reader)/([^/?#]+)", path)
    return m.group(1) if m else ""


def _litnet_is_free(book_html: str) -> bool | None:
    book = litnet.extract_ng_book(book_html)
    if not book:
        return None
    prices = book.get("prices")
    if isinstance(prices, dict) and "price" in prices:
        return prices.get("price") in (None, 0, 0.0)
    return None


def _litnet_text_length(book_html: str) -> int | None:
    """The book's length in characters as litnet states it (``total_chr_length``), if it does."""
    n = (litnet.extract_ng_book(book_html) or {}).get("total_chr_length")
    return int(n) if isinstance(n, (int, float)) and n > 0 else None


def _litnet_reader_chapters(reader_html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(reader_html, "lxml")
    opts = []
    for o in soup.select("select option[value]"):
        val = (o.get("value") or "").strip()
        if val.isdigit():
            opts.append((val, o.get_text(" ", strip=True) or f"Глава {len(opts) + 1}"))
    return opts


def _litnet_chapter_text(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    el = soup.select_one(".reader-text, .book-content, #reader-text")
    if not el:
        return ""
    for bad in el.select("script, style"):
        bad.decompose()
    return el.get_text("\n\n", strip=True)


def download_litnet(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    download_fn: Callable | None = None,
    get: HttpGet | None = None,
    chapters: int | None = None,
) -> Path:
    """``chapters`` (the count the listing gave) is checked when the reader lists none."""
    get = get or http_get
    book_html = _fetch_text(url, "litnet.com", get)
    is_free = _litnet_is_free(book_html)
    if is_free is False:
        raise samlib.NoFreeCopy(f"litnet.com: book is paid ({url})")
    text_length = text_length or _litnet_text_length(book_html)
    cand = litnet.parse_novel(book_html, url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")
    direct = _try_direct_file(book_html, url, out_path, title=book_title, author=book_author,
                              text_length=text_length, get=get)
    if direct is not None:
        return direct
    if download_fn is not None:
        try:
            return download_fn(url, out_dir)
        except Exception as e:  # noqa: BLE001 - fall back to reader pages
            log.info("litnet lncrawl download failed for %s: %s; trying reader pages", url, e)
    slug = _litnet_slug(url)
    if not slug:
        raise samlib.NoFreeCopy(f"litnet.com: cannot parse book slug from {url}")
    reader_url = f"https://litnet.com/ru/reader/{slug}"
    reader_html = _fetch_text(reader_url, "litnet.com", get)
    ch_opts = _litnet_reader_chapters(reader_html)
    got: list[tuple[str, str]] = []
    if ch_opts:
        for cid, ctitle in ch_opts:
            ch_html = _fetch_text(f"{reader_url}?c={cid}", "litnet.com", get,
                                  headers={"Referer": reader_url})
            text = _litnet_chapter_text(ch_html)
            if text:
                got.append((ctitle, text))
    else:
        text = _litnet_chapter_text(reader_html)
        if text:
            got.append((book_title or "Глава 1", text))
    if not got:
        raise samlib.NoFreeCopy(f"litnet.com: no readable free chapters at {reader_url}")
    _check_complete("litnet.com", len(got), len(ch_opts) or chapters, reader_url)
    total_len = sum(len(body) for _, body in got)
    if text_length and total_len < text_length * samlib.MIN_SIZE_SHARE:
        raise samlib.NoFreeCopy(f"litnet.com: book text looks incomplete ({total_len} chars)")
    return fb2.build_epub(book_title, book_author, got, out_path,
                          language="ru", description=cand.synopsis)


# --- fanfics.me -------------------------------------------------------------------------------

def _fanfics_id(url: str) -> str:
    m = re.search(r"/fic(\d+)", url)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=(\d+)", url)
    return m.group(1) if m else ""


def _fanfics_chapter_links(work_html: str, fic_id: str) -> list[tuple[int, str, str]]:
    soup = BeautifulSoup(work_html, "lxml")
    seen: set[int] = set()
    out: list[tuple[int, str, str]] = []
    for a in soup.select("a[href*='read.php?id=']"):
        href = a.get("href", "")
        query = parse_qs(urlsplit(href.split("#", 1)[0]).query)
        if query.get("id") != [fic_id]:   # the whole value: id=12 is not id=123
            continue
        chapter = (query.get("chapter") or [""])[0]
        if not chapter.isdigit():
            continue
        num = int(chapter)
        if num in seen:
            continue
        seen.add(num)
        clean_url = urljoin("https://fanfics.me", href.split("#", 1)[0])
        out.append((num, a.get_text(" ", strip=True) or f"Глава {num + 1}", clean_url))
    return sorted(out, key=lambda x: x[0])


def _fanfics_chapter_text(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    el = soup.select_one("div.chapter, div[id^='c'].chapter, .ReadText")
    if not el:
        return ""
    for bad in el.select("script, style, .chapter_nav"):
        bad.decompose()
    return el.get_text("\n\n", strip=True)


def _fanfics_is_gated(page_html: str) -> bool:
    low = (page_html or "").casefold()
    return "доступен только зарегистрированным" in low or "только зарегистрированным пользователям старше 18" in low


def download_fanfics(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    get: HttpGet | None = None,
    chapters: int | None = None,
) -> Path:
    """``chapters`` (the count the listing gave) is checked when the page links none."""
    get = get or http_get
    work_html = _fetch_text(url, "fanfics.me", get)
    if _fanfics_is_gated(work_html):
        raise BlockedError("fanfics.me: work requires an 18+ logged-in account")
    cand = fanfics.parse_novel(work_html, url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")
    direct = _try_direct_file(work_html, url, out_path, title=book_title, author=book_author,
                              text_length=text_length, get=get)
    if direct is not None:
        return direct
    fic_id = _fanfics_id(url)
    if not fic_id:
        raise samlib.NoFreeCopy(f"fanfics.me: cannot parse work id from {url}")
    ch_links = _fanfics_chapter_links(work_html, fic_id)
    listed = len(ch_links) or chapters
    if not ch_links:
        ch_links = [(0, book_title or "Глава 1", f"https://fanfics.me/read.php?id={fic_id}&chapter=0")]
    got: list[tuple[str, str]] = []
    for _, ctitle, ch_url in ch_links:
        ch_html = _fetch_text(ch_url, "fanfics.me", get, headers={"Referer": url})
        if _fanfics_is_gated(ch_html):
            raise BlockedError("fanfics.me: chapter requires an 18+ logged-in account")
        text = _fanfics_chapter_text(ch_html)
        if text:
            got.append((ctitle, text))
    if not got:
        raise samlib.NoFreeCopy(f"fanfics.me: no readable chapters for {url}")
    _check_complete("fanfics.me", len(got), listed, url)
    total_len = sum(len(body) for _, body in got)
    if text_length and total_len < text_length * samlib.MIN_SIZE_SHARE:
        raise samlib.NoFreeCopy(f"fanfics.me: book text looks incomplete ({total_len} chars)")
    return fb2.build_epub(book_title, book_author, got, out_path,
                          language="ru", description=cand.synopsis)


# --- ficbook.net ------------------------------------------------------------------------------

def _ficbook_numeric_id(page_html: str, url: str) -> str:
    # the whole path segment: '/readfic/01906b5e-6c0e-...' (a newer id) has no numeric id
    m = re.search(r"/(?:readfic|fanfic_download)/(\d+)(?=[/?#]|$)", url)
    if m:
        return m.group(1)
    m = re.search(r'(?:js-toggle-|fanfic-id["\']?\s*[:=]\s*["\']?)(\d+)', page_html)
    return m.group(1) if m else ""


def _ficbook_epub_url(num_id: str) -> str:
    return f"https://ficbook.net/fanfic_download/{num_id}/epub"


def _ficbook_part_links(work_html: str, work_url: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(work_html, "lxml")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for a in soup.select("ul.list-of-fanfic-parts li a[href^='/readfic/']"):
        u = urljoin("https://ficbook.net", a["href"].split("#", 1)[0].split("?", 1)[0])
        if u in seen:
            continue
        seen.add(u)
        out.append((a.get_text(" ", strip=True) or f"Часть {len(out) + 1}", u))
    return out


def _ficbook_part_text(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    el = soup.select_one("#content.js-part-text, .part_text, #content")
    if not el:
        return ""
    for bad in el.select("script, style"):
        bad.decompose()
    return el.get_text("\n\n", strip=True)


def download_ficbook(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    get: HttpGet | None = None,
    chapters: int | None = None,
) -> Path:
    """``chapters`` (the count the listing gave) is checked when the page lists no parts."""
    get = get or http_get
    # Try direct EPUB immediately if numeric id is already in the URL
    num_id = _ficbook_numeric_id("", url)
    out_path = _out_file(out_dir, author, title or "book")
    if num_id:
        res = _fetch_direct_checked(_ficbook_epub_url(num_id), url, get, timeout=300)
        if res is not None:
            status, hdrs, data = res
            if status == 200 and (saved := _save_direct_bytes_or_none(
                    "epub", data, out_path, title=title, author=author, text_length=text_length)):
                return saved
            _check_access(status, hdrs, data, "ficbook.net")
    work_html = _fetch_text(url, "ficbook.net", get)
    cand = ficbook.parse_novel(work_html, url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")
    direct = _try_direct_file(work_html, url, out_path, title=book_title, author=book_author,
                              text_length=text_length, get=get)
    if direct is not None:
        return direct
    if not num_id:
        num_id = _ficbook_numeric_id(work_html, url)
        if num_id:
            res = _fetch_direct_checked(_ficbook_epub_url(num_id), url, get, timeout=300)
            if res is not None:
                status, hdrs, data = res
                if status == 200 and (saved := _save_direct_bytes_or_none(
                        "epub", data, out_path, title=book_title, author=book_author,
                        text_length=text_length)):
                    return saved
                if hdrs.get("cf-mitigated", "").lower() == "challenge":
                    raise BlockedError("ficbook.net blocked by Cloudflare security challenge")
    parts = _ficbook_part_links(work_html, url)
    got: list[tuple[str, str]] = []
    if parts:
        for ptitle, purl in parts:
            phtml = _fetch_text(purl, "ficbook.net", get, headers={"Referer": url})
            text = _ficbook_part_text(phtml)
            if text:
                got.append((ptitle, text))
    else:
        text = _ficbook_part_text(work_html)
        if text:
            got.append((book_title or "Глава 1", text))
    if not got:
        raise samlib.NoFreeCopy(f"ficbook.net: no downloadable EPUB or readable parts for {url}")
    _check_complete("ficbook.net", len(got), len(parts) or chapters, url)
    total_len = sum(len(body) for _, body in got)
    if text_length and total_len < text_length * samlib.MIN_SIZE_SHARE:
        raise samlib.NoFreeCopy(f"ficbook.net: book text looks incomplete ({total_len} chars)")
    return fb2.build_epub(book_title, book_author, got, out_path,
                          language="ru", description=cand.synopsis)


# --- fb2.top ----------------------------------------------------------------------------------

def _fb2top_book_id(url: str) -> str:
    m = re.search(r"-(\d+)(?:/|$|\?)", urlsplit(url).path)
    return m.group(1) if m else ""


def _fb2top_read_parts(read_html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(read_html, "lxml")
    nums = {1}
    for a in soup.select("a[href*='/read/part-']"):
        m = re.search(r"/read/part-(\d+)", a.get("href", ""))
        if m:
            nums.add(int(m.group(1)))
    root = base_url.rstrip("/")
    return [f"{root}/read" if n == 1 else f"{root}/read/part-{n}" for n in sorted(nums)]


def _fb2top_reader_text(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    el = soup.select_one(".book-text, .reader-text, #text, article, .content")
    if not el:
        return ""
    for bad in el.select("script, style, nav, .pagination"):
        bad.decompose()
    return el.get_text("\n\n", strip=True)


def download_fb2top(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    text_length: int | None = None,
    get: HttpGet | None = None,
) -> Path:
    get = get or http_get
    clean_url = url.split("?", 1)[0].rstrip("/")
    book_html = _fetch_text(clean_url, "fb2.top", get)
    soup = BeautifulSoup(book_html, "lxml")
    has_non_litres_dl = bool(soup.select_one("a[href$='/download']"))
    has_litres_dl = bool(soup.select_one("a[href$='/download_litres']"))
    if has_litres_dl and not has_non_litres_dl:
        raise samlib.NoFreeCopy(f"fb2.top: only a LitRes preview fragment is listed for {clean_url}")

    cand = fb2top.parse_novel(book_html, clean_url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")

    # 1. Direct EPUB / FB2 link on book page (e.g. Samizdat /l/)
    direct = _try_direct_file(book_html, clean_url, out_path, title=book_title, author=book_author,
                              text_length=text_length, get=get)
    if direct is not None:
        return direct

    # 2. Direct link on /download subpage if linked
    dl_page_url = f"{clean_url}/download"
    if has_non_litres_dl:
        try:
            dl_html = _fetch_text(dl_page_url, "fb2.top", get, headers={"Referer": clean_url})
            direct = _try_direct_file(dl_html, dl_page_url, out_path, title=book_title,
                                      author=book_author, text_length=text_length, get=get)
            if direct is not None:
                return direct
        except samlib.NoFreeCopy:
            pass

    # 3. Direct /api/download/<id> FB2 endpoint (convert FB2 -> EPUB)
    bid = _fb2top_book_id(clean_url)
    if bid:
        api_url = f"https://fb2.top/api/download/{bid}"
        res = _fetch_direct_checked(api_url, dl_page_url, get, timeout=300)
        if res is None:
            raise samlib.NoFreeCopy(
                f"fb2.top: /api/download/{bid} redirected off-site or could not be fetched"
            )
        status, hdrs, data = res
        _check_access(status, hdrs, data, "fb2.top")
        if status == 200 and data:
            try:
                saved = _save_direct_bytes(
                    "fb2", data, out_path, title=book_title, author=book_author,
                    text_length=text_length,
                )
            except fb2.TrialFragmentError as e:
                raise samlib.NoFreeCopy(f"fb2.top: {e}") from e
            if saved is not None:
                return saved
            raise samlib.NoFreeCopy(f"fb2.top: /api/download/{bid} returned an unusable file")
        raise _status_error("fb2.top", status, f"/api/download/{bid}")

    raise samlib.NoFreeCopy(f"fb2.top: no downloadable file found for {clean_url}")


# --- flibusta.site ----------------------------------------------------------------------------

_FLIBUSTA = "flibusta.site"


def _flibusta_page(url: str, get: HttpGet) -> tuple[str, str]:
    """(address, html) of a Flibusta book's page. ``NoFreeCopy`` when the address names no book
    or the page offers neither FB2 nor EPUB; ``SamlibError`` (tried again) when the site says
    it is overloaded."""
    bid = flibusta.book_id(url)
    if not bid:
        raise samlib.NoFreeCopy(f"{_FLIBUSTA}: no book number in {url}")
    page_url = f"https://{_FLIBUSTA}/b/{bid}"
    page = _fetch_text(page_url, _FLIBUSTA, get)
    if not flibusta.has_file(page):
        if flibusta.is_overloaded(page):
            raise samlib.SamlibError(f"{_FLIBUSTA}: the server says it is overloaded")
        raise samlib.NoFreeCopy(f"{_FLIBUSTA}: {page_url} offers no FB2 or EPUB file "
                                "(withdrawn, or kept in another format)")
    return page_url, page


def _flibusta_files(page_url: str, page: str, get: HttpGet):
    """Yield ``(kind, bytes)`` for each file the book's page offers (``flibusta.files``: the FB2
    and then the EPUB the site makes from it, or the EPUB the book was added as), each as far as
    the site gives it. A refusal by a challenge or 403 is ``BlockedError``; an answer worth
    another try (429, 5xx, "overloaded") is raised as ``SamlibError`` after all were tried."""
    later: samlib.SamlibError | None = None
    for kind, part in flibusta.files(page):
        try:
            res = _fetch_direct_checked(f"{page_url}/{part}", page_url, get, timeout=300)
        except samlib.NoFreeCopy:
            raise
        except samlib.SamlibError as e:
            later = later or e
            continue
        if res is None:
            continue
        status, hdrs, data = res
        _check_access(status, hdrs, data, _FLIBUSTA)
        if status == 200 and (data.startswith(b"PK") or b"<FictionBook" in data[:4096]):
            yield kind, data
        elif status in _RETRY_STATUS or status >= 500 or (
                status == 200 and flibusta.is_overloaded(data[:8192].decode("utf-8", "ignore"))):
            later = later or samlib.SamlibError(f"{_FLIBUSTA}: the {kind} file of {page_url} "
                                                f"could not be fetched (HTTP {status})")
    if later is not None:
        raise later


def download_flibusta(
    url: str,
    out_dir: str | Path,
    title: str = "",
    author: str = "",
    get: HttpGet | None = None,
) -> Path:
    get = get or http_get
    page_url, page = _flibusta_page(url, get)
    cand = flibusta.parse_novel(page, page_url)
    book_title = title or cand.title
    book_author = author or (cand.author or "")
    out_path = _out_file(out_dir, book_author, book_title or "book")
    excerpt = False
    for kind, data in _flibusta_files(page_url, page, get):
        try:
            saved = _save_direct_bytes(kind, data, out_path, title=book_title, author=book_author)
        except fb2.TrialFragmentError:
            excerpt = True
            continue
        if saved is not None:
            return saved
    if excerpt:
        raise samlib.NoFreeCopy(f"{_FLIBUSTA}: the file of {page_url} is a LitRes excerpt, not the whole book")
    raise samlib.NoFreeCopy(f"{_FLIBUSTA}: no readable FB2 or EPUB file for {page_url}")


def _flibusta_sample(url: str, first: int, last: int, get: HttpGet) -> tuple[NovelInfo, list[Chapter]]:
    page_url, page = _flibusta_page(url, get)
    for kind, data in _flibusta_files(page_url, page, get):
        got = _sample_file(kind, data, first, last, page_url)
        if got is not None:
            return got
    raise samlib.NoFreeCopy(f"{_FLIBUSTA}: the file of {page_url} gives no text "
                            "(a LitRes excerpt, or a file that cannot be read)")


# --- native sampling --------------------------------------------------------------------------

def _slice(items: list, first: int, last: int) -> list:
    picked = []
    if first > 0:
        picked.extend(items[:first])
    if last > 0:
        picked.extend(items[-last:])
    seen: set[int] = set()
    return [c for c in picked if not (c.serial in seen or seen.add(c.serial))]


def _picked(n: int, first: int, last: int) -> list[int]:
    """Indexes (of ``n`` items) of the first ``first`` and the last ``last``, in order, once each."""
    idx = list(range(min(first, n))) if first > 0 else []
    if last > 0:
        idx += range(max(0, n - last), n)
    return list(dict.fromkeys(idx))


def _sample_file(kind: str, data: bytes, first: int, last: int, url: str) -> tuple[NovelInfo, list[Chapter]] | None:
    """A sample from a downloaded EPUB or FB2, or None when the file gives no text."""
    try:
        got = (fb2.extract_epub_chapters(data, first, last, url) if kind == "epub"
               else fb2.extract_fb2_chapters(data, first, last, url))
    except fb2.Fb2Error:
        return None
    return got if any(c.text.strip() for c in got[1]) else None


def _sample_direct(page_html: str, page_url: str, first: int, last: int,
                   get: HttpGet) -> tuple[NovelInfo, list[Chapter]] | None:
    """A sample from the first direct EPUB/FB2 link of the page that gives text, else None."""
    for kind, dl_url in _direct_download_urls(page_html, page_url):
        try:
            res = _fetch_direct_checked(dl_url, page_url, get)
        except samlib.SamlibError:
            continue
        if res is None:
            continue
        st, hdrs, data = res
        if st == 200 and not headers_is_challenge(st, hdrs, data):
            got = _sample_file(kind, data, first, last, page_url)
            if got is not None:
                return got
    return None


def sample_russian(
    url: str,
    first: int = 3,
    last: int = 1,
    fallback_sample: Callable | None = None,
    get: HttpGet | None = None,
) -> tuple[NovelInfo, list[Chapter]]:
    """Sample ``first`` + ``last`` chapters natively for the hosts in ``RU_DIRECT_HOSTS``.

    Prefers direct EPUB/FB2 download when offered on the page. ``author.today`` and all
    other hosts pass straight through to ``fallback_sample`` (``engine.sample`` when left
    out). Chapters without text are dropped; when none has any (a page layout the selectors no
    longer match, a failed fetch) ``EngineError`` is raised: an error to retry, never a sample
    for the content checks to reject.
    """
    host = host_of(url)
    if host not in RU_DIRECT_HOSTS:
        return (fallback_sample or engine.sample)(url, first=first, last=last)
    try:
        info, chs = _sample_native(host, url, first, last, get or http_get)
    except BlockedError as e:
        # a challenge, cookie gate or 403 is often temporary (an IP or a moment): worth another
        # try next run, so a plain EngineError; the attempt cap still stops a site that stays shut
        raise EngineError(str(e)) from e
    except samlib.NoFreeCopy as e:
        raise PermanentSampleError(str(e)) from e
    except samlib.SamlibError as e:
        raise EngineError(str(e)) from e
    chs = [c for c in chs if c.text.strip()]
    if not chs:
        raise EngineError(f"{host}: no chapter text could be read from {url}")
    return info, chs


def _sample_native(host: str, url: str, first: int, last: int,
                   get: HttpGet) -> tuple[NovelInfo, list[Chapter]]:
    if host == "litmarket.ru":
        book_html = _fetch_text(url, host, get)
        got = _sample_direct(book_html, url, first, last, get)
        if got is not None:
            return got
        r_title, r_author, raw_chs = _litmarket_reader_data(url, get)
        chs = [Chapter(i, ct, url, html_lib.escape(cb)) for i, (ct, cb) in enumerate(raw_chs, 1)]
        return NovelInfo(title=r_title, url=url, authors=r_author, chapter_count=len(chs)), _slice(chs, first, last)

    if host == "litnet.com":
        slug = _litnet_slug(url)
        if not slug:
            raise PermanentSampleError(f"litnet.com: cannot parse slug from {url}")
        reader_url = f"https://litnet.com/ru/reader/{slug}"
        reader_html = _fetch_text(reader_url, host, get)
        ch_opts = _litnet_reader_chapters(reader_html)
        if not ch_opts:
            text = _litnet_chapter_text(reader_html)
            return NovelInfo(title=slug, url=url, chapter_count=1), [Chapter(1, "Глава 1", reader_url, html_lib.escape(text))]
        chs = []
        for idx in _picked(len(ch_opts), first, last):
            cid, ctitle = ch_opts[idx]
            ch_url = f"{reader_url}?c={cid}"
            text = _litnet_chapter_text(_fetch_text(ch_url, host, get, headers={"Referer": reader_url}))
            chs.append(Chapter(idx + 1, ctitle, ch_url, html_lib.escape(text)))
        return NovelInfo(title=slug, url=url, chapter_count=len(ch_opts)), chs

    if host == "fanfics.me":
        work_html = _fetch_text(url, host, get)
        if _fanfics_is_gated(work_html):
            raise PermanentSampleError("fanfics.me: work requires an 18+ logged-in account")
        got = _sample_direct(work_html, url, first, last, get)
        if got is not None:
            return got
        ch_links = _fanfics_chapter_links(work_html, _fanfics_id(url))
        cand = fanfics.parse_novel(work_html, url)
        if not ch_links:
            raise PermanentSampleError(f"fanfics.me: no chapters found on {url}")
        chs = []
        for idx in _picked(len(ch_links), first, last):
            _, ctitle, ch_url = ch_links[idx]
            ch_html = _fetch_text(ch_url, host, get, headers={"Referer": url})
            if _fanfics_is_gated(ch_html):
                raise PermanentSampleError("fanfics.me: chapter requires an 18+ logged-in account")
            chs.append(Chapter(idx + 1, ctitle, ch_url, html_lib.escape(_fanfics_chapter_text(ch_html))))
        return NovelInfo(title=cand.title, url=url, authors=cand.author or "",
                         chapter_count=len(ch_links)), chs

    if host == "ficbook.net":
        num_id = _ficbook_numeric_id("", url)
        if num_id:
            res = _fetch_direct_checked(_ficbook_epub_url(num_id), url, get)
            if res is not None:
                st, hdrs, data = res
                got = _sample_file("epub", data, first, last, url) if st == 200 else None
                if got is not None:
                    return got
                _check_access(st, hdrs, data, host)
        work_html = _fetch_text(url, host, get)
        got = _sample_direct(work_html, url, first, last, get)
        if got is not None:
            return got
        cand = ficbook.parse_novel(work_html, url)
        parts = _ficbook_part_links(work_html, url)
        if not parts:
            text = _ficbook_part_text(work_html)
            return NovelInfo(title=cand.title, url=url, authors=cand.author or "",
                             chapter_count=1), [Chapter(1, cand.title or "Глава 1", url, html_lib.escape(text))]
        chs = []
        for idx in _picked(len(parts), first, last):
            ptitle, purl = parts[idx]
            text = _ficbook_part_text(_fetch_text(purl, host, get, headers={"Referer": url}))
            chs.append(Chapter(idx + 1, ptitle, purl, html_lib.escape(text)))
        return NovelInfo(title=cand.title, url=url, authors=cand.author or "",
                         chapter_count=len(parts)), chs

    if host == "fb2.top":
        clean_url = url.split("?", 1)[0].rstrip("/")
        book_html = _fetch_text(clean_url, host, get)
        got = _sample_direct(book_html, clean_url, first, last, get)
        if got is not None:
            return got
        cand = fb2top.parse_novel(book_html, clean_url)
        read_url = f"{clean_url}/read"
        read_html = _fetch_text(read_url, host, get, headers={"Referer": clean_url})
        part_urls = _fb2top_read_parts(read_html, clean_url)
        chs = []
        for idx in _picked(len(part_urls), first, last):
            phtml = read_html if idx == 0 else _fetch_text(part_urls[idx], host, get,
                                                           headers={"Referer": read_url})
            chs.append(Chapter(idx + 1, f"Часть {idx + 1}", part_urls[idx],
                               html_lib.escape(_fb2top_reader_text(phtml))))
        return NovelInfo(title=cand.title, url=clean_url, authors=cand.author or "",
                         chapter_count=len(part_urls)), chs

    if host == _FLIBUSTA:
        return _flibusta_sample(url, first, last, get)

    raise EngineError(f"no native sampler for {host}")


# --- cross-site free-copy fallback chain ------------------------------------------------------

def _best_match(items: list, title: str, author: str):
    best = None
    for item in items:
        cand_author = getattr(item, "author", None) or ""
        if not cand_author or not samlib.names_match(author, cand_author):
            continue
        score = samlib.title_score(title, item.title)
        if score < samlib.TITLE_MIN:
            continue
        if best is None or score > best[0]:
            best = (score, item)
    return best[1] if best else None


def _search_litmarket(title: str, author: str, out_dir: Path, text_length: int | None, get: HttpGet) -> Path:
    url = f"https://litmarket.ru/books/search?q={quote(title)}"
    status, hdrs, body = get(url, headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
    _check_access(status, hdrs, body, "litmarket.ru")
    if status != 200:
        raise _status_error("litmarket.ru", status, "search")
    try:
        data = json.loads(body)
        html_list = data.get("list") or "" if isinstance(data, dict) else ""
    except ValueError as e:
        raise samlib.NoFreeCopy("litmarket.ru: invalid search JSON") from e
    hit = _best_match(litmarket.parse_listing(html_list, "https://litmarket.ru", free_only=True), title, author)
    if hit is None:
        raise samlib.NoFreeCopy(f"litmarket.ru: no free match for {title!r} by {author!r}")
    return download_litmarket(hit.url, out_dir, title=title, author=author, text_length=text_length, get=get)


def _search_litnet(title: str, author: str, out_dir: Path, text_length: int | None,
                   download_fn: Callable | None, get: HttpGet) -> Path:
    url = f"https://litnet.com/ru/search?q={quote(title)}"
    page = _fetch_text(url, "litnet.com", get)
    items = litnet.parse_listing(page, "https://litnet.com", free_only=True)
    hit = _best_match(items, title, author)
    if hit is None:
        raise samlib.NoFreeCopy(f"litnet.com: no free match for {title!r} by {author!r}")
    return download_litnet(hit.url, out_dir, title=title, author=author,
                           text_length=text_length, download_fn=download_fn, get=get)


def _search_fanfics(title: str, author: str, out_dir: Path, text_length: int | None, get: HttpGet) -> Path:
    url = f"https://fanfics.me/find?title={quote(title)}&sort=stat"
    page = _fetch_text(url, "fanfics.me", get)
    hit = _best_match(fanfics.parse_listing(page, "https://fanfics.me"), title, author)
    if hit is None:
        raise samlib.NoFreeCopy(f"fanfics.me: no match for {title!r} by {author!r}")
    return download_fanfics(hit.url, out_dir, title=title, author=author, text_length=text_length, get=get)


def _search_ficbook(title: str, author: str, out_dir: Path, text_length: int | None, get: HttpGet) -> Path:
    url = f"https://ficbook.net/find?title={quote(title)}"
    page = _fetch_text(url, "ficbook.net", get)
    hit = _best_match(ficbook.parse_listing(page, "https://ficbook.net"), title, author)
    if hit is None:
        raise samlib.NoFreeCopy(f"ficbook.net: no match for {title!r} by {author!r}")
    return download_ficbook(hit.url, out_dir, title=title, author=author, text_length=text_length, get=get)


def _search_fb2top(title: str, author: str, out_dir: Path, text_length: int | None, get: HttpGet) -> Path:
    url = f"https://fb2.top/search?q={quote(title)}"
    page = _fetch_text(url, "fb2.top", get)
    hit = _best_match(fb2top.parse_listing(page, "https://fb2.top"), title, author)
    if hit is None:
        raise samlib.NoFreeCopy(f"fb2.top: no non-LitRes match for {title!r} by {author!r}")
    return download_fb2top(hit.url, out_dir, title=title, author=author, text_length=text_length, get=get)


def _adapt_samlib_get(get: HttpGet) -> Callable:
    """``get`` in the shape ``samlib`` takes (body only; an HTTP failure raises). Its requests to
    samlib.ru are paced by ``http_get`` at samlib's own 1.5 s."""
    def _sget(url: str, headers: dict | None = None, timeout: float = 60) -> bytes:
        status, _, body = get(url, headers=headers, timeout=timeout)
        if status >= 400:
            raise _status_error(host_of(url), status, url)
        return body
    return _sget


def fetch_free_epub(
    row: dict,
    out_dir: str | Path,
    cache_dir: Path | None = None,
    *,
    download_fn: Callable | None = None,
    get: HttpGet | None = None,
    text_length: int | None = None,
    sources: tuple[str, ...] | None = None,
    skip_host: str = "",
) -> Path:
    """Search free Russian mirrors in order for a complete copy of ``row``.

    Raises ``samlib.NoFreeCopy`` with all per-source reasons if every source answered that it
    has no complete copy; when any of them failed instead (no network, HTTP 429/5xx), a plain
    ``samlib.SamlibError``, so the book is tried again next run rather than given up on.
    """
    title = row.get("title") or ""
    author = row.get("author") or ""
    if not author:
        raise samlib.NoFreeCopy("the book has no author name to look for")
    getter = get or http_get
    out = Path(out_dir)
    host_for_source = {
        "samlib": "samlib.ru",
        "litmarket": "litmarket.ru",
        "litnet": "litnet.com",
        "fanfics": "fanfics.me",
        "ficbook": "ficbook.net",
        "fb2top": "fb2.top",
    }
    reasons: list[str] = []
    failed = False   # a source that could not be read, as opposed to one that has no copy
    for name in (sources or FALLBACK_ORDER):
        if skip_host and host_for_source.get(name) == skip_host:
            continue
        try:
            if name == "samlib":
                sget = _adapt_samlib_get(getter)
                length = text_length if text_length is not None else samlib.book_text_length(row["url"], sget)
                copy = samlib.find_copy(title, author, length, cache_dir, sget)
                return samlib.download_copy(copy, out, sget)
            if name == "litmarket":
                return _search_litmarket(title, author, out, text_length, getter)
            if name == "litnet":
                return _search_litnet(title, author, out, text_length, download_fn, getter)
            if name == "fanfics":
                return _search_fanfics(title, author, out, text_length, getter)
            if name == "ficbook":
                return _search_ficbook(title, author, out, text_length, getter)
            if name == "fb2top":
                return _search_fb2top(title, author, out, text_length, getter)
        except samlib.NoFreeCopy as e:
            reasons.append(f"{name}: {e}")
        except samlib.SamlibError as e:
            reasons.append(f"{name}: {e}")
            failed = True
    if failed:
        raise samlib.SamlibError("some free sources could not be read (tried again next run): "
                                 + "; ".join(reasons))
    raise samlib.NoFreeCopy("; ".join(reasons) or "no free Russian copy found")


def download_russian(
    cfg,
    row: dict,
    download_fn: Callable,
    out_dir: str | Path,
    cache_dir: Path | None = None,
    get: HttpGet | None = None,
) -> Path:
    """Download a Russian novel row: direct file first, then native reader/lncrawl, then fallbacks.

    The row's ``chapters`` (the count its listing gave) is checked against what the reader pages
    yield where the site lists no chapters of its own.
    """
    url = fetch_url(row)   # a stored row's url has no scheme; relative links need a full one
    host = host_of(url)
    title = row.get("title") or ""
    author = row.get("author") or ""
    getter = get or http_get
    listed = row.get("chapters")
    cache = cache_dir if cache_dir is not None else Path(cfg.download.library_dir) / "_cache"
    site_cfg = cfg.sites.get(host)
    rate_limit = site_cfg.rate_limit if site_cfg else None

    if host == "author.today":
        unknown = failed = None
        try:
            details = author_today_details(url, get=getter)
        except samlib.SamlibError as e:
            details, unknown = None, e
        text_length = int(details["textLength"]) if details and details.get("textLength") else None
        if author_today_is_free(details):
            try:
                return download_fn(fetch_url(row), out_dir, rate_limit=rate_limit)
            except Exception as e:  # noqa: BLE001 - fall back to free mirrors
                log.info("author.today free download failed for %s: %s; trying mirrors", url, e)
                failed = e
        try:
            return fetch_free_epub(row, out_dir, cache, download_fn=download_fn, get=getter,
                                   text_length=text_length, skip_host=host)
        except samlib.NoFreeCopy as e:
            if failed is not None:   # the work is free, so there is a copy: tried again next run
                raise samlib.SamlibError(f"the free download from author.today failed ({failed}); {e}") from e
            if unknown is None:
                raise
            # not "no free copy": the work itself may be free, so a later run tries again
            raise samlib.SamlibError(f"cannot tell whether the work is free ({unknown}); {e}") from e

    if host == "litmarket.ru":
        try:
            return download_litmarket(url, out_dir, title=title, author=author, get=getter)
        except samlib.NoFreeCopy:
            return fetch_free_epub(row, out_dir, cache, download_fn=download_fn, get=getter,
                                   skip_host=host)

    if host == "litnet.com":
        try:
            return download_litnet(url, out_dir, title=title, author=author,
                                   download_fn=download_fn, get=getter, chapters=listed)
        except samlib.NoFreeCopy:
            return fetch_free_epub(row, out_dir, cache, download_fn=download_fn, get=getter,
                                   skip_host=host)

    if host == "fanfics.me":
        return download_fanfics(url, out_dir, title=title, author=author, get=getter, chapters=listed)

    if host == "ficbook.net":
        return download_ficbook(url, out_dir, title=title, author=author, get=getter, chapters=listed)

    if host == "fb2.top":
        return download_fb2top(url, out_dir, title=title, author=author, get=getter)

    if host == _FLIBUSTA:
        return download_flibusta(url, out_dir, title=title, author=author, get=getter)

    if host == "samlib.ru":
        return samlib.fetch_epub(row, out_dir, cache, _adapt_samlib_get(getter))

    return download_fn(fetch_url(row), out_dir, rate_limit=rate_limit)
