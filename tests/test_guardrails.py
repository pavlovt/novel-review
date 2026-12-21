"""Guard-rail tests verifying that outbound network access is blocked during pytest runs."""
import socket

import pytest

from novel_review import discovery


def test_create_connection_blocks_external_host():
    with pytest.raises(OSError, match="outbound network"):
        socket.create_connection(("example.com", 80))


def test_socket_connect_blocks_external_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError, match="outbound network"):
            sock.connect(("93.184.216.34", 80))
    finally:
        sock.close()


def test_socket_connect_ex_blocks_external_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError, match="outbound network"):
            sock.connect_ex(("93.184.216.34", 80))
    finally:
        sock.close()


def test_discovery_make_scraper_blocked():
    with pytest.raises(OSError, match="tests never fetch real pages"):
        discovery.make_scraper("https://example.com")


def test_loopback_tcp_connect_allowed():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    conn = None
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        client.connect(("127.0.0.1", port))
        conn, _ = server.accept()
        assert conn is not None
    finally:
        if conn is not None:
            conn.close()
        client.close()
        server.close()
