"""Let the session-activity writer announce its steps after its commit

A transaction that sends a `NOTIFY` takes a lock that every other notifying
transaction waits on until its commit is durable. The trigger on
`session_activity_items` notified from inside every step's own transaction,
so every step an agent reported (a tool call, a message revision, a turn's
state) went through that lock.

The trigger now stands down for a step written in a transaction that sets
`switch.writer_announces` to `on`, as the triggers on `messages` and
`agent_events` do. The service recording steps sets it and hands the same
announcement to the process's `Announcer` once it has committed. Approval
requests, and every other writer of steps, still announce through the
trigger. Replaces the notify function only.

Expand only: a process from before this revision never sets the setting, so
for it the trigger announces as it did, and its listeners hear this release's
announcements on the same channel with the same payloads.

Revision ID: fe9cf47d119d
Revises: a7d3e9f1c4b2
Create Date: 2026-11-30 00:00:00.000000
"""

from alembic import op

revision: str = "fe9cf47d119d"
down_revision: str | None = "a7d3e9f1c4b2"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.execute(_NOTIFY_FUNCTION)


def downgrade() -> None:
    op.execute(_PREVIOUS_NOTIFY_FUNCTION)


# Frozen copy of `switch_core.db.session_activity_notify_ddl` as of this
# revision; the live module may change later, this migration must not.
_NOTIFY_FUNCTION = """
CREATE OR REPLACE FUNCTION switch_notify_session_activity() RETURNS trigger AS $$
DECLARE
    body jsonb := to_jsonb(NEW);
    key jsonb;
    payload text;
BEGIN
    IF TG_TABLE_NAME = 'session_activity_items' THEN
        -- The writer announces this step itself, after its commit.
        IF current_setting('switch.writer_announces', true) = 'on' THEN
            RETURN NULL;
        END IF;
        key := jsonb_build_object(
            'tenant_id', NEW.tenant_id,
            'agent_id', NEW.agent_id,
            'session_id', NEW.session_id,
            'room_id', NEW.room_id,
            'key', body->>'turn_id',
            'item_id', NEW.item_id,
            'revision', NEW.revision
        );
        payload := jsonb_build_object('table', TG_TABLE_NAME, 'key', key)::text;
    ELSE
        key := jsonb_build_object(
            'tenant_id', NEW.tenant_id,
            'agent_id', NEW.agent_id,
            'session_id', NEW.session_id,
            'room_id', NEW.room_id,
            'key', body->>'request_id'
        );
        payload := jsonb_build_object('table', TG_TABLE_NAME, 'row', body)::text;
        IF octet_length(payload) > 7500 THEN
            payload := jsonb_build_object('table', TG_TABLE_NAME, 'key', key)::text;
        END IF;
    END IF;
    PERFORM pg_notify('switch_session_activity', payload);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql
"""

# As `b7e1d4c9a2f6` installed it.
_PREVIOUS_NOTIFY_FUNCTION = """
CREATE OR REPLACE FUNCTION switch_notify_session_activity() RETURNS trigger AS $$
DECLARE
    body jsonb := to_jsonb(NEW);
    key jsonb;
    payload text;
BEGIN
    IF TG_TABLE_NAME = 'session_activity_items' THEN
        key := jsonb_build_object(
            'tenant_id', NEW.tenant_id,
            'agent_id', NEW.agent_id,
            'session_id', NEW.session_id,
            'room_id', NEW.room_id,
            'key', body->>'turn_id',
            'item_id', NEW.item_id,
            'revision', NEW.revision
        );
        payload := jsonb_build_object('table', TG_TABLE_NAME, 'key', key)::text;
    ELSE
        key := jsonb_build_object(
            'tenant_id', NEW.tenant_id,
            'agent_id', NEW.agent_id,
            'session_id', NEW.session_id,
            'room_id', NEW.room_id,
            'key', body->>'request_id'
        );
        payload := jsonb_build_object('table', TG_TABLE_NAME, 'row', body)::text;
        IF octet_length(payload) > 7500 THEN
            payload := jsonb_build_object('table', TG_TABLE_NAME, 'key', key)::text;
        END IF;
    END IF;
    PERFORM pg_notify('switch_session_activity', payload);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql
"""
