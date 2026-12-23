"""Parallel, resumable reads over id ranges with a count proof for every range.

:meth:`weclappy.Weclapp.iter_id_ranges` splits a list read into id ranges
(``id-gt`` / ``id-le``), reads several of them at once and hands them out in
ascending id order. A range is a filter, not a position: records that appear
or vanish cannot shift others out of a page.

**The proof.** Each range is counted, read and counted again. It is delivered
only when both counts equal the number of rows read. With a fixed time window
the matching set can only shrink (a changed record gets a newer timestamp and
leaves the window), so two equal counts mean the set did not change while it
was read. Anything else is split and read again, and after ``range_attempts``
rounds the iterator raises instead of delivering the range.

**The end.** The last range has no upper bound. Only its block carries
``complete=True``; every other end of the iteration is an exception, raised
after all confirmed ranges before it have been delivered.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Self

import requests
from urllib3.exceptions import DecodeError, HTTPError, ReadTimeoutError

from .concurrency import ConcurrencyController, Permit
from .entity import JsonDict
from .errors import (
    WeclappAPIError,
    WeclappBudgetExceededError,
    WeclappConcurrencyTimeoutError,
    WeclappRangeError,
    WeclappRateLimitError,
    WeclappResponseTooLargeError,
    WeclappTransportError,
    problem_type_suffix,
)
from .retry import TransportOutcome, classify_transport_error, retry_after_seconds

if TYPE_CHECKING:
    from .client import Weclapp

__all__ = [
    "DEFAULT_BLOCK_ROWS",
    "DEFAULT_MAX_BUFFERED_BYTES",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "RangeBlock",
    "RangeCheckpoint",
    "RequestBudget",
]

DEFAULT_BLOCK_ROWS = 5000
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_BUFFERED_BYTES = 64 * 1024 * 1024

type RateLimitMode = Literal["retry", "raise"]
type TimeWindow = tuple[int | None, int | None]

_POLL_SECONDS = 0.1
_CHUNK_BYTES = 64 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_MAX_PIECES = 16
_KEPT_HEADERS = (
    "Retry-After",
    "X-Weclapp-Wait-Ms",
    "X-Weclapp-Wait-Reason",
    "X-Correlation-ID",
    "X-Request-ID",
)
_MANAGED_KEYS = frozenset(
    {
        "page",
        "pageSize",
        "sort",
        "orderBy",
        "properties",
        "additionalProperties",
        "includeReferencedEntities",
        "id-gt",
        "id-ge",
        "id-lt",
        "id-le",
    }
)


# ------------------------------------------------------------------ public types
class RequestBudget:
    """Hard, thread-safe limit on physical requests and elapsed time.

    The clock starts when the object is created. One budget may be shared by
    several loads; call :meth:`take` before requests of your own that should
    count as well.

    Args:
        max_requests: Physical attempts allowed, retries and counts included.
        max_seconds: Seconds from now in which a request may still start.
        clock: Monotonic time source, injectable for tests.
    """

    def __init__(
        self,
        max_requests: int | None = None,
        max_seconds: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_requests is not None:
            _positive_int(max_requests, "max_requests")
        if max_seconds is not None and (
            isinstance(max_seconds, bool)
            or not isinstance(max_seconds, (int, float))
            or not math.isfinite(max_seconds)
            or max_seconds <= 0
        ):
            raise ValueError("max_seconds must be a finite positive number or None")
        self.max_requests = max_requests
        self._clock = clock
        self._deadline = None if max_seconds is None else clock() + max_seconds
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        """Requests taken so far."""
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int | None:
        """Requests left, or ``None`` without a request limit."""
        with self._lock:
            return None if self.max_requests is None else self.max_requests - self._used

    @property
    def seconds_left(self) -> float | None:
        """Seconds left (never negative), or ``None`` without a time limit."""
        return None if self._deadline is None else max(0.0, self._deadline - self._clock())

    def check_time(self) -> None:
        """Raise :class:`WeclappBudgetExceededError` once the time is used up."""
        if self.seconds_left == 0.0:
            raise WeclappBudgetExceededError("seconds")

    def take(self) -> None:
        """Take one request, or raise :class:`WeclappBudgetExceededError`."""
        self.check_time()
        with self._lock:
            if self.max_requests is not None and self._used >= self.max_requests:
                raise WeclappBudgetExceededError("requests")
            self._used += 1


@dataclass(frozen=True, slots=True)
class RangeCheckpoint:
    """Where to continue: every matching id up to ``after`` has been delivered.

    Attributes:
        after: Highest confirmed id bound.
        complete: The load has reached its end; resuming yields nothing.
        query: Fingerprint of API root, entity, filter, projection and window.
            Resuming a different query raises ``ValueError``.
    """

    after: int
    complete: bool
    query: str

    def to_json(self) -> str:
        """Serialise for storage next to the rows. Contains no filter values."""
        return json.dumps({"after": self.after, "complete": self.complete, "query": self.query})

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Restore a checkpoint written by :meth:`to_json`."""
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if (
            not isinstance(data, dict)
            or type(data.get("after")) is not int
            or data["after"] < 0
            or type(data.get("complete")) is not bool
            or not isinstance(data.get("query"), str)
        ):
            raise ValueError("not a weclappy range checkpoint")
        return cls(data["after"], data["complete"], data["query"])


@dataclass(frozen=True, slots=True)
class RangeBlock:
    """One confirmed id range.

    Attributes:
        rows: Records in ascending id order, exactly as weclapp sent them.
            May be empty.
        checkpoint: Store it in the same transaction as ``rows``.
    """

    rows: list[JsonDict]
    checkpoint: RangeCheckpoint

    @property
    def complete(self) -> bool:
        """Whether this is the last block of a finished load."""
        return self.checkpoint.complete


# ------------------------------------------------------------------ request guard
class _Halted(Exception):  # noqa: N818 - a signal, never raised to the caller
    """Internal: this request must not start, or not go on, because the load has ended."""


class ReadGuard:
    """Per-load request rules applied by ``Weclapp._send`` to every physical attempt."""

    def __init__(
        self,
        budget: RequestBudget | None,
        max_response_bytes: int,
        on_rate_limit: RateLimitMode,
    ) -> None:
        self.budget = budget
        self.max_response_bytes = max_response_bytes
        self.raise_on_rate_limit = on_rate_limit == "raise"
        self.reason: WeclappRateLimitError | None = None
        self._halted = threading.Event()
        self._closed = False

    def halt(self, reason: WeclappRateLimitError) -> None:
        """Let running requests finish, but start no further one."""
        self.reason = self.reason or reason
        self._halted.set()

    def close(self) -> None:
        """End the load: no further request, and running downloads stop."""
        self._closed = True
        self._halted.set()

    def check(self) -> None:
        if self._halted.is_set():
            raise _Halted
        if self.budget is not None:
            self.budget.check_time()

    def cap(self, timeout: float | tuple[float, float]) -> float | tuple[float, float]:
        """Shorten a client timeout to the time left."""
        self.check()
        left = None if self.budget is None else self.budget.seconds_left
        if left is None:
            return timeout
        left = max(left, 0.001)
        if isinstance(timeout, tuple):
            return min(timeout[0], left), min(timeout[1], left)
        return min(timeout, left)

    def acquire(self, controller: ConcurrencyController, timeout: float) -> Permit:
        """Wait for a read slot, but notice the end of the load while waiting."""
        deadline = time.monotonic() + timeout
        while True:
            self.check()
            left = deadline - time.monotonic()
            try:
                return controller.acquire(timeout=max(0.0, min(_POLL_SECONDS, left)))
            except WeclappConcurrencyTimeoutError:
                if left <= 0:
                    raise

    def pause(self, seconds: float) -> None:
        """Wait before a retry; do not sit out a delay that outlasts the budget."""
        left = None if self.budget is None else self.budget.seconds_left
        if left is not None and seconds >= left:
            raise WeclappBudgetExceededError("seconds")
        self._halted.wait(seconds)
        self.check()

    def fetch(
        self, session: requests.Session, method: str, url: str, kwargs: Mapping[str, Any]
    ) -> requests.Response:
        """Charge the budget, send one attempt and read its body within the limits."""
        self.check()
        if self.budget is not None:
            self.budget.take()
        options = {**kwargs, "timeout": self.cap(kwargs["timeout"]), "stream": True}
        response = session.request(method, url, **options)
        try:
            body = self._body(response)
        finally:
            response.close()
        # The attributes requests itself sets after reading a body.
        response._content = body
        response._content_consumed = True  # type: ignore[attr-defined]
        return response

    def _body(self, response: requests.Response) -> bytes:
        success = 200 <= response.status_code < 300
        limit = self.max_response_bytes if success else _MAX_ERROR_BYTES
        declared = response.headers.get("Content-Length", "")
        if success and declared.isascii() and declared.isdecimal() and int(declared) > limit:
            raise WeclappResponseTooLargeError(limit)
        data = bytearray()
        for chunk in _chunks(response):
            if self._closed:
                raise _Halted
            if self.budget is not None and self.budget.seconds_left == 0.0:
                raise requests.exceptions.ReadTimeout("time budget used up")
            data += chunk
            if len(data) > limit:
                if success:
                    raise WeclappResponseTooLargeError(limit)
                return bytes(data[:limit])
        return bytes(data)


def _chunks(response: requests.Response) -> Iterable[bytes]:
    """Body chunks as they arrive, with the exceptions ``requests`` would raise."""
    if getattr(response, "_content", False) is not False:
        # A caller-owned session that does not stream has read the body already.
        yield response.content or b""
        return
    read1 = getattr(response.raw, "read1", None)
    if read1 is None:
        yield from response.iter_content(_CHUNK_BYTES)
        return
    while True:
        # read1 returns what is there, so a trickling body cannot outlast the checks above.
        try:
            chunk = read1(_CHUNK_BYTES, decode_content=True)
        except DecodeError as exc:
            raise requests.exceptions.ContentDecodingError(exc) from exc
        except ReadTimeoutError as exc:
            raise requests.exceptions.ReadTimeout(exc) from exc
        except HTTPError as exc:
            raise requests.exceptions.ChunkedEncodingError(exc) from exc
        if not chunk:
            return
        yield chunk


def value_free_http_error(method: str, path: str, response: requests.Response) -> WeclappAPIError:
    """The typed error for ``response`` without body, query, or request headers."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    suffix = problem_type_suffix(payload.get("type")) if isinstance(payload, dict) else ""
    if not re.fullmatch(r"[a-z_]{1,64}", suffix):
        suffix = ""
    bare = requests.Response()
    bare.status_code = response.status_code
    bare.url = path
    bare.encoding = "utf-8"
    bare._content = json.dumps({"type": suffix} if suffix else {}).encode()
    for name in _KEPT_HEADERS:
        if name in response.headers:
            bare.headers[name] = response.headers[name]
    hint = f" ({suffix})" if suffix else ""
    error = WeclappAPIError.from_response(
        f"HTTP {response.status_code}{hint} for {method} {path}", bare, bare.text
    )
    if isinstance(error, WeclappRateLimitError):
        error.wait_seconds = retry_after_seconds(response)
    return error


def value_free_transport_error(
    method: str, path: str, exc: requests.RequestException
) -> WeclappTransportError:
    """A transport error without its cause, whose text would contain the full URL."""
    return WeclappTransportError(
        f"HTTP {method} request failed for {path}: {type(exc).__name__}",
        request_sent=classify_transport_error(exc) is TransportOutcome.UNKNOWN,
    )


# ------------------------------------------------------------------ range loader
@dataclass(frozen=True, slots=True)
class RangeQuery:
    """Validated arguments of one load."""

    path: str
    filters: dict[str, Any]
    listing: dict[str, Any]
    window: TimeWindow
    window_field: str
    fingerprint: str
    parallel: int
    page_size: int
    block_rows: int
    max_buffered_bytes: int
    attempts: int
    timeout: float | tuple[float, float] | None

    @classmethod
    def build(
        cls,
        client: Weclapp,
        entity: str,
        params: Mapping[str, Any] | None,
        *,
        properties: str | Iterable[str] | None,
        window: TimeWindow | None,
        window_field: str,
        parallel: int,
        page_size: int,
        block_rows: int,
        max_buffered_bytes: int,
        attempts: int,
        timeout: float | tuple[float, float] | None,
    ) -> RangeQuery:
        for name, value in (
            ("parallel", parallel),
            ("page_size", page_size),
            ("block_rows", block_rows),
            ("max_buffered_bytes", max_buffered_bytes),
            ("range_attempts", attempts),
        ):
            _positive_int(value, name)
        filters = {key: value for key, value in (params or {}).items() if value is not None}
        for key in sorted(_MANAGED_KEYS & set(filters)):
            raise ValueError(f"iter_id_ranges manages '{key}' itself")
        listing = (
            {"serializeNulls": filters.pop("serializeNulls")}
            if ("serializeNulls" in filters)
            else {}
        )
        begin, end = window = _window(window)
        for operator, bound in (("ge", begin), ("le", end)):
            if bound is not None:
                key = f"{window_field}-{operator}"
                if key in filters:
                    raise ValueError(f"'{key}' is set both in params and by window")
                filters[key] = bound
        if properties is not None:
            names = properties.split(",") if isinstance(properties, str) else list(properties)
            names = [name.strip() for name in names if name.strip()]
            if not names:
                raise ValueError("properties must name at least one property or be None")
            if window != (None, None):
                names.append(window_field)
            listing["properties"] = ",".join(dict.fromkeys(["id", *names]))
        path = client._path(entity)
        identity = [client.base_url, path, sorted(filters.items()), sorted(listing.items())]
        digest = hashlib.sha256(json.dumps(identity, default=str).encode()).hexdigest()
        return cls(
            path=path,
            filters=filters,
            listing=listing,
            window=window,
            window_field=window_field,
            fingerprint=digest,
            parallel=min(parallel, client.concurrency.ceiling),
            page_size=page_size,
            block_rows=block_rows,
            max_buffered_bytes=max_buffered_bytes,
            attempts=attempts,
            timeout=timeout,
        )


@dataclass(slots=True)
class _Range:
    """Ids above ``low`` up to and including ``high``; ``None`` is the open end."""

    low: int
    high: int | None
    attempt: int = 1
    known: int | None = None
    exact: bool = False
    future: Future[_Outcome] | None = None


@dataclass(frozen=True, slots=True)
class _Read:
    """Rows that both counts agree on."""

    rows: list[JsonDict]
    size: int


@dataclass(frozen=True, slots=True)
class _Differs:
    """The counts and the rows disagree; ``cut`` is where to split for the next attempt."""

    cut: int | None


@dataclass(frozen=True, slots=True)
class _TooMany:
    """More rows than one block may hold, up to the id ``top``."""

    count: int
    top: int


@dataclass(frozen=True, slots=True)
class _TooHeavy:
    """The rows up to ``cut`` already fill the memory share of one block."""

    cut: int
    rows: int


type _Outcome = _Read | _Differs | _TooMany | _TooHeavy


@dataclass
class RangeLoader:
    """Plans ranges on the caller's thread; workers count and read them."""

    client: Weclapp
    query: RangeQuery
    guard: ReadGuard
    after: int
    queue: deque[_Range] = field(default_factory=deque)
    edge: int | None = None
    """Lower bound of the next unplanned range; ``None`` once the open end is planned."""
    top: int = 0
    """Highest id seen when the span was probed. Only a planning hint."""
    unplanned: int = 0
    """Estimated rows above ``edge``."""
    seen: deque[tuple[int, int]] = field(default_factory=lambda: deque(maxlen=5))
    failed: bool = False

    def __post_init__(self) -> None:
        self.page_size = min(self.query.page_size, self.query.block_rows)
        self.target = max(1, self.query.block_rows * 17 // 20)
        # Half of the memory for ranges being read, half for finished ones that wait.
        self.share = max(1, self.query.max_buffered_bytes // (2 * self.query.parallel + 2))

    def run(self, *, finished: bool = False) -> Generator[RangeBlock]:
        if finished:
            return
        pool = ThreadPoolExecutor(self.query.parallel, thread_name_prefix="weclappy-range")
        try:
            yield from self._blocks(pool)
        finally:
            # Wait for running requests: a follow-up load must not come on top of them.
            self.guard.close()
            pool.shutdown(wait=True, cancel_futures=True)

    # ------------------------------------------------------------ caller's thread
    def _blocks(self, pool: ThreadPoolExecutor) -> Generator[RangeBlock]:
        total = self._count(self.after, None)
        if total <= self.query.block_rows:
            self.queue.append(_Range(self.after, None, known=total))
        elif self._tight():
            self.queue.append(_Range(self.after, None))
        elif (top := self._top(self.after)) is None:
            self.queue.append(_Range(self.after, None, attempt=2))
        else:
            self._replan(self.after, total, top)
        while True:
            self._fill(pool)
            item = self.queue[0]
            if item.future is None:
                raise WeclappBudgetExceededError("requests")
            while not item.future.done():
                # Keep all threads busy while the first range is still being read.
                running = [r.future for r in self.queue if r.future and not r.future.done()]
                wait(running, return_when=FIRST_COMPLETED)
                self._fill(pool)
            error = item.future.exception()
            if error is not None:
                raise (
                    self.guard.reason
                    if (isinstance(error, _Halted) and self.guard.reason)
                    else error
                )
            outcome = item.future.result()
            self.queue.popleft()
            if isinstance(outcome, _Read):
                yield self._confirmed(item, outcome.rows)
                if item.high is None:
                    return
            else:
                self._again(item, outcome)

    def _confirmed(self, item: _Range, rows: list[JsonDict]) -> RangeBlock:
        if item.high is None:
            through = _row_id(rows[-1]) if rows else item.low
        else:
            through = item.high
            self.seen.append((len(rows), through - item.low))
        return RangeBlock(rows, RangeCheckpoint(through, item.high is None, self.query.fingerprint))

    def _again(self, item: _Range, outcome: _Differs | _TooMany | _TooHeavy) -> None:
        """Put smaller ranges in the place of one that could not be confirmed as it was."""
        low, high = item.low, item.high
        match outcome:
            case _TooMany(count, top) if high is None:
                self._replan(low, count, top)
                return
            case _TooMany(count, top):
                pieces = min(_MAX_PIECES, max(2, math.ceil(count / self.target)), top - low)
                if pieces < 2:
                    self._unconfirmed()
                self.seen.append((count, top - low))
                bounds = [low + (top - low) * step // pieces for step in range(pieces + 1)]
                parts = [_Range(start, stop, item.attempt) for start, stop in pairwise(bounds)]
            case _TooHeavy(cut, rows):
                self.target = max(1, min(self.target, rows * 17 // 20))
                parts = [_Range(low, cut, item.attempt), _Range(cut, high, item.attempt)]
            case _Differs(cut):
                if item.attempt >= self.query.attempts:
                    self._unconfirmed()
                attempt = item.attempt + 1
                parts = (
                    [_Range(low, high, attempt)]
                    if cut is None or cut == high
                    else [_Range(low, cut, attempt), _Range(cut, high, attempt)]
                )
        self.queue.extendleft(reversed(parts))

    def _unconfirmed(self) -> NoReturn:
        raise WeclappRangeError(
            f"an id range of {self.query.path} could not be confirmed: its count and its rows "
            f"still differ after {self.query.attempts} attempts; resume from the last checkpoint"
        )

    def _replan(self, low: int, count: int, top: int) -> None:
        """Plan the open rest anew. Its first range is always closed, so every round moves on."""
        self.seen.clear()
        self.seen.append((count, top - low))
        high = low + max(1, min(top - low, self.target * (top - low) // count))
        self.queue.append(_Range(low, high))
        self.edge, self.top, self.unplanned = high, top, count - self.target

    def _plan(self, low: int) -> _Range:
        """The next range, sized by the rows per id seen last, open once the rest fits."""
        if self.unplanned <= 0:
            self.edge = None
            return _Range(low, None)
        rows = sum(count for count, _ in self.seen)
        span = sum(width for _, width in self.seen)
        widest = max(width for _, width in self.seen)
        width = max(1, min(self.target * span // rows if rows else 4 * widest, 4 * widest))
        self.unplanned -= self.target
        self.edge = low + width if low + width < self.top else None
        return _Range(low, self.edge)

    def _fill(self, pool: ThreadPoolExecutor) -> None:
        """Start every range that request budget, memory and thread count allow."""
        while True:
            item = next((entry for entry in self.queue if entry.future is None), None)
            if item is None:
                if self.edge is None or len(self.queue) > 2 * self.query.parallel:
                    return
                if self.queue and self.failed:
                    return
                item = self._plan(self.edge)
                self.queue.append(item)
            if item is self.queue[0] and self._tight() and not item.exact:
                item = self._exact(item)
            most = self._allowance(item)
            if most < 1:
                return
            item.future = pool.submit(self._work, item, most)

    def _tight(self) -> bool:
        """Whether the budget is too low to afford ranges of a wrongly estimated size."""
        left = None if self.guard.budget is None else self.guard.budget.remaining
        return left is not None and left < 3 * self._cost()

    def _cost(self) -> int:
        return 2 + math.ceil(self.query.block_rows / self.page_size)

    def _exact(self, item: _Range) -> _Range:
        """Cut the first range to exactly one page, found by reading ids only.

        Estimates repeat themselves in the next run. This does not, so every run
        with at least five requests confirms something.
        """
        item.exact = True
        if item.known is not None and item.known <= self.page_size:
            return item
        size = self.page_size
        params = {**self._bounds(item.low, item.high), "properties": "id", "sort": "id"}
        rows, _ = self._get(self.query.path, {**params, "page": 1, "pageSize": size})
        self._check_rows(rows, item.low, item.high)
        if len(rows) < size or _row_id(rows[-1]) == item.high:
            return item
        cut = _row_id(rows[-1])
        first = _Range(item.low, cut, item.attempt, exact=True)
        self.queue.popleft()
        self.queue.extendleft((_Range(cut, item.high, item.attempt), first))
        return first

    def _allowance(self, item: _Range) -> int:
        """Rows this range may read now; 0 if it has to wait."""
        block, size = self.query.block_rows, self.page_size
        budget = self.guard.budget
        left = None if budget is None else budget.remaining
        if item is self.queue[0]:
            # The first range decides about progress and may use whatever is left.
            if left is None or item.known == 0:
                return block
            return min(block, max(0, left - (2 if item.known is None else 1)) * size)
        running = [r for r in self.queue if r.future is not None and not r.future.done()]
        if self.failed or len(running) >= self.query.parallel:
            return 0
        if left is not None and left < self._cost() * (len(running) + 1):
            return 0
        held = sum(self._size(entry) for entry in self.queue)
        if held + (len(running) + 1) * self.share > self.query.max_buffered_bytes - self.share:
            return 0
        return block

    @staticmethod
    def _size(item: _Range) -> int:
        future = item.future
        if future is None or not future.done() or future.exception() is not None:
            return 0
        outcome = future.result()
        return outcome.size if isinstance(outcome, _Read) else 0

    # ------------------------------------------------------------ worker threads
    def _work(self, item: _Range, most: int) -> _Outcome:
        try:
            return self._load(item, most)
        except BaseException:
            self.failed = True
            raise

    def _load(self, item: _Range, most: int) -> _Outcome:
        low, high = item.low, item.high
        before = item.known if item.known is not None else self._count(low, high)
        if before > most:
            top = self._top(low) if high is None else high
            return _Differs(None) if top is None else _TooMany(before, top)
        rows: list[JsonDict] = []
        size, cursor = 0, low
        # A server may cap pages below the requested size, so only the count ends a range.
        while len(rows) < before:
            page, weight = self._page(cursor, high)
            if not page:
                break
            if rows and size + weight > self.share:
                return _TooHeavy(cursor, len(rows))
            rows += page
            size += weight
            cursor = _row_id(page[-1])
        if len(rows) == before and (before == 0 or self._count(low, high) == before):
            return _Read(rows, size)
        if not rows:
            return _Differs(None)
        # Split off the settled part of an open end, or halve a closed range.
        return _Differs(cursor if high is None else _row_id(rows[(len(rows) - 1) // 2]))

    def _bounds(self, low: int, high: int | None) -> dict[str, Any]:
        bounds = {**self.query.filters, "id-gt": str(low)}
        if high is not None:
            bounds["id-le"] = str(high)
        return bounds

    def _get(self, path: str, params: Mapping[str, Any]) -> tuple[Any, int]:
        """The ``result`` of one read and the size of its body."""
        client = self.client
        body: bytes = client._send(
            "GET",
            client._build_url(path),
            guard=self.guard,
            params=dict(params),
            timeout=self.query.timeout or client.timeout,
        )
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or "result" not in payload:
            raise WeclappRangeError(f"weclapp sent no usable JSON result for {path}")
        return payload["result"], len(body)

    def _count(self, low: int, high: int | None) -> int:
        path = f"{self.query.path}/count"
        total, _ = self._get(path, self._bounds(low, high))
        if type(total) is not int or total < 0:
            raise WeclappRangeError(f"weclapp sent an invalid count for {path}")
        return total

    def _page(self, low: int, high: int | None) -> tuple[list[JsonDict], int]:
        while True:
            size = self.page_size
            params = {
                **self._bounds(low, high),
                **self.query.listing,
                "sort": "id",
                "page": 1,
                "pageSize": size,
            }
            try:
                rows, weight = self._get(self.query.path, params)
            except WeclappResponseTooLargeError:
                if size == 1:
                    raise
                self.page_size = max(1, min(self.page_size, size // 2))
                continue
            self._check_rows(rows, low, high)
            return rows, weight

    def _check_rows(self, rows: Any, low: int, high: int | None) -> None:
        begin, end = self.query.window
        previous = low
        valid = isinstance(rows, list)
        for row in rows if valid else ():
            key = _row_id(row)
            stamp = row.get(self.query.window_field)
            valid = (
                previous < key
                and (high is None or key <= high)
                and (begin is None or not isinstance(stamp, int) or begin <= stamp)
                and (end is None or not isinstance(stamp, int) or stamp <= end)
            )
            if not valid:
                break
            previous = key
        if not valid:
            raise WeclappRangeError(
                f"weclapp sent rows of {self.query.path} outside the requested range, "
                "window or order"
            )

    def _top(self, low: int) -> int | None:
        """Highest id above ``low``. It only sizes ranges; completeness never depends on it."""
        params = {**self._bounds(low, None), "properties": "id", "sort": "-id"}
        rows, _ = self._get(self.query.path, {**params, "page": 1, "pageSize": 2})
        keys = [_row_id(row) for row in rows] if isinstance(rows, list) else []
        if keys != sorted(set(keys), reverse=True):
            raise WeclappRangeError(f"weclapp did not sort {self.query.path} by descending id")
        return keys[0] if keys and keys[0] > low else None


def _row_id(row: Any) -> int:
    value = row.get("id") if isinstance(row, dict) else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise WeclappRangeError("weclapp sent a row without a numeric id")


def _positive_int(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _window(window: TimeWindow | None) -> TimeWindow:
    if window is None:
        return None, None
    if (
        not isinstance(window, tuple)
        or len(window) != 2
        or any(value is not None and type(value) is not int for value in window)
    ):
        raise ValueError("window must be (begin, end) in epoch milliseconds or None")
    begin, end = window
    if begin is not None and end is not None and begin > end:
        raise ValueError("window must not end before it begins")
    return begin, end
