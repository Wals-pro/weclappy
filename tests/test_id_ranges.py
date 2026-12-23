"""iter_id_ranges: completeness, order, resumption and memory, against an in-memory tenant."""

from __future__ import annotations

import random
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest

from fakeserver import FakeSession, FakeTenant, Outcome, Reply
from weclappy import (
    ConcurrencyController,
    ConcurrencySettings,
    RangeBlock,
    RangeCheckpoint,
    RequestBudget,
    Weclapp,
    WeclappBudgetExceededError,
    WeclappRangeError,
)

URL = "https://acme.weclapp.com/webapp/api/v2/"
END = 1_000_000
SMALL: dict[str, Any] = {"page_size": 10, "block_rows": 30, "window": (None, END)}


def sparse_rows(count: int, seed: int = 1) -> list[dict[str, Any]]:
    """Ids with dense clusters and wide gaps, all inside the window."""
    rng = random.Random(seed)
    rows, key = [], rng.randrange(1, 5000)
    for index in range(count):
        key += rng.choice((1, 1, 1, 2, 7, 400 if index % 40 == 0 else 3))
        rows.append(
            {
                "id": str(key),
                "name": f"Record {key}",
                "group": str(index % 2),
                "lastModifiedDate": rng.randrange(1, END + 1),
            }
        )
    return rows


def client_for(
    tenant: FakeTenant, interceptor: Callable[..., Outcome | None] | None = None, most: int = 8
) -> Weclapp:
    controller = ConcurrencyController(
        ConcurrencySettings(max_concurrency=most, initial_concurrency=most)
    )
    client = Weclapp(URL, "secret-token", concurrency=controller)
    client.session.request = FakeSession(tenant, interceptor)  # type: ignore[method-assign]
    return client


def ids(blocks: list[RangeBlock]) -> list[str]:
    return [row["id"] for block in blocks for row in block.rows]


def until_error(load: Any, error: type[Exception]) -> tuple[list[RangeBlock], Exception]:
    """The blocks delivered before ``load`` ends with ``error``."""
    blocks: list[RangeBlock] = []
    while True:
        try:
            blocks.append(next(load))
        except error as exc:
            return blocks, exc


def assert_finished(blocks: list[RangeBlock]) -> None:
    assert [block.complete for block in blocks] == [False] * (len(blocks) - 1) + [True]
    keys = [int(key) for key in ids(blocks)]
    assert keys == sorted(set(keys))
    marks = [block.checkpoint.after for block in blocks]
    assert marks == sorted(marks)


# ------------------------------------------------------------------ plain loads
@pytest.mark.parametrize("parallel", [1, 2, 8])
@pytest.mark.parametrize("count", [0, 1, 9, 10, 30, 31, 700])
def test_every_row_arrives_once_and_in_order(count: int, parallel: int) -> None:
    rows = sparse_rows(count)
    blocks = list(
        client_for(FakeTenant({"article": rows})).iter_id_ranges(
            "article", parallel=parallel, **SMALL
        )
    )
    assert_finished(blocks)
    assert [row for block in blocks for row in block.rows] == rows
    assert max(len(block.rows) for block in blocks) <= 30


def test_ranges_are_read_side_by_side_up_to_the_given_number() -> None:
    state = {"now": 0, "most": 0}
    lock = threading.Lock()

    def slow(*_: Any) -> None:
        with lock:
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
        time.sleep(0.003)
        with lock:
            state["now"] -= 1

    client = client_for(FakeTenant({"article": sparse_rows(600)}), slow)
    list(client.iter_id_ranges("article", parallel=3, **SMALL))
    assert state["most"] == 3


def test_filter_projection_window_and_page_size_reach_every_request() -> None:
    rows = sparse_rows(200)
    tenant = FakeTenant({"article": rows})
    blocks = list(
        client_for(tenant).iter_id_ranges(
            "article",
            {"group-eq": "1", "serializeNulls": "true"},
            properties=["name"],
            window=(1000, 500_000),
            page_size=7,
            block_rows=20,
        )
    )
    expected = [
        {key: row[key] for key in ("id", "name", "lastModifiedDate")}
        for row in rows
        if row["group"] == "1" and 1000 <= row["lastModifiedDate"] <= 500_000
    ]
    assert [row for block in blocks for row in block.rows] == expected
    for hit in tenant.hits:
        assert hit.query["group-eq"] == "1"
        assert hit.query["lastModifiedDate-ge"] == "1000"
        assert hit.query["lastModifiedDate-le"] == "500000"
    pages = [h for h in tenant.hits if h.path == "article" and h.query["sort"] == "id"]
    assert {h.query["pageSize"] for h in pages} == {"7"}
    assert {h.query["properties"] for h in pages} == {"id,name,lastModifiedDate"}
    assert {h.query["serializeNulls"] for h in pages} == {"true"}
    assert all("serializeNulls" not in h.query for h in tenant.hits_for("GET", "article/count"))


def test_small_read_costs_three_requests_and_an_empty_one_a_single_count() -> None:
    tenant = FakeTenant({"article": sparse_rows(5), "unit": []})
    client = client_for(tenant)
    list(client.iter_id_ranges("article"))
    assert len(tenant.hits) == 3
    [block] = client.iter_id_ranges("unit")
    assert (block.rows, block.complete, len(tenant.hits)) == ([], True, 4)


# ------------------------------------------------------------------ changing data
class Churn:
    """Creates, changes and deletes records between any two requests, for a while."""

    def __init__(self, tenant: FakeTenant, seed: int, changes: int = 60) -> None:
        self.tenant, self.rng, self.left = tenant, random.Random(seed), changes
        self.touched: set[str] = set()
        self.lock = threading.Lock()

    def __call__(self, *_: Any) -> None:
        with self.lock, self.tenant._lock:
            table = self.tenant.tables["article"]
            if self.left <= 0 or self.rng.random() < 0.5:
                return
            self.left -= 1
            index = self.rng.randrange(len(table))
            self.touched.add(table[index]["id"])
            match self.rng.randrange(3):
                case 0:
                    del table[index]
                case 1:
                    table[index] = {**table[index], "lastModifiedDate": END + 1}
                case _:
                    key = max(int(row["id"]) for row in table) + 1
                    table.append({"id": str(key), "lastModifiedDate": END + 1})


@pytest.mark.parametrize("seed", range(12))
def test_changes_while_loading_leave_no_gap_and_no_double(seed: int) -> None:
    rows = sparse_rows(500, seed)
    tenant = FakeTenant({"article": rows})
    churn = Churn(tenant, seed)
    blocks = list(
        client_for(tenant, churn).iter_id_ranges("article", parallel=4, range_attempts=20, **SMALL)
    )
    assert_finished(blocks)
    found = set(ids(blocks))
    untouched = {row["id"] for row in rows} - churn.touched
    assert untouched <= found <= {row["id"] for row in rows}


@pytest.mark.parametrize("seed", range(4))
def test_new_records_without_a_window_do_not_disturb_the_old_ones(seed: int) -> None:
    rows = sparse_rows(300, seed)
    tenant = FakeTenant({"article": rows})
    left = [40]

    def create(*_: Any) -> None:
        with tenant._lock:
            if left[0]:
                left[0] -= 1
                key = int(tenant.tables["article"][-1]["id"]) + 1
                tenant.tables["article"].append({"id": str(key)})

    options = SMALL | {"window": None, "range_attempts": 50}
    blocks = list(client_for(tenant, create).iter_id_ranges("article", **options))
    assert_finished(blocks)
    assert ids(blocks)[: len(rows)] == [row["id"] for row in rows]


def omit(tenant: FakeTenant, victim: str, times: int, then: Callable[[], None] = lambda: None):
    """An interceptor whose first ``times`` pages covering ``victim`` leave it out."""
    lock, left = threading.Lock(), [times]

    def intercept(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if path != "article" or query.get("sort") != "id":
            return None
        reply = tenant.dispatch(method, path, query, body)
        assert isinstance(reply, Reply)
        kept = [row for row in reply.body["result"] if row["id"] != victim]
        with lock:
            if len(kept) == len(reply.body["result"]) or not left[0]:
                return reply
            left[0] -= 1
        then()
        return Reply(200, {"result": kept})

    return intercept


def test_row_left_out_of_a_page_is_read_again() -> None:
    rows = sparse_rows(200)
    tenant = FakeTenant({"article": rows})
    client = client_for(tenant, omit(tenant, rows[77]["id"], times=1))
    blocks = list(client.iter_id_ranges("article", **SMALL))
    assert_finished(blocks)
    assert ids(blocks) == [row["id"] for row in rows]


def test_range_that_never_agrees_is_not_delivered() -> None:
    rows = sparse_rows(200)
    tenant = FakeTenant({"article": rows})
    victim = rows[77]["id"]
    client = client_for(tenant, omit(tenant, victim, times=10**6))
    blocks, error = until_error(client.iter_id_ranges("article", **SMALL), WeclappRangeError)
    assert "could not be confirmed" in str(error)
    assert not any(block.complete for block in blocks)
    assert blocks
    assert blocks[-1].checkpoint.after < int(victim)
    assert ids(blocks) == [
        row["id"] for row in rows if int(row["id"]) <= blocks[-1].checkpoint.after
    ]
    assert victim not in str(error)


def test_gap_hidden_by_a_vanishing_row_is_found_by_the_first_count() -> None:
    rows = sparse_rows(20)
    tenant = FakeTenant({"article": rows})

    def vanish() -> None:
        # Afterwards the second count equals the rows read, although one is missing.
        with tenant._lock:
            tenant.tables["article"].pop(3)

    client = client_for(tenant, omit(tenant, rows[8]["id"], times=1, then=vanish))
    blocks = list(client.iter_id_ranges("article", **SMALL | {"page_size": 30}))
    assert_finished(blocks)
    assert rows[8]["id"] in ids(blocks)


def test_server_that_caps_pages_below_the_requested_size() -> None:
    rows = sparse_rows(150)
    tenant = FakeTenant({"article": rows})

    def cap(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if path == "article" and int(query["pageSize"]) > 4:
            return tenant.dispatch(method, path, {**query, "pageSize": "4"}, body)
        return None

    blocks = list(client_for(tenant, cap).iter_id_ranges("article", **SMALL))
    assert_finished(blocks)
    assert ids(blocks) == [row["id"] for row in rows]


def _swap(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return rows[::-1]


def _double(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return rows[:1] * 2 + rows[2:]


def _outside(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [*rows[:-1], {**rows[-1], "lastModifiedDate": END + 1}]


def _foreign(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**rows[0], "id": "0"}, *rows[1:]]


def _nameless(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"name": "x"}, *rows[1:]]


@pytest.mark.parametrize("change", [_swap, _double, _outside, _foreign, _nameless])
def test_rows_that_contradict_the_request_are_refused(change: Any) -> None:
    tenant = FakeTenant({"article": sparse_rows(8)})

    def tamper(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if path != "article":
            return None
        reply = tenant.dispatch(method, path, query, body)
        assert isinstance(reply, Reply)
        return Reply(200, {"result": change(reply.body["result"])})

    with pytest.raises(WeclappRangeError):
        list(client_for(tenant, tamper).iter_id_ranges("article", **SMALL))


@pytest.mark.parametrize(
    "body", [{}, {"result": None}, {"result": "5"}, {"result": -1}, {"result": True}, [], "<html>"]
)
def test_unusable_count_is_never_taken_for_an_empty_table(body: Any) -> None:
    tenant = FakeTenant({"article": sparse_rows(3)})
    tenant.script("GET", "article/count", Reply(200, body))
    with pytest.raises(WeclappRangeError):
        list(client_for(tenant).iter_id_ranges("article"))


def test_ignored_descending_sort_is_reported() -> None:
    tenant = FakeTenant({"article": sparse_rows(100)})

    def ascending(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        if query.get("sort") == "-id":
            return tenant.dispatch(method, path, {**query, "sort": "id"}, body)
        return None

    with pytest.raises(WeclappRangeError, match="descending"):
        list(client_for(tenant, ascending).iter_id_ranges("article", **SMALL))


def test_list_that_hides_counted_rows_ends_in_an_error() -> None:
    rows = sparse_rows(100)
    tenant = FakeTenant({"article": rows, "visible": rows[:5]})

    def hide(method: str, path: str, query: dict[str, str], body: Any) -> Outcome | None:
        return tenant.dispatch(method, "visible", query, body) if path == "article" else None

    load = client_for(tenant, hide).iter_id_ranges("article", **SMALL)
    blocks, _ = until_error(load, WeclappRangeError)
    assert not any(block.complete for block in blocks)


# ------------------------------------------------------------------ resumption
@pytest.mark.parametrize("seed", range(6))
def test_resuming_after_any_block_gives_the_same_rows(seed: int) -> None:
    rows = sparse_rows(300, seed)
    tenant = FakeTenant({"article": rows})
    blocks = list(client_for(tenant).iter_id_ranges("article", **SMALL))
    for cut in range(1, len(blocks) + 1):
        stored = blocks[cut - 1].checkpoint.to_json()
        rest = client_for(tenant).iter_id_ranges(
            "article", resume=RangeCheckpoint.from_json(stored), **SMALL
        )
        assert ids(blocks[:cut]) + ids(list(rest)) == [row["id"] for row in rows]


def test_interrupted_runs_with_changes_in_between_stay_complete() -> None:
    rows = sparse_rows(500)
    tenant = FakeTenant({"article": rows})
    churn = Churn(tenant, seed=5)
    found: list[str] = []
    checkpoint, runs = None, 0
    while checkpoint is None or not checkpoint.complete:
        runs += 1
        load = client_for(tenant, churn).iter_id_ranges(
            "article", resume=checkpoint, range_attempts=20, **SMALL
        )
        for _ in range(3):
            block = next(load, None)
            if block is None:
                break
            found += [row["id"] for row in block.rows]
            checkpoint = RangeCheckpoint.from_json(block.checkpoint.to_json())
        load.close()
    assert runs > 3
    assert len(found) == len(set(found))
    assert {row["id"] for row in rows} - churn.touched <= set(found)


def test_threads_go_on_behind_a_slow_first_range_but_only_a_limited_way() -> None:
    rows = sparse_rows(2000)
    tenant = FakeTenant({"article": rows})
    start = int(rows[0]["id"])
    held: list[int] = []
    release, waiting = threading.Event(), threading.Event()

    def hold(method: str, path: str, query: dict[str, str], body: Any) -> None:
        if path == "article" and query["sort"] == "id" and int(query["id-gt"]) < start:
            held.append(len(tenant.hits))
            waiting.set()
            release.wait(10)

    load = client_for(tenant, hold).iter_id_ranges("article", parallel=2, **SMALL)
    first: list[RangeBlock] = []
    reader = threading.Thread(target=lambda: first.append(next(b for b in load if b.rows)))
    reader.start()
    assert waiting.wait(5)
    before = -1
    while before != len(tenant.hits):
        before = len(tenant.hits)
        time.sleep(0.1)
    # Two threads hold at most five ranges, the waiting first one included.
    later = {h.query["id-gt"] for h in tenant.hits[held[0] :] if h.path == "article/count"}
    assert 2 <= len(later) <= 6
    release.set()
    reader.join(5)
    assert not first[0].complete
    load.close()
    assert not [t for t in threading.enumerate() if t.name.startswith("weclappy-range")]


def test_buffered_bytes_are_limited() -> None:
    rows = [{**row, "text": "x" * 1000} for row in sparse_rows(600)]
    tenant = FakeTenant({"article": rows})
    limit = 60_000
    load = client_for(tenant).iter_id_ranges(
        "article", parallel=2, max_buffered_bytes=limit, **SMALL | {"page_size": 5}
    )
    blocks = [next(load)]
    loader = load.gi_frame.f_locals["self"]
    most = 0
    for block in load:
        blocks.append(block)
        time.sleep(0.002)
        most = max(most, sum(loader._size(entry) for entry in loader.queue))
    assert_finished(blocks)
    assert ids(blocks) == [row["id"] for row in rows]
    assert 0 < most <= limit
    # One block never takes more than its share, here a sixth.
    assert max(len(block.rows) for block in blocks) * 1000 <= limit / 6


def test_finished_checkpoint_yields_nothing_and_a_foreign_one_is_refused() -> None:
    tenant = FakeTenant({"article": sparse_rows(5)})
    client = client_for(tenant)
    [block] = client.iter_id_ranges("article", {"group-eq": "0"}, **SMALL)
    tenant.hits.clear()
    assert (
        list(client.iter_id_ranges("article", {"group-eq": "0"}, resume=block.checkpoint, **SMALL))
        == []
    )
    assert tenant.hits == []
    for entity, params, options in (
        ("unit", {"group-eq": "0"}, SMALL),
        ("article", {"group-eq": "1"}, SMALL),
        ("article", {"group-eq": "0"}, SMALL | {"window": (None, END + 1)}),
        ("article", {"group-eq": "0"}, SMALL | {"properties": "name"}),
    ):
        with pytest.raises(ValueError, match="different query"):
            client.iter_id_ranges(entity, params, resume=block.checkpoint, **options)


@pytest.mark.parametrize(
    "text", ["", "[]", "{}", '{"after": -1, "complete": false, "query": "x"}', '{"after": 1}']
)
def test_damaged_checkpoint_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="checkpoint"):
        RangeCheckpoint.from_json(text)


@pytest.mark.parametrize(
    ("params", "options"),
    [
        ({"page": 2}, {}),
        ({"id-gt": "5"}, {}),
        ({"additionalProperties": "x"}, {}),
        ({"lastModifiedDate-le": 5}, {"window": (None, 9)}),
        ({}, {"window": (9, 5)}),
        ({}, {"window": (1.5, None)}),
        ({}, {"properties": " , "}),
        ({}, {"parallel": 0}),
        ({}, {"page_size": True}),
        ({}, {"block_rows": -1}),
        ({}, {"max_response_bytes": 0}),
        ({}, {"range_attempts": 0}),
        ({}, {"on_rate_limit": "ignore"}),
        ({}, {"timeout": -1}),
    ],
)
def test_arguments_are_checked_before_the_first_request(params: Any, options: Any) -> None:
    tenant = FakeTenant()
    with pytest.raises(ValueError):  # noqa: PT011 - every message differs
        client_for(tenant).iter_id_ranges("article", params, **options)
    assert tenant.hits == []


# ------------------------------------------------------------------ budget and progress
@pytest.mark.parametrize("most", [5, 6, 8, 12, 20, 35])
def test_small_budgets_are_kept_exactly_and_still_finish(most: int) -> None:
    rows = sparse_rows(300)
    tenant = FakeTenant({"article": rows})
    found: list[str] = []
    checkpoint = None
    for _ in range(150):
        tenant.hits.clear()
        budget = RequestBudget(max_requests=most)
        try:
            for block in client_for(tenant).iter_id_ranges(
                "article", resume=checkpoint, budget=budget, parallel=4, **SMALL
            ):
                found += [row["id"] for row in block.rows]
                checkpoint = block.checkpoint
            break
        except WeclappBudgetExceededError:
            pass
        finally:
            assert len(tenant.hits) == budget.used <= most
    assert checkpoint is not None
    assert checkpoint.complete
    assert Counter(found) == Counter(row["id"] for row in rows)
