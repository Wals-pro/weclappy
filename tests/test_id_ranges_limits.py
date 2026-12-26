"""iter_id_ranges: budget, rate limits, response limits, sessions and value-free errors."""

from __future__ import annotations

import gzip
import json
import logging
import threading
import time
import traceback
from typing import Any

import pytest
import requests

from fakeserver import (
    CLOSE,
    HANG,
    FakeSession,
    FakeTenant,
    FakeWeclappServer,
    Outcome,
    Reply,
    make_rows,
    problem,
)
from weclappy import (
    ConcurrencyController,
    ConcurrencySettings,
    RangeBlock,
    RequestBudget,
    RetryPolicy,
    Weclapp,
    WeclappAPIError,
    WeclappAuthenticationError,
    WeclappBudgetExceededError,
    WeclappError,
    WeclappRangeError,
    WeclappRateLimitError,
    WeclappResponseTooLargeError,
    WeclappTransportError,
)

URL = "https://acme.weclapp.com/webapp/api/v2/"
SECRET = "Confidential-Value-4711"
TOKEN = "token-0815"
FAST = RetryPolicy(backoff_factor=0.001, rate_limit_backoff=0.001, jitter=False)
PATIENT = RetryPolicy(
    max_retries=99, rate_limit_retries=99, backoff_factor=0, rate_limit_backoff=0, jitter=False
)
SMALL: dict[str, Any] = {"page_size": 10, "block_rows": 30}


def controller(most: int = 8, cooldown: float = 0.0) -> ConcurrencyController:
    return ConcurrencyController(
        ConcurrencySettings(
            max_concurrency=most, initial_concurrency=most, min_rate_limit_cooldown=cooldown
        )
    )


def client_for(tenant: FakeTenant, interceptor: Any = None, **options: Any) -> Weclapp:
    options = {"retry_policy": FAST, "concurrency": controller()} | options
    client = Weclapp(URL, TOKEN, **options)
    client.session.request = FakeSession(tenant, interceptor)  # type: ignore[method-assign]
    return client


def read_until_error(load: Any) -> tuple[list[RangeBlock], WeclappError]:
    blocks: list[RangeBlock] = []
    try:
        for block in load:
            blocks.append(block)
    except WeclappError as exc:
        return blocks, exc
    pytest.fail("the load ended without an error")


def ids(blocks: list[RangeBlock]) -> list[str]:
    return [row["id"] for block in blocks for row in block.rows]


# ------------------------------------------------------------------ request budget
def test_budget_is_exact_when_many_threads_take_at_once() -> None:
    budget = RequestBudget(max_requests=500)
    barrier = threading.Barrier(16)
    taken: list[int] = []

    def work() -> None:
        barrier.wait()
        mine = 0
        try:
            while True:
                budget.take()
                mine += 1
        except WeclappBudgetExceededError:
            taken.append(mine)

    threads = [threading.Thread(target=work) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(taken) == budget.used == 500
    assert budget.remaining == 0


@pytest.mark.parametrize("most", range(1, 60, 7))
def test_retries_and_counts_are_charged_to_the_budget(most: int) -> None:
    tenant = FakeTenant({"article": make_rows(400)})
    lock, turn = threading.Lock(), [0]

    def flaky(*_: Any) -> Outcome | None:
        with lock:
            turn[0] += 1
            return {0: Reply(503), 1: CLOSE, 2: Reply(429)}.get(turn[0] % 9)

    budget = RequestBudget(max_requests=most)
    client = client_for(tenant, flaky, retry_policy=PATIENT)
    blocks, error = read_until_error(
        client.iter_id_ranges("article", budget=budget, parallel=6, **SMALL)
    )
    assert isinstance(error, WeclappBudgetExceededError)
    assert error.limit == "requests"
    assert not isinstance(error, WeclappAPIError)
    assert len(tenant.hits) == budget.used <= most
    assert not any(block.complete for block in blocks)
    assert ids(blocks) == [str(key) for key in range(1, len(ids(blocks)) + 1)]


def test_one_budget_covers_several_loads_and_own_requests() -> None:
    client = client_for(FakeTenant({"article": make_rows(5), "unit": make_rows(5)}))
    budget = RequestBudget(max_requests=9)
    budget.take()
    list(client.iter_id_ranges("article", budget=budget))
    list(client.iter_id_ranges("unit", budget=budget))
    assert budget.remaining == 0
    with pytest.raises(WeclappBudgetExceededError):
        list(client.iter_id_ranges("unit", budget=budget))


def test_time_limit_stops_new_requests_and_keeps_confirmed_blocks() -> None:
    tenant = FakeTenant({"article": make_rows(3000)})
    client = client_for(tenant, lambda *_: time.sleep(0.01))
    budget = RequestBudget(max_seconds=0.4)
    begin = time.monotonic()
    blocks, error = read_until_error(client.iter_id_ranges("article", budget=budget, **SMALL))
    assert time.monotonic() - begin < 1.5
    assert isinstance(error, WeclappBudgetExceededError)
    assert error.limit == "seconds"
    assert blocks
    assert budget.seconds_left == 0


def test_time_limit_does_not_sit_out_a_longer_retry_delay() -> None:
    tenant = FakeTenant({"article": make_rows(5)})
    tenant.script("GET", "article/count", Reply(429, headers={"Retry-After": "30"}))
    begin = time.monotonic()
    _, error = read_until_error(
        client_for(tenant).iter_id_ranges("article", budget=RequestBudget(max_seconds=5))
    )
    assert isinstance(error, WeclappBudgetExceededError)
    assert time.monotonic() - begin < 1


def test_time_limit_ends_hanging_and_trickling_responses() -> None:
    with FakeWeclappServer(FakeTenant({"article": make_rows(5)})) as server:
        server.tenant.script("GET", "article/count", HANG)
        client = Weclapp(server.base_url, TOKEN, retry_policy=FAST)
        begin = time.monotonic()
        _, error = read_until_error(
            client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.3))
        )
        assert isinstance(error, WeclappBudgetExceededError)
        assert time.monotonic() - begin < 2


class TrickleRaw:
    """A body that sends one byte at a time and never ends."""

    def read1(self, amt: int, decode_content: bool) -> bytes:
        time.sleep(0.01)
        return b" "

    def close(self) -> None: ...

    def release_conn(self) -> None: ...


def test_time_limit_applies_within_a_body() -> None:
    client = client_for(FakeTenant())

    def trickle(*_: Any, **__: Any) -> requests.Response:
        response = requests.Response()
        response.status_code, response.raw = 200, TrickleRaw()
        return response

    client.session.request = trickle  # type: ignore[method-assign, assignment]
    begin = time.monotonic()
    _, error = read_until_error(
        client.iter_id_ranges("article", budget=RequestBudget(max_seconds=0.2))
    )
    assert isinstance(error, WeclappBudgetExceededError)
    assert time.monotonic() - begin < 1


def test_timeouts_are_shortened_to_the_time_left() -> None:
    client = client_for(FakeTenant({"article": make_rows(5)}))
    seen: list[Any] = []
    inner = client.session.request

    def spy(method: str, url: str, **kwargs: Any) -> requests.Response:
        seen.append((kwargs["timeout"], kwargs["headers"], kwargs["stream"]))
        return inner(method, url, **kwargs)

    client.session.request = spy  # type: ignore[method-assign, assignment]
    list(client.iter_id_ranges("article", budget=RequestBudget(max_seconds=10), timeout=(5, 60)))
    for (connect, read), headers, stream in seen:
        assert connect == 5
        assert read <= 10
        assert int(headers["X-Weclapp-Request-Timeout-Ms"]) <= 9000
        assert stream is True


@pytest.mark.parametrize(
    "options",
    [
        {"max_requests": 0},
        {"max_requests": True},
        {"max_seconds": 0},
        {"max_seconds": float("nan")},
    ],
)
def test_budget_arguments_are_checked(options: Any) -> None:
    with pytest.raises(ValueError, match="max_"):
        RequestBudget(**options)


# ------------------------------------------------------------------ rate limits
def test_one_429_pauses_every_thread() -> None:
    tenant = FakeTenant({"article": make_rows(600)})
    lock = threading.Lock()
    times: list[float] = []
    limited: list[float] = []

    def limit(*_: Any) -> Outcome | None:
        time.sleep(0.002)
        with lock:
            times.append(time.monotonic())
            if len(times) == 25:
                limited.append(time.monotonic())
                return Reply(429)
        return None

    client = client_for(tenant, limit, concurrency=controller(cooldown=0.4))
    blocks = list(client.iter_id_ranges("article", parallel=6, **SMALL))
    assert len(ids(blocks)) == 600
    # Requests already on their way may still arrive; then nothing until the pause is over.
    pause = [t - limited[0] for t in times if 0.05 < t - limited[0] < 0.38]
    assert pause == []


def test_caller_can_ask_for_an_end_with_waiting_time_instead_of_retries() -> None:
    tenant = FakeTenant({"article": make_rows(900)})
    lock, turn, refused = threading.Lock(), [0], threading.Event()
    late: list[str] = []

    def limit(method: str, path: str, query: dict[str, str], _: Any) -> Outcome | None:
        if refused.is_set():
            late.append(path)
        with lock:
            turn[0] += 1
            number = turn[0]
        if number == 40:
            # The refusal is processed while the other threads still wait for their answers.
            threading.Timer(0.1, refused.set).start()
            return Reply(429, headers={"Retry-After": "90"})
        if number > 34 and query.get("pageSize", "1") != "1":
            refused.wait(5)
        return None

    client = client_for(tenant, limit)
    begin = time.monotonic()
    blocks, error = read_until_error(
        client.iter_id_ranges("article", parallel=6, on_rate_limit="raise", **SMALL)
    )
    assert time.monotonic() - begin < 2
    assert isinstance(error, WeclappRateLimitError)
    assert error.wait_seconds == 90
    assert late == []
    assert blocks
    assert not any(block.complete for block in blocks)
    assert client.stats.retries == 0


def test_waiting_time_without_a_header_comes_from_the_policy() -> None:
    tenant = FakeTenant({"article": make_rows(5)})
    tenant.script("GET", "article/count", Reply(429))
    client = client_for(tenant, retry_policy=RetryPolicy(rate_limit_backoff=7, jitter=False))
    _, error = read_until_error(client.iter_id_ranges("article", on_rate_limit="raise"))
    assert isinstance(error, WeclappRateLimitError)
    assert error.wait_seconds == 7


def test_transient_failures_are_retried_like_any_read() -> None:
    tenant = FakeTenant({"article": make_rows(5)})
    tenant.script("GET", "article/count", Reply(503), CLOSE, Reply(429))
    [block] = client_for(tenant).iter_id_ranges("article")
    assert len(block.rows) == 5


def test_failure_in_a_later_range_does_not_cost_the_earlier_ones() -> None:
    tenant = FakeTenant({"article": make_rows(300)})

    def fail(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if path == "article" and query["sort"] == "id" and int(query["id-gt"]) >= 100:
            return Reply(500)
        if int(query["id-gt"]) < 100:
            time.sleep(0.01)
        return None

    client = client_for(tenant, fail, retry_policy=RetryPolicy(max_retries=0))
    blocks, error = read_until_error(client.iter_id_ranges("article", **SMALL))
    assert isinstance(error, WeclappAPIError)
    assert error.status_code == 500
    assert blocks[-1].checkpoint.after > 70


# ------------------------------------------------------------------ response limit
def test_too_large_pages_are_read_in_smaller_ones() -> None:
    rows = [{**row, "text": "x" * 500} for row in make_rows(120)]
    with FakeWeclappServer(FakeTenant({"article": rows})) as server:
        client = Weclapp(server.base_url, TOKEN)
        blocks = list(client.iter_id_ranges("article", max_response_bytes=6000, **SMALL))
        assert ids(blocks) == [row["id"] for row in rows]
        assert blocks[-1].complete
        assert client.stats.requests == len(server.hits)


def test_single_record_above_the_limit_is_an_error() -> None:
    tenant = FakeTenant({"article": [{"id": "1", "text": SECRET * 100}]})
    client = client_for(tenant)
    blocks, error = read_until_error(client.iter_id_ranges("article", max_response_bytes=500))
    assert blocks == []
    assert isinstance(error, WeclappResponseTooLargeError)
    assert error.limit == 500


class CountingRaw:
    """An endless body that records how much of it was read."""

    def __init__(self) -> None:
        self.read = 0

    def read1(self, amt: int, decode_content: bool) -> bytes:
        self.read += amt
        return b"x" * amt

    def close(self) -> None: ...

    def release_conn(self) -> None: ...


@pytest.mark.parametrize("status", [200, 500])
def test_reading_stops_at_the_limit(status: int) -> None:
    raw = CountingRaw()

    def endless(*_: Any, **__: Any) -> requests.Response:
        response = requests.Response()
        response.status_code, response.raw = status, raw
        return response

    client = client_for(FakeTenant(), retry_policy=RetryPolicy(max_retries=0))
    client.session.request = endless  # type: ignore[method-assign, assignment]
    _, error = read_until_error(client.iter_id_ranges("article", max_response_bytes=100_000))
    assert isinstance(error, WeclappAPIError)
    assert raw.read <= 200_000


def test_compressed_bodies_are_measured_after_decoding() -> None:
    small = gzip.compress(json.dumps({"result": [], "pad": "x" * 500_000}).encode())
    assert len(small) < 10_000
    with FakeWeclappServer() as server:
        reply = Reply(200, small, {"Content-Encoding": "gzip"}, "application/json")
        server.tenant.script("GET", "article", *[reply] * 12)
        client = Weclapp(server.base_url, TOKEN)
        [block] = client.iter_id_ranges("article")
        assert block.complete
        _, error = read_until_error(client.iter_id_ranges("article", max_response_bytes=100_000))
        assert isinstance(error, WeclappResponseTooLargeError)


# ------------------------------------------------------------------ sessions and real sockets
def test_caller_owned_session_is_used_for_every_request() -> None:
    class Own(requests.Session):
        calls = 0

        def request(self, *args: Any, **kwargs: Any) -> requests.Response:
            type(self).calls += 1
            return super().request(*args, **kwargs)

    with FakeWeclappServer(
        FakeTenant({"article": make_rows(400)}), concurrency_limit=3, processing_delay=0.001
    ) as server:
        client = Weclapp(server.base_url, TOKEN, session=Own())
        blocks = list(client.iter_id_ranges("article", parallel=4, **SMALL))
        assert len(ids(blocks)) == 400
        assert Own.calls == len(server.hits)
        assert server.max_in_flight <= 4


def test_hook_that_refuses_a_request_ends_the_load_with_its_own_error() -> None:
    class JobStoppedError(Exception):
        pass

    turn = [0]

    def check_job(_: Any) -> None:
        turn[0] += 1
        if turn[0] > 20:
            raise JobStoppedError

    tenant = FakeTenant({"article": make_rows(400)})
    client = client_for(tenant, before_request=check_job)
    with pytest.raises(JobStoppedError):
        list(client.iter_id_ranges("article", **SMALL))
    assert len(tenant.hits) == 20


# ------------------------------------------------------------------ errors without values
def own_log(caplog: Any) -> str:
    """Without urllib3, whose DEBUG level prints every URL."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name == "weclappy")


def everything_said(error: BaseException, log: str) -> str:
    """All texts a log or an error reporter would pick up."""
    parts, todo = [log], [error]
    while todo:
        exc = todo.pop()
        parts += [str(exc), repr(exc), repr(vars(exc)), "".join(traceback.format_exception(exc))]
        response = getattr(exc, "response", None)
        if response is not None:
            parts += [response.text, response.url, repr(response.headers), repr(response.request)]
        parts += [repr(value) for value in getattr(exc, "__dict__", {}).values()]
        parts.append(str(getattr(exc, "doc", "")))
        todo += [linked for linked in (exc.__cause__, exc.__context__) if linked is not None]
    return "\n".join(parts)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (Reply(500, {"error": SECRET}), WeclappAPIError),
        (problem(400, "validation", detail=SECRET, title=SECRET), WeclappAPIError),
        (problem(400, SECRET), WeclappAPIError),
        (Reply(401, SECRET), WeclappAuthenticationError),
        (Reply(429, {"error": SECRET}), WeclappRateLimitError),
        (Reply(302, headers={"Location": f"https://x/?{SECRET}"}), WeclappAPIError),
        (Reply(200, f"<html>{SECRET}</html>"), WeclappRangeError),
        (Reply(200, {"result": SECRET}), WeclappRangeError),
        (CLOSE, WeclappTransportError),
    ],
)
@pytest.mark.parametrize("path", ["article/count", "article"])
def test_errors_name_neither_credentials_nor_values(
    outcome: Outcome, expected: type[Exception], path: str, caplog: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    with FakeWeclappServer(FakeTenant({"article": make_rows(5)})) as server:
        server.tenant.script("GET", path, *[outcome] * 4)
        client = Weclapp(
            server.base_url, TOKEN, retry_policy=RetryPolicy(max_retries=0, rate_limit_retries=0)
        )
        # A filter value belongs to the data as well; -ge on the id keeps all rows matching.
        load = client.iter_id_ranges("article", {"version-ge": "0", "customerId-ne": SECRET})
        server.tenant._filtered = lambda entity, query: list(  # type: ignore[method-assign]
            server.tenant.tables[entity]
        )
        _, error = read_until_error(load)
    assert isinstance(error, expected)
    said = everything_said(error, own_log(caplog))
    assert SECRET not in said
    assert TOKEN not in said


def test_connection_errors_do_not_reveal_the_url_with_its_filter(caplog: Any) -> None:
    client = Weclapp(
        "http://127.0.0.1:9/webapp/api/v2/", TOKEN, retry_policy=RetryPolicy(max_retries=0)
    )
    _, error = read_until_error(client.iter_id_ranges("article", {"name-eq": SECRET}))
    assert isinstance(error, WeclappTransportError)
    assert error.__context__ is None
    assert SECRET not in everything_said(error, own_log(caplog))


def test_typed_error_keeps_status_problem_type_and_safe_headers() -> None:
    tenant = FakeTenant()
    reply = problem(400, "request_timeout")
    headers = {"X-Correlation-ID": "abc", "Set-Cookie": SECRET}
    tenant.script("GET", "article/count", Reply(400, reply.body, headers))
    client = client_for(tenant, retry_policy=RetryPolicy(problem_retries=0))
    _, error = read_until_error(client.iter_id_ranges("article"))
    assert isinstance(error, WeclappAPIError)
    assert error.is_request_timeout
    assert (error.status_code, error.correlation_id) == (400, "abc")
    assert SECRET not in everything_said(error, "")
