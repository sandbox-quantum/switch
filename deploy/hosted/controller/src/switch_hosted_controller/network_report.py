"""`switch-network-report`: where each box connects, summed per minute and sent to Core.

Runs beside squid, in squid's pod. squid writes one line per request it handles to a file in the pod's own log
folder (`access_log stdio:/var/log/squid/box.log logformat=switch_box`, flushed per line), and this follows it,
keeping the file short: past `TRUNCATE_AT` bytes, read to the end, it empties the file (squid appends, so its next
line starts at the top again). Not squid's UDP log module: that holds lines until about 1400 bytes have built up,
whatever `buffered_logs` says, so a quiet box's requests would arrive minutes late.

Every `WINDOW_S` this sends Core one report for the whole cluster (`POST /gateway/hosted-network/report`, on its own
bearer): per box, its totals, how many distinct hosts it reached and its `MAX_HOSTS` busiest hosts by bytes. Core
turns each box's entry into one security log line, so the box cluster costs Core one small request a minute and the
log one line per box per minute.

No hostname leaves this process in a report, not even hashed: a host is named in the report by a random id (`h-` and 8 hex
digits) this process gives it the first time it sees it and keeps only in memory (`HostIds`), so the same host keeps
its id while this process runs and gets a new one after a restart. Another squid replica's reporter has its own ids.

squid's line (`switch_box`): `<epoch> <login> <squid status>/<http status> <host> <port> <bytes up> <bytes down>
<category>`. A refusal is squid's `TCP_DENIED` other than a 407: a 407 asks the client for its proxy login, which it
then sends. `<category>` is the request's host category and what the operator's policy gave it (squid's
`switch_category` note, from the operator's host rules in the egress settings), `<policy>:<category>` with the policy `block`, `watch` or `allow`,
or `-` for none; each category is counted per box and host, with its policy (`categories`). A box's
agents log in as `box-<id>` and its controller as `box-<id>-ctl` (`egress_lists.BoxEgress`); both count for the box.
A line without a box login (refused before any box's rule) is counted as unattributed.

**Threat-list hits are the one exception** (`Halter`). A request squid refused under a category whose policy is `halt`
(a threat list: the feed of malicious domains in squid's own config, or the DNS Firewall's answers, which the host
rules recognise by address) is posted to Core at once, not summed: `POST /gateway/hosted-network/threat` with the
box's squid id, the host and the list, on a second bearer of the reporter's own (`egress_threat_token`). Core
suspends the box's owner as the operator and stops the box, and records the hit; its security line pages. A hit is
also logged here, by box id, host and list, and nothing else ever is. A hit that can't be halted (no box login,
Core refusing it, Core unreachable, no credential) is logged as an `Egress threat ALERT` line, which pages from the
box cluster's own logs. A hit for the same box, host and list as one Core took, or refused for good, in the last
`HALT_QUIET_S` isn't sent or alerted on again.

If Core can't be reached, the window's sums are kept and merged into the next one, and older ones beyond that are
dropped and counted (`dropped_windows`), so a long outage costs memory for one window, not one per minute.

Settings (its container):

- `SWITCH_NETWORK_REPORT_CORE_URL`: Core, https only.
- `SWITCH_NETWORK_REPORT_TOKEN_FILE`: the reporter's own Core credential (`network_report_token`), read on every call.
- `SWITCH_NETWORK_REPORT_CORE_CA`: when set, the only CA trusted for Core.
- `SWITCH_NETWORK_REPORT_THREAT_TOKEN_FILE`: the reporter's second Core credential (`egress_threat_token`), for
  threat-list hits alone, read on every call. Unset, the reporter still runs (its reports go on), logs a loud
  warning at start, and logs each hit as an `Egress threat ALERT ... (no credential, not halted)`, once per
  `HALT_QUIET_S` for the same box, host and list. A missing or empty file at a hit is an `Egress threat ALERT`.
- `SWITCH_NETWORK_REPORT_FILE`: the file squid writes the lines to (default `/var/log/squid/box.log`).

Neither credential nor the Core URL is ever logged, and no host either, but a threat-list hit's.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import ssl
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import Request

from .box_operator_main import opener, read_token
from .workers_main import WorkersConfigError, check_core_url

logger = logging.getLogger(__name__)

PREFIX = "SWITCH_NETWORK_REPORT_"
WINDOW_S = 60.0
MAX_HOSTS = 10  # Core's own limit per box
MAX_HOST_IDS = 100_000  # past it, every host gets a new id
MAX_BOXES = 60_000  # per window, above the box ceiling's limit; past it, a box's requests count as unattributed
# A window is sent in posts of at most this many boxes (Core's own limit per post) and this many bytes, so a large
# one is never one huge body: under the 1 MiB a proxy in front of Core may allow by default.
POST_MAX_BOXES = 2000
POST_MAX_BYTES = 512 * 1024
MAX_HOSTS_TRACKED = 5000  # per box per window; beyond it, a new host counts but isn't kept
CALL_TIMEOUT_S = 10.0
DEFAULT_FILE = "/var/log/squid/box.log"
TRUNCATE_AT = 8 * 1024 * 1024
POLL_S = 1.0

# `box-<id>` and `box-<id>-ctl`, where <id> is `box-k1-<16 hex>` (box-keyed) or `k1-<16 hex>` (person-keyed).
LOGIN_RE = re.compile(r"^box-((?:box-)?k1-[0-9a-f]{16})(?:-ctl)?$")
HOST_RE = re.compile(r"^[A-Za-z0-9.:\[\]_-]{1,253}$")
# A threat hit's host as Core takes it (`gateway/hosted_network.threat_host` in Core, which this must agree with): a
# name (an IPv4 address reads as one) or an IP literal, IPv6 bracketed or not; lower case.
THREAT_NAME_RE = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62}))*\.?$")
# A host category and its action, as squid tags a request with them (`switch_category`).
CATEGORY_RE = re.compile(r"^(block|halt|watch|allow):([a-z0-9][a-z0-9-]{0,31})$")
HALT = "halt"
REPORT_PATH = "/gateway/hosted-network/report"
THREAT_PATH = "/gateway/hosted-network/threat"
# A hit for the same box, host and list as one Core took, or refused for good, this long ago isn't sent again: the
# box is already being stopped and its owner suspended, or a person has been paged to act, and each hit Core records
# pages. The same goes for an alert about a hit that couldn't be sent at all (no credential, a host Core can't read).
HALT_QUIET_S = 600.0
MAX_PENDING_HALTS = 200
# Waits between attempts at a hit Core couldn't be reached for; the last repeats.
HALT_RETRY_S = (5.0, 15.0, 60.0)
HALT_POLL_S = 0.5
# Core's answers that won't change on a retry: refused (401), no such box (404), a hit it can't read (422), or past
# its limit of halts an hour (429, a person's to act on: it paged).
FINAL_STATUSES = frozenset({400, 401, 403, 404, 422, 429})


@dataclass
class Totals:
    requests: int = 0
    denied: int = 0
    bytes_up: int = 0
    bytes_down: int = 0
    # Requests by host category, each with the category's policy: {"malware": {"requests": 2, "policy": "block"}}.
    categories: dict[str, dict[str, Any]] = field(default_factory=dict)

    def add(self, other: Totals) -> None:
        self.requests += other.requests
        self.denied += other.denied
        self.bytes_up += other.bytes_up
        self.bytes_down += other.bytes_down
        for name, entry in other.categories.items():
            mine = self.categories.setdefault(name, {"requests": 0, "policy": entry["policy"]})
            mine["requests"] += entry["requests"]
            mine["policy"] = entry["policy"]  # the latest, should the policy change mid-window


@dataclass
class BoxWindow:
    totals: Totals = field(default_factory=Totals)
    hosts: dict[str, Totals] = field(default_factory=dict)
    # Hosts seen past MAX_HOSTS_TRACKED: counted in `distinct`, not kept.
    untracked_hosts: int = 0

    @property
    def distinct(self) -> int:
        return len(self.hosts) + self.untracked_hosts


@dataclass
class Window:
    boxes: dict[str, BoxWindow] = field(default_factory=dict)
    unattributed: int = 0
    lines: int = 0
    # Lines that weren't a `switch_box` line, by how many fields they had: a squid whose format changed shows up
    # in the reporter's log (counts only, never a line's content).
    unreadable: dict[int, int] = field(default_factory=dict)

    def empty(self) -> bool:
        return not self.boxes and not self.unattributed


def parse(line: str) -> tuple[str | None, str, Totals] | None:
    """(box id or None, host:port, one request's totals) from one `switch_box` line; None for a line that isn't
    one."""
    parts = line.split()
    if len(parts) != 8:
        return None
    _, login, status, host, port, up, down, category = parts
    try:
        bytes_up, bytes_down = int(up), int(down)
    except ValueError:
        return None
    if not HOST_RE.fullmatch(host) or not port.isdigit():
        return None
    matched = LOGIN_RE.fullmatch(login)
    code, _, http = status.partition("/")
    denied = (code == "TCP_DENIED" and http != "407") or code == "NONE_NONE"
    tagged = CATEGORY_RE.fullmatch(category)
    return (
        matched.group(1) if matched else None,
        f"{host}:{port}",
        Totals(
            1,
            1 if denied else 0,
            max(bytes_up, 0),
            max(bytes_down, 0),
            {tagged.group(2): {"requests": 1, "policy": tagged.group(1)}} if tagged else {},
        ),
    )


class Aggregator:
    """The open window, safe to add to from the reading thread while the sender takes it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._window = Window()

    def add_line(self, line: str) -> None:
        parsed = parse(line)
        with self._lock:
            self._window.lines += 1
            if parsed is None:
                fields = len(line.split())
                self._window.unreadable[fields] = self._window.unreadable.get(fields, 0) + 1
                return
            box, host, one = parsed
            if box is None:
                self._window.unattributed += 1
                return
            if box not in self._window.boxes and len(self._window.boxes) >= MAX_BOXES:
                self._window.unattributed += 1
                return
            entry = self._window.boxes.setdefault(box, BoxWindow())
            entry.totals.add(one)
            if host in entry.hosts:
                entry.hosts[host].add(one)
            elif len(entry.hosts) < MAX_HOSTS_TRACKED:
                entry.hosts[host] = one
            else:
                entry.untracked_hosts += 1

    def take(self) -> Window:
        with self._lock:
            taken, self._window = self._window, Window()
        return taken


def threat_host(host: str) -> bool:
    """Whether Core takes `host` (already lower case) as a threat hit's host."""
    if len(host) > 253:
        return False
    if THREAT_NAME_RE.fullmatch(host):
        return True
    bracketed = host.startswith("[") and host.endswith("]")
    literal = host[1:-1] if bracketed else host
    try:
        address = ipaddress.ip_address(literal)
    except ValueError:
        return False
    return "%" not in literal and (not bracketed or address.version == 6)


@dataclass(frozen=True)
class ThreatHit:
    box: str | None  # None: no box's login on the line
    host: str
    list: str


def threat_hit(line: str) -> ThreatHit | None:
    """The hit on a `switch_box` line tagged `halt:<list>`, or None. squid's 407 (asking for the proxy login, which
    the client then sends) isn't one: the request that follows, with the login, is."""
    parts = line.split()
    if len(parts) != 8:
        return None
    _, login, status, host, _port, _, _, category = parts
    tagged = CATEGORY_RE.fullmatch(category)
    if tagged is None or tagged.group(1) != HALT or status == "TCP_DENIED/407":
        return None
    if not HOST_RE.fullmatch(host):
        return None
    matched = LOGIN_RE.fullmatch(login)
    return ThreatHit(matched.group(1) if matched else None, host.lower(), tagged.group(2))


@dataclass
class _Pending:
    hit: ThreatHit
    attempts: int = 0
    not_before: float = 0.0


class Halter:
    """Threat-list hits, posted to Core one at a time from its own thread, in the order squid logged them; a hit
    Core couldn't be reached for is tried again after `HALT_RETRY_S`, behind the others. With no `post` (the
    reporter has no threat credential) nothing is sent, and each hit is an ALERT."""

    def __init__(
        self,
        post: Callable[[Mapping[str, Any]], None] | None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._post = post
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: deque[_Pending] = deque()
        # When each (box, host, list) was last taken by Core, or settled without a halt (refused for good, or
        # alerted on): either way it is quiet for `HALT_QUIET_S`.
        self._quiet: dict[tuple[str, str, str], float] = {}

    def _settle(self, hit: ThreatHit) -> None:
        """Called with the lock held."""
        now = self._clock()
        self._quiet[(str(hit.box), hit.host, hit.list)] = now
        for key in [k for k, at in self._quiet.items() if at < now - HALT_QUIET_S]:
            del self._quiet[key]

    def add_line(self, line: str) -> None:
        hit = threat_hit(line)
        if hit is None:
            return
        if hit.box is None:
            logger.error(
                "Egress threat ALERT: a request with no box login asked for %s, on threat list %s; no box to halt.",
                hit.host,
                hit.list,
            )
            return
        key = (hit.box, hit.host, hit.list)
        unsent: str | None = None
        with self._lock:
            settled = self._quiet.get(key)
            if settled is not None and self._clock() - settled < HALT_QUIET_S:
                return
            if any(p.hit == hit for p in self._pending):
                return
            if self._post is None:
                unsent = "no credential, not halted"
            elif not threat_host(hit.host):
                unsent = "a host Core can't read, not halted"
            if unsent is not None:
                self._settle(hit)
                full = False
            elif len(self._pending) >= MAX_PENDING_HALTS:
                full = True
            else:
                full = False
                self._pending.append(_Pending(hit))
        if unsent is not None:
            logger.error(
                "Egress threat ALERT: box %s asked for %s, on threat list %s (%s); halt it by hand.",
                hit.box,
                hit.host,
                hit.list,
                unsent,
            )
            return
        if full:
            logger.error(
                "Egress threat ALERT: box %s asked for %s, on threat list %s, and %d hits are already waiting for "
                "Core; this one is dropped.",
                hit.box,
                hit.host,
                hit.list,
                MAX_PENDING_HALTS,
            )
            return
        logger.warning(
            "Egress threat: box %s asked for %s, on threat list %s; asking Core to halt it.",
            hit.box,
            hit.host,
            hit.list,
        )

    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def pump(self) -> bool:
        """Posts the first hit that's due, if any. True when one was tried."""
        now = self._clock()
        with self._lock:
            due = next((p for p in self._pending if p.not_before <= now), None)
            if due is None:
                return False
            self._pending.remove(due)
        hit = due.hit
        assert self._post is not None  # nothing is queued without it
        try:
            self._post({"box": hit.box, "host": hit.host, "list": hit.list})
        except HTTPError as error:
            if error.code in FINAL_STATUSES:
                with self._lock:
                    self._settle(hit)
                logger.error(
                    "Egress threat ALERT: Core refused to halt box %s for %s, on threat list %s (HTTP %d); halt it "
                    "by hand. Not sent again for %ds.",
                    hit.box,
                    hit.host,
                    hit.list,
                    error.code,
                    int(HALT_QUIET_S),
                )
                return True
            self._retry(due, f"HTTP {error.code}")
            return True
        except Exception as error:
            self._retry(due, type(error).__name__)
            return True
        with self._lock:
            self._settle(hit)
        logger.warning(
            "Egress threat: Core halted box %s for %s, on threat list %s.",
            hit.box,
            hit.host,
            hit.list,
        )
        return True

    def _retry(self, due: _Pending, why: str) -> None:
        wait = HALT_RETRY_S[min(due.attempts, len(HALT_RETRY_S) - 1)]
        due.attempts += 1
        due.not_before = self._clock() + wait
        with self._lock:
            self._pending.append(due)
        logger.error(
            "Egress threat ALERT: couldn't reach Core to halt box %s for %s, on threat list %s (%s, attempt %d); "
            "trying again in %ds.",
            due.hit.box,
            due.hit.host,
            due.hit.list,
            why,
            due.attempts,
            int(wait),
        )

    def run(self, stop: threading.Event, poll_s: float = HALT_POLL_S) -> None:
        while not stop.is_set():
            if not self.pump():
                stop.wait(poll_s)


class Lines(Protocol):
    def add_line(self, line: str) -> None: ...


class Both:
    """Each line to the window's sums and to the halter."""

    def __init__(self, aggregator: Aggregator, halter: Halter):
        self._aggregator = aggregator
        self._halter = halter

    def add_line(self, line: str) -> None:
        self._aggregator.add_line(line)
        self._halter.add_line(line)


def merge(into: Window, other: Window) -> None:
    """`other`'s sums added to `into`'s: an unsent window carried into the next."""
    into.unattributed += other.unattributed
    into.lines += other.lines
    for fields, count in other.unreadable.items():
        into.unreadable[fields] = into.unreadable.get(fields, 0) + count
    for box, theirs in other.boxes.items():
        ours = into.boxes.setdefault(box, BoxWindow())
        ours.totals.add(theirs.totals)
        ours.untracked_hosts += theirs.untracked_hosts
        for host, totals in theirs.hosts.items():
            if host in ours.hosts:
                ours.hosts[host].add(totals)
            else:
                ours.hosts[host] = totals


class HostIds:
    """A random id per host, for as long as this process runs; nothing derived from the name."""

    def __init__(self, token: Callable[[], str] = lambda: secrets.token_hex(4)):
        self._ids: dict[str, str] = {}
        self._token = token

    def of(self, host: str) -> str:
        found = self._ids.get(host)
        if found is not None:
            return found
        if len(self._ids) >= MAX_HOST_IDS:
            self._ids.clear()
        taken = set(self._ids.values())
        new = "h-" + self._token()
        while new in taken:
            new = "h-" + self._token()
        self._ids[host] = new
        return new


def _box_entry(box: str, entry: BoxWindow, ids: HostIds) -> dict[str, Any]:
    busiest = sorted(
        entry.hosts.items(), key=lambda kv: (-(kv[1].bytes_up + kv[1].bytes_down), kv[0])
    )[:MAX_HOSTS]
    return {
        "box": box,
        **vars(entry.totals),
        "distinct_hosts": entry.distinct,
        "hosts": [{"host": ids.of(host), **vars(totals)} for host, totals in busiest],
    }


def report_bodies(
    window: Window, window_s: float, dropped_windows: int, ids: HostIds
) -> list[tuple[dict[str, Any], list[str]]]:
    """The window as posts to Core, each with the boxes it names: at most `POST_MAX_BOXES` boxes and about
    `POST_MAX_BYTES` each. The first carries the window's unattributed requests and dropped windows; the others carry
    none, so Core never counts them twice. Always at least one."""
    seconds = max(1, min(3600, round(window_s)))
    posts: list[tuple[list[dict[str, Any]], list[str]]] = [([], [])]
    size = 0
    for box, entry in sorted(window.boxes.items()):
        line = _box_entry(box, entry, ids)
        line_size = len(json.dumps(line, separators=(",", ":"))) + 1
        boxes, names = posts[-1]
        if boxes and (len(boxes) >= POST_MAX_BOXES or size + line_size > POST_MAX_BYTES):
            posts.append(([], []))
            boxes, names = posts[-1]
            size = 0
        boxes.append(line)
        names.append(box)
        size += line_size
    return [
        (
            {
                "window_seconds": seconds,
                "boxes": boxes,
                "unattributed_requests": window.unattributed if i == 0 else 0,
                "dropped_windows": dropped_windows if i == 0 else 0,
            },
            names,
        )
        for i, (boxes, names) in enumerate(posts)
    ]


def report_body(
    window: Window, window_s: float, dropped_windows: int, ids: HostIds
) -> dict[str, Any]:
    """The whole window as one body (a window small enough for one post)."""
    return {
        "window_seconds": max(1, min(3600, round(window_s))),
        "boxes": [_box_entry(box, entry, ids) for box, entry in sorted(window.boxes.items())],
        "unattributed_requests": window.unattributed,
        "dropped_windows": dropped_windows,
    }


class CoreApi:
    def __init__(
        self,
        url: str,
        token_file: Path,
        context: ssl.SSLContext | None,
        path: str,
    ):
        self._url = check_core_url(url).rstrip("/") + path
        self._token_file = token_file
        self._ctx = context or ssl.create_default_context()

    def send(self, body: Mapping[str, Any]) -> None:
        req = Request(
            self._url,
            method="POST",
            data=json.dumps(body, separators=(",", ":")).encode(),
            headers={
                "Authorization": "Bearer " + read_token(self._token_file),
                "Content-Type": "application/json",
            },
        )
        with opener(self._ctx).open(req, timeout=CALL_TIMEOUT_S) as r:
            r.read()


class Reporter:
    """Sends a window every `window_s`; a window Core didn't take is merged into the next, once."""

    def __init__(
        self,
        aggregator: Aggregator,
        send: Callable[[Mapping[str, Any]], None],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._aggregator = aggregator
        self._send = send
        self._clock = clock
        self._carried: Window | None = None
        self._carried_s = 0.0
        self._dropped = 0
        self._last = clock()
        self._ids = HostIds()

    def tick(self) -> bool:
        """Takes the window and sends it with whatever was carried. True when Core took it."""
        now = self._clock()
        window = self._aggregator.take()
        window_s = now - self._last
        self._last = now
        if self._carried is not None:
            merge(window, self._carried)
            window_s += self._carried_s
        if window.unreadable:
            logger.warning(
                "Network lines not read: %s (fields: lines)",
                ", ".join(f"{n}: {c}" for n, c in sorted(window.unreadable.items())),
            )
        if window.empty() and not self._dropped:
            self._carried = None
            return True
        sent: set[str] = set()
        head_sent = False
        try:
            for body, names in report_bodies(window, window_s, self._dropped, self._ids):
                self._send(body)
                head_sent = True
                sent.update(names)
        except Exception as error:
            if head_sent:
                # Core took the first post (the unattributed and dropped counts) and the boxes before this one:
                # only the boxes after it are left.
                self._dropped = 0
                window = Window(boxes={b: e for b, e in window.boxes.items() if b not in sent})
            if self._carried is not None:
                # Already carried once: this window goes, and is counted.
                self._dropped += 1
                self._carried, self._carried_s = None, 0.0
            else:
                self._carried, self._carried_s = window, window_s
            logger.warning(
                "Network report not sent (%s); %d window(s) dropped so far.",
                type(error).__name__,
                self._dropped,
            )
            return False
        logger.info(
            "Network report sent: boxes=%d lines=%d unattributed=%d",
            len(window.boxes),
            window.lines,
            window.unattributed,
        )
        self._carried, self._carried_s, self._dropped = None, 0.0, 0
        return True


def follow(
    aggregator: Lines,
    path: Path,
    stop: threading.Event,
    poll_s: float = POLL_S,
    truncate_at: int = TRUNCATE_AT,
) -> None:
    """squid's lines as they're appended to `path`, from where the file ends when this starts. A file that got
    shorter (emptied by this, or by anyone) is read again from its start; one not there yet is waited for."""
    offset: int | None = None
    partial = b""
    while not stop.is_set():
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            offset, partial = 0, b""
            stop.wait(poll_s)
            continue
        if offset is None:
            offset = size
        if size < offset:
            offset, partial = 0, b""
        if size > offset:
            with path.open("rb") as f:
                f.seek(offset)
                data = f.read(size - offset)
            offset += len(data)
            *lines, partial = (partial + data).split(b"\n")
            for raw in lines:
                aggregator.add_line(raw.decode("utf-8", "replace"))
            if offset >= truncate_at and not partial:
                # Everything up to here is read. A line squid appends between the read and this is lost.
                with path.open("r+b") as f:
                    f.truncate(0)
                offset = 0
            continue
        stop.wait(poll_s)


def threat_halter(token_file: str | None, url: str, context: ssl.SSLContext | None) -> Halter:
    """The halter, posting to Core on the threat credential, or, without one, alerting on each hit."""
    if token_file:
        return Halter(CoreApi(url, Path(token_file), context, THREAT_PATH).send)
    logger.warning(
        "Network reporter has no threat credential (%sTHREAT_TOKEN_FILE unset): squid still refuses threat-list "
        "hosts and each hit is an Egress threat ALERT here, but no box is halted and no owner suspended.",
        PREFIX,
    )
    return Halter(None)


def main(environ: Mapping[str, str] | None = None) -> int:
    env = dict(os.environ if environ is None else environ)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        url = env[PREFIX + "CORE_URL"]
        token_file = Path(env[PREFIX + "TOKEN_FILE"])
        threat_token = env.get(PREFIX + "THREAT_TOKEN_FILE")
        check_core_url(url)
        path = Path(env.get(PREFIX + "FILE", DEFAULT_FILE))
    except (KeyError, ValueError, WorkersConfigError) as error:
        logger.error("Network reporter not started: bad setting (%s).", type(error).__name__)
        return 2
    ca = env.get(PREFIX + "CORE_CA")
    context = ssl.create_default_context(cafile=ca) if ca else None
    aggregator = Aggregator()
    reporter = Reporter(aggregator, CoreApi(url, token_file, context, REPORT_PATH).send)
    halter = threat_halter(threat_token, url, context)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    threading.Thread(
        target=follow, args=(Both(aggregator, halter), path, stop), daemon=True
    ).start()
    threading.Thread(target=halter.run, args=(stop,), daemon=True).start()
    logger.info(
        "Network reporter on: following squid's box lines, a report every %ds", int(WINDOW_S)
    )
    while not stop.wait(WINDOW_S):
        reporter.tick()
    reporter.tick()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
