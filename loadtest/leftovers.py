# Runs inside a switch-core pod, fed to `python -` over `kubectl exec -i`.
# Reads only: it counts what a load run left in the database, after the run's
# cleanup said it was done.
#
#   python - TENANT PREFIX   rows in TENANT named with PREFIX ("load-RUN-" for
#                            one run, "load-" for every load run)
#
# The cleanup counts what it left by asking the gateway's lists, which is what
# a person sees. This asks the tables, which is what the server pays for: on
# staging the lists said nothing was left while more than 32,767 clients were,
# and switch-core stopped starting.
#
# Prints one JSON line. Connects with the pod's own DB_* environment, bound to
# TENANT as the server's sessions are, so row-level security applies.
import asyncio
import json
import os
import sys

import asyncpg


async def count(tenant, prefix):
    conn = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ.get("DB_PORT") or 5432),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
        ssl="prefer",
    )
    try:
        await conn.execute("select set_config('app.tenant_id', $1, false)", tenant)
        named = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        named += "%"
        return {
            "agents": await conn.fetchval(
                "select count(*) from agents where tenant_id = $1 and name like $2",
                tenant,
                named,
            ),
            # An agent's client goes with the agent, in one transaction. One
            # with no agent is a row nothing will ever remove, whichever run
            # made it, so these are counted for the whole workspace.
            "agent_clients_without_an_agent": await conn.fetchval(
                "select count(*) from clients c where c.tenant_id = $1 "
                "and c.type = 'agent' and not exists "
                "(select 1 from agents a where a.client_id = c.id)",
                tenant,
            ),
            "api_keys": await conn.fetchval(
                "select count(*) from api_keys where tenant_id = $1 and label like $2",
                tenant,
                named,
            ),
            "rooms_active": await conn.fetchval(
                "select count(*) from rooms where tenant_id = $1 and name like $2 "
                "and archived_at is null",
                tenant,
                named,
            ),
            # Archived is where a run's rooms end, so these are not leftovers.
            # They are reported because they and their messages stay for good.
            "rooms_archived": await conn.fetchval(
                "select count(*) from rooms where tenant_id = $1 and name like $2 "
                "and archived_at is not null",
                tenant,
                named,
            ),
        }
    finally:
        await conn.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(count(sys.argv[1], sys.argv[2]))), flush=True)
