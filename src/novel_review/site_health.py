"""Failures in plain words, and which sites a run should leave alone for a while."""
from __future__ import annotations

import re
import time

_monotonic = time.monotonic   # tests replace this
FAILURES = 3                  # this many failures in a row and the site is left alone ...
WAITS = (600, 1200)           # ... for so many seconds, then tried again; after the last wait: given up


def is_certificate_error(error: object) -> bool:
    """The site's TLS certificate is not valid: trying again soon cannot help."""
    return "CertificateVerifyError" in str(error) or "CERTIFICATE_VERIFY_FAILED" in str(error)


def is_book_problem(error: object) -> bool:
    """The site answered; it is this one book that is not complete there."""
    return str(error).startswith(("truncated download", "incomplete download"))


def plain(error: object) -> str:
    """A failure in words that say what happened; the full text stays in the log and the stage."""
    text = str(error) or type(error).__name__
    text = re.sub(r"^#\d+ (review|download): ", "", text)
    text = re.sub("[\u2500-\u257f]+|-{6,}", " ", text)   # the frame lncrawl draws around an error
    if is_certificate_error(text):
        return "the site's security certificate is not valid (it may have expired)"
    if m := re.search(r"gave no output for (\d+)s", text):
        return f"the downloader (lncrawl) stopped responding: nothing for {int(m[1]) // 60} min"
    if m := re.search(r"lncrawl timed out after ([\d.]+)s", text):
        return f"the downloader (lncrawl) did not finish in {max(1, round(float(m[1]) / 60))} min"
    if "lncrawl not found" in text:
        return "the downloader (lncrawl) is not installed"
    if "gave up after" in text:   # the page reader's own words
        for sign, words in (("DNSError", "its address does not exist any more"),
                            ("(Timeout)", "the site does not answer"),
                            (r"challenge|Bot Fight|automated|rate limited", "the site blocks programs"),
                            (r"upstream error|origin unavailable", "the site answers with an error"),
                            (r"transport failure", "no connection to the site")):
            if re.search(sign if "|" in sign else re.escape(sign), text):
                return words
    if "Failed to parse chapter list" in text:
        return "the downloader (lncrawl) cannot read the site's chapter lists"
    if "OperationalError" in text:
        return "the downloader's (lncrawl's) database was busy"
    if "PermissionError" in text and "config.json" in text:
        return "the downloader's (lncrawl's) settings file was busy"
    if "no output file reported" in text:
        return "the downloader (lncrawl) could not get this book from the site"
    if "validation error for" in text:
        return "the AI's answer was cut off or garbled"
    return " ".join(text.split())[:240]


def is_not_found(error: object) -> bool:
    """The site answered that it has no such page (HTTP 404)."""
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status == 404 or str(error).startswith("404 ")


class SiteHealth:
    """Counts each site's failures in a row. Used by a run's main thread only. With `lists` it is
    about a site's lists of books, not the books: the site is never given up for them, only left
    alone again and again, since a run can last for days."""

    def __init__(self, lists: bool = False) -> None:
        self.lists = lists
        self._fails: dict[str, int] = {}
        self._strikes: dict[str, int] = {}
        self._until: dict[str, float] = {}
        self.dead: dict[str, str] = {}       # site -> why it is not used any more in this run
        self.paused: dict[str, str] = {}     # site -> why it is left alone for now

    def ok(self, host: str) -> None:
        for d in (self._fails, self._strikes, self._until, self.paused):
            d.pop(host, None)

    def failed(self, host: str, error: object) -> str:
        """Record a failure. Returns what was decided about the site, or '' when nothing was."""
        if host in self.dead:
            return ""
        if is_certificate_error(error):
            return self.give_up(host, plain(error))
        self._fails[host] = self._fails.get(host, 0) + 1
        if self._fails[host] < FAILURES:
            return ""
        strike = self._strikes[host] = self._strikes.get(host, 0) + 1
        if strike > len(WAITS) and not self.lists:
            return self.give_up(host, f"it kept failing: {plain(error)}")
        wait = WAITS[min(strike, len(WAITS)) - 1]
        self._until[host] = _monotonic() + wait
        self.paused[host] = f"{self._fails[host]} failures in a row, the last one: {plain(error)}"
        what = "Its lists are left alone" if self.lists else "Its books wait"
        return f"{host}: {self.paused[host]}. {what}; trying it again in {wait // 60} min."

    def give_up(self, host: str, why: str) -> str:
        self.ok(host)
        self.dead[host] = why
        return f"{host} is not used any more in this run: {why}"

    def tries_left(self, host: str) -> int:
        """How many more failures in a row and the site is left alone: one after a pause."""
        return max(1, FAILURES - self._fails.get(host, 0))

    def wait_left(self, host: str) -> float:
        return max(0.0, self._until.get(host, 0.0) - _monotonic())
