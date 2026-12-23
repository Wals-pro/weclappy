"""Connections of one ``iter_id_ranges`` load, which another thread can end.

``requests`` offers no way to give up a request whose headers are still missing.
Every load therefore has connections of its own that report to the :class:`Attempt`
of their thread. No other request of the client uses them, so ending one of them
cannot hit anything outside the load.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager, suppress
from functools import cache
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool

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


class _Reporting(HTTPConnection):
    """Mixed into the connection class urllib3 would use: plain, TLS or SOCKS."""

    def connect(self) -> None:
        super().connect()
        _report(self)

    def request(self, *args: Any, **kwargs: Any) -> None:
        _report(self)
        super().request(*args, **kwargs)


@cache
def _reporting(pool: type[HTTPConnectionPool]) -> type[HTTPConnectionPool]:
    """``pool`` with connections that follow an :class:`Attempt`."""
    connection = type("_Connection", (_Reporting, pool.ConnectionCls), {})
    return type("_Pool", (pool,), {"ConnectionCls": connection})


def _follow(manager: Any) -> None:
    # A new dict: the old one belongs to urllib3 and serves everyone.
    pools = manager.pool_classes_by_scheme
    manager.pool_classes_by_scheme = {scheme: _reporting(pool) for scheme, pool in pools.items()}


class AbandonableAdapter(HTTPAdapter):
    """The standard adapter with connections that follow an :class:`Attempt`."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        _follow(self.poolmanager)

    def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
        known = proxy in self.proxy_manager
        manager = super().proxy_manager_for(proxy, **kwargs)
        if not known:
            _follow(manager)
        return manager


class LoadConnections:
    """The connections of one load, apart from those of ``default``."""

    def __init__(self, default: HTTPAdapter, pool_connections: int, pool_maxsize: int) -> None:
        self._default = default
        self._adapter = AbandonableAdapter(
            max_retries=0,
            pool_connections=pool_connections,
            pool_maxsize=pool_maxsize,
            pool_block=True,
        )
        self._closed = False

    def session_for(self, session: requests.Session, url: str) -> requests.Session:
        """``session`` with the connections of this load instead of the default ones.

        Everything else is shared: headers, cookies, authentication, TLS checks, proxies.
        If the caller mounted an adapter of their own for ``url``, it stays in charge.
        """
        if session.get_adapter(url) is not self._default:
            return session
        own = object.__new__(type(session))
        own.__dict__.update(session.__dict__)
        own.adapters = {"http://": self._adapter, "https://": self._adapter}
        return own

    def close(self) -> None:
        """Close idle connections now and busy ones after their request."""
        self._closed = True
        self._adapter.close()

    def release(self) -> None:
        """Keep nothing open once :meth:`close` was called; for the end of a request."""
        if self._closed:
            self._adapter.close()
