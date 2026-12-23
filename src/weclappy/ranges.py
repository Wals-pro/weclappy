"""Parallel, resumable reads over id ranges with a count proof for every range.

:meth:`weclappy.Weclapp.iter_id_ranges` splits a list read into id ranges
(``id-gt`` / ``id-le``), reads several of them at once and hands them out in
ascending id order. A range is a filter, not a position: records that appear
or vanish cannot shift others out of a page.

**The bounds.** One small request asks for the id of the n-th record above the
last bound. It gives the next range a real id as its upper bound and says at
the same time that ``n`` records lie in it. Nothing is estimated from the
distribution of ids, so a repeated run plans the same ranges.

**The proof.** A range is delivered only when

1. its pages were read by id until nothing can follow: up to its upper bound,
   or, when that row is gone or the range is open, until a page came back empty,
2. the count before and the count after both equal the number of rows read.

The first rule alone keeps every record that matches all the time, whatever
else changes. The second one finds answers that contradict each other. A count
of zero is a count like any other and never replaces reading. A range that
fails is split and read again, and after ``range_attempts`` rounds the iterator
raises instead of delivering it.

**The end.** The last range has no upper bound. Only its block carries
``complete=True``; every other end of the iteration is an exception, raised
after all confirmed ranges before it have been delivered.

**The limits.** Requests and memory are reserved for the first undelivered
range before any later one may use them. Later ranges give way; the first one
always gets on.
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
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import requests
from urllib3.exceptions import DecodeError, HTTPError, ReadTimeoutError

from ._connections import Attempt, LoadConnections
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

DEFAULT_BLOCK_ROWS = 10_000
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_BUFFERED_BYTES = 64 * 1024 * 1024

type RateLimitMode = Literal["retry", "raise"]
type TimeWindow = tuple[int | None, int | None]

_POLL_SECONDS = 0.1
_CHUNK_BYTES = 64 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_CHECKPOINT_VERSION = 1
_LEAST_PAGES = 7
"""Pages a block should have: it costs two requests besides them."""
_SPARE = 0.9
"""Part of the memory that is planned with; records differ in size."""
_FINAL = frozenset({401, 403, 429})
"""Refusals that a lower page number does not change."""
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

    Checkpoints come from :attr:`RangeBlock.checkpoint` or :meth:`from_json`. The
    checksum finds damaged and mixed-up fields. It uses no secret, so it is no
    protection against deliberate forgery.

    Attributes:
        after: Highest confirmed id bound.
        complete: The load has reached its end; resuming yields nothing.
        query: Fingerprint of API root, entity, filter, projection and window.
            Resuming a different query raises ``ValueError``.
        checksum: SHA-256 over the format version and all fields above.
    """

    after: int
    complete: bool
    query: str
    checksum: str

    def __post_init__(self) -> None:
        if (
            type(self.after) is not int
            or self.after < 0
            or type(self.complete) is not bool
            or not isinstance(self.query, str)
            or self.checksum != self._sum(self.after, self.complete, self.query)
        ):
            raise ValueError("damaged weclappy range checkpoint")

    @staticmethod
    def _sum(after: int, complete: bool, query: str) -> str:
        fields = json.dumps([_CHECKPOINT_VERSION, after, complete, query])
        return hashlib.sha256(fields.encode()).hexdigest()

    @classmethod
    def _create(cls, after: int, complete: bool, query: str) -> Self:
        return cls(after, complete, query, cls._sum(after, complete, query))

    def to_json(self) -> str:
        """Serialise for storage next to the rows. Contains no filter values."""
        return json.dumps(
            {
                "version": _CHECKPOINT_VERSION,
                "after": self.after,
                "complete": self.complete,
                "query": self.query,
                "checksum": self.checksum,
            }
        )

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Restore a checkpoint written by :meth:`to_json`; anything else is a ``ValueError``."""
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            data = None
        if not isinstance(data, dict) or "version" not in data:
            raise ValueError("not a weclappy range checkpoint")
        if type(data["version"]) is not int or data["version"] != _CHECKPOINT_VERSION:
            raise ValueError("unknown version of a weclappy range checkpoint")
        if set(data) != {"version", "after", "complete", "query", "checksum"}:
            raise ValueError("damaged weclappy range checkpoint")
        return cls(data["after"], data["complete"], data["query"], data["checksum"])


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


class _GiveWay(Exception):  # noqa: N818 - a signal, never raised to the caller
    """Internal: going on would use requests reserved for an earlier range."""


class _NoRoom(WeclappResponseTooLargeError):  # noqa: N818 - a signal, never raised to the caller
    """Internal: the page does not fit into the memory left for its range."""


class Lane:
    """What one range may use. :class:`ReadGuard` asks it before every request and chunk."""

    weighs = False
    """Whether the body of the current request stays in memory (pages do, counts do not)."""

    def spend(self, budget: RequestBudget) -> None:
        raise NotImplementedError

    def restart(self) -> None:
        raise NotImplementedError

    def grow(self, size: int) -> None:
        raise NotImplementedError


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
        self.lanes = threading.local()
        self.connections: LoadConnections | None = None
        """Connections of this load alone; ``None`` leaves them to a caller-owned session."""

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
        lane: Lane | None = getattr(self.lanes, "lane", None)
        if self.budget is not None:
            if lane is None:
                self.budget.take()
            else:
                lane.spend(self.budget)
        options = {**kwargs, "timeout": self.cap(kwargs["timeout"]), "stream": True}
        weighing = lane if lane is not None and lane.weighs else None

        def attempt() -> requests.Response:
            own = self.connections
            sender = session if own is None else own.session_for(session, url)
            try:
                response = sender.request(method, url, **options)
                try:
                    body = self._body(response, weighing)
                finally:
                    response.close()
            finally:
                if own is not None:
                    own.release()
            # The attributes requests itself sets after reading a body.
            response._content = body
            response._content_consumed = True  # type: ignore[attr-defined]
            return response

        return self._in_time(attempt)

    def _in_time(self, attempt: Callable[[], requests.Response]) -> requests.Response:
        """The result of ``attempt``, given up when the time budget ends.

        A read timeout only limits the gap between two bytes, and it starts again with
        every byte. Headers that trickle in, or a body that stalls after late headers,
        would outlast any budget, so with a time limit a helper thread does the work.
        At the limit its connection is shut down, which ends the thread. That needs the
        connections of the load; with a caller-owned session or adapter the thread stays
        until the server lets go.
        """
        left = None if self.budget is None else self.budget.seconds_left
        if left is None:
            return attempt()
        found: list[requests.Response | BaseException] = []
        current = Attempt()

        def work() -> None:
            try:
                with current.running():
                    found.append(attempt())
            except BaseException as exc:
                found.append(exc)

        helper = threading.Thread(target=work, name="weclappy-attempt", daemon=True)
        helper.start()
        helper.join(left)
        if not found:
            current.abandon()
            helper.join(_POLL_SECONDS)
            raise requests.exceptions.ReadTimeout("time budget used up")
        result = found.pop()
        if isinstance(result, BaseException):
            try:
                raise result
            finally:
                del result  # no cycle through the traceback
        return result

    def _body(self, response: requests.Response, lane: Lane | None) -> bytes:
        success = 200 <= response.status_code < 300
        limit = self.max_response_bytes if success else _MAX_ERROR_BYTES
        declared = response.headers.get("Content-Length", "")
        if success and declared.isascii() and declared.isdecimal() and int(declared) > limit:
            raise WeclappResponseTooLargeError(limit)
        data = bytearray()
        if lane is not None:
            lane.restart()
        for chunk in _chunks(response):
            if self._closed:
                raise _Halted
            if lane is not None:
                lane.grow(len(chunk))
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
        # read1 returns what is there, so a trickling body cannot outlast the end of the load.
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


@dataclass(slots=True, eq=False)
class _Range:
    """Ids above ``low`` up to and including ``high``; ``None`` is the open end."""

    low: int
    high: int | None
    guess: int = 0
    """Expected rows. Only a planning hint."""
    known: int | None = None
    """Rows according to a count taken before reading."""
    attempt: int = 1
    most: int | None = None
    """Rows that fit into memory, learned from an earlier attempt."""
    first: bool = False
    """The first undelivered range: it may use what is reserved for it."""
    patient: bool = False
    """Had to give way; starts again only as the first range."""
    promised: int = 0
    """Requests reserved for the rest of this range."""
    again: bool = False
    """Has to be read again before any other range may take requests."""
    kept: int = 0
    """Bytes of the pages held."""
    loading: int = 0
    """Bytes of the page being received."""
    future: Future[_Outcome] | None = None

    @property
    def rows(self) -> int:
        return self.guess if self.known is None else self.known

    @property
    def running(self) -> bool:
        return self.future is not None and not self.future.done()

    @property
    def checks(self) -> int:
        """Requests besides pages and first count: the last count and, at the open end,
        the empty page."""
        return 2 if self.high is None else 1


@dataclass(frozen=True, slots=True)
class _Read:
    """Rows that both counts agree on, read to the end of their range."""

    rows: list[JsonDict]


@dataclass(frozen=True, slots=True)
class _Differs:
    """The counts and the rows disagree; ``cut`` is where to split for the next attempt."""

    cut: int | None
    rows: int


@dataclass(frozen=True, slots=True)
class _Resize:
    """``count`` rows are too many for the memory (``most``) or the requests left."""

    count: int
    most: int | None = None


@dataclass(frozen=True, slots=True)
class _Later:
    """The range had to give way to earlier ones."""


type _Outcome = _Read | _Differs | _Resize | _Later


class _Lane(Lane):
    """Books the requests and bytes of one range in its loader."""

    def __init__(self, loader: RangeLoader, item: _Range) -> None:
        self.loader = loader
        self.item = item

    def spend(self, budget: RequestBudget) -> None:
        item = self.item
        with self.loader.lock:
            if item.promised > 0:
                item.promised -= 1
            elif not item.first and (self.loader.free() or 0) < 1 and budget.max_requests:
                raise _GiveWay
            budget.take()

    def restart(self) -> None:
        with self.loader.lock:
            self.item.loading = 0

    def grow(self, size: int) -> None:
        loader, item = self.loader, self.item
        with loader.lock:
            held = item.kept + item.loading if item.first else loader.held_later()
            limit = loader.first_bytes if item.first else loader.later_bytes
            if held + size > limit:
                raise _NoRoom(limit)
            item.loading += size

    def keep(self) -> None:
        item = self.item
        with self.loader.lock:
            item.kept, item.loading = item.kept + item.loading, 0


class RangeLoader:
    """Plans ranges on the caller's thread; workers count and read them."""

    def __init__(self, client: Weclapp, query: RangeQuery, guard: ReadGuard, after: int) -> None:
        self.client = client
        self.query = query
        self.guard = guard
        self.after = after
        self.queue: deque[_Range] = deque()
        """Undelivered ranges without gaps between them; the last one is the open end."""
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.failed = False
        self.page_size = min(query.page_size, query.block_rows)
        self.per_page = self.page_size
        """Rows a full page really has; a server may send fewer than requested."""
        self.row_bytes = 0.0
        self.learned = False
        """Whether a first page has shown ``per_page`` and ``row_bytes``."""
        # The first range can always use its half, so it never waits for a later one.
        self.later_bytes = query.max_buffered_bytes // 2
        self.first_bytes = query.max_buffered_bytes - self.later_bytes
        self.deepest = query.block_rows
        """Highest page number asked for; lowered when the server refuses it."""

    def run(self, *, finished: bool = False) -> Generator[RangeBlock]:
        if finished:
            return
        pool = ThreadPoolExecutor(self.query.parallel, thread_name_prefix="weclappy-range")
        try:
            try:
                yield from self._blocks(pool)
                return
            except _Halted:
                pass  # Any thread may notice the end; the caller gets what caused it.
            raise self.guard.reason or WeclappRangeError("the load was ended")
        finally:
            # Wait for running requests: a follow-up load must not come on top of them.
            self.guard.close()
            pool.shutdown(wait=True, cancel_futures=True)
            # Stored errors hold frames, those hold the range, and the range holds the error.
            # Break the circle, or connections stay open until the next garbage collection.
            for item in self.queue:
                item.future = None
            self.queue.clear()

    # ------------------------------------------------------------ caller's thread
    def _blocks(self, pool: ThreadPoolExecutor) -> Generator[RangeBlock]:
        self.queue.append(_Range(self.after, None, known=self._count(self.after, None)))
        while True:
            self.wake.clear()
            self._settle()
            self._fill(pool)
            item = self.queue[0]
            future = item.future
            if future is None or not future.done():
                self.wake.wait()
                continue
            if (error := future.exception()) is not None:
                try:
                    raise error
                finally:
                    del error, future, item
            outcome = future.result()
            if not isinstance(outcome, _Read):
                continue  # Finished just now; _settle puts it back.
            with self.lock:
                self.queue.popleft()
            block, last = self._confirmed(item, outcome.rows), item.high is None
            del item, future, outcome
            yield block
            del block
            if last:
                return

    def _confirmed(self, item: _Range, rows: list[JsonDict]) -> RangeBlock:
        through = item.high
        if through is None:
            through = _row_id(rows[-1]) if rows else item.low
        mark = RangeCheckpoint._create(through, item.high is None, self.query.fingerprint)
        return RangeBlock(rows, mark)

    def _settle(self) -> None:
        """Put back every range that has to be read again, in smaller parts where useful."""
        for item in list(self.queue):
            future = item.future
            if future is None or not future.done() or future.exception():
                continue
            match future.result():
                case _Read():
                    continue
                case _Differs(cut, rows):
                    if item.attempt >= self.query.attempts:
                        if item is self.queue[0]:
                            raise self._unconfirmed()
                        continue  # Earlier ranges are delivered before this error.
                    attempt = item.attempt + 1
                    if cut is None or cut == item.high:
                        parts = [_Range(item.low, item.high, rows, attempt=attempt)]
                    else:
                        half = rows if item.high is None else (rows + 1) // 2
                        parts = [
                            _Range(item.low, cut, half, attempt=attempt),
                            _Range(cut, item.high, rows - half, attempt=attempt),
                        ]
                case _Resize(count, most):
                    parts = [
                        _Range(item.low, item.high, known=count, attempt=item.attempt, most=most)
                    ]
                case _Later():
                    parts = [
                        _Range(item.low, item.high, item.rows, attempt=item.attempt, patient=True)
                    ]
            self._replace(item, parts)

    def _replace(self, item: _Range, parts: list[_Range]) -> None:
        with self.lock:
            place = self.queue.index(item)
            del self.queue[place]
            for part in reversed(parts):
                self.queue.insert(place, part)

    def _unconfirmed(self) -> WeclappRangeError:
        return WeclappRangeError(
            f"an id range of {self.query.path} could not be confirmed: its count and its rows "
            f"still differ after {self.query.attempts} attempts; resume from the last checkpoint"
        )

    def _fill(self, pool: ThreadPoolExecutor) -> None:
        """Start every range that requests, memory and thread count allow."""
        while True:
            with self.lock:
                self.queue[0].first = True
            place, item = next(
                ((n, entry) for n, entry in enumerate(self.queue) if entry.future is None),
                (0, None),
            )
            if item is None or sum(r.running for r in self.queue) >= self.query.parallel:
                return
            if not item.first and (
                self.failed
                or not self.learned
                or item.patient
                or place > 2 * self.query.parallel
                or not self._fits(item)
            ):
                return
            cut = self._admit(item)
            if cut is None:
                return
            if cut == 0:
                item.future = future = pool.submit(self._work, item)
                future.add_done_callback(lambda _: self.wake.set())
                continue
            try:
                self._split(item, cut)
            except Exception as exc:
                if item.first:
                    raise
                # Earlier ranges are delivered before this error.
                self.failed = True
                item.future = future = Future()
                future.set_exception(exc)

    def _most(self, item: _Range) -> int:
        """Rows ``item`` may have: one block, its share of the memory, whole pages."""
        most = self.query.block_rows if item.most is None else item.most
        if self.row_bytes:
            most = min(most, self._room(self.row_bytes))
        most = min(most, self.query.block_rows)
        return most - most % self.per_page if most > self.per_page else most

    def _room(self, row_bytes: float) -> int:
        """Rows of this size in one block: an equal share of the memory, but whenever half
        of it allows, enough pages to be worth the counts. Then fewer ranges run at once."""
        rows = _SPARE * self.later_bytes / row_bytes
        return max(1, int(rows / self.query.parallel), int(min(rows, _LEAST_PAGES * self.per_page)))

    def _fits(self, item: _Range) -> bool:
        """Whether a later range will find room for its rows."""
        with self.lock:
            later = sum(
                max(r.kept + r.loading, r.rows * self.row_bytes if r.running else 0)
                for r in self.queue
                if not r.first
            )
        return later + min(item.rows, self._most(item)) * self.row_bytes <= self.later_bytes

    def free(self) -> int | None:
        """Requests not reserved for a running range, or ``None`` without a limit."""
        left = None if self.guard.budget is None else self.guard.budget.remaining
        if left is None:
            return None
        if any(r.again for r in self.queue):
            return 0
        return left - sum(r.promised for r in self.queue)

    def held_later(self) -> int:
        return sum(r.kept + r.loading for r in self.queue if not r.first)

    def _admit(self, item: _Range) -> int | None:
        """0 to start ``item``, the rows to cut off first, or ``None`` to wait."""
        with self.lock:
            free, most, page = self.free(), self._most(item), self.per_page
            need = (item.known is None) + math.ceil(item.rows / page) + item.checks
            if item.rows <= most and (free is None or need <= free):
                item.promised = need
                return 0
            if item.rows > most:
                most = min(most, self.deepest)
            if free is None:
                return most
            if not item.first:
                return most if item.rows > most and free >= 2 + math.ceil(most / page) else None
            # Spend what is left on a smaller range: one request to cut, one to count.
            if (rows := min(most, self.deepest, (free - 2) * page)) > 0:
                return rows
            if any(r.running for r in self.queue):
                return None
        raise WeclappBudgetExceededError("requests")

    def _split(self, item: _Range, rows: int) -> None:
        """Cut ``rows`` rows off the lower end of ``item``."""
        try:
            cut = self._nth(item.low, item.high, rows)
        except WeclappAPIError as exc:
            if exc.status_code is None or exc.status_code < 400 or exc.status_code in _FINAL:
                raise
            if not self._shallower(rows, straight=exc.status_code >= 500):
                exc.add_note(self._depth_hint(rows))
                raise
            return
        if cut is None:
            if not item.first:
                item.patient = True  # The first range has a right to the requests this takes.
                return
            count = self._count(item.low, item.high)
            if count >= rows:
                if not self._shallower(rows):
                    raise WeclappRangeError(self._depth_hint(rows))
                return
            if item.attempt >= self.query.attempts:
                raise self._unconfirmed()
            parts = [
                _Range(item.low, item.high, known=count, attempt=item.attempt + 1, most=item.most)
            ]
        elif cut == item.high:
            parts = [_Range(item.low, cut, known=rows, attempt=item.attempt, most=item.most)]
        else:
            attempt = 1 if item.high is None else item.attempt
            parts = [
                _Range(item.low, cut, known=rows, attempt=item.attempt, most=item.most),
                _Range(cut, item.high, max(0, item.rows - rows), attempt=attempt),
            ]
        self._replace(item, parts)

    def _shallower(self, page: int, *, straight: bool = False) -> bool:
        """Ask for lower page numbers from now on; ``False`` if one page of rows is reached."""
        if page <= self.per_page:
            return False
        self.deepest = self.per_page if straight else max(self.per_page, page // 2)
        return True

    def _depth_hint(self, page: int) -> str:
        return (
            f"weclapp gave no usable answer to page={page} with pageSize=1 for "
            f"{self.query.path}, which finds the bound of a range; "
            "set block_rows to the highest page number it accepts"
        )

    # ------------------------------------------------------------ worker threads
    def _work(self, item: _Range) -> _Outcome:
        lane = self.guard.lanes.lane = _Lane(self, item)
        outcome: _Outcome | None = None
        try:
            outcome = self._load(item, lane)
        except _GiveWay:
            outcome = _Later()
        except _NoRoom:
            # The first range handles this itself, see _page.
            outcome = _Later()
        except BaseException:
            self.failed = True
            raise
        finally:
            del self.guard.lanes.lane
            with self.lock:
                item.promised = item.loading = 0
                if not isinstance(outcome, _Read):
                    item.kept = 0
                    item.again = item.first
        return outcome

    def _load(self, item: _Range, lane: _Lane) -> _Outcome:
        before = item.known
        if before is None:
            before = self._count(item.low, item.high)
            if before > self._most(item) or not self._reserve(item, before):
                return _Resize(before, item.most)
        rows: list[JsonDict] = []
        cursor = item.low
        # Neither a count nor a short page ends a range: only its last id or an empty page.
        while cursor != item.high:
            page = self._page(cursor, item, lane, len(rows))
            if page is None:
                return _Resize(before, len(rows))
            if not page:
                break
            rows += page
            cursor = _row_id(page[-1])
            if len(rows) > before:
                break
            if not self._learn(item, len(page), len(rows), before, ended=cursor == item.high):
                return _Resize(before, item.most)
            if len(rows) < before:
                limit = self.first_bytes if item.first else self.later_bytes
                if item.kept * before > limit * len(rows):
                    return _Resize(before, self._room(item.kept / len(rows)))
        if len(rows) == before == self._count(item.low, item.high):
            return _Read(rows)
        if not rows:
            return _Differs(None, before)
        # Split off the settled part of an open end, or halve a closed range.
        cut = cursor if item.high is None else _row_id(rows[(len(rows) - 1) // 2])
        return _Differs(cut, len(rows))

    def _reserve(self, item: _Range, rows: int) -> bool:
        """Reserve the requests for ``rows`` more rows; whether there are enough of them."""
        with self.lock:
            need = math.ceil(rows / self.per_page) + item.checks
            free = self.free()
            enough = free is None or need <= free + item.promised
            if enough or item.first:
                item.promised = need
            return enough

    def _learn(self, item: _Range, page: int, rows: int, before: int, *, ended: bool) -> bool:
        """Note what a page shows about the server; whether the range can go on."""
        with self.lock:
            if page < self.page_size and rows < before and not ended:
                self.per_page = page
            else:
                self.per_page = min(self.page_size, max(self.per_page, page))
            self.row_bytes = item.kept / rows
            enough = self._reserve(item, before - rows)
            self.learned = True
        self.wake.set()
        return enough

    def _bounds(self, low: int, high: int | None) -> dict[str, Any]:
        bounds = {**self.query.filters, "id-gt": str(low)}
        if high is not None:
            bounds["id-le"] = str(high)
        return bounds

    def _get(self, path: str, params: Mapping[str, Any]) -> Any:
        """The ``result`` of one read."""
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
        return payload["result"]

    def _count(self, low: int, high: int | None) -> int:
        path = f"{self.query.path}/count"
        total = self._get(path, self._bounds(low, high))
        if type(total) is not int or total < 0:
            raise WeclappRangeError(f"weclapp sent an invalid count for {path}")
        return total

    def _nth(self, low: int, high: int | None, number: int) -> int | None:
        """Id of the ``number``-th row above ``low``: that many rows lie up to this id."""
        params = {**self._bounds(low, high), "properties": "id", "sort": "id"}
        rows = self._get(self.query.path, {**params, "page": number, "pageSize": 1})
        if not isinstance(rows, list) or len(rows) > 1:
            raise WeclappRangeError(f"weclapp ignored the page size for {self.query.path}")
        if not rows:
            return None
        key = _row_id(rows[0])
        if key <= low or (high is not None and key > high):
            raise WeclappRangeError(f"weclapp sent rows of {self.query.path} outside the range")
        return key

    def _page(self, low: int, item: _Range, lane: _Lane, held: int) -> list[JsonDict] | None:
        """The next rows above ``low``, or ``None`` if they do not fit beside the ``held`` ones."""
        while True:
            size = self.page_size
            params = {
                **self._bounds(low, item.high),
                **self.query.listing,
                "sort": "id",
                "page": 1,
                "pageSize": size,
            }
            first = item.first
            lane.weighs = True
            try:
                rows = self._get(self.query.path, params)
            except WeclappResponseTooLargeError as exc:
                if isinstance(exc, _NoRoom):
                    if not first:
                        raise
                    if held:
                        return None
                if size == 1:
                    raise WeclappResponseTooLargeError(exc.limit) from None
                with self.lock:
                    self.page_size = max(1, min(self.page_size, size // 2))
                    self.per_page = min(self.per_page, self.page_size)
                continue
            finally:
                lane.weighs = False
            self._check_rows(rows, low, item.high)
            lane.keep()
            return cast("list[JsonDict]", rows)

    def _check_rows(self, rows: Any, low: int, high: int | None) -> None:
        begin, end = self.query.window
        previous = low
        valid = isinstance(rows, list)
        for row in rows if valid else ():
            key = _row_id(row)
            valid = previous < key and (high is None or key <= high)
            if valid and (begin, end) != (None, None):
                stamp = row.get(self.query.window_field)
                if type(stamp) is not int:
                    raise WeclappRangeError(
                        f"weclapp sent a row of {self.query.path} without a timestamp in "
                        "window_field, so its place in the window cannot be checked"
                    )
                valid = (begin is None or begin <= stamp) and (end is None or stamp <= end)
            if not valid:
                break
            previous = key
        if not valid:
            raise WeclappRangeError(
                f"weclapp sent rows of {self.query.path} outside the requested range, "
                "window or order"
            )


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
