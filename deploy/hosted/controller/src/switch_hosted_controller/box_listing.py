"""Every box's StatefulSet in one LIST, for the passes that look at every box.

The scaler's full round and the operator's update pass each used to read each box's `box` StatefulSet by name: one
call per box, 10,000 calls a pass at that many boxes. With the cluster's `list` on StatefulSets (label
`app=switch-box`), a pass reads them all at once instead:

- **From the API server's cache** (`resourceVersion=0`), never a quorum read of etcd. A cached list can be a moment
  behind, which is fine: it only decides what to look at, and every write still re-reads its one box by name just
  before it (the scaler's scale, the update pass's image patch at the version read).
- **Read as it arrives, kept small.** Some API servers ignore `limit` with `resourceVersion=0` and send the whole list
  in one reply: 50,000 boxes are about half a gigabyte of JSON. The reply is parsed one item at a time as it streams
  in, and each box keeps only what the passes read: its replicas, ready replicas and each container's name and image.
  Boxes in the same state on the same images share one frozen object, so a snapshot of 50,000 boxes is a few MB.
- **On its own timer.** A snapshot is used for `every_s` before the next LIST (the scaler's rounds run every 10 s and
  list once a minute; the update pass, every minute, lists each pass). In the background, the next LIST is begun just
  before the read that will want it (by the last LIST's duration and a margin), so a pass gets a list seconds old,
  not one begun at the pass before it, and still never waits for it.
- **Backing off, never N GETs.** A LIST that fails (a 429, a 5xx, a timeout, a reply out of shape) is asked again
  after 30 s, doubling to 10 minutes. Meanwhile the last snapshot is used while it is younger than `stale_s`; past
  that, `read` raises `ListUnavailable` and the pass waits, rather than reading thousands of boxes one by one from an
  API server that is already struggling.
- **Today's cluster.** Until the cluster grants the `list`, it is refused (401 or 403): `read` answers None and the
  passes read box by box, as before. The LIST is asked again every `RETRY_REFUSED_S`, so a grant made later is
  picked up without a restart.

`mode` says how the last read was answered (`list`, `cached`, `stale`, `get`, `pending` or `off`), for each pass's log
line. A LIST failing for 10 minutes is an ALERT. With `background`, the LIST runs on a thread of its own, and a pass
never waits behind it: the scaler's starts and wakes, and the operator's claims, go on while 50,000 boxes are read.
"""

from __future__ import annotations

import codecs
import io
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from types import MappingProxyType
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import quote

from .box_names import KNOWN_BOX_NAMESPACE_RE

logger = logging.getLogger(__name__)

BOX = "box"
BOX_SELECTOR = "app=switch-box"
#: Objects per page, where the API server pages a cached list: a box StatefulSet is up to about 10 KB.
PAGE = 250
#: How long a socket read on the LIST may wait (the scaler's other calls are capped at 5 s).
PAGE_TIMEOUT_S = 30.0
#: The most pages one LIST follows, and the most boxes it holds: 400 pages of 250 is 100,000 boxes, twice the highest
#: box ceiling (50,000), so a server that never stops paging can't hold a pass for ever.
MAX_PAGES = 400
MAX_BOXES = PAGE * MAX_PAGES
#: How long after a refused LIST (no `list` grant yet) it is asked again.
RETRY_REFUSED_S = 600.0
#: After a failed LIST: the first wait before asking again, doubling to the longest.
BACKOFF_FIRST_S = 30.0
BACKOFF_MAX_S = 600.0
#: A LIST failing this long (since the last good one) is an ALERT, once until it lists again.
ALERT_AFTER_S = 600
#: In the background, how long the first `read` after starting waits for the first LIST, so the first pass after a
#: restart runs on it rather than being skipped (a LIST of 50,000 boxes takes several seconds). Past it, the pass
#: waits for the next, as before: never a read per box.
FIRST_WAIT_S = 30.0
#: In the background, the next LIST is begun this far ahead of the read that will next want one (the last LIST's
#: duration and a half, and this margin, at least `PREFETCH_MIN_LEAD_S`), so that read gets a list seconds old rather
#: than one begun at the read before it.
PREFETCH_MARGIN_S = 3.0
PREFETCH_MIN_LEAD_S = 5.0
#: How much of the reply is read at a time.
CHUNK = 64 * 1024

LIST_PATH = f"/apis/apps/v1/statefulsets?labelSelector={quote(BOX_SELECTOR)}&limit={PAGE}"
#: The first page from the API server's cache. A continued page carries only its token: the API server refuses a
#: `resourceVersion` beside `continue`.
FIRST_PATH = LIST_PATH + "&resourceVersion=0"

#: `open_list(path, timeout)`: the reply to a GET, as a stream to read (an HTTPError for a status from 300 up).
OpenList = Callable[[str, float], AbstractContextManager[IO[bytes]]]


class ListUnavailable(RuntimeError):
    """The LIST is backing off after a failure, and no snapshot young enough is left: the pass waits."""


class _Reply:
    """A list reply, read as it streams in: `items` yields each element of `items` as soon as it is whole, and
    `continue_token` is the page token, once the reply is read."""

    _decoder = json.JSONDecoder()

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._utf8 = codecs.getincrementaldecoder("utf-8")()
        self._buf = ""
        self._pos = 0
        self._eof = False
        self.continue_token = ""

    def _more(self) -> bool:
        if self._eof:
            return False
        chunk = self._stream.read(CHUNK)
        if self._pos:  # what was read is let go, so the buffer stays about a chunk long
            self._buf, self._pos = self._buf[self._pos :], 0
        if not chunk:
            self._eof = True
            self._buf += self._utf8.decode(b"", final=True)
            return False
        self._buf += self._utf8.decode(chunk)
        return True

    def _next(self) -> str:
        """The next character that isn't white space, not taken."""
        while True:
            while self._pos < len(self._buf) and self._buf[self._pos] in " \t\r\n":
                self._pos += 1
            if self._pos < len(self._buf):
                return self._buf[self._pos]
            if not self._more():
                raise ValueError("the list reply ended early")

    def _take(self, allowed: str) -> str:
        found = self._next()
        if found not in allowed:
            raise ValueError("not a list reply")
        self._pos += 1
        return found

    def _value(self) -> Any:
        self._next()
        while True:
            try:
                value, end = self._decoder.raw_decode(self._buf, self._pos)
            except json.JSONDecodeError:
                if self._more():
                    continue  # not whole yet
                raise ValueError("not a list reply") from None
            if end == len(self._buf) and not isinstance(value, (dict, list, str)) and self._more():
                continue  # a number or a word may go on in the next chunk
            self._pos = end
            return value

    def items(self) -> Iterator[Any]:
        self._take("{")
        if self._next() == "}":
            self._pos += 1
            return
        while True:
            key = self._value()
            if not isinstance(key, str):
                raise ValueError("not a list reply")
            self._take(":")
            if key == "items" and self._next() == "[":
                self._pos += 1
                if self._next() == "]":
                    self._pos += 1
                else:
                    while True:
                        yield self._value()
                        if self._take(",]") == "]":
                            break
            else:
                value = self._value()
                if key == "metadata" and isinstance(value, dict):
                    token = value.get("continue")
                    self.continue_token = token if isinstance(token, str) else ""
            if self._take(",}") == "}":
                return


class _Shapes:
    """One frozen object per box state and image set, shared by every box in it."""

    def __init__(self) -> None:
        self._seen: dict[Any, Any] = {}

    def _one(self, key: Any, make: Callable[[], Any]) -> Any:
        found = self._seen.get(key)
        if found is None:
            found = self._seen[key] = make()
        return found

    def containers(self, raw: Any) -> tuple[Mapping[str, Any], ...]:
        pairs = tuple(
            (str(c.get("name") or ""), str(c.get("image") or ""))
            for c in (raw if isinstance(raw, list) else ())
            if isinstance(c, dict)
        )
        return self._one(
            ("containers", pairs),
            lambda: tuple(MappingProxyType({"name": n, "image": i}) for n, i in pairs),
        )

    def box(
        self, replicas: int, ready: int, containers: tuple, init: tuple, pods: int = 0
    ) -> Mapping[str, Any]:
        template = self._one(
            ("template", id(containers), id(init)),
            lambda: MappingProxyType(
                {"spec": MappingProxyType({"containers": containers, "initContainers": init})}
            ),
        )
        return self._one(
            ("box", replicas, ready, pods, id(template)),
            lambda: MappingProxyType(
                {
                    "spec": MappingProxyType({"replicas": replicas, "template": template}),
                    # `replicas` here is the pods still there, a terminating one included.
                    "status": MappingProxyType({"readyReplicas": ready, "replicas": pods}),
                }
            ),
        )


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def slim(item: Any, shapes: _Shapes | None = None) -> tuple[str, Mapping[str, Any]] | None:
    """A box's StatefulSet as the passes read it: (its namespace, its replicas, ready replicas, pods still there and containers'
    names and images, in the StatefulSet's own shape, frozen). None for anything that isn't a box's `box` StatefulSet."""
    if not isinstance(item, dict):
        return None
    meta = item.get("metadata")
    if not isinstance(meta, dict) or meta.get("name") != BOX:
        return None
    namespace = meta.get("namespace")
    if not isinstance(namespace, str) or not KNOWN_BOX_NAMESPACE_RE.fullmatch(namespace):
        return None
    shapes = shapes if shapes is not None else _Shapes()
    spec = _object(item.get("spec"))
    pod = _object(_object(spec.get("template")).get("spec"))
    status = _object(item.get("status"))
    return namespace, shapes.box(
        _count(spec.get("replicas")),
        _count(status.get("readyReplicas")),
        shapes.containers(pod.get("containers")),
        shapes.containers(pod.get("initContainers")),
        _count(status.get("replicas")),
    )


def open_from_call(call: Callable[..., Any]) -> OpenList:
    """A stream over a client that answers parsed JSON (`call("GET", path)`), for clients without a streaming read."""

    def open_list(path: str, timeout: float) -> AbstractContextManager[IO[bytes]]:
        return io.BytesIO(json.dumps(call("GET", path)).encode())

    return open_list


class BoxLister:
    """Every box's StatefulSet in one LIST (`read`), or None to read box by box. See the module's notes.

    With `background`, the LIST runs on a thread of its own and `read` never waits for it: it answers from the last
    finished list, so a pass that starts or wakes a box never waits behind several seconds of reading 50,000 boxes.
    Only the very first `read` waits for the first LIST, up to `first_wait_s`, so the first pass after a restart isn't
    skipped; past that it raises ListUnavailable and the pass waits for the next."""

    def __init__(
        self,
        open_list: OpenList,
        clock: Callable[[], float] = time.monotonic,
        every_s: float = 0.0,
        stale_s: float = 0.0,
        timeout: float = PAGE_TIMEOUT_S,
        background: bool = False,
        first_wait_s: float = FIRST_WAIT_S,
        schedule: Callable[[float, Callable[[], None]], None] | None = None,
    ):
        self._open = open_list
        self._clock = clock
        self._every_s = every_s
        self._stale_s = stale_s
        self._timeout = timeout
        self._background = background
        self._first_wait_s = first_wait_s
        self._served = False  # whether any `read` has been answered yet
        # In the background: when to begin the next LIST ahead of the read that wants it (`_plan_next`).
        self._schedule = schedule if schedule is not None else _timer
        self._last_read: float | None = None
        self._gap: float | None = None  # between the last two reads
        self._duration = 0.0  # of the last LIST
        self._planned = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._refused_at: float | None = None
        self._snapshot: dict[str, Mapping[str, Any]] | None = None
        self._read_at = 0.0
        self._fresh = False
        self._failures = 0
        self._failing_since: float | None = None
        self._retry_at = 0.0
        self._alerted = False
        self.mode = ""

    def read(self) -> dict[str, Mapping[str, Any]] | None:
        """Every box namespace's `box` StatefulSet, slimmed (`slim`), by namespace; the same dict until the next
        LIST, so a caller may replace an entry it read again by name. None while the cluster refuses the LIST: read
        box by box. Raises ListUnavailable while the LIST backs off with no snapshot young enough, or, in the
        background, before the first LIST has finished."""
        now = self._clock()
        with self._lock:
            start = self._due(now) and (self._thread is None or not self._thread.is_alive())
            if start and self._background:
                self._thread = threading.Thread(
                    target=self._refresh, args=(now,), name="box-list", daemon=True
                )
                self._thread.start()
        if start and not self._background:
            self._refresh(now)
        if self._background and not self._served and self._snapshot is None:
            # The first pass since starting: worth a few seconds' wait for the first LIST, not a skipped pass.
            self.wait(self._first_wait_s)
        self._served = True
        if self._background and self._every_s > 0:
            self._plan_next(now)
        return self._serve(now)

    def _plan_next(self, now: float) -> None:
        """Begin the next LIST just before the read that will want it: reads come about every `_gap` apart, and the
        snapshot is due again `every_s` after its LIST began. Without this, a read in the background gets the list
        begun at the read before it (a minute old, for a pass a minute apart)."""
        if self._last_read is not None and now > self._last_read:
            self._gap = now - self._last_read
        self._last_read = now
        if self._planned:
            return
        with self._lock:
            base = self._read_at if self._snapshot is not None else now
        gap = self._gap or self._every_s
        due = base + self._every_s
        reads = max(1, -(-(due - now) // gap))  # the first read at or after the snapshot is due
        lead = max(PREFETCH_MIN_LEAD_S, self._duration * 1.5 + PREFETCH_MARGIN_S)
        self._planned = True
        self._schedule(max(0.0, reads * gap - lead), self._prefetch)

    def _prefetch(self) -> None:
        """The planned LIST, begun now unless one is running, the LIST is refused or it's backing off."""
        self._planned = False
        now = self._clock()
        with self._lock:
            if self._refused_at is not None and now - self._refused_at < RETRY_REFUSED_S:
                return
            if now < self._retry_at or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._refresh, args=(now,), name="box-list", daemon=True
            )
            self._thread.start()

    @property
    def listed_at(self) -> float | None:
        """When the LIST behind the snapshot `read` last answered with began, on this lister's clock (a box written
        at or after it may be older in the snapshot than in the cluster); None without one."""
        with self._lock:
            return self._read_at if self._snapshot is not None else None

    def now(self) -> float:
        return self._clock()

    def wait(self, timeout: float | None = None) -> None:
        """Until the LIST running in the background, if any, has finished (for tests and a clean stop)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _due(self, now: float) -> bool:
        if self._refused_at is not None and now - self._refused_at < RETRY_REFUSED_S:
            return False
        if self._snapshot is not None and now - self._read_at < self._every_s:
            return False
        return now >= self._retry_at

    def _refresh(self, started: float) -> None:
        """One LIST, its outcome kept for `_serve`. Never raises."""
        try:
            snapshot = self._list()
            self._duration = max(0.0, self._clock() - started)
        except HTTPError as error:
            if error.code in (401, 403):
                with self._lock:
                    if self._refused_at is None:
                        logger.info(
                            "Box StatefulSets can't be listed (%s): reading them box by box.",
                            error.code,
                        )
                    self._refused_at, self._snapshot = started, None
                return
            self._failed(started, str(error.code), _retry_after(error))
            return
        except Exception as error:  # a timeout, a dropped connection, a reply out of shape
            self._failed(started, type(error).__name__, None)
            return
        with self._lock:
            if self._refused_at is not None or self._failures:
                logger.info("Box StatefulSets are listed again in one read.")
            self._refused_at, self._failures, self._failing_since = None, 0, None
            self._retry_at, self._alerted = 0.0, False
            self._snapshot, self._read_at, self._fresh = snapshot, started, True

    def _failed(self, started: float, why: str, retry_after: float | None) -> None:
        with self._lock:
            self._failures += 1
            if self._failing_since is None:
                self._failing_since = self._read_at if self._snapshot is not None else started
            wait = min(BACKOFF_FIRST_S * 2 ** (self._failures - 1), BACKOFF_MAX_S)
            if retry_after is not None:
                wait = min(max(wait, retry_after), BACKOFF_MAX_S)
            self._retry_at = started + wait
        logger.warning("Box StatefulSets list failed (%s): asked again in %.0fs.", why, wait)

    def _serve(self, now: float) -> dict[str, Mapping[str, Any]] | None:
        with self._lock:
            if self._refused_at is not None:
                return self._answer("get", None)
            snapshot, age = self._snapshot, now - self._read_at
            if (
                self._failures
                and not self._alerted
                and self._failing_since is not None
                and now - self._failing_since >= ALERT_AFTER_S
            ):
                self._alerted = True
                logger.error(
                    "Box StatefulSets ALERT: the box list has been unreadable for over %d minutes; what needs it"
                    " waits.",
                    ALERT_AFTER_S // 60,
                )
            if snapshot is not None and self._fresh:
                self._fresh = False
                return self._answer("list", snapshot)
            if snapshot is not None and age < self._every_s:
                return self._answer("cached", snapshot)
            if snapshot is not None and age <= self._stale_s:
                return self._answer("stale" if self._failures else "cached", snapshot)
            self._answer("off" if self._failures else "pending", None)
        raise ListUnavailable("the box StatefulSets list isn't ready")

    def _answer(
        self, mode: str, snapshot: dict[str, Mapping[str, Any]] | None
    ) -> dict[str, Mapping[str, Any]] | None:
        """Logs each change of how the boxes are read (never between a fresh LIST and its reuse), then answers."""
        usual = ("list", "cached")
        if mode != self.mode and not (mode in usual and self.mode in usual):
            logger.info("Box StatefulSets read: %s.", mode)
        self.mode = mode
        return snapshot

    def _list(self) -> dict[str, Mapping[str, Any]]:
        """Every page, from the first. A page token that expired mid-read (410) starts the LIST again, once."""
        for attempt in (1, 2):
            shapes = _Shapes()
            found: dict[str, Mapping[str, Any]] = {}
            token = ""
            try:
                for _ in range(MAX_PAGES):
                    path = (LIST_PATH + f"&continue={quote(token)}") if token else FIRST_PATH
                    with self._open(path, self._timeout) as stream:
                        reply = _Reply(stream)
                        for item in reply.items():
                            box = slim(item, shapes)
                            if box is not None:
                                found[box[0]] = box[1]
                                if len(found) > MAX_BOXES:
                                    raise ValueError("too many boxes")
                    token = reply.continue_token
                    if not token:
                        return found
                raise ValueError("too many pages")
            except HTTPError as error:
                if error.code != 410 or attempt == 2 or not token:
                    raise
        raise AssertionError("unreachable")


def _timer(delay: float, job: Callable[[], None]) -> None:
    timer = threading.Timer(delay, job)
    timer.daemon = True
    timer.start()


def _retry_after(error: HTTPError) -> float | None:
    """A 429's or 503's `Retry-After`, in seconds, when it says one."""
    raw = error.headers.get("Retry-After") if error.headers is not None else None
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None
