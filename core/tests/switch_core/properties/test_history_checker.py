"""The history checks in `properties/history/delivery.py`: a run the machine's
code produced passes them, and each fails on a history with its bug planted."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.switch_core.properties.delivery_machine import Delivery, machine_on

_PATH = Path(__file__).parents[4] / "properties" / "history" / "delivery.py"
_SPEC = importlib.util.spec_from_file_location("history_delivery", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
history_delivery = importlib.util.module_from_spec(_SPEC)
sys.modules["history_delivery"] = history_delivery
_SPEC.loader.exec_module(history_delivery)


@pytest.fixture
def run(postgres_schema: str) -> Iterator[Delivery]:
    """A database after a few posts, one agent addressed in each, two in one."""
    machine = machine_on(postgres_schema)()
    try:
        for writer, addressed in enumerate(
            [{"alpha"}, {"alpha", "beta"}, {"alpha"}], start=1
        ):
            machine.begin_post(writer, "r1", frozenset(addressed))
            machine.end_post(writer, "commit")
        machine.begin_post(4, "r2", frozenset({"beta"}))
        machine.end_post(4, "commit")
        yield machine
    finally:
        machine.teardown()


def _found(machine: Delivery, mutate: str | None) -> list[str]:
    async def go() -> list[str]:
        connection = await asyncpg.connect(
            machine.url.replace("postgresql+asyncpg://", "postgresql://")
        )
        try:
            if mutate is not None:
                changed = await connection.execute(mutate)
                assert not changed.endswith(" 0"), (
                    f"the planted bug changed no row ({changed}), so it proves nothing"
                )
            history = await history_delivery.load(connection, None)
        finally:
            await connection.close()
        return history_delivery.violations(history)

    found: list[str] = machine.run(go())
    return found


def test_a_history_the_code_wrote_passes(run: Delivery) -> None:
    assert _found(run, None) == []


@pytest.mark.parametrize(
    ("property_id", "mutation"),
    [
        (
            "delivery.own-seq-contiguous",
            "UPDATE agent_events SET created_at = created_at - interval '1 hour' "
            "WHERE seq = (SELECT max(seq) FROM agent_events a "
            "WHERE a.agent_id = agent_events.agent_id)",
        ),
        (
            "delivery.addressed-exactly-once",
            "WITH moved AS (UPDATE agent_event_heads SET last_seq = last_seq + 1 "
            "RETURNING agent_id, last_seq) "
            "INSERT INTO agent_events (tenant_id, agent_id, seq, room_id, room_seq, "
            "message_key, type, payload, notifiable) "
            "SELECT e.tenant_id, e.agent_id, m.last_seq, e.room_id, e.room_seq, "
            "NULL, e.type, e.payload, e.notifiable "
            "FROM agent_events e JOIN moved m ON m.agent_id = e.agent_id "
            "WHERE e.seq = (SELECT min(seq) FROM agent_events a "
            "WHERE a.agent_id = e.agent_id)",
        ),
        (
            "delivery.decided-at-write",
            "WITH pair AS (SELECT agent_id, room_id, min(room_seq) AS first_room_seq "
            "FROM agent_events WHERE type <> 'command' "
            "GROUP BY agent_id, room_id HAVING count(DISTINCT room_seq) >= 2 "
            "ORDER BY agent_id, room_id LIMIT 1), "
            "moved AS (UPDATE agent_event_heads h SET last_seq = h.last_seq + 1 "
            "FROM pair p WHERE h.agent_id = p.agent_id RETURNING h.agent_id, h.last_seq) "
            "INSERT INTO agent_events (tenant_id, agent_id, seq, room_id, room_seq, "
            "message_key, type, payload, notifiable) "
            "SELECT e.tenant_id, e.agent_id, m.last_seq, e.room_id, e.room_seq, "
            "NULL, e.type, e.payload, e.notifiable "
            "FROM agent_events e JOIN pair p "
            "ON p.agent_id = e.agent_id AND p.room_id = e.room_id "
            "AND e.room_seq = p.first_room_seq "
            "JOIN moved m ON m.agent_id = e.agent_id "
            "ORDER BY e.seq LIMIT 1",
        ),
        (
            "delivery.decided-at-write",
            "UPDATE agent_events SET room_seq = 0 "
            "WHERE (agent_id, seq) = ("
            "SELECT agent_id, seq FROM agent_events WHERE type <> 'command' "
            "ORDER BY agent_id, seq LIMIT 1)",
        ),
        (
            "delivery.decided-at-write",
            "UPDATE client_rooms SET joined_at = now() + interval '1 hour' "
            "WHERE (client_id, room_id) = ("
            "SELECT a.client_id, e.room_id FROM agent_events e "
            "JOIN agents a ON a.id = e.agent_id WHERE e.type <> 'command' "
            "ORDER BY e.agent_id, e.seq LIMIT 1)",
        ),
        (
            "delivery.no-events-after-leave",
            "DELETE FROM client_rooms WHERE client_id = "
            "(SELECT client_id FROM agents WHERE id = "
            "(SELECT agent_id FROM agent_events LIMIT 1))",
        ),
        (
            "retention.erasure-complete",
            "INSERT INTO person_erasures (id, tenant_id, external_user_ids, "
            "member_client_ids, state, completed_at) "
            "SELECT 'erasure-1', tenant_id, '[]'::jsonb, "
            "jsonb_build_array(sender_client_id), 'done', now() + interval '1 hour' "
            "FROM messages WHERE sender_client_id IS NOT NULL LIMIT 1",
        ),
        (
            "delivery.no-silent-loss",
            "INSERT INTO agent_event_drops (tenant_id, agent_id, room_id, "
            "dropped_through) SELECT tenant_id, agent_id, room_id, seq + 1 "
            "FROM agent_events WHERE seq = (SELECT max(seq) FROM agent_events a "
            "WHERE a.agent_id = agent_events.agent_id) LIMIT 1",
        ),
    ],
)
def test_each_check_fails_on_its_bug(
    run: Delivery, property_id: str, mutation: str
) -> None:
    found: list[Any] = _found(run, mutation)
    assert any(line.startswith(f"{property_id}: ") for line in found), found


def test_decided_at_write_allows_async_decision_service_settlement(
    run: Delivery,
) -> None:
    """An event settled after commit via `pending_decisions` carries
    `routed_reason` and may legitimately land with a higher `agent_events.seq`
    than a later room row's write-time event."""
    mutation = (
        "WITH pair AS (SELECT agent_id, room_id, min(room_seq) AS first_room_seq "
        "FROM agent_events WHERE type <> 'command' "
        "GROUP BY agent_id, room_id HAVING count(DISTINCT room_seq) >= 2 "
        "ORDER BY agent_id, room_id LIMIT 1), "
        "moved AS (UPDATE agent_event_heads h SET last_seq = h.last_seq + 1 "
        "FROM pair p WHERE h.agent_id = p.agent_id RETURNING h.agent_id, h.last_seq) "
        "INSERT INTO agent_events (tenant_id, agent_id, seq, room_id, room_seq, "
        "message_key, type, payload, notifiable) "
        "SELECT e.tenant_id, e.agent_id, m.last_seq, e.room_id, e.room_seq, "
        "NULL, e.type, "
        "jsonb_set(e.payload, '{payload,routed_reason}', '\"decided\"'::jsonb, true), "
        "e.notifiable "
        "FROM agent_events e JOIN pair p "
        "ON p.agent_id = e.agent_id AND p.room_id = e.room_id "
        "AND e.room_seq = p.first_room_seq "
        "JOIN moved m ON m.agent_id = e.agent_id "
        "ORDER BY e.seq LIMIT 1"
    )
    found = _found(run, mutation)
    assert not any(line.startswith("delivery.decided-at-write: ") for line in found), (
        found
    )


def test_decided_at_write_allows_incomplete_attachment_group_sweep(
    run: Delivery,
) -> None:
    """An incomplete multi-file post given up on by `_decide_due` is stored at
    its deadline with `message_key = group_id` and the incompleteness notice
    (`files arrived`) in its body."""
    mutation = (
        "WITH pair AS (SELECT agent_id, room_id, min(room_seq) AS first_room_seq "
        "FROM agent_events WHERE type <> 'command' "
        "GROUP BY agent_id, room_id HAVING count(DISTINCT room_seq) >= 2 "
        "ORDER BY agent_id, room_id LIMIT 1), "
        "moved AS (UPDATE agent_event_heads h SET last_seq = h.last_seq + 1 "
        "FROM pair p WHERE h.agent_id = p.agent_id RETURNING h.agent_id, h.last_seq) "
        "INSERT INTO agent_events (tenant_id, agent_id, seq, room_id, room_seq, "
        "message_key, type, payload, notifiable) "
        "SELECT e.tenant_id, e.agent_id, m.last_seq, e.room_id, e.room_seq, "
        "'grp-sweep-deadline', e.type, "
        "jsonb_set(e.payload, '{payload,body}', '\"[1 of 2 files arrived]\"'::jsonb, true), "
        "e.notifiable "
        "FROM agent_events e JOIN pair p "
        "ON p.agent_id = e.agent_id AND p.room_id = e.room_id "
        "AND e.room_seq = p.first_room_seq "
        "JOIN moved m ON m.agent_id = e.agent_id "
        "ORDER BY e.seq LIMIT 1"
    )
    found = _found(run, mutation)
    assert not any(line.startswith("delivery.decided-at-write: ") for line in found), (
        found
    )


def test_decided_at_write_flags_unmarked_backfill_of_pre_join_row(
    run: Delivery,
) -> None:
    """Back-filling an unmarked own event for a pre-join row after a newer
    write-time event MUST be flagged by `decided_at_write`."""
    mutation = (
        "WITH pair AS (SELECT agent_id, room_id, min(room_seq) AS first_room_seq "
        "FROM agent_events WHERE type <> 'command' "
        "GROUP BY agent_id, room_id HAVING count(DISTINCT room_seq) >= 2 "
        "ORDER BY agent_id, room_id LIMIT 1), "
        "pre_join AS (UPDATE messages msg SET sent_at = cr.joined_at - INTERVAL '5 minutes' "
        "FROM pair p JOIN agents a ON a.id = p.agent_id "
        "JOIN client_rooms cr ON cr.client_id = a.client_id AND cr.room_id = p.room_id "
        "WHERE msg.room_id = p.room_id AND msg.seq = p.first_room_seq), "
        "moved AS (UPDATE agent_event_heads h SET last_seq = h.last_seq + 1 "
        "FROM pair p WHERE h.agent_id = p.agent_id RETURNING h.agent_id, h.last_seq) "
        "INSERT INTO agent_events (tenant_id, agent_id, seq, room_id, room_seq, "
        "message_key, type, payload, notifiable) "
        "SELECT e.tenant_id, e.agent_id, m.last_seq, e.room_id, e.room_seq, "
        "NULL, e.type, e.payload, e.notifiable "
        "FROM agent_events e JOIN pair p "
        "ON p.agent_id = e.agent_id AND p.room_id = e.room_id "
        "AND e.room_seq = p.first_room_seq "
        "JOIN moved m ON m.agent_id = e.agent_id "
        "ORDER BY e.seq LIMIT 1"
    )
    found = _found(run, mutation)
    assert any(line.startswith("delivery.decided-at-write: ") for line in found), found


def test_a_tag_reads_only_the_agents_and_rooms_named_so(run: Delivery) -> None:
    async def go() -> tuple[int, int, int]:
        connection = await asyncpg.connect(
            run.url.replace("postgresql+asyncpg://", "postgresql://")
        )
        try:
            scoped = await history_delivery.load(connection, "alpha")
            nothing = await history_delivery.load(connection, "no-such-tag")
            everything = await history_delivery.load(connection, None)
        finally:
            await connection.close()
        return len(scoped.events), len(nothing.events), len(everything.events)

    scoped, nothing, everything = run.run(go())
    assert (scoped, nothing) == (3, 0)
    assert everything == 5


_ASSERTIONS_PATH = (
    Path(__file__).parents[4] / "properties" / "history" / "assertions.py"
)
_ASSERTIONS_SPEC = importlib.util.spec_from_file_location(
    "history_assertions", _ASSERTIONS_PATH
)
assert _ASSERTIONS_SPEC is not None and _ASSERTIONS_SPEC.loader is not None
history_assertions = importlib.util.module_from_spec(_ASSERTIONS_SPEC)
sys.modules["history_assertions"] = history_assertions
_ASSERTIONS_SPEC.loader.exec_module(history_assertions)


def _record(kind: str, message: str, condition: bool, hit: bool = True) -> str:
    return json.dumps(
        {
            "antithesis_assert": {
                "display_type": kind,
                "message": message,
                "condition": condition,
                "hit": hit,
                "details": {},
            }
        }
    )


def test_the_assertion_log_fails_on_a_false_always_a_reached_unreachable_and_a_missing_sometimes() -> (
    None
):
    log = "\n".join(
        [
            '{"antithesis_sdk": {}}',
            _record("Always", "a: held", True),
            _record("Always", "a: broke", False),
            _record("AlwaysOrUnreachable", "b: broke", False),
            _record("Unreachable", "c: reached", False),
            _record("Sometimes", "d: false then true", False),
            _record("Sometimes", "d: false then true", True),
            _record("Sometimes", "e: only false", False),
        ]
    )
    found = history_assertions.problems(
        history_assertions.read(log)[1],
        ["d: false then true", "e: only false", "f: never called"],
        ["e: only false", "g: not called"],
    )
    assert [line.split(":")[0] for line in found] == [
        "always",
        "always",
        "unreachable",
        "never satisfied",
        "never satisfied",
        "never called",
    ]
    assert "a: broke" in found[0] and "b: broke" in found[1]
    assert "e: only false" in found[3] and "f: never called" in found[4]
    assert "g: not called" in found[5]


def test_a_clean_assertion_log_passes_and_a_line_that_is_not_json_is_an_error() -> None:
    clean = "\n".join([_record("Always", "a", True), _record("Sometimes", "b", True)])
    header, records = history_assertions.read(clean)
    assert not header
    assert history_assertions.problems(records, ["b"], ["a"]) == []
    with pytest.raises(ValueError, match="line 2"):
        history_assertions.read(_record("Always", "a", True) + "\nnot json")
    with pytest.raises(ValueError, match="no message"):
        history_assertions.read('{"antithesis_assert": {"display_type": "Always"}}')


def test_the_assertion_messages_the_scripts_require_exist_in_the_server() -> None:
    root = Path(__file__).parents[4]
    server = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (root / "core" / "switch_core").rglob("*.py")
    )
    scripts = [
        root / "properties" / "run-machine.sh",
        root / "console" / "tooling-e2e" / "scripts" / "ephemeral-stack.sh",
    ]
    wanted = [
        message
        for script in scripts
        for message in re.findall(
            r'--(?:require|called) "([^"]+)"', script.read_text(encoding="utf-8")
        )
    ]
    assert len(wanted) >= 3
    assert [m for m in wanted if f'"{m}"' not in server] == []
