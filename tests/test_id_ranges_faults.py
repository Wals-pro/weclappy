"""iter_id_ranges: refused requests, large records and requests left behind."""

from __future__ import annotations

import random
import socket
import threading
import time
from itertools import pairwise
from typing import Any

import pytest
import requests

from fakeserver import CLOSE, FakeTenant, Outcome, Reply, make_rows
from test_id_ranges_guarantees import Table, client_for, ids, slow_server
from weclappy import (
    RangeBlock,
    RangeCheckpoint,
    RequestBudget,
    RetryPolicy,
    Weclapp,
    WeclappAPIError,
    WeclappBudgetExceededError,
    WeclappError,
    WeclappRangeError,
    WeclappRateLimitError,
    WeclappResponseTooLargeError,
)

QUICK = RetryPolicy(backoff_factor=0.0, rate_limit_backoff=0.0, jitter=False)


def is_page(path: str, query: dict[str, str]) -> bool:
    return not path.endswith("/count") and query.get("pageSize") != "1"


def is_bound(query: dict[str, str]) -> bool:
    return query.get("pageSize") == "1" and query.get("properties") == "id"


def read(load: Any) -> tuple[list[RangeBlock], WeclappError | None]:
    """The blocks and the public error of a load; anything else fails the test."""
    blocks: list[RangeBlock] = []
    caught: WeclappError | None = None
    try:
        for block in load:
            blocks.append(block)
    except WeclappError as error:
        caught = error
    if caught is not None:
        assert type(caught).__module__ == "weclappy.errors"
    return blocks, caught


# ------------------------------------------------------------------ the original error
@pytest.mark.parametrize("round_", range(3))
def test_a_429_reaches_the_caller_while_the_first_range_is_cut_again(round_: int) -> None:
    rows = [{"id": str(key), "text": "x" * (10 if key <= 10 else 400)} for key in range(1, 501)]
    refused = threading.Event()
    lock = threading.Lock()

    def refuse(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if not is_page(path, query):
            return None
        low = int(query["id-gt"])
        with lock:
            if low >= 50 and not refused.is_set():
                refused.set()
                return Reply(429, {"title": "x"}, headers={"Retry-After": "7"})
        if low == 10:
            assert refused.wait(5)
            time.sleep(0.05)  # until the refusal has ended the load
        return None

    blocks, error = read(
        client_for(FakeTenant({"article": rows}), refuse).iter_id_ranges(
            "article",
            page_size=10,
            block_rows=50,
            parallel=4,
            max_buffered_bytes=20_000,
            on_rate_limit="raise",
        )
    )
    assert blocks == []
    assert isinstance(error, WeclappRateLimitError)
    assert error.wait_seconds == 7


@pytest.mark.parametrize("parallel", [1, 2, 4])
@pytest.mark.parametrize("cause", ["seconds", "requests", "size", "status", "closed"])
def test_every_other_cause_reaches_the_caller_too(cause: str, parallel: int) -> None:
    """The same shape of data; the first range is cut again while the cause strikes."""
    rows = [{"id": str(key), "text": "x" * (10 if key <= 10 else 400)} for key in range(1, 501)]
    rows[59]["text"] = "x" * (9_000 if cause == "size" else 400)

    def strike(method: str, path: str, query: dict[str, str], body: Any) -> Any:
        if is_page(path, query):
            low = int(query["id-gt"])
            if low == 10 and cause == "seconds":
                time.sleep(0.5)
            if low >= 50 and cause in ("status", "closed"):
                return CLOSE if cause == "closed" else Reply(503, {"title": "x"})
        return None

    for most in range(4, 30, 3) if cause == "requests" else (999,):
        client = client_for(FakeTenant({"article": rows}), strike)
        client.retry_policy = RetryPolicy(max_retries=0)
        _, error = read(
            client.iter_id_ranges(
                "article",
                page_size=10,
                block_rows=50,
                parallel=parallel,
                max_buffered_bytes=20_000,
                max_response_bytes=8_000,
                budget=RequestBudget(
                    max_requests=most, max_seconds=0.3 if cause == "seconds" else None
                ),
                on_rate_limit="raise",
            )
        )
        if cause in ("seconds", "requests"):
            assert isinstance(error, WeclappBudgetExceededError)
            assert error.limit == cause
        elif cause == "size":
            assert isinstance(error, WeclappResponseTooLargeError)
        else:
            assert isinstance(error, WeclappAPIError)
            assert error.status_code == (503 if cause == "status" else None)


@pytest.mark.parametrize("seed", range(12))
def test_any_mix_of_faults_ends_with_a_public_error_that_names_the_cause(seed: int) -> None:
    """100 loads per seed; about 90 of them end with an error."""
    rng = random.Random(seed)
    failed = 0
    for case in range(100):
        # Mostly small records first: the first range is then cut again while others run.
        light = rng.choice((0, 10, 10, 20))
        rows = [
            {**r, "text": "x" * (10 if key < light else rng.choice((300, 400, 900)))}
            for key, r in enumerate(make_rows(120))
        ]
        kinds = rng.sample(["429", "503", "400", "closed", "budget", "size"], rng.randint(1, 3))
        stop = rng.random() < 0.7
        at = {rng.randint(2, 25): kind for kind in kinds}
        lock, number, sent = threading.Lock(), [0], set[str]()
        lasting = rng.random() < 0.5

        def fault(
            method: str,
            path: str,
            query: dict[str, str],
            body: Any,
            *,
            at: Any = at,
            lock: Any = lock,
            number: Any = number,
            sent: Any = sent,
            lasting: bool = lasting,
        ) -> Any:
            with lock:
                number[0] += 1
                due = [k for n, k in at.items() if n == number[0] or (lasting and n < number[0])]
                kind = next((k for k in due if k in ("429", "503", "400", "closed")), None)
                if kind is not None:
                    sent.add(kind)
            if kind == "closed":
                return CLOSE
            headers = {"Retry-After": "3"} if kind == "429" else {}
            return Reply(int(kind), {"title": "x"}, headers=headers) if kind else None

        client = client_for(FakeTenant({"article": rows}), fault)
        client.retry_policy = RetryPolicy(
            max_retries=1, backoff_factor=0.0, rate_limit_retries=0, jitter=False
        )
        blocks, error = read(
            client.iter_id_ranges(
                "article",
                page_size=10,
                block_rows=rng.choice((10, 30, 60)),
                parallel=rng.choice((1, 4, 8)),
                max_buffered_bytes=rng.choice((5_000, 20_000, 10**6)),
                max_response_bytes=700 if "size" in kinds else 10**6,
                budget=RequestBudget(max_requests=rng.randint(4, 30) if "budget" in kinds else 999),
                on_rate_limit="raise" if stop else "retry",
            )
        )
        found = ids(blocks)
        failed += error is not None
        assert found == list(range(1, len(found) + 1)), case
        if error is None:
            assert blocks[-1].complete
            assert len(found) == 120
        elif isinstance(error, WeclappRateLimitError):
            assert "429" in sent
            assert error.wait_seconds is not None
            assert error.wait_seconds >= 3
        elif isinstance(error, WeclappBudgetExceededError):
            assert "budget" in kinds
        elif isinstance(error, WeclappResponseTooLargeError):
            assert "size" in kinds or max(len(r["text"]) for r in rows) == 900
        else:
            assert isinstance(error, WeclappAPIError), (case, error)
            assert sent & {"503", "400", "closed"}
    assert failed > 60


# ------------------------------------------------------------------ large records
@pytest.mark.parametrize("parallel", [4, 8])
@pytest.mark.parametrize("uneven", [False, True])
@pytest.mark.parametrize("kib", [1, 2, 4])
def test_large_records_do_not_multiply_the_requests(kib: int, uneven: bool, parallel: int) -> None:
    """A tenth of the default sizes with 10,000 rows: as many requests as with 100,000."""
    rng = random.Random(kib)
    table = Table(list(range(1, 10_001)))
    texts = ["x" * int(kib * 1000 * (rng.uniform(0.3, 1.7) if uneven else 1)) for _ in range(500)]

    def heavy(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        reply = table(method, path, query, body)
        if is_page(path, query):
            rows = [{**r, "text": texts[int(r["id"]) % 500]} for r in reply.body["result"]]
            return Reply(200, {"result": rows})
        return reply

    blocks = client_for(FakeTenant(), heavy).iter_id_ranges(
        "article",
        parallel=parallel,
        page_size=100,
        block_rows=1000,
        max_buffered_bytes=64 * 1024 * 1024 // 10,
    )
    assert sum(len(block.rows) for block in blocks) == 10_000
    assert table.requests <= 136


# ------------------------------------------------------------------ refused page numbers
@pytest.mark.parametrize("parallel", [1, 4])
@pytest.mark.parametrize("deepest", [10, 25, 60])
@pytest.mark.parametrize("answer", ["empty", 400, 500])
def test_a_limit_on_page_numbers_leads_to_smaller_blocks(
    answer: Any, deepest: int, parallel: int
) -> None:
    table = Table(list(range(1, 501)))

    def limited(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        reply = table(method, path, query, body)
        if is_bound(query) and int(query["page"]) > deepest:
            return Reply(200, {"result": []}) if answer == "empty" else Reply(answer, {})
        return reply

    client = client_for(FakeTenant(), limited)
    client.retry_policy = QUICK
    blocks = list(client.iter_id_ranges("article", page_size=10, block_rows=100, parallel=parallel))
    assert ids(blocks) == table.keys
    assert blocks[-1].complete
    assert max(len(block.rows) for block in blocks[:-1]) <= deepest


@pytest.mark.parametrize("answer", ["empty", 400, 500])
def test_a_refusal_of_every_page_number_names_the_parameter_that_helps(answer: Any) -> None:
    table = Table(list(range(1, 501)))

    def limited(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        reply = table(method, path, query, body)
        if is_bound(query) and int(query["page"]) > 5:
            return Reply(200, {"result": []}) if answer == "empty" else Reply(answer, {})
        return reply

    client = client_for(FakeTenant(), limited)
    client.retry_policy = QUICK
    blocks, error = read(client.iter_id_ranges("article", page_size=10, block_rows=100))
    assert blocks == []
    assert type(error) is (WeclappRangeError if answer == "empty" else WeclappAPIError)
    assert "block_rows" in "\n".join([str(error), *getattr(error, "__notes__", [])])
    assert table.requests < 30
    assert ids(list(client.iter_id_ranges("article", page_size=10, block_rows=5))) == table.keys


def test_a_server_error_for_a_high_page_number_is_not_provoked_again() -> None:
    """Such requests are expensive for the server: go down to one page at once."""
    table = Table(list(range(1, 501)))
    refused: list[int] = []

    def limited(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        if is_bound(query) and int(query["page"]) > 10:
            refused.append(int(query["page"]))
            return Reply(500, {})
        return table(method, path, query, body)

    client = client_for(FakeTenant(), limited)
    client.retry_policy = RetryPolicy(max_retries=2, backoff_factor=0.0, jitter=False)
    load = client.iter_id_ranges("article", page_size=10, block_rows=100, parallel=1)
    assert ids(list(load)) == table.keys
    assert refused == [100] * 3


def test_a_later_range_that_lost_its_rows_does_not_ask_again_and_again() -> None:
    tenant = FakeTenant({"article": make_rows(300)})
    asked = threading.Event()
    empty: list[int] = []

    def vanish(method: str, path: str, query: dict[str, str], body: Any) -> None:
        low = int(query.get("id-gt", 0))
        if is_bound(query) and low >= 50:
            del tenant.tables["article"][60:]
            empty.append(low)
            asked.set()
        elif is_page(path, query) and low == 0:
            asked.wait(5)
            time.sleep(0.2)  # time for the caller to ask again

    load = client_for(tenant, vanish).iter_id_ranges(
        "article", page_size=10, block_rows=50, parallel=2
    )
    assert ids(list(load)) == list(range(1, 61))
    assert len(empty) <= 2


def test_rows_that_vanish_before_the_bound_is_asked_for_are_counted_again() -> None:
    tenant = FakeTenant({"article": make_rows(100)})

    def vanish(method: str, path: str, query: dict[str, str], body: Any) -> None:
        if is_bound(query):
            del tenant.tables["article"][20:]

    blocks = list(client_for(tenant, vanish).iter_id_ranges("article", page_size=10, block_rows=50))
    assert ids(blocks) == list(range(1, 21))
    assert blocks[-1].complete


# ------------------------------------------------------------------ requests left behind
def left() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("weclappy-")]


@pytest.mark.parametrize("answer", [b"", b"HTTP/1.1 200 OK\r\nX-Slow: "])
@pytest.mark.parametrize("proxied", [False, True])
def test_timed_out_loads_leave_neither_threads_nor_connections(
    answer: bytes, proxied: bool
) -> None:
    gone = threading.Semaphore(0)
    release = time.monotonic() + 8

    def trickle(connection: socket.socket) -> None:
        connection.sendall(answer)
        connection.settimeout(0.05)
        while time.monotonic() < release:
            try:
                if connection.recv(1) == b"":
                    break
            except TimeoutError:
                if answer:
                    connection.sendall(b"x")
            except OSError:
                break
        if time.monotonic() < release:
            gone.release()

    with slow_server(trickle) as url:
        client = Weclapp(
            "http://acme.invalid/webapp/api/v2/" if proxied else url, "token", timeout=30
        )
        if proxied:
            client.session.proxies = {"http": url}
        for _ in range(4):
            begin = time.monotonic()
            budget = RequestBudget(max_seconds=0.3)
            with pytest.raises(WeclappBudgetExceededError):
                list(client.iter_id_ranges("article", budget=budget))
            assert time.monotonic() - begin < 1
            assert gone.acquire(timeout=2)
        client.close()
        deadline = time.monotonic() + 1
        while left() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert left() == []


def test_a_silent_server_holds_threads_of_a_foreign_session_only_until_the_limit() -> None:
    """Such a session has ordinary connections; the shortened read timeout ends them."""
    release = threading.Event()

    def silent(connection: socket.socket) -> None:
        release.wait(5)

    with slow_server(silent) as url, requests.Session() as session:
        client = Weclapp(url, "token", timeout=30, session=session)
        with pytest.raises(WeclappBudgetExceededError):
            list(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3)))
        deadline = time.monotonic() + 1
        while left() and time.monotonic() < deadline:
            time.sleep(0.01)
        found = left()
        release.set()
    assert found == []


# ------------------------------------------------------------------ protections of the plan
def test_retries_of_a_later_range_do_not_use_up_the_requests_of_the_first() -> None:
    """The later range fails over and over while the first one still needs its reserve."""
    table = Table(list(range(1, 1001)))
    tries, lock, spent = [0], threading.Lock(), threading.Event()

    def fail(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        if is_page(path, query):
            low = int(query["id-gt"])
            if low >= 50:
                with lock:
                    tries[0] += 1
                    if tries[0] >= 25:
                        spent.set()
                return Reply(503, {})
            if low == 20:
                spent.wait(0.5)
        return table(method, path, query, body)

    client = client_for(FakeTenant(), fail)
    client.retry_policy = RetryPolicy(max_retries=50, backoff_factor=0.0, jitter=False)
    blocks, error = read(
        client.iter_id_ranges(
            "article",
            page_size=10,
            block_rows=50,
            parallel=2,
            budget=RequestBudget(max_requests=20),
        )
    )
    assert tries[0] > 0
    assert ids(blocks) == list(range(1, 51))
    assert isinstance(error, WeclappBudgetExceededError)


def test_an_unconfirmed_later_range_does_not_hold_back_the_blocks_before_it() -> None:
    table = Table(list(range(1, 101)))
    wrong = threading.Event()

    def lie(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        reply = table(method, path, query, body)
        if path.endswith("/count") and query["id-gt"] == "20":
            wrong.set()
            return Reply(200, {"result": 7})
        if is_page(path, query) and query["id-gt"] == "10":
            assert wrong.wait(5)
            time.sleep(0.05)  # the later range has finished by now
        return reply

    blocks, error = read(
        client_for(FakeTenant(), lie).iter_id_ranges(
            "article", page_size=10, block_rows=20, parallel=2, range_attempts=1
        )
    )
    assert ids(blocks) == list(range(1, 21))
    assert isinstance(error, WeclappRangeError)


def test_blocks_keep_their_size_when_a_range_fills_up_during_the_load() -> None:
    rows = [{"id": str(key * 100)} for key in range(1, 41)]
    tenant = FakeTenant({"article": rows})
    counts = [0]

    def fill(method: str, path: str, query: dict[str, str], body: Any) -> None:
        if path.endswith("/count"):
            counts[0] += 1
            if counts[0] == 2:  # the count after reading the first range
                table = tenant.tables["article"]
                table[:0] = [{"id": str(key)} for key in range(1, 100)]

    blocks = list(
        client_for(tenant, fill).iter_id_ranges("article", page_size=5, block_rows=20, parallel=1)
    )
    assert len(ids(blocks)) == 139
    assert max(len(block.rows) for block in blocks) <= 20
    assert all(a < b for a, b in pairwise(ids(blocks)))


@pytest.mark.parametrize("key", [0, 9999])
def test_a_bound_outside_its_range_is_refused(key: int) -> None:
    table = Table(list(range(1, 101)))
    asked = [0]

    def wrong(method: str, path: str, query: dict[str, str], body: Any) -> Reply:
        if is_bound(query):
            asked[0] += 1
            # Closed ranges are cut only after a change; the open one has no upper bound.
            if key == 0 or "id-le" in query:
                return Reply(200, {"result": [{"id": str(key)}]})
        reply = table(method, path, query, body)
        if is_page(path, query) and key:
            rows = [{**row, "text": "x" * 300} for row in reply.body["result"]]
            return Reply(200, {"result": rows})
        return reply

    load = client_for(FakeTenant(), wrong).iter_id_ranges(
        "article",
        page_size=5,
        block_rows=50,
        parallel=1,
        max_buffered_bytes=12_000,
        budget=RequestBudget(max_requests=200),
    )
    with pytest.raises(WeclappRangeError, match="outside the range"):
        list(load)
    assert asked[0] > 0


# ------------------------------------------------------------------ budget with halved pages
@pytest.mark.parametrize("count", [1, 2, 3, 9, 40])
@pytest.mark.parametrize(("page_size", "halvings"), [(8, 3), (10, 3), (32, 5)])
def test_small_budgets_get_on_when_only_one_record_fits(
    page_size: int, halvings: int, count: int
) -> None:
    """The documented minimum: six requests and one for each halving, down to one record."""
    rows = [{**row, "text": "x" * 500} for row in make_rows(count)]
    checkpoint: RangeCheckpoint | None = None
    found: list[int] = []
    while checkpoint is None or not checkpoint.complete:
        blocks, error = read(
            client_for(FakeTenant({"article": rows})).iter_id_ranges(
                "article",
                page_size=page_size,
                block_rows=100,
                resume=checkpoint,
                max_response_bytes=700,
                budget=RequestBudget(max_requests=6 + halvings),
            )
        )
        assert blocks, error
        found += ids(blocks)
        checkpoint = blocks[-1].checkpoint
    assert found == list(range(1, count + 1))
