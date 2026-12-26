"""iter_id_ranges uses connections of its own; all other calls work as without it.

Real local servers, because the connections themselves are what is tested.
"""

from __future__ import annotations

import gc
import json
import shutil
import socket
import socketserver
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
import urllib3.util.connection
from requests.adapters import HTTPAdapter

from weclappy import (
    ConcurrencyController,
    ConcurrencySettings,
    OutgoingRequest,
    RequestBudget,
    RequestMetrics,
    RetryPolicy,
    Weclapp,
    WeclappAPIError,
    WeclappBudgetExceededError,
    WeclappError,
    WeclappRateLimitError,
    WeclappTransportError,
    ranges,
)
from weclappy._connections import Attempt

ROWS = 60
SMALL: dict[str, Any] = {"page_size": 10, "block_rows": 20, "parallel": 2}
Hook = Callable[["Web", BaseHTTPRequestHandler, str, dict[str, str]], bool | None]


class Web:
    """HTTP/1.1 with keep-alive over ids 1 to ``ROWS`` of any entity."""

    def __init__(self, hook: Hook | None = None, tls: ssl.SSLContext | None = None) -> None:
        self.seen: list[tuple[str, int, dict[str, str]]] = []
        """Entity path, client port and headers of every request."""
        self.open = 0
        self.lock = threading.Lock()
        web = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def setup(self) -> None:
                super().setup()
                with web.lock:
                    web.open += 1

            def finish(self) -> None:
                with web.lock:
                    web.open -= 1
                super().finish()

            def answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urlsplit(self.path)
                path, query = url.path.split("/v2/")[1], dict(parse_qsl(url.query))
                with web.lock:
                    web.seen.append((path, self.client_address[1], dict(self.headers)))
                if hook is not None and hook(web, self, path, query):
                    return
                low = int(query.get("id-gt", 0))
                high = min(ROWS, int(query.get("id-le", ROWS)))
                if path.endswith("/count"):
                    web.reply(self, {"result": max(0, high - low)})
                    return
                size = int(query.get("pageSize", 100))
                start = low + 1 + (int(query.get("page", 1)) - 1) * size
                keys = range(start, min(high, start + size - 1) + 1)
                web.reply(self, {"id": "1", "result": [{"id": str(key)} for key in keys]})

            do_GET = do_POST = answer  # noqa: N815

            def log_message(self, format: str, *args: Any) -> None:
                pass

        class Server(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        scheme = "http" if tls is None else "https"
        self.url = f"{scheme}://localhost:{self.port}/webapp/api/v2/"

    @staticmethod
    def reply(handler: BaseHTTPRequestHandler, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def ports(self, entity: str) -> set[int]:
        return {port for path, port, _ in self.seen if path.split("/")[0] == entity}


@contextmanager
def serving(server: socketserver.BaseServer) -> Iterator[None]:
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def web(hook: Hook | None = None, tls: ssl.SSLContext | None = None) -> Iterator[Web]:
    found = Web(hook, tls)
    with serving(found.server):
        yield found


class Socks(socketserver.ThreadingTCPServer):
    """A SOCKS5 proxy that leads every request to one port of this machine."""

    daemon_threads = True

    def __init__(self, port: int) -> None:
        self.hosts: list[bytes] = []
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def take(self, size: int) -> bytes:
                data = b""
                while len(data) < size and (more := self.request.recv(size - len(data))):
                    data += more
                return data

            def handle(self) -> None:
                self.take(self.take(2)[1])
                self.request.sendall(b"\5\0")
                kind = self.take(4)[3]
                proxy.hosts.append(self.take({1: 4, 4: 16}.get(kind) or self.take(1)[0]))
                self.take(2)
                with socket.create_connection(("127.0.0.1", port)) as target:
                    self.request.sendall(b"\5\0\0\1" + bytes(6))
                    back = threading.Thread(target=pump, args=(target, self.request), daemon=True)
                    back.start()
                    pump(self.request, target)
                    back.join(5)

        super().__init__(("127.0.0.1", 0), Handler)

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"


def pump(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A self-signed certificate for ``localhost`` with its key, made for this run."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("needs openssl to make a certificate")
    path = tmp_path_factory.mktemp("tls") / "localhost.pem"
    subprocess.run(
        [
            *(openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"),
            *("-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"),
            *("-keyout", str(path), "-out", str(path.with_suffix(".crt"))),
        ],
        check=True,
        capture_output=True,
    )
    path.write_text(path.read_text() + path.with_suffix(".crt").read_text())
    return path


def server_context(certificate: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    return context


def ids(load: Any) -> list[int]:
    return [int(row["id"]) for block in load for row in block.rows]


def settles(condition: Callable[[], bool], seconds: float = 2) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def no_threads_left() -> bool:
    return not any(t.name.startswith("weclappy-") for t in threading.enumerate())


def trickle(handler: BaseHTTPRequestHandler, seconds: float = 4) -> bool:
    """Headers that never end, until the client hangs up or ``seconds`` have passed."""
    handler.close_connection = True
    end = time.monotonic() + seconds
    try:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
        while time.monotonic() < end:
            handler.wfile.write(b"x")
            time.sleep(0.02)
    except OSError:
        pass
    return True


# ------------------------------------------------------------------ SOCKS proxies
@pytest.mark.parametrize("scheme", ["socks5", "socks5h"])
@pytest.mark.parametrize("way", ["session", "ALL_PROXY", "HTTPS_PROXY"])
def test_every_call_works_through_a_socks_proxy(
    scheme: str, way: str, certificate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("NO_PROXY", "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("no_proxy", "unused.invalid")  # not the settings of this machine
    tls = server_context(certificate) if way == "HTTPS_PROXY" else None
    with web(tls=tls) as target, Socks(target.port) as proxy, serving(proxy):
        address = f"{scheme}://{proxy.address}"
        with Weclapp(target.url, "token") as client:
            client.session.verify = str(certificate.with_suffix(".crt"))
            if way == "session":
                client.session.proxies = {"http": address}
            else:
                monkeypatch.setenv(way, address)
            assert client.count("article") == ROWS
            assert client.post("article", {"name": "x"})["id"] == "1"
            assert len(proxy.hosts) == 1
            assert ids(client.iter_id_ranges("article", **SMALL)) == [*range(1, ROWS + 1)]
            timed = client.iter_id_ranges("article", budget=RequestBudget(max_seconds=30), **SMALL)
            assert ids(timed) == [*range(1, ROWS + 1)]
        assert len(proxy.hosts) >= 3
        assert len(proxy.hosts) == len({port for _, port, _ in target.seen})
        assert {host == b"localhost" for host in proxy.hosts} == {scheme == "socks5h"}


def test_the_time_limit_also_ends_requests_behind_a_socks_proxy() -> None:
    with (
        web(lambda _, handler, path, query: trickle(handler)) as target,
        Socks(target.port) as proxy,
        serving(proxy),
        Weclapp(target.url, "token") as client,
    ):
        client.session.proxies = {"http": f"socks5h://{proxy.address}"}
        with pytest.raises(WeclappBudgetExceededError):
            ids(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3)))
        assert settles(no_threads_left, 1)
        assert len(proxy.hosts) == 1


# ------------------------------------------------------------------ nothing outside the load
@pytest.mark.parametrize("other", ["post", "get", "load"])
@pytest.mark.parametrize("foreign", [False, True])
def test_the_time_limit_of_a_load_cannot_hit_another_request(
    other: str, foreign: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit strikes when urllib3 has the connection back, but the helper still runs."""
    read, arrived, ended = threading.Event(), threading.Event(), threading.Event()
    chunks, abandon = ranges._chunks, Attempt.abandon

    def held(response: requests.Response) -> Iterator[bytes]:
        yield from chunks(response)
        if "/article" in response.url and not read.is_set():
            read.set()
            ended.wait(5)

    def strike(attempt: Attempt) -> None:
        arrived.wait(5)
        abandon(attempt)
        ended.set()

    def hook(_: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> None:
        if path.startswith("contract") and not arrived.is_set():
            arrived.set()
            ended.wait(5)

    monkeypatch.setattr(ranges, "_chunks", held)
    monkeypatch.setattr(Attempt, "abandon", strike)
    metrics: list[RequestMetrics] = []
    result: list[Any] = []
    with web(hook) as target, requests.Session() as session:
        client = Weclapp(
            target.url,
            "token",
            session=session if foreign else None,
            on_response=metrics.append,
        )

        def call() -> None:
            read.wait(5)
            try:
                if other == "post":
                    result.append(client.post("contract", {"name": "x"})["id"])
                elif other == "get":
                    result.append(client.count("contract"))
                else:
                    result.append(len(ids(client.iter_id_ranges("contract", **SMALL))))
            except WeclappError as error:
                result.append(error)

        caller = threading.Thread(target=call)
        caller.start()
        with pytest.raises(WeclappBudgetExceededError):
            ids(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3)))
        caller.join(10)
        client.close()
    assert ended.is_set()
    assert result == ["1" if other == "post" else ROWS]
    assert [m.error for m in metrics if "contract" in m.path and (m.error or m.attempt > 1)] == []


def test_only_loads_use_connections_that_can_be_ended() -> None:
    with web() as target, Weclapp(target.url, "token") as client:
        for prefix in ("http://", "https://"):
            assert type(client.session.get_adapter(prefix)) is HTTPAdapter
        client.count("contract")
        loads = [client.iter_id_ranges(name, **SMALL) for name in ("article", "party")]
        for blocks in zip(*loads, strict=True):  # both at the same time
            assert [len(block.rows) for block in blocks] in ([20, 20], [0, 0])
            client.count("contract")
        assert len(target.ports("contract")) == 1
        used = [target.ports(name) for name in ("contract", "article", "party")]
        assert len(set.union(*used)) == sum(map(len, used))


# ------------------------------------------------------------------ settings of the client
def test_a_load_keeps_headers_cookies_hooks_and_retries_of_the_client() -> None:
    failed = threading.Event()

    def hook(web: Web, handler: BaseHTTPRequestHandler, path: str, query: Any) -> bool:
        if path == "article" and not failed.is_set():
            failed.set()
            web.reply(handler, {}, 503)
            return True
        return False

    with web(hook) as target, Weclapp(target.url, "secret", user_agent="exporter") as client:
        client.retry_policy = RetryPolicy(backoff_factor=0.0, jitter=False)
        client.session.headers["X-Late"] = "yes"
        client.session.cookies.set("route", "7")
        client.before_request = lambda request: request.headers.update({"X-Hook": "yes"})
        assert len(ids(client.iter_id_ranges("article", **SMALL))) == ROWS
        assert failed.is_set()
        for _, _, headers in target.seen:
            assert headers["AuthenticationToken"] == "secret"
            assert headers["User-Agent"] == "exporter"
            assert headers["Cookie"] == "route=7"
            assert headers["X-Late"] == headers["X-Hook"] == "yes"


def test_a_load_checks_certificates_like_the_client(certificate: Path) -> None:
    with (
        web(tls=server_context(certificate)) as target,
        Weclapp(target.url, "token", max_retries=0) as client,
    ):
        client.session.trust_env = False
        with pytest.raises(WeclappError, match="SSLError"):
            ids(client.iter_id_ranges("article"))
        assert target.seen == []
        client.session.verify = str(certificate.with_suffix(".crt"))
        assert len(ids(client.iter_id_ranges("article"))) == ROWS


class Counting(HTTPAdapter):
    calls = 0

    def send(self, *args: Any, **kwargs: Any) -> requests.Response:
        self.calls += 1
        return super().send(*args, **kwargs)


@pytest.mark.parametrize("owned", [False, True])
def test_a_session_or_adapter_of_the_caller_stays_in_charge(owned: bool) -> None:
    adapter = Counting(max_retries=0)
    with web() as target, requests.Session() as session:
        client = Weclapp(target.url, "token", session=None if owned else session)
        client.session.mount("http://", adapter)
        before = dict(client.session.__dict__)
        budget = RequestBudget(max_seconds=30)
        assert len(ids(client.iter_id_ranges("article", budget=budget, **SMALL))) == ROWS
        assert adapter.calls == len(target.seen)
        assert client.session.get_adapter(target.url) is adapter
        assert client.session.__dict__ == before
        client.close()


# ------------------------------------------------------------------ cleaning up
@pytest.mark.parametrize("way", ["client", "load", "end"])
def test_the_connections_of_a_load_are_closed(way: str) -> None:
    late, closed = threading.Event(), threading.Event()

    def before_request(request: OutgoingRequest) -> None:
        if way == "client" and (request.params or {}).get("id-gt") == "20":
            late.set()
            closed.wait(5)

    with web() as target:
        controller = ConcurrencyController(ConcurrencySettings())  # outlives the client
        client = Weclapp(target.url, "token", concurrency=controller, before_request=before_request)
        load = client.iter_id_ranges("article", **SMALL)
        next(load)
        kept = client._loads.copy()  # not only closed by the garbage collection
        assert kept
        assert target.open > 0
        if way == "client":
            assert late.wait(5)
            client.close()
            sent = len(target.seen)
            closed.set()
            assert settles(lambda: len(target.seen) > sent)  # a connection opened after close()
        elif way == "load":
            load.close()
        else:
            ids(load)
        assert settles(lambda: target.open == 0)
        assert bool(client._loads) == (way == "client")
        load.close()
        assert client._loads == set()
        client.close()


@pytest.fixture
def no_collection() -> Iterator[None]:
    """Without the garbage collector, only what the load closes itself is closed."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.mark.usefixtures("no_collection")
@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize(
    ("fault", "asked", "retries", "expected"),
    [
        (400, "page", 1, WeclappAPIError),
        (404, "page", 1, WeclappAPIError),
        (429, "page", 1, WeclappRateLimitError),
        (503, "page", 1, WeclappAPIError),
        ("drop", "page", 0, WeclappTransportError),
        # The load recovers from these: by a retry or with smaller blocks.
        ("drop", "page", 1, None),
        (400, "bound", 1, None),
        (404, "bound", 1, None),
    ],
)
def test_nothing_stays_open_after_a_failed_request(
    fault: int | str, asked: str, retries: int, expected: type[WeclappError] | None, timed: bool
) -> None:
    failed: list[int] = []

    def hook(web: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> bool:
        kind = "bound" if query.get("pageSize") == "1" else "page"
        if path != "article" or kind != asked or (asked == "page" and query.get("id-gt") != "20"):
            return False
        failed.append(1)
        if expected is None and len(failed) > 1:
            return False
        if isinstance(fault, int):
            web.reply(handler, {}, fault)
            return True
        # The connection of the other thread survives and is idle afterwards.
        settles(lambda: web.open > 1)
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_RDWR)
        return True

    policy = RetryPolicy(max_retries=retries, backoff_factor=0.0)
    with web(hook) as target, Weclapp(target.url, "token", retry_policy=policy) as client:
        budget = RequestBudget(max_seconds=30) if timed else None
        load = client.iter_id_ranges("article", on_rate_limit="raise", budget=budget, **SMALL)
        if expected is None:
            assert len(ids(load)) == ROWS
        else:
            with pytest.raises(expected) as caught:
                ids(load)
            status = getattr(caught.value, "status_code", None)
            assert status == (None if fault == "drop" else fault)
        assert failed
        assert settles(lambda: target.open == 0)  # before client.close()


@pytest.mark.usefixtures("no_collection")
@pytest.mark.parametrize("way", ["load", "client"])
def test_closing_an_unfinished_load_leaves_nothing_open_after_a_failure(way: str) -> None:
    refused = threading.Event()

    def hook(web: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> bool:
        if query.get("pageSize") != "1" or refused.is_set():
            return False
        refused.set()
        web.reply(handler, {}, 400)
        return True

    with web(hook) as target:
        client = Weclapp(target.url, "token")
        load = client.iter_id_ranges("article", **SMALL)
        try:
            next(load)
            assert refused.is_set()
            assert target.open > 0
            (load if way == "load" else client).close()
            assert settles(lambda: target.open == 0)
        finally:
            load.close()
            client.close()


@pytest.mark.parametrize("ending", ["refused", "closed"])
def test_the_end_of_a_load_leaves_a_second_load_alone(ending: str) -> None:
    """The second load has a request under way while the first one ends."""
    waiting, ended = threading.Event(), threading.Event()

    def hook(web: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> bool:
        if path == "party" and not waiting.is_set():
            waiting.set()
            ended.wait(5)
        if path == "article" and ending == "refused" and "id-gt" in query:
            web.reply(handler, {}, 400)
            return True
        return False

    metrics: list[RequestMetrics] = []
    found: list[int] = []
    with web(hook) as target, Weclapp(target.url, "token", on_response=metrics.append) as client:
        second = threading.Thread(
            target=lambda: found.extend(ids(client.iter_id_ranges("party", **SMALL)))
        )
        second.start()
        assert waiting.wait(5)
        first = client.iter_id_ranges("article", **SMALL)
        if ending == "refused":
            with pytest.raises(WeclappAPIError):
                ids(first)
        else:
            next(first)
            first.close()
        ended.set()
        second.join(10)
        assert found == list(range(1, ROWS + 1))
        assert [m for m in metrics if "party" in m.path and (m.error or m.attempt > 1)] == []


def test_closing_the_client_does_not_strand_a_request_waiting_for_a_connection() -> None:
    """One connection for two threads: one reads while the other waits for its turn."""
    busy, closed = threading.Event(), threading.Event()

    def hook(_: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> None:
        if path == "article" and query.get("id-gt") == "20" and not busy.is_set():
            busy.set()
            closed.wait(5)

    metrics: list[RequestMetrics] = []
    found: list[int] = []
    with web(hook) as target:
        controller = ConcurrencyController(ConcurrencySettings())  # outlives the client
        client = Weclapp(
            target.url,
            "token",
            concurrency=controller,
            pool_maxsize=1,
            on_response=metrics.append,
        )
        load = client.iter_id_ranges("article", **SMALL)
        reader = threading.Thread(target=lambda: found.extend(ids(load)), daemon=True)
        reader.start()
        assert busy.wait(5)
        time.sleep(0.1)  # let the other thread queue up
        client.close()
        closed.set()
        reader.join(10)
        assert found == list(range(1, ROWS + 1))
        assert [m for m in metrics if m.error or m.attempt > 1] == []
        assert settles(lambda: target.open == 0)


# ------------------------------------------------------------------ requests given up
def test_the_time_limit_ends_a_request_on_a_reused_connection() -> None:
    def hook(_: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> bool:
        return path == "article" and trickle(handler)

    with web(hook) as target, Weclapp(target.url, "token") as client:
        with pytest.raises(WeclappBudgetExceededError):
            ids(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.4)))
        assert [path for path, _, _ in target.seen] == ["article/count", "article"]
        assert len(target.ports("article")) == 1
        assert settles(no_threads_left, 1)


def test_a_connection_that_opens_after_the_time_limit_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended = threading.Event()
    connect, abandon = urllib3.util.connection.create_connection, Attempt.abandon

    def late(*args: Any, **kwargs: Any) -> socket.socket:
        found = connect(*args, **kwargs)
        ended.wait(5)
        return found

    def strike(attempt: Attempt) -> None:
        abandon(attempt)
        ended.set()

    monkeypatch.setattr(urllib3.util.connection, "create_connection", late)
    monkeypatch.setattr(Attempt, "abandon", strike)
    with web() as target, Weclapp(target.url, "token") as client:
        with pytest.raises(WeclappBudgetExceededError):
            ids(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3)))
        assert ended.is_set()
        assert settles(no_threads_left, 1)
        assert settles(lambda: target.open == 0)
        assert target.seen == []


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_refusal_of_the_client_does_not_lead_to_lower_page_numbers(status: int) -> None:
    asked: list[int] = []

    def hook(web: Web, handler: BaseHTTPRequestHandler, path: str, query: dict[str, str]) -> bool:
        if query.get("pageSize") != "1":
            return False
        asked.append(int(query["page"]))
        if len(asked) > 1:  # let a load that goes on come to an end
            return False
        web.reply(handler, {}, status)
        return True

    policy = RetryPolicy(rate_limit_retries=0, rate_limit_backoff=0.0, jitter=False)
    with web(hook) as target, Weclapp(target.url, "token", retry_policy=policy) as client:
        load = client.iter_id_ranges("article", page_size=5, block_rows=40, parallel=1)
        with pytest.raises(WeclappAPIError) as caught:
            ids(load)
    assert caught.value.status_code == status
    assert asked == [40]
