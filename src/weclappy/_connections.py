"""Connections that another thread can end.

``requests`` offers no way to give up a request whose headers are still missing.
The sessions a client creates itself therefore use connections that report to the
:class:`Attempt` of their thread. Without one they behave as usual.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager, suppress
from typing import Any

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

_thread = threading.local()


class Attempt:
    """One request that runs in a thread of its own and may be abandoned."""

    def __init__(self) -> None:
        self.gone = False
        self._connections: list[HTTPConnection] = []

    @contextmanager
    def running(self) -> Generator[None]:
        """Follow the connections this thread uses."""
        _thread.attempt = self
        try:
            yield
        finally:
            del _thread.attempt

    def use(self, connection: HTTPConnection) -> None:
        # First note, then look; abandon() does it the other way round.
        self._connections.append(connection)
        if self.gone:
            connection.close()
            raise TimeoutError("request abandoned")

    def abandon(self) -> None:
        """Let a pending read end now. A connection being opened ends when it is ready."""
        self.gone = True
        for connection in self._connections:
            sock = connection.sock
            if isinstance(sock, socket.socket):
                with suppress(OSError):
                    # Not SSLSocket.shutdown: it would drop the TLS state under the reader.
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _report(connection: HTTPConnection) -> None:
    attempt: Attempt | None = getattr(_thread, "attempt", None)
    if attempt is not None:
        attempt.use(connection)


class _HTTPConnection(HTTPConnection):
    def connect(self) -> None:
        super().connect()
        _report(self)

    def request(self, *args: Any, **kwargs: Any) -> None:
        _report(self)
        super().request(*args, **kwargs)


class _HTTPSConnection(HTTPSConnection):
    def connect(self) -> None:
        super().connect()
        _report(self)

    def request(self, *args: Any, **kwargs: Any) -> None:
        _report(self)
        super().request(*args, **kwargs)


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


_POOLS = {"http": _HTTPPool, "https": _HTTPSPool}


class AbandonableAdapter(HTTPAdapter):
    """The standard adapter with connections that follow an :class:`Attempt`."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _POOLS

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        manager = super().proxy_manager_for(*args, **kwargs)
        manager.pool_classes_by_scheme = _POOLS
        return manager
