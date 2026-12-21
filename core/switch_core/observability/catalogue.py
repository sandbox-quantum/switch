"""Every metric this server emits, and the attributes each may carry.

Nothing undeclared can be recorded — the registry rejects an unknown name or
attribute key. Two reasons, both sharper on a multi-tenant server:

**Cardinality.** A metric costs its number of distinct attribute combinations,
and the values that feel most natural to attach — room id, agent id, the raw
path — are unbounded. Declaring the permitted keys makes that a test failure
rather than an invoice.

**Disclosure.** Dashboards are read by people who are not entitled to a given
tenant's rows, so tenant attribution stays out of metrics. Tenant-attributed
reporting is a product-events concern (CHOO-2806) carried as log records.

Every attribute VALUE must come from a fixed set the code controls. Where that
cannot be guaranteed at the call site, it does not belong in a metric.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from switch_core.observability.otlp import SUB_MILLISECOND_BOUNDS_MS

MetricKind = Literal["sum", "gauge", "histogram"]

# A ceiling, not a target: crossing it means a call site is passing something
# unbounded, and the registry says so rather than absorbing it.
MAX_SERIES_PER_METRIC = 500


@dataclass(frozen=True)
class MetricSpec:
    name: str
    kind: MetricKind
    unit: str
    description: str
    attributes: frozenset[str] = field(default_factory=frozenset)
    # Histograms only, and only where the default set cannot resolve the
    # measurement: bounds are the resolution, and a histogram whose readings
    # all land in one bucket reports that bucket for ever. None means the
    # shared latency bounds, which suit anything measured in tens of
    # milliseconds and upwards.
    bounds: tuple[float, ...] | None = None


def _spec(
    name: str,
    kind: MetricKind,
    unit: str,
    description: str,
    *attributes: str,
    bounds: tuple[float, ...] | None = None,
) -> MetricSpec:
    return MetricSpec(
        name=name,
        kind=kind,
        unit=unit,
        description=description,
        attributes=frozenset(attributes),
        bounds=bounds,
    )


# ── HTTP ─────────────────────────────────────────────────────────────────────
# `route` is the template, never the resolved path. `status_class` is
# "2xx"/"4xx"/"5xx": the question is "are we failing", and the code is in the
# logs.
HTTP_REQUESTS = _spec(
    "switch.http.requests",
    "sum",
    "{request}",
    "HTTP requests served, by route and outcome.",
    "route",
    "method",
    "status_class",
)
HTTP_REQUEST_DURATION = _spec(
    "switch.http.request.duration",
    "histogram",
    "ms",
    "Wall time to serve an HTTP request. The agent event streams and the MCP "
    "mount are counted but not timed: they are held open for a wait the caller "
    "chooses. See `observability.http.UNTIMED_ROUTES`.",
    "route",
    "method",
)
# A gateway request answered without being served, because its caller
# (`caller`, 429), the budget of requests without a session (`anonymous`, 503)
# or the process (`process`, 503) had as many requests running as it may for
# longer than the request could wait, or because its body had not arrived in
# time once it had its turn (`slow_body`, 408) (`gateway/admission.py`).
GATEWAY_TURNED_AWAY = _spec(
    "switch.http.gateway_turned_away",
    "sum",
    "{request}",
    "Gateway requests answered without being served, because their caller "
    "(`caller`), the budget of requests without a session (`anonymous`) or "
    "the process (`process`) had as many running as it may for longer than "
    "they could wait, or because their body did not arrive in time "
    "(`slow_body`).",
    "reason",
)

# The long-lived gateway streams this process holds, by `kind` (`chat_events`,
# `chat_activity`, `changes`), counted from when each is accepted
# (`gateway/stream_caps.py`).
GATEWAY_STREAMS_OPEN = _spec(
    "switch.http.gateway_streams.open",
    "gauge",
    "{stream}",
    "Long-lived gateway streams (chats feed, activity feed, change notices) "
    "this process holds, by kind.",
    "kind",
)
# A long-lived gateway stream refused: its caller already held as many of that
# `kind` as it may, all opened too recently to close (`caller`, 429), or the
# process held as many streams as it may (`process`, 503).
GATEWAY_STREAMS_TURNED_AWAY = _spec(
    "switch.http.gateway_streams.turned_away",
    "sum",
    "{stream}",
    "Long-lived gateway streams refused, because their caller (`caller`) or "
    "the process (`process`) already held as many as it may.",
    "kind",
    "reason",
)
# A caller's oldest stream of a `kind`, closed to make room for a newer one of
# theirs past `GATEWAY_STREAMS_PER_CALLER`.
GATEWAY_STREAMS_CLOSED_FOR_NEWER = _spec(
    "switch.http.gateway_streams.closed_for_newer",
    "sum",
    "{stream}",
    "Long-lived gateway streams closed because their caller opened a newer one "
    "of the same kind past the limit.",
    "kind",
)

# A caller that kept repeating a refused request, answered 429 from memory
# (`refusal_breaker.py`). `route` is the template of the route that refused it.
HTTP_REFUSALS_THROTTLED = _spec(
    "switch.http.refusals_throttled",
    "sum",
    "{request}",
    "Requests answered 429 without being served, because the same caller had "
    "the same request refused repeatedly. By the route that refused it.",
    "route",
)

# ── Database ─────────────────────────────────────────────────────────────────
DB_POOL_IN_USE = _spec(
    "switch.db.pool.in_use",
    "gauge",
    "{connection}",
    "The most connections checked out of the pool at once since the last "
    "reading — a peak, not a snapshot. Exhaustion here is a burst that fills and "
    "drains the pool inside a few hundred milliseconds, which a value sampled "
    "once a minute would step straight over.",
)
DB_POOL_SIZE = _spec(
    "switch.db.pool.size",
    "gauge",
    "{connection}",
    "Connections the pool is holding.",
)
DB_POOL_OVERFLOW = _spec(
    "switch.db.pool.overflow",
    "gauge",
    "{connection}",
    "Connections open beyond the pool's nominal size.",
)
# The pool gauges say how full the pool got; this says when full stopped being
# enough. The pool queues rather than sheds when saturated, so a request that
# waited out `db_pool_timeout` without a connection is the failure a peak at the
# ceiling only implies. Counted on the request path, which is where every
# observed timeout has originated — auth resolves a token against the database
# before the handler runs, so a saturated pool surfaces there first. A
# background loop that times out is logged, not counted here.
DB_POOL_TIMEOUTS = _spec(
    "switch.db.pool.timeouts",
    "sum",
    "{timeout}",
    "Requests that gave up waiting for a pooled connection. Loud where a pool "
    "at its ceiling is only suggestive: this is a request that got no connection "
    "at all within the timeout.",
)
# How long a connection stayed borrowed, by who borrowed it. The peak above
# says the pool filled; this says which code was holding it. `caller` is the
# first switch_core function on the stack when the connection was handed out,
# as `module:function`, so the series count is bounded by the code, not the
# traffic. A hold far longer than the queries inside it is code awaiting
# something else with a connection in hand.
DB_POOL_HOLD_DURATION = _spec(
    "switch.db.pool.hold.duration",
    "histogram",
    "ms",
    "How long a pooled connection stayed checked out, by the code that "
    "borrowed it. Compare with query duration: a hold much longer than its "
    "queries is code waiting on something else while holding a connection.",
    "caller",
)
# The timeouts above count requests that waited the full `db_pool_timeout`;
# this is every wait, so a pool that makes requests queue for 200 ms shows up
# long before one makes them give up.
DB_POOL_WAIT_DURATION = _spec(
    "switch.db.pool.wait.duration",
    "histogram",
    "ms",
    "Time from asking the pool for a connection to getting one, including "
    "opening a new one when the pool grows. Requests that timed out are not "
    "here; they are counted in switch.db.pool.timeouts.",
    bounds=SUB_MILLISECOND_BOUNDS_MS,
)
# The pool gauges say whether connections are scarce; this says whether the
# database is slow, which is the other half and the one a slow request is
# usually about. `operation` is the statement's leading keyword mapped through
# a fixed table — never the statement, which is unbounded and carries literals.
DB_QUERY_DURATION = _spec(
    "switch.db.query.duration",
    "histogram",
    "ms",
    "Round trip for one statement, measured around the driver call. A "
    "statement that raised is not timed: a query that failed in four "
    "milliseconds is not evidence the database is fast. Not every statement "
    "the process runs — see `observability/query.py` for what is outside it, "
    "notably migrations and the message listener.",
    "operation",
    bounds=SUB_MILLISECOND_BOUNDS_MS,
)

# What the database itself reports, sampled by this server on a connection of
# its own rather than one from the pool above: the case worth seeing is the pool
# exhausted, when a pooled connection is the one thing a sampler cannot get.
# Only the server role's own sessions in its own database are counted, which is
# also all `pg_stat_activity` shows a role that is not a superuser.
DB_SERVER_CONNECTIONS = _spec(
    "switch.db.server.connections",
    "gauge",
    "{connection}",
    "Sessions the database holds for this server's role, by state, as of the "
    "last sample. `idle_in_transaction` is a connection checked out and held "
    "across work that is not a query, the usual way a pool runs dry. Counts "
    "every replica's sessions, not only this one's.",
    "state",
)
DB_SERVER_TRANSACTIONS = _spec(
    "switch.db.server.transactions",
    "sum",
    "{transaction}",
    "Transactions committed or rolled back in this server's database, from the "
    "database's own counters. Counts every client of the database, every "
    "replica included.",
)

# ── Message transport ────────────────────────────────────────────────────────
MESSAGES_SENT = _spec(
    "switch.messages.sent",
    "sum",
    "{message}",
    "Messages accepted into the room, counted after the write commits. "
    "`kind:ephemeral` is the exception: presence-like state is delivered live "
    "and never stored. `actor` is who wrote it: human, agent, system or bridge.",
    "kind",
    "actor",
)
MESSAGES_DELIVERED = _spec(
    "switch.messages.delivered",
    "sum",
    "{message}",
    "Messages handed to a client's handler. `actor` is who read it: agent, "
    "system or bridge. Never human, because a human actor reads nothing.",
    "kind",
    "actor",
)
SEND_FAILURES = _spec(
    "switch.messages.send_failures",
    "sum",
    "{failure}",
    "Sends that raised before the row was committed. Without this a database "
    "outage shows as an absence, which is what a quiet room looks like too. "
    "`actor` is who was writing.",
    "kind",
    "actor",
)
# The files the workspaces store (`delivery/media_limits.py`), as each was
# last measured at a post with files in this process. No workspace is named:
# the one past the threshold is named in the log.
MEDIA_STORED_BYTES_LARGEST = _spec(
    "switch.media.stored_bytes_largest",
    "gauge",
    "By",
    "The most file bytes one workspace stores, as last measured at a post "
    "with files. Compare with WORKSPACE_MEDIA_QUOTA_BYTES.",
)
MEDIA_WORKSPACES_NEAR_QUOTA = _spec(
    "switch.media.workspaces_near_quota",
    "gauge",
    "{workspace}",
    "Workspaces storing at least 80% of WORKSPACE_MEDIA_QUOTA_BYTES in files, "
    "as last measured at a post with files. Each is named in a warning log "
    "line when it crosses.",
)
# A message or room command a person or an agent sent that was refused before
# it reached the router (`delivery/send_limits.py`). `reason` is `too_long` or
# `rate_limited`; `actor` is `human` or `agent`.
MESSAGES_REFUSED = _spec(
    "switch.messages.refused",
    "sum",
    "{message}",
    "Messages and room commands a person or an agent sent that were refused "
    "before they were written: `reason:too_long` for one longer than "
    "MAX_MESSAGE_CHARS, `reason:rate_limited` for one sent faster than one "
    "sender's allowance (MESSAGE_RATE_BURST, MESSAGE_RATE_PER_SECOND), and "
    "for a post's files `reason:media_post_too_large`, "
    "`reason:media_rate_limited` or `reason:media_quota` "
    "(`delivery/media_limits.py`). The sender is told why. `actor` is who "
    "sent it: human or agent.",
    "reason",
    "actor",
)
DELIVERY_FAILURES = _spec(
    "switch.messages.delivery_failures",
    "sum",
    "{failure}",
    "Delivery-loop iterations that raised. The loop survives these by design, "
    "which is what makes them invisible without a counter. `actor` is whose "
    "loop it was.",
    "actor",
)
OBSERVER_FAILURES = _spec(
    "switch.messages.observer_failures",
    "sum",
    "{failure}",
    "Reports about a message that raised: the transport telling its observer "
    "after the commit, or the router reporting a message addressed to an agent "
    "once it has committed. The message is unaffected and only the report is lost, so these are "
    "caught by design and invisible without a counter. `actor` is who was "
    "writing or reading.",
    "actor",
)
DELIVERY_BACKLOG_SKIPPED = _spec(
    "switch.messages.backlog_skipped",
    "sum",
    "{message}",
    "Room rows a consumer resuming from its stored cursor stepped over because "
    "they were too old to act on (`transport/cursors.py`, BACKLOG_MAX_AGE): "
    "rows written while no process read for that client, past the cap. They "
    "stay in the room's history; the command replies and platform posts they "
    "would have caused were never made. `actor` is whose consumer it was.",
    "actor",
)
ROUTING_FAILURES = _spec(
    "switch.messages.routing_failures",
    "sum",
    "{failure}",
    "Work the router could not do for one agent while the message it was "
    "routing still went out: deciding whether the message is for the agent "
    "(`stage` decide), storing the agent's own event for it "
    "(`stage` store), a reply or report owed once it committed "
    "(`stage` after_commit), or deciding a multi-file post given up on "
    "(`stage` sweep). Each is caught so one agent cannot cost a room its "
    "message, which is what makes it invisible without a counter.",
    "stage",
)
DELIVERY_LAG = _spec(
    "switch.messages.delivery_lag",
    "histogram",
    "ms",
    "Age of a message when it reached a client's handler — whether the room is "
    "keeping up, measured per delivery rather than inferred from a queue. "
    "`actor` is who read it.",
    "kind",
    "actor",
)

# ── Shared room reads ────────────────────────────────────────────────────────
# The per-room cache of recent rows (`transport/room_cache.py`). Every value
# below comes from a fixed set in that module.
DELIVERY_CACHE_READS = _spec(
    "switch.delivery_cache.reads",
    "sum",
    "{read}",
    "A transport asking the room cache for the rows after its cursor. "
    "`outcome` is hit (served from memory), filled (served after waiting for "
    "the room's one read), or why it fell back to its own database read: "
    "behind (cursor below what is held), evicted (dropped while it waited, "
    "and the read it waited for could not answer it), "
    "unwatched, or gave_up.",
    "outcome",
)
DELIVERY_CACHE_FILLS = _spec(
    "switch.delivery_cache.fills",
    "sum",
    "{fill}",
    "Database reads made by the room cache on behalf of every member of a "
    "room. `outcome` is ok, failed, or discarded (the room was dropped while "
    "it read).",
    "outcome",
)
DELIVERY_CACHE_ROWS_READ = _spec(
    "switch.delivery_cache.rows_read",
    "sum",
    "{row}",
    "Rows the room cache read from the database. Against "
    "switch.messages.delivered, the number of deliveries each read served.",
)
DELIVERY_CACHE_EVICTIONS = _spec(
    "switch.delivery_cache.evictions",
    "sum",
    "{eviction}",
    "Rows or rooms the room cache let go of, by reason: bytes or rooms (the "
    "process-wide limits), rows or age (one room's), unwatched (its last "
    "member left), invalidated.",
    "reason",
)
DELIVERY_CACHE_BYTES = _spec(
    "switch.delivery_cache.bytes",
    "gauge",
    "By",
    "Estimated memory the room cache holds, against room_delivery_cache_max_bytes.",
)
DELIVERY_CACHE_ROOMS = _spec(
    "switch.delivery_cache.rooms",
    "gauge",
    "{room}",
    "Rooms the room cache holds rows for.",
)

# ── Bridges ──────────────────────────────────────────────────────────────────
# Both bridges report the same metrics. `bridge` is "collaboration" or
# "agent". For a collaboration bridge `platform` is one of the registered
# adapter types, bounded by the code; the agent bridge reports "switch",
# because agents speak Switch's own protocol. On the agent side an event in is
# an operation an agent called (`event` is the operation's name, bounded by the
# registry), an event out is one delivered on its stream, and a call is an
# operation's run.
BRIDGE_EVENTS_IN = _spec(
    "switch.bridge.events_in",
    "sum",
    "{event}",
    "Events accepted by a bridge: from a platform, or operations from an agent.",
    "bridge",
    "platform",
    "event",
)
BRIDGE_EVENTS_OUT = _spec(
    "switch.bridge.events_out",
    "sum",
    "{event}",
    "Relays attempted out through a bridge, to a platform or down an agent's "
    "stream — the denominator "
    "`switch.bridge.errors` is a fraction of.",
    "bridge",
    "platform",
    "kind",
)
BRIDGE_ERRORS = _spec(
    "switch.bridge.errors",
    "sum",
    "{error}",
    "Bridge operations that raised, by direction and `kind`: `auth` (the "
    "credentials invalid or revoked, a 401), `forbidden` (the credentials "
    "accepted but this chat or action refused: a 403, a bot removed from a "
    "chat, a missing scope), `rate_limited`, `not_found` (the channel or chat "
    "gone), `network` (unreachable, timed out), `platform_error` (a 5xx) or "
    "`other`. `bridge_name` is the collaboration bridge's display name, as on "
    "`switch.bridges.crashed`, so an alert can say which workspace; the agent "
    "bridge's is `switch`.",
    "bridge",
    "platform",
    "bridge_name",
    "direction",
    "kind",
)
BRIDGES_RUNNING = _spec(
    "switch.bridges.running",
    "gauge",
    "{bridge}",
    "Collaboration bridges with a live task, by platform. A configured bridge "
    "missing here has crashed — and without `platform` the total says how many "
    "died and never which, which is the first thing anyone asks.",
    "bridge",
    "platform",
)
BRIDGES_CRASHED = _spec(
    "switch.bridges.crashed",
    "gauge",
    "{bridge}",
    "1 for each configured collaboration bridge whose task has died, by "
    "platform and the bridge's display name; 0 once it runs again. The bridges "
    "health check says that one is down, this says which.",
    "platform",
    "bridge_name",
)
BRIDGE_CALL_DURATION = _spec(
    "switch.bridge.call.duration",
    "histogram",
    "ms",
    "Round trip for one outbound call to a collaboration platform. The bridge "
    "counters say whether relays are failing; this says whether they are "
    "arriving late, which is what a room that feels unresponsive actually is.",
    "bridge",
    "platform",
    "kind",
)
BRIDGE_THROTTLE_HELD = _spec(
    "switch.bridge.throttle.held",
    "histogram",
    "s",
    "How long a publication was held back by a platform rate limit, recorded "
    "each time one is refused for it. `delivery` separates a bot one tenant "
    "owns from a shared app bot, where one tenant's burst holds back every "
    "other tenant's — a rising `shared` reading is what says per-tenant "
    "fairness has started to matter.",
    "platform",
    "delivery",
    bounds=(1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)

# ── Messaging app installs ───────────────────────────────────────────────────
MESSAGING_EVENTS_IGNORED = _spec(
    "switch.messaging.events_ignored",
    "sum",
    "{event}",
    "Authentic webhook events from a workspace nobody installed the app into, "
    "on a platform where that is routine — a shared bot sitting in chats "
    'nobody claimed (`reason` "unowned") — and activity in a channel with no '
    "room from someone who is not a linked member, on a platform where anyone "
    "can reach the app and only a member's makes a room (`reason` "
    '"not_linked_member"). Counted rather than warned about so that the drops '
    "which are real losses, each reported where its cause is known, are not "
    "buried.",
    "platform",
    "reason",
)

# ── Agent protocol ───────────────────────────────────────────────────────────
# The agent-side counterpart to the delivery counters above. An event that
# reaches the buffer and is dropped before the agent reads it is the same class
# of loss as a delivery that raised, and until this existed only one of the two
# was countable.
AGENT_EVENTS_DROPPED = _spec(
    "switch.agent.events_dropped",
    "sum",
    "{event}",
    "Agents' own events (`agent_events` rows) deleted once older than the "
    'retention window. `reason` is always "retention". A client that resumes '
    "from before a deleted event is told it missed events in that room.",
    "reason",
)
# This histogram records how many events one read of an agent's events
# returned, or how many unaddressed messages one unread count found.
# `operation` is "read" or "unread".
AGENT_BUFFER_SCANNED = _spec(
    "switch.agent.buffer.scanned",
    "histogram",
    "{event}",
    "Events one read of an agent's events returned, or unaddressed messages one "
    "unread count found. A read never returns more than its limit.",
    "operation",
    bounds=(0.0, 10.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 1500.0, 2000.0),
)
AGENT_BUFFER_SCAN_DURATION = _spec(
    "switch.agent.buffer.scan.duration",
    "histogram",
    "ms",
    "Wall time of one buffer read or unread count. A read runs on every pass "
    "of a connection's delivery loop, an unread count on every addressed event "
    "it delivers.",
    "operation",
    bounds=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 100.0),
)
# `reason` is from a fixed set the refusal sites choose: `transport_removed` is
# a client still asking for the retired event stream, the one way to see old
# clients that never manage to connect at all.
AGENT_CONNECTIONS_REFUSED = _spec(
    "switch.agent.connections_refused",
    "sum",
    "{connection}",
    "Agent connections refused on opening, by reason: transport_removed (an "
    "old client asking for the event stream), protocol (no agent-protocol "
    "revision in common), unauthorized (no valid credential), other.",
    "reason",
)
# An agent or controller connection told to open again later because this
# process was already opening as many as it takes at once (`open_gate.py`).
# A burst of these is a reconnect storm being paced, after a pod went away.
AGENT_OPENS_DEFERRED = _spec(
    "switch.agent.opens_deferred",
    "sum",
    "{connection}",
    "Agent and controller connection opens refused with a time to come back, "
    "because this process was opening as many as it takes at once. By route: "
    "agent_socket, agent_event_stream, controller_open, controller_socket.",
    "route",
)
AGENT_REQUESTS_TURNED_AWAY = _spec(
    "switch.agent.requests_turned_away",
    "sum",
    "{request}",
    "Agent bridge requests answered at once without being served "
    "(`bridges/agent/admission.py`): their caller (`caller`) or the process "
    "(`process`) had as many running as it may for longer than they could "
    "wait, their agent held as many long polls as it may (`long_poll`), or "
    "the process was looking up as many unknown tokens as it may "
    "(`token_lookup`).",
    "reason",
)
AGENT_CONNECTIONS_EXPIRED = _spec(
    "switch.agent.connections_expired",
    "sum",
    "{connection}",
    "Agent connections closed on a lapsed heartbeat, whichever path noticed: "
    "the sweep, the next use of the dead connection, or its own event stream. "
    "A steady rate against a flat connection count is churn, which a gauge "
    "alone cannot show.",
)

# Agent controller connections, by what happened to one: `opened` (a fresh
# open on this process), `adopted` (a socket attaching here to a connection
# another process opened), `taken_over` (closed here because a newer
# connection replaced it through another process), and `closed` with the
# close code as `reason` (heartbeat_lapsed, taken_over, ...). These were
# info log lines, hundreds of thousands a day on pilot while controllers
# reconnected every few seconds; a rate is what says that is happening.
CONTROLLER_CONNECTIONS = _spec(
    "switch.controllers.connections",
    "sum",
    "{connection}",
    "Agent controller connection events, by event: opened, adopted, "
    "taken_over, closed (with the close code as reason). A steady rate "
    "against a flat count of controllers is reconnect churn.",
    "event",
    "reason",
)

# Every stream open, by what it was. `reattach` is a live connection whose
# socket came back; `after_lapse` and `after_close` are a connection id this
# process closed recently, coming back; `fresh` is one this process has never
# seen, which is a first connect or anything after a server restart. A burst
# of `after_lapse` is the reconnect storm the expiry counter only implies.
AGENT_CONNECTIONS_OPENED = _spec(
    "switch.agent.connections_opened",
    "sum",
    "{connection}",
    "Agent event streams opened, by kind: reattach, after_lapse, after_close or fresh.",
    "kind",
)

# ── Agents and clients ───────────────────────────────────────────────────────
# `client` is the declared artifact when the registry knows the name, else
# `other` or `unknown`. Never the declared version: the client chooses it.
# `transport` is `websocket`, `detached` (the stream dropped, and the
# connection waits out its heartbeat window), or `controller` (run by an
# agent controller, on that controller's connection).
AGENTS_CONNECTED = _spec(
    "switch.agents.connected",
    "gauge",
    "{agent}",
    "Agents holding a live protocol connection, by transport and client. An "
    "agent connected more than one way counts once under each, so summing "
    "across the attributes can exceed the number of agents.",
    "transport",
    "client",
)
CONSUMERS_RUNNING = _spec(
    "switch.consumers.running",
    "gauge",
    "{consumer}",
    "Room consumers with a live read loop. Actors that only write (a person on "
    "another platform) run no loop and are not counted. A collaboration "
    "bridge's workspace consumer counts under switch.bridges.running.",
)

# ── Service tokens ───────────────────────────────────────────────────────────
# `connector` is a catalog slug ("unknown" for a name the catalog does not
# hold) and `outcome` is "issued" or the reason code the request was refused
# with, both fixed sets (`connections/broker.py`). Not `service`: Datadog
# reserves that tag for the emitting service (switch-core). A steady stream of refusals from
# one agent, or issues well above one an hour per session, is worth a look.
SERVICE_TOKEN_REQUESTS = _spec(
    "switch.service_tokens.requests",
    "sum",
    "{request}",
    "Service token requests, by connector and outcome: issued, or the reason "
    "code the request was refused with.",
    "connector",
    "outcome",
)
# A GitHub grant placed again in a way that changed it: moved to another
# installation, or repositories gone missing or back. `trigger` is reconnect,
# token, check or sweep; `outcome` the grant's state after it (ok, partial,
# no_access). A run of partial or no_access after an App change is people
# reconnecting before the new App was installed where their agents work.
SERVICE_GRANT_PLACEMENTS = _spec(
    "switch.service_grants.placements",
    "sum",
    "{placement}",
    "GitHub grants placed again with a change, by trigger and the grant's "
    "state after it.",
    "trigger",
    "outcome",
)

# ── Process and runtime ──────────────────────────────────────────────────────
# What an infrastructure agent would report, and there is none deployed. Still
# useful once there is: the process knows things the node does not.
RUNTIME_MEMORY_RSS = _spec(
    "switch.runtime.memory_rss",
    "gauge",
    "By",
    "Resident set size of the server process.",
)
RUNTIME_CPU_SECONDS = _spec(
    "switch.runtime.cpu_seconds",
    "sum",
    "s",
    "CPU time consumed by the server process.",
    "mode",
)
RUNTIME_OPEN_FDS = _spec(
    "switch.runtime.open_fds",
    "gauge",
    "{file}",
    "Open file descriptors. Climbing without bound is a leak.",
)
RUNTIME_EVENT_LOOP_LAG = _spec(
    "switch.runtime.event_loop_lag",
    "gauge",
    "ms",
    "The longest the event loop was blocked since the last reading, measured "
    "by a probe that wakes every 100 ms. The server is single-threaded, so "
    "this is the one number that says whether anything is being starved.",
)
# Every stall the probe sees, not only the worst per interval: how often the
# loop blocks and for how long. Below the threshold is ordinary scheduling
# jitter and would only drown the stalls that matter.
RUNTIME_EVENT_LOOP_STALLS = _spec(
    "switch.runtime.event_loop_stalls",
    "histogram",
    "ms",
    "Event-loop stalls of 50 ms or more, by how long the loop was blocked. "
    "The count says how often, the buckets say how bad.",
    bounds=(50.0, 100.0, 200.0, 300.0, 500.0, 750.0, 1000.0, 2000.0, 5000.0),
)
# One per process start, so a restart lines up against everything else on a
# dashboard. The version is already on every series' resource.
RUNTIME_STARTS = _spec(
    "switch.runtime.starts",
    "sum",
    "{start}",
    "Process starts. A marker: deploys and restarts, to line up against "
    "reconnect bursts and pool peaks.",
)
RUNTIME_GC_COLLECTIONS = _spec(
    "switch.runtime.gc_collections",
    "sum",
    "{collection}",
    "Garbage collections, by generation.",
    "generation",
)
# Measured from inside the collector, so unlike the event-loop lag above it
# catches every pause, not only one that happens to overlap the sweep timer's
# wake. A full collection walks every tracked object with the interpreter lock
# held: on a large heap that freezes the event loop as surely as blocking code.
RUNTIME_GC_PAUSE = _spec(
    "switch.runtime.gc_pause",
    "histogram",
    "ms",
    "How long each garbage collection stopped the process, by generation. "
    "Generation 2 is the full collection, the one that grows with the heap.",
    "generation",
    bounds=(0.1, 0.5, 1.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0),
)

# ── Decision routing ─────────────────────────────────────────────────────────
# Auto-route asks a decision backend which agent, if any, should answer a
# person's untagged message (`decision/client.py`, `delivery/router.py`).
# `backend` is the kind of backend that was asked — `server_default`,
# `endpoint`, `haiku_anthropic`, `haiku_bedrock`, `self_hosted`, `gemini` or
# `machine` — never which endpoint, workspace or machine: those are per tenant
# and live in the decision record the router logs for each message. `model` is
# the model that answered, as the server's own decision service names it
# (`gemini-decision-1`, `claude-haiku-5-5`, ...; for `gemini`, the fallback's
# model when the fallback answered): a workspace's own endpoint is
# `workspace_endpoint` whatever it says, a decision with no answer is
# `unknown`, and a name that is not plain, or past the few a process keeps, is
# `other`
# (`decision.client.MAX_MODEL_LABELS`). `backend` says who was asked, `model`
# what answered: the server default is one backend whichever model it runs.
#
# `fallback` and `answered_by` come from the server's decision service's
# answer. `fallback` is its fallback outcome: `not_needed` (the default model
# answered before the fallback started), `won` (the fallback answered first),
# `lost` (the fallback started but the default answered first),
# `primary_failed` (the default failed and the fallback answered), `none` (no
# fallback is configured for the default), or `unknown` (no answer, a
# workspace's own endpoint, or a service that does not say). `answered_by` is
# the service's backend that answered (`bedrock_openai`, `bedrock`,
# `systemone`, ...; `other` for a name Switch does not know, `unknown` when
# there is no answer or the service does not say, `workspace_endpoint` for a
# workspace's own endpoint).
DECISION_LATENCY_BOUNDS_MS: tuple[float, ...] = (
    25.0,
    50.0,
    100.0,
    200.0,
    300.0,
    500.0,
    750.0,
    1000.0,
    1500.0,
    2000.0,
    3000.0,
    5000.0,
    10000.0,
    30000.0,
    120000.0,
)
DECISION_REQUESTS = _spec(
    "switch.decision.requests",
    "sum",
    "{decision}",
    "Decisions asked of a backend, by backend and outcome: `agent` (it picked "
    "one), `none` (it picked nobody, or its pick fell below the threshold) or "
    "`failed` (no usable answer). `model` is the model that answered, "
    "`answered_by` the decision service's backend that answered it, and "
    "`fallback` whether its fallback was needed and who won.",
    "backend",
    "model",
    "outcome",
    "fallback",
    "answered_by",
)
DECISION_FAILURES = _spec(
    "switch.decision.failures",
    "sum",
    "{failure}",
    "Decisions that got no usable answer, by backend and reason (`timeout`, "
    "`unreachable`, `error_status`, `bad_answer`, `key_unreadable`, "
    "`endpoint_refused`). `model` is `unknown` unless an answer came back.",
    "backend",
    "model",
    "reason",
)
# What a failed answer said went wrong behind the service, from the fixed
# `error_kind` the decision service sends. Anything else, including an
# endpoint that sends none, is `unknown`: the body is never read.
DECISION_BACKEND_ERRORS = _spec(
    "switch.decision.backend_errors",
    "sum",
    "{error}",
    "Failed answers by what the backend said went wrong behind it: the model "
    "server unreachable, timing out or erroring, the model not loaded, "
    "credentials missing, the upstream refusing, the model provider throttling "
    "the service (`throttled`), or `unknown`. No answer came "
    "back, so `model` is `unknown` (or `workspace_endpoint`).",
    "backend",
    "model",
    "kind",
)
DECISION_DURATION = _spec(
    "switch.decision.duration",
    "histogram",
    "ms",
    "Wall time of one decision request, measured by Switch around the whole "
    "request, failures included. Compare with switch.decision.model_time: the "
    "gap is the network and the backend's queue.",
    "backend",
    "model",
    bounds=DECISION_LATENCY_BOUNDS_MS,
)
DECISION_MODEL_TIME = _spec(
    "switch.decision.model_time",
    "histogram",
    "ms",
    "How long the backend says its model took for an answered decision. "
    "Missing for an endpoint that does not say.",
    "backend",
    "model",
    bounds=DECISION_LATENCY_BOUNDS_MS,
)
DECISION_CONFIDENCE = _spec(
    "switch.decision.confidence",
    "histogram",
    "1",
    "The backend's confidence in each answered decision, 0 to 1, for setting "
    "the threshold: how many answers fall just under it.",
    "backend",
    "model",
    bounds=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
)
# One per undecided message, however it ended — the one place every path meets
# (`MessageRouter._record_settled`). A message decided twice, after a lease
# lapsed or a restart, is counted once per attempt that settled it.
DECISION_SETTLED = _spec(
    "switch.decision.settled",
    "sum",
    "{message}",
    "Undecided messages by how they ended: `delivered`, `nobody_chosen`, "
    "`nobody_failed`, `triage`, `dropped_not_member`, `dropped_not_allowed`, "
    "`expired`, `settled_elsewhere` or `unavailable`.",
    "outcome",
)
DECISION_WAIT = _spec(
    "switch.decision.wait",
    "histogram",
    "ms",
    "Time from a person's message to it being settled, queueing included: "
    "what the person waited for an answer to start.",
    "outcome",
    bounds=DECISION_LATENCY_BOUNDS_MS,
)
# Sampled from the database by the decision sweep (`decision/pending_gauge.py`).
# Every replica reports the same server-wide value, so read these with max.
DECISION_PENDING = _spec(
    "switch.decision.pending",
    "gauge",
    "{message}",
    "Messages waiting for a decision, across the server. Every replica reports "
    "the same value: read with max, not sum.",
)
DECISION_PENDING_OLDEST_AGE = _spec(
    "switch.decision.pending.oldest_age",
    "gauge",
    "s",
    "Age of the oldest message waiting for a decision. Messages past the "
    "pending limit (two minutes by default) are dropped as expired. Read with "
    "max.",
)
DECISION_NOTICES = _spec(
    "switch.decision.notices",
    "sum",
    "{notice}",
    '"Auto-route is unavailable" notices posted to rooms (at most one an hour '
    "per room).",
)
# What happened to a person's message that tagged nobody, once per message,
# wherever the router settled it (`decision/untagged.py`): sent for a decision
# (`decided`), delivered by a rule (`follow_up`, `one_to_one`, `one_agent`),
# or not routed, with why: small talk, no text, a file with no caption, a
# room in Mentions only, or an auto-route room whose decisions the kill switch
# or the breaker held back (`gate_closed`).
DECISION_UNTAGGED = _spec(
    "switch.decision.untagged",
    "sum",
    "{message}",
    "People's untagged messages by what happened to them: `decided`, "
    "`follow_up`, `one_to_one`, `one_agent`, `skipped_small_talk`, "
    "`skipped_empty`, `skipped_file_without_text`, `mentions_only` or "
    "`gate_closed` (auto-route held back by the kill switch or the breaker).",
    "outcome",
)
# Per process: each replica has its own breaker (`decision/gate.py`), so read
# with max to see whether any replica's is open.
DECISION_BREAKER_OPEN = _spec(
    "switch.decision.breaker_open",
    "gauge",
    "1",
    "1 while this process's decision breaker is open or half-open after "
    "repeated failures: auto-route rooms follow the follow-up rules and no "
    "decision is requested. 0 when closed.",
)
# Read from the database by every replica, so every replica reports the same
# value once it has re-read it (within about ten seconds): read with max.
DECISION_KILLSWITCH_OFF = _spec(
    "switch.decision.killswitch_off",
    "gauge",
    "1",
    "1 while the operator has turned auto-route off server-wide "
    "(`switch-auto-route off`), 0 otherwise.",
)

# ── Rooms ────────────────────────────────────────────────────────────────────
# Sampled from the database every minute by each replica that routes by
# decision (`decision/routing_gauge.py`), so every replica reports the same
# server-wide value: read with max, not sum. `mode` is the room's routing
# (`auto_route`, `follow_ups`, `mentions_only`, `one_agent`); `source` says
# whether the room chose it (`own`) or follows its workspace's default
# (`workspace_default`) or the server's (`server_default`). Archived rooms are
# not counted.
ROOMS_ROUTING = _spec(
    "switch.rooms.routing",
    "gauge",
    "{room}",
    "Rooms by routing mode, and whether each chose it or follows a default. "
    "Every replica reports the same value: read with max, not sum.",
    "mode",
    "source",
)

# ── WorkOS directory mirror ──────────────────────────────────────────────────
# Reported only by the process running the mirror (`workos_mirror.py`), and
# only under `ORGANIZATION_DIRECTORY=workos`: no reading means nobody runs it.
# Read with max, which also covers the moment a hold changes hands.
WORKOS_CURSOR_AGE = _spec(
    "switch.workos.cursor_age",
    "gauge",
    "s",
    "Seconds since a pass of the WorkOS mirror last read the membership events "
    "through. Grows while passes fail, WorkOS refuses where the mirror reads "
    "from, or an event keeps failing, so a removal made in WorkOS waits. Up to "
    "30 s is normal.",
)
WORKOS_RECHECK_OLDEST_AGE = _spec(
    "switch.workos.recheck.oldest_age",
    "gauge",
    "s",
    "Seconds the longest-waiting organization has been in the WorkOS mirror's "
    "full recheck, checked on every pass after a change for it failed. 0 when "
    "none waits.",
)
WORKOS_FULL_CHECK_AGE = _spec(
    "switch.workos.full_check.age",
    "gauge",
    "s",
    "Seconds since the WorkOS mirror last finished checking every linked "
    "organization's members in full, which it does when it starts and once a "
    "day.",
)
WORKOS_ORGANIZATION_DELETED = _spec(
    "switch.workos.organization_deleted",
    "sum",
    "{organization}",
    "WorkOS organizations deleted while a Switch organization followed them. "
    "The Switch organization keeps its members, rooms and agents, and is left "
    "for an operator to remove.",
)
# `stage` is `sign_in` (a member signing in) or `daily_check` (the mirror's
# full check of every linked organization).
WORKOS_WORKSPACE_SETUP_FAILED = _spec(
    "switch.workos.workspace_setup_failed",
    "sum",
    "{failure}",
    "Linked organizations whose workspace setup failed: making their Default "
    "workspace, or adding their members to their workspaces.",
    "stage",
)
WORKOS_LINK_FAILED = _spec(
    "switch.workos.link_failed",
    "sum",
    "{failure}",
    "WorkOS organizations that sign-in could not read or link.",
)


# ── The official Signal app's daemon ─────────────────────────────────────────
# Reported only by the process running the daemon's upkeep
# (`bridges/collaboration/signal/upkeep.py`), and only on a server with
# SIGNAL_DAEMON_URL set: no reading means nobody runs it. One process runs it
# at a time, so read with max, which also covers the moment it changes hands.
SIGNAL_DAEMON_REACHABLE = _spec(
    "switch.signal.daemon.reachable",
    "gauge",
    "1",
    "1 when the server's Signal daemon answered the last health check, 0 when "
    "it did not. While it is 0 no workspace on the official Signal app sends "
    "or receives. Checked every few minutes.",
)
SIGNAL_ACCOUNTS_MISSING = _spec(
    "switch.signal.accounts.missing",
    "gauge",
    "{account}",
    "Installed Signal accounts the server's daemon did not list at the last "
    "health check. One missing at one check may be an account that failed to "
    "load as the daemon started; its workspace is told to link it again if it "
    "is still missing at the next. An account the upkeep deleted because its "
    "phone never confirmed it is not counted. Only reported while the daemon "
    "answers.",
)
# `reason` is `abandoned_link` (linked by a flow that ended with no install),
# `unconfirmed` (never confirmed from its phone in time) or `delete_on_sight`
# (ended by Switch when the daemon could not delete it, and deleted on asking
# again while the daemon left it out).
SIGNAL_ACCOUNTS_DELETED = _spec(
    "switch.signal.accounts.deleted",
    "sum",
    "{account}",
    "Signal accounts the daemon's upkeep deleted from the server's daemon, by "
    "`reason`.",
    "reason",
)


# ── Data retention and erasure ───────────────────────────────────────────────
# Reported only by a process running the sweeps (`retention/service.py`,
# `retention/erasure.py`), from when each loop starts. Every replica runs
# them, each over every workspace, so read the age with max: the worst
# replica's is the one that says a sweep is stuck. `job` is `messages`,
# `media`, `leftovers`, `audit_history` or `erasure`.
RETENTION_LAST_SUCCESS_AGE = _spec(
    "switch.retention.last_success_age",
    "gauge",
    "s",
    "Seconds since a data retention or erasure job last completed a pass with "
    "no failure, by `job`; since the loop started if none has yet. Retention "
    "passes run hourly and erasure every few seconds, so a reading well past "
    "that interval is a job that keeps failing.",
    "job",
)
RETENTION_FAILURES = _spec(
    "switch.retention.failures",
    "sum",
    "{run}",
    "Data retention or erasure passes that failed, by `job`: counted once per "
    "pass, however many workspaces failed in it. The traceback is in the log.",
    "job",
)


# ── Health ───────────────────────────────────────────────────────────────────
# One series per dependency, so a dashboard shows which one broke.
HEALTH_CHECK = _spec(
    "switch.health.check",
    "gauge",
    "{status}",
    "1 when a readiness dependency passed its last check, 0 when it failed.",
    "check",
)

# ── Hosted agents ────────────────────────────────────────────────────────────
# Read from what cloud machines' controllers already send Core (their status
# reports) and from the hosted controller service's calls. Only cloud machines
# count, never a laptop or an SSH host. No id of any kind is an attribute, and
# every value is a word from a fixed set mapped in `observability/hosted.py`,
# never a report's text. The gauges are reported by one process only, the one
# holding the hosted metrics advisory lock, so several Core processes don't
# each report every machine. `backend` is the kind of cloud machine, from the
# machine row: `vm` for a v1 machine and `box` for a box. The
# series with no `backend` are reported by boxes only.
HOSTED_AGENTS = _spec(
    "switch.hosted.agents",
    "gauge",
    "{agent}",
    "Agents on cloud machines, by the process state and session state each "
    "machine last reported. Reports older than 3 minutes are left out. A v1 "
    "machine reports no session state, so its `session` is always `none`.",
    "process",
    "session",
    "backend",
)
HOSTED_AGENTS_STOPPED = _spec(
    "switch.hosted.agents_stopped",
    "gauge",
    "{agent}",
    "Agents on cloud machines that are crashed or failed, by reason: "
    "`out_of_memory`, `crash_loop`, and any other reason `other`.",
    "reason",
    "backend",
)
HOSTED_AGENT_RESTARTS_10M = _spec(
    "switch.hosted.agent_restarts_10m",
    "gauge",
    "{restart}",
    "Agent restarts on hosted boxes in the last 10 minutes, summed over every "
    "agent's reported count.",
)
HOSTED_SESSIONS = _spec(
    "switch.hosted.sessions",
    "gauge",
    "{session}",
    "Sessions on cloud machines: `running` now, and the `max` the machines "
    "allow. Running over max is how full the machines are.",
    "kind",
    "backend",
)
HOSTED_WAITING_FOR_ROOM = _spec(
    "switch.hosted.waiting_for_room",
    "gauge",
    "{session}",
    "Sessions on hosted boxes waiting for room to start, summed over every "
    "agent's reported count.",
)
HOSTED_BOXES_VALVE_MEMORY = _spec(
    "switch.hosted.boxes_valve_memory",
    "gauge",
    "{box}",
    "Hosted boxes whose valve reports a memory problem: `unprotected` (it has "
    "never read the box's memory) or `failing` (its readings fail).",
    "state",
)
HOSTED_BOX_MEMORY_USED = _spec(
    "switch.hosted.box_memory_used",
    "histogram",
    "%",
    "How full a cloud machine's memory was, per status report: 100 × (total − "
    "available) ÷ total, once per machine report (a machine serving several "
    "workspaces counts once). The max and p95 show the fullest machines.",
    "backend",
    bounds=(25.0, 50.0, 60.0, 70.0, 75.0, 80.0, 85.0, 90.0, 92.0, 95.0, 98.0),
)
HOSTED_BOX_ANON_MEMORY = _spec(
    "switch.hosted.box_anon_memory",
    "histogram",
    "By",
    "A hosted box's anonymous memory (`AnonPages`), per status report, where "
    "the box sends it.",
    bounds=tuple(float(2**n) for n in range(27, 36)),
)
HOSTED_GATEWAY = _spec(
    "switch.hosted.gateway",
    "gauge",
    "{count}",
    "The provider gateway on hosted boxes: `agents` whose login it fronts, "
    "and calls it `refused` since each controller started.",
    "kind",
)
HOSTED_BOX_EVICTIONS = _spec(
    "switch.hosted.box_evictions",
    "sum",
    "{eviction}",
    "Hosted boxes pushed off their machine, as the operator reports them.",
)
HOSTED_VALVE_PARKS = _spec(
    "switch.hosted.valve_parks",
    "sum",
    "{session}",
    "Sessions the box valve parked on hosted boxes: the rise in each box's "
    "since-start count, so a controller restart reads as a reset, not a drop.",
)
HOSTED_BOXES_REPORTING = _spec(
    "switch.hosted.boxes_reporting",
    "gauge",
    "{machine}",
    "Cloud machines that should be running and sent a status report in the "
    "last 3 minutes. Below switch.hosted.boxes_expected means a machine has "
    "gone silent.",
    "backend",
)
HOSTED_BOXES_EXPECTED = _spec(
    "switch.hosted.boxes_expected",
    "gauge",
    "{machine}",
    "Cloud machines that should be running: ready, and wanted running. A "
    "machine stopped by its owner or for idleness is not expected.",
    "backend",
)
HOSTED_MACHINE_EVENTS = _spec(
    "switch.hosted.machine_events",
    "sum",
    "{event}",
    "Cloud machine changes, as committed: `requested`, `ready`, `failed`, "
    "`woken` and `stopped`, at the points where product telemetry reports "
    "the same change. `reason` is a fixed word (the claim's change, the "
    "failure, what woke it, why it stopped, or `new` and `restart` for "
    "ready).",
    "event",
    "reason",
    "backend",
)
HOSTED_CLAIM_REFUSED = _spec(
    "switch.hosted.claim_refused",
    "sum",
    "{claim}",
    "Cloud machine claims refused at a limit. `reason` is a fixed word: "
    "`workspace_full` (the workspace's `HOSTED_LAUNCH_CAPACITY_PER_WORKSPACE`) or "
    "`person_full` (the person's `HOSTED_BOXES_PER_PERSON`). "
    "Never which workspace or person.",
    "reason",
)
HOSTED_POOL_SIZE = _spec(
    "switch.hosted.pool.size",
    "gauge",
    "{box}",
    "The warm pool's configured size (`HOSTED_POOL_SIZE`), as this Core "
    "process reads it: 0 is no pool.",
)
HOSTED_POOL_BOXES = _spec(
    "switch.hosted.pool.boxes",
    "gauge",
    "{box}",
    "Warm pool boxes by `state`: `requested` (being made), `waiting` (ready "
    "for the next person's first start) and `retiring` (for the reaper). "
    "Never which box.",
    "state",
)
HOSTED_POOL_CLAIMS = _spec(
    "switch.hosted.pool.claims",
    "sum",
    "{claim}",
    "New boxes with the warm pool on, by `path`: `pool` (a waiting box was "
    "taken) or `fallback` (none was, so one was made from scratch).",
    "path",
)
HOSTED_POOL_FALLBACKS = _spec(
    "switch.hosted.pool.fallbacks",
    "sum",
    "{claim}",
    "New boxes with the warm pool on that got no pool box, by `reason`, a "
    "fixed word (`observability.hosted.POOL_FALLBACKS`): which check sent the "
    "claim to a box made from scratch. Never who.",
    "reason",
)
HOSTED_POOL_REFILL_SECONDS = _spec(
    "switch.hosted.pool.refill_seconds",
    "histogram",
    "s",
    "How long a warm pool box took from Core asking for it to the operator "
    "reporting it made.",
    bounds=(10.0, 15.0, 20.0, 30.0, 45.0, 60.0, 90.0, 120.0, 300.0, 900.0),
)
HOSTED_POOL_RETIRED = _spec(
    "switch.hosted.pool.retired",
    "sum",
    "{box}",
    "Warm pool boxes retired for the reaper, by `reason`: `image`, `age`, "
    "`size`, `make_failed` or `failed_claim` (a bind that failed before its "
    "owner was written).",
    "reason",
)
HOSTED_POOL_REAP_REFUSED = _spec(
    "switch.hosted.pool.reap_refused",
    "sum",
    "{report}",
    "Reaper reports Core refused: a box reported gone that Core never agreed "
    "to reap (not retiring, not reapable, or its bind reached its owner). "
    "Should always be 0.",
)
HOSTED_OPERATOR_BOXES_LIVE = _spec(
    "switch.hosted.operator_boxes_live",
    "gauge",
    "{box}",
    "The box operator's live boxes (its box map entries not listed for "
    "removal), from its report with each claim. Absent until it sends one.",
)
HOSTED_OPERATOR_CEILING = _spec(
    "switch.hosted.operator_ceiling",
    "gauge",
    "{box}",
    "The ceiling the box operator refuses new boxes at, from its report with "
    "each claim. Absent until it sends one.",
)
# The box operator's image update rollout, from the summary it sends with
# each claim (`observability.hosted.ROLLOUT_STAGES` and friends). Tags are
# fixed words and a short digest only; absent from an operator that doesn't
# send the summary.
HOSTED_ROLLOUT_TARGET = _spec(
    "switch.hosted.rollout_target",
    "gauge",
    "{image}",
    "1 for the image the box operator is moving boxes to, as the digest's "
    "first 12 hex characters in `image`, from its report with each claim. "
    "Absent until it sends one.",
    "image",
)
HOSTED_ROLLOUT_STAGE = _spec(
    "switch.hosted.rollout_stage",
    "gauge",
    "{stage}",
    "1 for the stage the box operator's image update is at, 0 for the rest, "
    "by `stage`: `dropped`, `rest`, `critical` (a critical update, "
    "which moves every asleep box at once), `canary` (only from an operator "
    "from before, which moved canary boxes first), `done` (every "
    "live box on the target) or `idle` (no target, or no boxes). Absent until "
    "it sends one.",
    "stage",
)
HOSTED_ROLLOUT_BOXES = _spec(
    "switch.hosted.rollout_boxes",
    "gauge",
    "{box}",
    "Boxes the box operator's image update has moved to the target, by "
    "`stage` (`dropped`, `canary`, `rest`, `critical`) and `state`: "
    "`moved` (all of them), `waiting_to_wake` (not woken since) and `ready` "
    "(woken and ready on the new image). Never which box.",
    "stage",
    "state",
)
HOSTED_ROLLOUT_BLOCKED = _spec(
    "switch.hosted.rollout_blocked",
    "gauge",
    "{reason}",
    "1 while the box operator's image update is held up for `reason`, else "
    "0, every reason every time: `paused` (by its settings), "
    "`stopped_box_not_ready` (a moved box didn't come ready in time; stopped "
    "until the target changes), `no_boxes_asleep` (the stage's boxes are all "
    "awake, and only an asleep box is moved) or `waiting_on_canaries` (only "
    "from an operator from before: no canary box has woken ready on the new "
    "image yet).",
    "reason",
)
HOSTED_BOX_REMOVALS = _spec(
    "switch.hosted.box_removals",
    "sum",
    "{removal}",
    "Box removals by `outcome`: `claimed` (the provisioner took one), "
    "`removed` (confirmed gone), `refused` (a confirmation or a reaper check "
    "Core didn't back) and `unjustified` (a `box-removals` entry with no "
    "claim). The last two should always be 0. Never which box.",
    "outcome",
)
HOSTED_UPDATE_NOW = _spec(
    "switch.hosted.update_now",
    "sum",
    "{update}",
    "Presses of Update on a cloud device and how updates ended, by `result`: "
    "`accepted`, `downgraded` (asked to go now by someone not shown that agents "
    "were busy while a turn ran, so it waits), `changed` (a waiting update asked "
    "to go now or keep waiting), the refusals `not_owner`, `not_available`, "
    "`target_changed`, `in_progress`, `limit`, `daily_limit` and `busy`, "
    "`waiting_for_slot` (ready to restart, held at the 20 restarting at once), then "
    "`done` or `failed`; a `failed` one by `reason` (`not_available`, `stopped`, "
    "`update_failed`, `start_failed`, `rollback_failed`, `stayed_busy`, "
    "`newer_testing`, `move_unconfirmed`), any other `none`. Never which box or who.",
    "result",
    "reason",
)
HOSTED_UPDATE_NOW_SECONDS = _spec(
    "switch.hosted.update_now_seconds",
    "histogram",
    "s",
    "How long an update its owner pressed took, from the press to the box "
    "running the new image (waiting for its turns to end included).",
    bounds=(30.0, 60.0, 90.0, 120.0, 180.0, 300.0, 600.0, 1800.0, 3600.0, 7200.0),
)
HOSTED_RECONCILER_SILENCE = _spec(
    "switch.hosted.reconciler_silence",
    "gauge",
    "s",
    "Seconds since this Core process last heard from the hosted controller "
    "service (its machine list poll or an observation), counted from the "
    "process's start until it first hears. Each process reports its own: the "
    "minimum over pods is how long the reconciler has been silent.",
)
HOSTED_ROLLOUT_PRESS_HELD = _spec(
    "switch.hosted.rollout_press_held",
    "gauge",
    "{box}",
    "Boxes the box operator holds off its update target because an owner's "
    "update didn't start on it and they were moved back: the rollout leaves "
    "them on their old image until the target changes. From its report with "
    "each claim; absent from an operator that doesn't say.",
)
HOSTED_BOX_ROLLBACK = _spec(
    "switch.hosted.box_rollback",
    "sum",
    "{event}",
    "The box image rollout's automatic rollback, by `event`: `stuck` (a box the "
    "operator said never came ready on the target), `rolled_back` (moved back "
    "to the image it ran before), `rollback_failed` (and not ready on that "
    "either), `no_room_retry` (Core retried a start the cluster had no room "
    "for). Never which box.",
    "event",
)
HOSTED_BOX_ROLLBACK_SECONDS = _spec(
    "switch.hosted.box_rollback_seconds",
    "histogram",
    "s",
    "How long a stuck box took to recover: from the operator saying it's stuck "
    "to it saying it moved it back.",
    bounds=(30.0, 60.0, 120.0, 300.0, 600.0, 1200.0, 1800.0, 3600.0, 7200.0),
)
HOSTED_ROLLOUT_RECOVERY = _spec(
    "switch.hosted.rollout_recovery",
    "gauge",
    "{box}",
    "Boxes the box operator's rollout to its current target has, by `state`: "
    "`stuck` (never came ready there, to be moved back), `rolled_back`, "
    "`rollback_failed`, `left_for_a_person` (stuck after coming ready, or with "
    "nothing to move back to) and `waiting_for_room` (the capacity pause). "
    "From its report with each claim; absent from an operator that doesn't say.",
    "state",
)
HOSTED_ALERTS_OPEN = _spec(
    "switch.hosted.alerts_open",
    "gauge",
    "{alert}",
    "Operator alerts open now, by condition. No target: the "
    "box, machine or service is on the operator's Alerts tab, never here.",
    "condition",
)
HOSTED_PROVIDER_LOGIN_PROBLEMS = _spec(
    "switch.hosted.provider_login_problems",
    "gauge",
    "{provider}",
    "AI providers installed on cloud machines whose login is `missing` or "
    "`expired`, by provider (a fixed list, otherwise `other`), so agents on "
    "them can't run. Reports older than 3 minutes are left out.",
    "provider",
    "reason",
    "backend",
)
HOSTED_PROVISION_SECONDS = _spec(
    "switch.hosted.provision_seconds",
    "histogram",
    "s",
    "How long a new cloud machine took from its claim to its first status "
    "report. Starts after the first aren't timed.",
    "backend",
    bounds=(60.0, 120.0, 180.0, 240.0, 300.0, 420.0, 600.0, 900.0, 1200.0, 1800.0),
)
HOSTED_START_SECONDS = _spec(
    "switch.hosted.start_seconds",
    "histogram",
    "s",
    "A hosted agents v2 box start, timed from the person's first request that "
    "needs it (the start clock), in stages that add up to `total`: by `case` "
    "(first_start or wake) and `stage`, both fixed words "
    "(`observability.hosted.START_CASES` and `START_STAGES`), and `from_pool` "
    "(`yes`, `no` or `none`). `since_box_request` times a first start from its "
    "box request instead, which may predate the click (a sign-up); "
    "`first_reply` and `reply_after_ready` time the agent's first message, from "
    "the click and from ready: both include however long the person took to "
    "write to the agent, so neither says the agent was slow. "
    "`reply_after_message` does: the agent's first message timed from the "
    "first message addressed to it since the click, or from ready when that "
    "message came before the box was ready; nothing when the agent spoke "
    "without being written to. None of the three is part of `total`. Never a "
    "user, workspace or machine.",
    "case",
    "stage",
    "from_pool",
    bounds=(
        1.0,
        2.0,
        5.0,
        10.0,
        15.0,
        20.0,
        30.0,
        45.0,
        60.0,
        90.0,
        120.0,
        180.0,
        300.0,
        600.0,
    ),
)
HOSTED_DISK_USED = _spec(
    "switch.hosted.disk_used",
    "histogram",
    "%",
    "How full a cloud machine's disk was, per status report (once per "
    "machine): 100 × (total − free) ÷ total. The max and p95 show the fullest "
    "machines.",
    "backend",
    bounds=(25.0, 50.0, 60.0, 70.0, 75.0, 80.0, 85.0, 90.0, 92.0, 95.0, 98.0),
)
HOSTED_BOXES = _spec(
    "switch.hosted.boxes",
    "gauge",
    "{box}",
    "Hosted agents v2 boxes that have an owner, by `state`: `in_use` (ready "
    "with a session running), `awake_idle` (ready, no session running), "
    "`asleep` (wanted stopped: for idleness, by its owner or by an operator), "
    "`retained`, `starting` (wanted running, not yet ready) and `error`. A box "
    "being deleted is left out. Warm pool boxes nobody "
    "owns yet are in switch.hosted.pool.boxes. Never which box.",
    "state",
)
HOSTED_BOXES_BY_AGENTS = _spec(
    "switch.hosted.boxes_by_agents",
    "gauge",
    "{box}",
    "Hosted agents v2 boxes by how many agents each last reported, as a "
    "bucket word in `agents` (`observability.hosted.AGENT_BUCKETS`). A box "
    "asleep counts by its last report; one that has never reported is left "
    "out. Never which box.",
    "agents",
)
HOSTED_BOXES_BY_IMAGE = _spec(
    "switch.hosted.boxes_by_image",
    "gauge",
    "{box}",
    "Hosted agents v2 boxes by the image their box container runs (asleep: "
    "the one it wakes on), as the digest's first 12 hex characters in "
    "`image` (`unknown` when not reported), for following an update across "
    "boxes. Never which box.",
    "image",
)
HOSTED_AGENTS_PER_BOX_MAX = _spec(
    "switch.hosted.agents_per_box_max",
    "gauge",
    "{agent}",
    "The most agents any one hosted agents v2 box last reported, counted as "
    "for switch.hosted.boxes_by_agents.",
)
HOSTED_BOX_CPU_USED = _spec(
    "switch.hosted.box_cpu_used",
    "histogram",
    "%",
    "How busy a hosted agents v2 box's processors were since its previous "
    "status report, as a share (0 to 100) of the processors it sees, from its "
    "/proc/stat, per report where the box sends it. The box can make it up: "
    "for charts only.",
    bounds=(5.0, 10.0, 25.0, 50.0, 60.0, 70.0, 75.0, 80.0, 85.0, 90.0, 95.0, 98.0),
)
HOSTED_BOX_START_STEP_SECONDS = _spec(
    "switch.hosted.box_start_step_seconds",
    "histogram",
    "s",
    "The cluster's own steps in a hosted agents v2 box start, as the box "
    "scaler read them from the box pod's status, by `case` (first_start or "
    "wake) and `step` (`observability.hosted.START_STEPS`), both fixed words. "
    "They sit inside switch.hosted.start_seconds' `box_running` stage and are "
    "not part of its `total`. Never a user, workspace, machine, pod or node.",
    "case",
    "step",
    bounds=(0.5, 1.0, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0, 300.0),
)
HOSTED_ROUTE_REFUSALS = _spec(
    "switch.hosted.route_refusals",
    "sum",
    "{request}",
    "Requests on the hosted box routes refused with a 4xx or 503 that the "
    "status class alone can't tell apart, by `route` and `reason`, both fixed "
    "words (`observability.hosted.REFUSED_ROUTES` and `ROUTE_REFUSALS`) "
    "chosen by the branch that refused, never the message. 5xx and the "
    "overall rate are in switch.http.requests.",
    "route",
    "reason",
)
OBSERVABILITY_SAMPLE_FAILURES = _spec(
    "switch.observability.sample_failures",
    "sum",
    "{failure}",
    "Samples a background metrics sampler couldn't take, by its fixed name. "
    "Its own warning never reaches Datadog (the observability package's logs "
    "are kept out of the export), so this is what shows a broken sampler.",
    "sampler",
)
HOSTED_CLOUD_ERRORS = _spec(
    "switch.hosted.cloud_errors",
    "sum",
    "{error}",
    "Cloud calls the hosted controller service saw fail, by call "
    "(`launch`, `start`, `stop`, `terminate`, `volume`, `describe` or `other`) "
    "and kind (`capacity`, `throttled`, `permission` or `other`). Never the "
    "cloud's own code or message.",
    "call",
    "kind",
    "backend",
)
HOSTED_CONTROLLER_ERRORS = _spec(
    "switch.hosted.controller_errors",
    "sum",
    "{error}",
    "Errors the hosted controller service hit while it kept running, by kind "
    "(`cloud`, `core_api`, `state` or `other`), as it reports them to Core.",
    "kind",
)
HOSTED_CONTROLLER_RESTARTS = _spec(
    "switch.hosted.controller_restarts",
    "sum",
    "{restart}",
    "Agent controllers on cloud machines that restarted: a status report "
    "naming a new start time for the same controller.",
    "backend",
)
AUTH_SIGN_IN_FAILURES = _spec(
    "switch.auth.sign_in_failures",
    "sum",
    "{failure}",
    "Password sign-ins refused for a wrong password or an unknown email. No "
    "attributes: never the email, the account or the caller's address.",
)
AUTH_IDENTITY_SESSION_CHECKS = _spec(
    "switch.auth.identity_session_checks",
    "sum",
    "{check}",
    "Checks of a WorkOS AuthKit session a gateway sign-in stands on, by "
    "`outcome`: `alive`, `ended` (the session ended there, so the Switch "
    "session ends too) or `failed` (WorkOS could not be asked; the session is "
    "kept and asked again later). No account or session id.",
    "outcome",
)
# `limit` is `email` or `client_address`, the sign-in limit that locked
# (`gateway/login_limits.py`). Email lock-outs coming steadily with no
# address lock-outs beside them are someone keeping one person out on
# purpose, which the per-email lock lets anyone who knows the email do.
AUTH_SIGN_IN_LOCKOUTS = _spec(
    "switch.auth.sign_in_lockouts",
    "sum",
    "{lockout}",
    "Password sign-in lock-outs, by the limit that locked: `email` (failures "
    "with one email address, whether or not an account has it) or "
    "`client_address` (failures from one client address). Counted when the "
    "failed attempt that reached the limit is refused, never the email, the "
    "account or the address.",
    "limit",
)
CONTROLLER_CREDENTIAL_REFUSALS = _spec(
    "switch.controller.credential_refusals",
    "sum",
    "{refusal}",
    "Controller credentials refused with a 401, by reason code and kind of "
    "route (`agent`, `management`, `controller`, `hosted_controller`, "
    "`hosted_provisioner`, `hosted_operator` or `other`), never the path or "
    "any part of the credential. Also `locked_out` "
    "for a request refused while its address is locked out, and "
    "`lockout_started` each time an address is locked out for repeated "
    "refusals.",
    "reason",
    "route",
)

# ── Switch Trust ───────────────────────────────────────────────────────────
# `reason` is `timeout`, `refused` or `error` (`trust/client.py`).
TRUST_CHECK_FAILURES = _spec(
    "switch.trust.check_failures",
    "sum",
    "{check}",
    "Switch Trust checks that did not complete, so the message or file went "
    "through unchecked with a visible note: `reason:timeout` when Switch Trust "
    "did not answer within SWITCH_TRUST_TIMEOUT_SECONDS, `reason:refused` when "
    "it answered with an error status, `reason:error` for anything else (not "
    "reachable, an answer that could not be read, settings that could not be "
    "read). A run of timeouts is worth a look: each one lets a message through "
    "unchecked.",
    "reason",
)

# ── Unhandled exceptions ────────────────────────────────────────────────────
# Recorded by `switch_core.runtime_errors`. `component` is `http`, `websocket`
# or `task`; `type` is a common exception class by name (a fixed list), or
# `other`.
RUNTIME_UNHANDLED_EXCEPTIONS = _spec(
    "switch.runtime.unhandled_exceptions",
    "sum",
    "{exception}",
    "Exceptions nothing in Core handled, by where they escaped (`http`, "
    "`websocket` or a background `task`) and the nearest common exception "
    "class, by name, from a fixed list (anything else `other`). Each "
    "also writes one `runtime.unhandled_exception` log line beside the full "
    "stack the server already logs.",
    "component",
    "type",
)

# ── Skill blob storage (S3) ─────────────────────────────────────────────────
SKILL_STORAGE_S3_ERRORS = _spec(
    "switch.skill_storage.s3_errors",
    "sum",
    "{error}",
    "S3 skill blob reads, writes, or integrity checks that failed (`skill_blob_store.py`).",
    "operation",
)
SKILL_STORAGE_DELETE_FAILURES = _spec(
    "switch.skill_storage.delete_failures",
    "sum",
    "{failure}",
    "After-commit S3 skill blob deletes that failed; left as orphans for sweep.",
)
SKILL_STORAGE_DROPPED_DELETES = _spec(
    "switch.skill_storage.dropped_deletes",
    "sum",
    "{delete}",
    "Queued S3 skill blob deletes dropped on queue overflow or shutdown drain timeout; left for sweep.",
)
SKILL_STORAGE_CACHE_HITS = _spec(
    "switch.skill_storage.cache_hits",
    "sum",
    "{hit}",
    "Verified S3 skill blob reads answered from the per-process memory cache.",
)

CATALOGUE: dict[str, MetricSpec] = {
    spec.name: spec
    for spec in (
        HTTP_REQUESTS,
        HTTP_REQUEST_DURATION,
        HTTP_REFUSALS_THROTTLED,
        GATEWAY_TURNED_AWAY,
        GATEWAY_STREAMS_OPEN,
        GATEWAY_STREAMS_TURNED_AWAY,
        GATEWAY_STREAMS_CLOSED_FOR_NEWER,
        DB_POOL_IN_USE,
        DB_POOL_SIZE,
        DB_POOL_OVERFLOW,
        DB_POOL_TIMEOUTS,
        DB_POOL_HOLD_DURATION,
        DB_POOL_WAIT_DURATION,
        DB_QUERY_DURATION,
        DB_SERVER_CONNECTIONS,
        DB_SERVER_TRANSACTIONS,
        MESSAGES_SENT,
        MESSAGES_DELIVERED,
        SEND_FAILURES,
        MESSAGES_REFUSED,
        MEDIA_STORED_BYTES_LARGEST,
        MEDIA_WORKSPACES_NEAR_QUOTA,
        DELIVERY_FAILURES,
        OBSERVER_FAILURES,
        DELIVERY_BACKLOG_SKIPPED,
        ROUTING_FAILURES,
        DELIVERY_LAG,
        DELIVERY_CACHE_READS,
        DELIVERY_CACHE_FILLS,
        DELIVERY_CACHE_ROWS_READ,
        DELIVERY_CACHE_EVICTIONS,
        DELIVERY_CACHE_BYTES,
        DELIVERY_CACHE_ROOMS,
        BRIDGE_EVENTS_IN,
        BRIDGE_EVENTS_OUT,
        BRIDGE_ERRORS,
        BRIDGES_RUNNING,
        BRIDGES_CRASHED,
        BRIDGE_CALL_DURATION,
        BRIDGE_THROTTLE_HELD,
        MESSAGING_EVENTS_IGNORED,
        AGENT_EVENTS_DROPPED,
        AGENT_BUFFER_SCANNED,
        AGENT_BUFFER_SCAN_DURATION,
        AGENT_CONNECTIONS_REFUSED,
        AGENT_CONNECTIONS_EXPIRED,
        AGENT_OPENS_DEFERRED,
        AGENT_REQUESTS_TURNED_AWAY,
        AGENT_CONNECTIONS_OPENED,
        CONTROLLER_CONNECTIONS,
        AGENTS_CONNECTED,
        CONSUMERS_RUNNING,
        SERVICE_TOKEN_REQUESTS,
        SERVICE_GRANT_PLACEMENTS,
        RUNTIME_MEMORY_RSS,
        RUNTIME_CPU_SECONDS,
        RUNTIME_OPEN_FDS,
        RUNTIME_EVENT_LOOP_LAG,
        RUNTIME_EVENT_LOOP_STALLS,
        RUNTIME_STARTS,
        RUNTIME_GC_COLLECTIONS,
        RUNTIME_GC_PAUSE,
        DECISION_REQUESTS,
        DECISION_FAILURES,
        DECISION_BACKEND_ERRORS,
        DECISION_DURATION,
        DECISION_MODEL_TIME,
        DECISION_CONFIDENCE,
        DECISION_SETTLED,
        DECISION_WAIT,
        DECISION_PENDING,
        DECISION_PENDING_OLDEST_AGE,
        DECISION_NOTICES,
        DECISION_UNTAGGED,
        DECISION_BREAKER_OPEN,
        DECISION_KILLSWITCH_OFF,
        ROOMS_ROUTING,
        WORKOS_CURSOR_AGE,
        WORKOS_RECHECK_OLDEST_AGE,
        WORKOS_FULL_CHECK_AGE,
        WORKOS_ORGANIZATION_DELETED,
        WORKOS_WORKSPACE_SETUP_FAILED,
        WORKOS_LINK_FAILED,
        SIGNAL_DAEMON_REACHABLE,
        SIGNAL_ACCOUNTS_MISSING,
        SIGNAL_ACCOUNTS_DELETED,
        RETENTION_LAST_SUCCESS_AGE,
        RETENTION_FAILURES,
        HEALTH_CHECK,
        HOSTED_AGENTS,
        HOSTED_AGENTS_STOPPED,
        HOSTED_AGENT_RESTARTS_10M,
        HOSTED_SESSIONS,
        HOSTED_WAITING_FOR_ROOM,
        HOSTED_BOXES_VALVE_MEMORY,
        HOSTED_BOX_MEMORY_USED,
        HOSTED_BOX_ANON_MEMORY,
        HOSTED_GATEWAY,
        HOSTED_BOX_EVICTIONS,
        HOSTED_VALVE_PARKS,
        HOSTED_BOXES_REPORTING,
        HOSTED_BOXES_EXPECTED,
        HOSTED_MACHINE_EVENTS,
        HOSTED_CLAIM_REFUSED,
        HOSTED_POOL_SIZE,
        HOSTED_POOL_BOXES,
        HOSTED_POOL_CLAIMS,
        HOSTED_POOL_FALLBACKS,
        HOSTED_POOL_REFILL_SECONDS,
        HOSTED_POOL_RETIRED,
        HOSTED_POOL_REAP_REFUSED,
        HOSTED_BOX_REMOVALS,
        HOSTED_UPDATE_NOW,
        HOSTED_UPDATE_NOW_SECONDS,
        HOSTED_OPERATOR_BOXES_LIVE,
        HOSTED_OPERATOR_CEILING,
        HOSTED_ROLLOUT_TARGET,
        HOSTED_ROLLOUT_STAGE,
        HOSTED_ROLLOUT_BOXES,
        HOSTED_ROLLOUT_BLOCKED,
        HOSTED_ROLLOUT_PRESS_HELD,
        HOSTED_BOX_ROLLBACK,
        HOSTED_BOX_ROLLBACK_SECONDS,
        HOSTED_ROLLOUT_RECOVERY,
        HOSTED_RECONCILER_SILENCE,
        HOSTED_ALERTS_OPEN,
        HOSTED_PROVIDER_LOGIN_PROBLEMS,
        HOSTED_PROVISION_SECONDS,
        HOSTED_START_SECONDS,
        HOSTED_DISK_USED,
        HOSTED_BOXES,
        HOSTED_BOXES_BY_AGENTS,
        HOSTED_BOXES_BY_IMAGE,
        HOSTED_AGENTS_PER_BOX_MAX,
        HOSTED_BOX_CPU_USED,
        HOSTED_BOX_START_STEP_SECONDS,
        HOSTED_ROUTE_REFUSALS,
        OBSERVABILITY_SAMPLE_FAILURES,
        HOSTED_CLOUD_ERRORS,
        HOSTED_CONTROLLER_ERRORS,
        HOSTED_CONTROLLER_RESTARTS,
        AUTH_SIGN_IN_FAILURES,
        AUTH_IDENTITY_SESSION_CHECKS,
        AUTH_SIGN_IN_LOCKOUTS,
        CONTROLLER_CREDENTIAL_REFUSALS,
        TRUST_CHECK_FAILURES,
        RUNTIME_UNHANDLED_EXCEPTIONS,
        SKILL_STORAGE_S3_ERRORS,
        SKILL_STORAGE_DELETE_FAILURES,
        SKILL_STORAGE_DROPPED_DELETES,
        SKILL_STORAGE_CACHE_HITS,
    )
}
