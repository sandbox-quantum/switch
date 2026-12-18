"""The trigger that stamps each `cloud_machines` row with the transaction that last wrote it.

The box scaler reads the hosted controller's machine list every few seconds.
With thousands of boxes, sending every machine each time is the cost, so the
list can be asked for only what changed since a cursor
(`GET /hosted-controller/machines?since=…`).

**Why a transaction id, not `updated_at`.** A timestamp is set when a
transaction runs, not when it commits: a write that commits after a reader
has moved its cursor past the write's time is never sent. Instead every row
carries `change_xid`, the 64-bit id of the transaction that last wrote it,
and the reader's cursor is the oldest transaction still running when it read
(`txid_snapshot_xmin`). Any write by a transaction older than that had
committed (or rolled back) before the read, so the read saw it; any younger
one has an id at or above the cursor, so the next read sends it. A row can be
sent twice, never missed.

**It is a trigger rather than a column the writers set** so that no write can
forget it, the same reason `notify_ddl.py` gives for messages. A writer that
changes something the list derives from another table sets nothing here
directly: it writes the machine's row in the same transaction, and the trigger
stamps it. A provision result sets the row's `updated_at`
(`record_provision_result`) and a missing report sets `change_xid` itself
(`record_box_missing`), so `box_expected` is sent again either way.

The migration that installs this carries its own frozen copy; this copy is
what `create_all` builds for the tests.
"""

from __future__ import annotations

CHANGE_XID_FUNCTION_NAME = "switch_cloud_machine_change_xid"
CHANGE_XID_TRIGGER_NAME = "cloud_machines_change_xid"

CREATE_CHANGE_XID_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {CHANGE_XID_FUNCTION_NAME}() RETURNS trigger AS $$
BEGIN
    NEW.change_xid := txid_current();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

CREATE_CHANGE_XID_TRIGGER = f"""
CREATE TRIGGER {CHANGE_XID_TRIGGER_NAME}
    BEFORE INSERT OR UPDATE ON cloud_machines
    FOR EACH ROW EXECUTE FUNCTION {CHANGE_XID_FUNCTION_NAME}()
"""

DROP_CHANGE_XID_TRIGGER = (
    f"DROP TRIGGER IF EXISTS {CHANGE_XID_TRIGGER_NAME} ON cloud_machines"
)
DROP_CHANGE_XID_FUNCTION = f"DROP FUNCTION IF EXISTS {CHANGE_XID_FUNCTION_NAME}()"
