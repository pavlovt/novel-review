"""Parse lncrawl's sources/_index.json (data only; lncrawl is never imported)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def host_of(url: str) -> str:
    """Lower-case host without 'www.'; accepts bare hosts too."""
    host = urlsplit(url if "://" in url else "//" + url).hostname or ""
    return host.lower().removeprefix("www.")


def default_index_path(home: Path | None = None, env=None) -> Path | None:
    """The newest _index.json of an installed lncrawl, or None. Looks inside the pipx venv of
    lightnovel-crawler (the index that matches the installed crawlers) and in ~/.lncrawl, where
    older lncrawl versions kept it."""
    home = Path(home) if home else Path.home()
    env = os.environ if env is None else env
    pipx_homes = [home / "pipx", home / ".local" / "pipx"]
    if env.get("PIPX_HOME"):
        pipx_homes.append(Path(env["PIPX_HOME"]))
    if env.get("LOCALAPPDATA"):
        pipx_homes.append(Path(env["LOCALAPPDATA"]) / "pipx" / "pipx")
    found = [home / ".lncrawl" / "sources" / "_index.json"]
    for p in pipx_homes:
        venv = p / "venvs" / "lightnovel-crawler"
        found += venv.glob("Lib/site-packages/sources/_index.json")       # Windows
        found += venv.glob("lib/python*/site-packages/sources/_index.json")
    found = [f for f in found if f.is_file()]
    return max(found, key=lambda f: f.stat().st_mtime) if found else None


# the sites of the crawlers in lncrawl_sources/ (see engine.install_crawlers): address, language
OWN_SOURCES = (("https://www.lixnov.com/", "en"),)


@dataclass
class Source:
    base_urls: list[str]
    language: str = "en"
    can_search: bool = False
    has_mtl: bool = False
    request_rate_limit: float | None = None
    is_disabled: bool = False
    hosts: set[str] = field(default_factory=set)


class SourceIndex:
    def __init__(self, sources: list[Source]):
        self.sources = sources
        self._by_host = {h: s for s in sources for h in s.hosts}

    @classmethod
    def from_data(cls, data) -> SourceIndex:
        """Accepts the index as a list of entries, or a dict whose 'crawlers' (or 'sources')
        value is a list or a mapping of entries."""
        if isinstance(data, dict):
            data = data.get("crawlers", data.get("sources", data))
        entries = list(data.values()) if isinstance(data, dict) else data
        sources = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            urls = [u for u in e.get("base_urls") or [] if isinstance(u, str)]
            sources.append(Source(
                base_urls=urls,
                language=e.get("language") or "en",
                can_search=bool(e.get("can_search", False)),
                has_mtl=bool(e.get("has_mtl", False)),
                request_rate_limit=e.get("request_rate_limit"),
                is_disabled=bool(e.get("is_disabled", False)),
                hosts={host_of(u) for u in urls},
            ))
        return cls(sources)

    @classmethod
    def load(cls, path: str | Path) -> SourceIndex:
        """The index file plus the sites of this app's own crawlers (`OWN_SOURCES`), which
        lncrawl loads from its user sources folder and does not list in its index."""
        with open(path, encoding="utf-8") as f:
            index = cls.from_data(json.load(f))
        own = [Source(base_urls=[u], language=lang, hosts={host_of(u)})
               for u, lang in OWN_SOURCES if host_of(u) not in index._by_host]
        return cls(index.sources + own) if own else index

    def find(self, url: str) -> Source | None:
        return self._by_host.get(host_of(url))

    def can_download(self, url: str) -> bool:
        s = self.find(url)
        return s is not None and not s.is_disabled

    def has_mtl(self, url: str) -> bool:
        s = self.find(url)
        return bool(s and s.has_mtl)

    def searchable(self, language: str | None = "en") -> list[Source]:
        return [s for s in self.sources if s.can_search and not s.is_disabled
                and (language is None or s.language == language)]
