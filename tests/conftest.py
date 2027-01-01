"""No test may reach a real site: `russian_sources._make_session` and `discovery.make_scraper`
(curl_cffi sessions) are replaced by stubs that refuse every request, and `socket` outbound
connections to non-loopback hosts are blocked. Pacing waits and the wait for a batch are off unless a test sets them."""
import ipaddress
import socket
import threading

import pytest

from novel_review import cycles, discovery, engine, runner, russian_sources


class _NoNetworkSession:
    def get(self, url, **kw):
        raise OSError(f"tests never fetch real pages: {url}")


def _no_scraper(base_url, *args, **kw):
    raise OSError(f"tests never fetch real pages: {base_url}")


def _is_loopback_address(address) -> bool:
    if not isinstance(address, tuple) or not address:
        return True
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if not isinstance(host, str):
        return False
    host = host.strip("[]")
    if host in ("127.0.0.1", "::1", "localhost", "", "0.0.0.0", "::"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guard_socket_address(sock, address):
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    if not _is_loopback_address(address):
        raise OSError(f"tests never connect to outbound network: {address!r}")


@pytest.fixture(autouse=True)
def _no_real_http(monkeypatch):
    monkeypatch.setattr(russian_sources, "_make_session", _NoNetworkSession)
    monkeypatch.setattr(russian_sources, "_SESSION_LOCAL", threading.local())
    monkeypatch.setattr(russian_sources, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(runner, "BATCH_WAIT", 0)   # a run ends without waiting (tests/test_batch_wait.py waits)
    monkeypatch.setattr(russian_sources, "_HOST_INTERVAL", {})
    monkeypatch.setattr(discovery, "make_scraper", _no_scraper)
    # no test writes into the real lncrawl data folder (tests/test_lixnov.py installs into its own)
    monkeypatch.setattr(engine, "_ensure_crawlers", lambda: None)
    # a Russian book is in no cycle, unless a test says otherwise (tests/test_cycles.py)
    monkeypatch.setattr(cycles, "find_cycle", lambda url, link, get=None: None)

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def guarded_connect(self, address):
        _guard_socket_address(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _guard_socket_address(self, address)
        return orig_connect_ex(self, address)

    def guarded_create_connection(address, *args, **kwargs):
        if not _is_loopback_address(address):
            raise OSError(f"tests never connect to outbound network: {address!r}")
        return orig_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
