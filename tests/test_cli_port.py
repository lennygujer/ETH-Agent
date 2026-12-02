"""Port-Prüfung vor dem Start: echter Lauscher = belegt, TIME_WAIT nach Neustart = frei."""

import socket
import threading

from eth_agent.cli import port_in_use


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_listening_port_is_busy():
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    try:
        assert port_in_use("127.0.0.1", srv.getsockname()[1])
    finally:
        srv.close()


def test_time_wait_counts_as_free():
    port = _free_port()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen()

    def accept_and_close():
        conn, _ = srv.accept()
        conn.close()                      # Server schliesst zuerst -> TIME_WAIT auf Serverseite

    t = threading.Thread(target=accept_and_close)
    t.start()
    cli = socket.create_connection(("127.0.0.1", port))
    t.join()
    cli.recv(1)
    cli.close()
    srv.close()                           # wie ein beendeter Dienst: Lauscher weg, Verbindung in TIME_WAIT
    assert port_in_use("127.0.0.1", port) is None
