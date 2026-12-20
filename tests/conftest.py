"""No test may reach a real site through `russian_sources.http_get`: its curl_cffi session goes past
any socket-level network block, so here it is replaced by one that refuses every request (a test
that wants pages passes or patches in a fake `get`). Pacing waits are off unless a test sets them."""
import threading

import pytest

from novel_review import russian_sources


class _NoNetworkSession:
    def get(self, url, **kw):
        raise OSError(f"tests never fetch real pages: {url}")


@pytest.fixture(autouse=True)
def _no_real_http(monkeypatch):
    monkeypatch.setattr(russian_sources, "_make_session", _NoNetworkSession)
    monkeypatch.setattr(russian_sources, "_SESSION_LOCAL", threading.local())
    monkeypatch.setattr(russian_sources, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(russian_sources, "_HOST_INTERVAL", {})
