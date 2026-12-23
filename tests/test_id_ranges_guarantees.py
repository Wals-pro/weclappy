"""iter_id_ranges: what a finished load, a checkpoint, a budget and a memory limit promise."""

from __future__ import annotations

import gc
import json
import random
import socket
import threading
import time
from bisect import bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import requests
import urllib3.util.connection as target

from fakeserver import FakeSession, FakeTenant, FakeWeclappServer, Outcome, Reply, make_rows
from weclappy import (
    ConcurrencyController,
    ConcurrencySettings,
    RangeBlock,
    RangeCheckpoint,
    RequestBudget,
    Weclapp,
    WeclappBudgetExceededError,
    WeclappError,
    WeclappRangeError,
    WeclappResponseTooLargeError,
    ranges,
)

URL = "https://acme.weclapp.com/webapp/api/v2/"
END = 1_000_000


def client_for(tenant: FakeTenant, interceptor: Any = None) -> Weclapp:
    controller = ConcurrencyController(
        ConcurrencySettings(max_concurrency=8, initial_concurrency=8)
    )
    client = Weclapp(URL, "token", concurrency=controller)
    client.session.request = FakeSession(tenant, interceptor)  # type: ignore[method-assign]
    return client


def ids(blocks: list[RangeBlock]) -> list[int]:
    return [int(row["id"]) for block in blocks for row in block.rows]


class Table:
    """A large table that answers by bisection and may cap its pages."""

    def __init__(self, keys: list[int], *, cap: int | None = None, delay: float = 0) -> None:
        self.keys, self.cap, self.delay = keys, cap, delay
        self.requests = 0
        self.lock = threading.Lock()

    def __call__(self, method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        with self.lock:
            self.requests += 1
        time.sleep(self.delay)
        low = bisect_right(self.keys, int(query.get("id-gt", 0)))
        high = bisect_right(self.keys, int(query["id-le"])) if "id-le" in query else None
        found = self.keys[low:high]
        if path.endswith("/count"):
            return Reply(200, {"result": len(found)})
        size = int(query["pageSize"])
        begin = (int(query["page"]) - 1) * size
        page = found[begin : begin + min(size, self.cap or size)]
        return Reply(200, {"result": [{"id": str(key)} for key in page]})

    def client(self) -> Weclapp:
        return client_for(FakeTenant(), self)


# ------------------------------------------------------------------ nothing is missing at the end
@pytest.mark.parametrize(
    ("field", "window"),
    [
        ("createdDate", (None, END)),
        ("lastModifiedDate", None),
        ("lastModifiedDate", (1, None)),
    ],
)
def test_a_record_that_joins_never_pushes_out_one_that_always_matched(
    field: str, window: Any
) -> None:
    rows = [
        {"id": str(key), "active": str(key != 55).lower(), field: 5}
        for key in sorted([*range(10, 101, 10), 55])
    ]
    tenant = FakeTenant({"article": rows})
    pages: list[str] = []

    def change(method: str, path: str, query: dict[str, str], body: Any) -> None:
        if path != "article":
            return
        pages.append(path)
        if len(pages) == 2:
            tenant.tables["article"][5]["active"] = "true"  # 55 joins, then 10 leaves
        elif len(pages) == 3:
            tenant.tables["article"][0]["active"] = "false"

    def second(method: str, path: str, query: dict[str, str], body: Any) -> None:
        change(method, path, query, body)
        if len(pages) == 2:
            tenant.tables["article"][0]["active"] = "false"

    for interceptor in (change, second):
        tenant.tables["article"][5]["active"] = "false"
        tenant.tables["article"][0]["active"] = "true"
        pages.clear()
        blocks = list(
            client_for(tenant, interceptor).iter_id_ranges(
                "article",
                {"active-eq": "true"},
                window=window,
                window_field=field,
                page_size=5,
                block_rows=30,
            )
        )
        assert blocks[-1].complete
        assert set(range(20, 101, 10)) <= set(ids(blocks))


@pytest.mark.parametrize("cap", [None, 3])
@pytest.mark.parametrize("seed", range(15))
def test_steady_records_survive_any_mix_of_joins_and_leaves(seed: int, cap: int | None) -> None:
    rng = random.Random(seed)
    rows = [{"id": str(key), "active": rng.choice(["true", "false"])} for key in range(1, 241)]
    tenant = FakeTenant({"article": rows})
    steady = {int(row["id"]) for row in rows if row["active"] == "true"}
    lock, left = threading.Lock(), [40]

    def flip(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        with lock:
            if left[0]:
                left[0] -= 1
                for wanted in ("true", "false"):
                    row = rng.choice([r for r in tenant.tables["article"] if r["active"] != wanted])
                    row["active"] = wanted
                    steady.discard(int(row["id"]))
            if cap and path == "article" and int(query["pageSize"]) > cap:
                return tenant.dispatch(method, path, {**query, "pageSize": str(cap)}, body)
        return None

    blocks = list(
        client_for(tenant, flip).iter_id_ranges(
            "article", {"active-eq": "true"}, page_size=5, block_rows=20, range_attempts=60
        )
    )
    found = ids(blocks)
    assert blocks[-1].complete
    assert steady <= set(found)
    assert found == sorted(set(found))


# ------------------------------------------------------------------ a wrong zero
def test_a_single_wrong_zero_never_ends_a_load() -> None:
    rows = make_rows(120)
    turn = 0
    while True:
        turn += 1
        tenant = FakeTenant({"article": rows})
        counts = [0]

        def lie(method: str, path: str, *_: Any, at: int = turn, seen: Any = counts) -> Any:
            if path != "article/count":
                return None
            seen[0] += 1
            return Reply(200, {"result": 0}) if seen[0] == at else None

        load = client_for(tenant, lie).iter_id_ranges(
            "article", page_size=10, block_rows=20, parallel=1
        )
        blocks = list(load)
        assert ids(blocks) == list(range(1, 121)), f"count {turn} was wrong"
        assert blocks[-1].complete
        if counts[0] < turn:
            break
    assert turn > 5


def test_a_lasting_wrong_zero_is_an_error() -> None:
    def lie(method: str, path: str, *_: Any) -> Outcome | None:
        return Reply(200, {"result": 0}) if path == "article/count" else None

    load = client_for(FakeTenant({"article": make_rows(50)}), lie).iter_id_ranges(
        "article", page_size=10, block_rows=20
    )
    with pytest.raises(WeclappRangeError):
        list(load)


# ------------------------------------------------------------------ checkpoints
@pytest.mark.parametrize(
    "change",
    [
        {"after": 80},
        {"after": 10**9},
        {"after": "17"},
        {"complete": True},
        {"version": 99},
        {"version": None},
        {"query": "0" * 64},
        {"checksum": "0" * 64},
        {"extra": 1},
    ],
)
def test_altered_checkpoints_are_refused(change: dict[str, Any]) -> None:
    client = client_for(FakeTenant({"article": make_rows(100)}))
    options: Any = {"page_size": 10, "block_rows": 17}
    text = next(client.iter_id_ranges("article", **options)).checkpoint.to_json()
    data = json.loads(text)
    rest = list(client.iter_id_ranges("article", resume=RangeCheckpoint.from_json(text), **options))
    assert ids(rest) == list(range(data["after"] + 1, 101))
    with pytest.raises(ValueError, match="checkpoint"):
        client.iter_id_ranges(
            "article", resume=RangeCheckpoint.from_json(json.dumps(data | change)), **options
        )


def test_fields_of_two_checkpoints_cannot_be_mixed() -> None:
    client = client_for(FakeTenant({"article": make_rows(100)}))
    first, *_, last = client.iter_id_ranges("article", page_size=10, block_rows=17)
    one, two = json.loads(first.checkpoint.to_json()), json.loads(last.checkpoint.to_json())
    for name in ("after", "complete"):
        with pytest.raises(ValueError, match="checkpoint"):
            RangeCheckpoint.from_json(json.dumps(one | {name: two[name]}))


# ------------------------------------------------------------------ progress with a small budget
def runs_until_complete(table: Table, most: int, **options: Any) -> int:
    """Every run on its own has to confirm at least one block and keep its budget."""
    checkpoint: RangeCheckpoint | None = None
    found: list[int] = []
    runs = 0
    while checkpoint is None or not checkpoint.complete:
        runs += 1
        table.requests = 0
        budget = RequestBudget(max_requests=most)
        blocks = []
        try:
            for block in table.client().iter_id_ranges(
                "article", resume=checkpoint, budget=budget, **options
            ):
                blocks.append(block)
        except WeclappBudgetExceededError:
            pass
        assert table.requests == budget.used <= most
        assert blocks, f"run {runs} with {most} requests confirmed nothing"
        found += ids(blocks)
        checkpoint = blocks[-1].checkpoint
    assert found == table.keys
    return runs


def half_dense(count: int) -> list[int]:
    dense = list(range(1, count // 2 + 1))
    return dense + [dense[-1] + 500 * step for step in range(1, count // 2 + 1)]


@pytest.mark.parametrize("delay", [0, 0.01])
def test_budget_of_eleven_gets_through_a_table_with_two_densities(delay: float) -> None:
    table = Table(half_dense(40_000), delay=delay)
    runs = runs_until_complete(table, 11, page_size=1000, block_rows=1000, parallel=4)
    assert runs <= 14


@pytest.mark.parametrize("delay", [0, 0.001])
@pytest.mark.parametrize(
    ("most", "cap"),
    [
        # Six requests are the documented minimum when the server shortens pages.
        *((most, None) for most in (4, 5, *range(6, 60, 4), 23, 29, 59)),
        *((most, 4) for most in (*range(6, 60, 4), 23, 29, 59)),
    ],
)
def test_every_run_confirms_a_block(most: int, cap: int | None, delay: float) -> None:
    table = Table(half_dense(400), cap=cap, delay=delay)
    runs_until_complete(table, most, page_size=10, block_rows=50, parallel=4)


# ------------------------------------------------------------------ requests
@pytest.mark.parametrize("parallel", [4, 8])
@pytest.mark.parametrize(
    ("count", "gaps", "most"),
    [
        (0, False, 3),
        (800, False, 4),
        (12_000, False, 18),
        (12_000, True, 18),
        (100_000, False, 122),
        (100_000, True, 122),
    ],
)
def test_requests_of_an_undisturbed_load(count: int, gaps: bool, most: int, parallel: int) -> None:
    rng = random.Random(count)
    keys, key = [], 0
    for index in range(count):
        key += 1_000_000 if gaps and index % 1500 == 0 else rng.choice((1, 1, 1, 2, 3))
        keys.append(key)
    table = Table(keys)
    assert ids(list(table.client().iter_id_ranges("article", parallel=parallel))) == keys
    assert table.requests == most


# ------------------------------------------------------------------ memory
@pytest.mark.parametrize("limit", [400_000, 1_000_000, 4_000_000])
def test_undelivered_rows_never_exceed_the_buffer(limit: int) -> None:
    text = "x" * 20_000
    table = Table(list(range(1, 201)))
    lock = threading.Lock()
    waiting: set[str] = set()
    peak = [0]

    def heavy(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        time.sleep(0.01 if query.get("id-gt") == "0" else 0.002)
        reply = table(method, path, query, body)
        if path != "article" or query["pageSize"] == "1":
            return reply
        rows = [{**row, "text": text} for row in reply.body["result"]]
        with lock:
            # A page that does not fit is cut off on the wire and never becomes rows.
            if len(json.dumps(rows)) <= limit // 2:
                waiting.update(row["id"] for row in rows)
            peak[0] = max(peak[0], len(waiting) * len(text))
        return Reply(200, {"result": rows})

    found: list[int] = []
    load = client_for(FakeTenant(), heavy).iter_id_ranges(
        "article", page_size=50, block_rows=100, parallel=8, max_buffered_bytes=limit
    )
    for block in load:
        found += ids([block])
        with lock:
            waiting.difference_update(row["id"] for row in block.rows)
    assert found == table.keys
    assert 0 < peak[0] <= limit


def test_held_bytes_are_booked_exactly_and_stay_below_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(3)
    rows = [{**row, "text": "x" * rng.randrange(10, 6000)} for row in make_rows(400)]
    peaks: list[tuple[int, int]] = []
    real = ranges._Lane.grow

    def grow(lane: Any, size: int) -> None:
        real(lane, size)
        with lane.loader.lock:
            held = [(r.first, r.kept + r.loading) for r in lane.loader.queue]
        peaks.append((sum(n for first, n in held if first), sum(n for f, n in held if not f)))
        time.sleep(0.0001)  # let the pages of several ranges arrive side by side

    monkeypatch.setattr(ranges._Lane, "grow", grow)
    monkeypatch.setattr(ranges, "_CHUNK_BYTES", 2000)
    blocks = list(
        client_for(FakeTenant({"article": rows})).iter_id_ranges(
            "article", page_size=10, block_rows=40, parallel=6, max_buffered_bytes=150_000
        )
    )
    assert ids(blocks) == list(range(1, 401))
    assert 0 < max(first for first, _ in peaks) <= 75_000
    assert 0 < max(later for _, later in peaks) <= 75_000


def test_a_record_above_half_the_buffer_is_an_error() -> None:
    rows = [*make_rows(3), {"id": "4", "text": "x" * 3000}, *make_rows(3, start=5)]
    client = client_for(FakeTenant({"article": rows}))
    options: Any = {"page_size": 2, "block_rows": 4}
    assert ids(list(client.iter_id_ranges("article", max_buffered_bytes=8000, **options))) == [
        *range(1, 8)
    ]
    load = client.iter_id_ranges("article", max_buffered_bytes=4000, **options)
    blocks: list[RangeBlock] = []
    with pytest.raises(WeclappResponseTooLargeError) as caught:
        blocks.extend(iter(load))
    assert caught.value.limit == 2000
    assert ids(blocks) == [1, 2, 3]


# ------------------------------------------------------------------ time, connections, timestamps
@contextmanager
def slow_server(send: Callable[[socket.socket], None]) -> Iterator[str]:
    """Accepts requests and hands each connection to ``send``."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve(connection: socket.socket) -> None:
        with connection:
            try:
                connection.recv(65536)
                send(connection)
            except OSError:
                pass

    def accept() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(connection,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/webapp/api/v2/"
    finally:
        listener.close()


def _trickle(connection: socket.socket) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\n")
    for number in range(40):
        connection.sendall(f"X-{number}: 1\r\n".encode())
        time.sleep(0.1)


def _stall(connection: socket.socket) -> None:
    """Late headers, then a body that stops: the read timeout starts again."""
    time.sleep(0.8)
    connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n{"res')
    time.sleep(3)


@pytest.mark.parametrize("send", [_trickle, _stall])
def test_trickling_headers_and_late_stalls_do_not_outlast_the_time_limit(
    send: Callable[[socket.socket], None],
) -> None:
    with slow_server(send) as url:
        client = Weclapp(url, "token")
        budget = RequestBudget(max_seconds=1)
        begin = time.monotonic()
        with pytest.raises(WeclappBudgetExceededError) as caught:
            list(client.iter_id_ranges("article", budget=budget))
        assert time.monotonic() - begin < 1.5
        assert caught.value.limit == "seconds"


@pytest.mark.parametrize("trickling", [False, True])
def test_connections_left_behind_end_soon_after_the_time_limit(trickling: bool) -> None:
    """A silent server runs into the cut read timeout, a trickling body into the end signal."""
    done = threading.Event()

    def send(connection: socket.socket) -> None:
        if trickling:
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n")
        connection.settimeout(0.05)
        for _ in range(100):
            if trickling:
                connection.sendall(b" ")
            try:
                if connection.recv(1) == b"":
                    break
            except TimeoutError:
                continue
        else:
            return
        done.set()

    with slow_server(send) as url:
        client = Weclapp(url, "token", timeout=30)
        with pytest.raises(WeclappBudgetExceededError):
            list(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3)))
        assert done.wait(2)


def test_errors_pass_through_the_time_limit_unchanged() -> None:
    client = Weclapp("http://127.0.0.1:9/webapp/api/v2/", "token", max_retries=0)
    with pytest.raises(WeclappError, match="ConnectionError"):
        list(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=5)))


def test_closing_ends_running_downloads() -> None:
    """Without the end signal the load would wait for a body that never ends."""
    table = Table(list(range(1, 401)))
    endless = threading.Event()
    stop = time.monotonic() + 8

    class Endless:
        def read1(self, amt: int, decode_content: bool) -> bytes:
            endless.set()
            time.sleep(0.01)
            return b" " if time.monotonic() < stop else b""

        def close(self) -> None: ...

        def release_conn(self) -> None: ...

    client = table.client()
    inner = client.session.request

    def answer(method: str, url: str, **kwargs: Any) -> requests.Response:
        query = kwargs["params"]
        if query.get("pageSize") == 10 and int(query["id-gt"]) >= 100:
            response = requests.Response()
            response.status_code, response.raw = 200, Endless()
            return response
        return inner(method, url, **kwargs)

    client.session.request = answer  # type: ignore[method-assign, assignment]
    load = client.iter_id_ranges("article", page_size=10, block_rows=20, parallel=4)
    next(load)
    while not endless.is_set():
        next(load)
    begin = time.monotonic()
    load.close()
    assert time.monotonic() - begin < 2


@pytest.mark.parametrize("budget", [None, 60.0])
def test_closing_early_leaves_no_connection_open(budget: float | None) -> None:
    rows = [{**row, "text": "x" * 2000} for row in make_rows(2000)]
    opened: list[socket.socket] = []

    fake = FakeWeclappServer(FakeTenant({"article": rows}), processing_delay=0.002)
    with fake as server, pytest.MonkeyPatch.context() as patch:
        real = target.create_connection

        def note(*args: Any, **kwargs: Any) -> socket.socket:
            opened.append(real(*args, **kwargs))
            return opened[-1]

        patch.setattr(target, "create_connection", note)
        gc.collect()
        gc.disable()
        try:
            client = Weclapp(server.base_url, "token")
            load = client.iter_id_ranges(
                "article",
                page_size=100,
                block_rows=200,
                parallel=4,
                budget=None if budget is None else RequestBudget(max_seconds=budget),
            )
            next(load)
            next(load)
            load.close()
            del load
            client.close()
            del client
            deadline = time.monotonic() + 2
            while any(s.fileno() != -1 for s in opened) and time.monotonic() < deadline:
                time.sleep(0.02)
            still = [s for s in opened if s.fileno() != -1]
        finally:
            gc.enable()
    assert opened
    assert still == []


@pytest.mark.parametrize("stamp", [None, "5", True])
def test_rows_without_a_timestamp_are_refused_with_a_window(stamp: Any) -> None:
    good = {"id": "1", "lastModifiedDate": 5}
    bad = {"id": "2"} if stamp is None else {"id": "2", "lastModifiedDate": stamp}

    def answer(method: str, path: str, *_: Any) -> Outcome:
        return Reply(200, {"result": 2 if path.endswith("count") else [good, bad]})

    client = client_for(FakeTenant(), answer)
    with pytest.raises(WeclappRangeError, match="timestamp"):
        list(client.iter_id_ranges("article", window=(None, END)))
