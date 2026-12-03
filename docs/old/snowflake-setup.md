# Snowflake on a self-hosted server

Agents can query Snowflake through a Snowflake-managed MCP server that an
administrator makes in their own account. Nothing is registered on the Switch
server: each person pastes a programmatic access token (PAT) and names the
account and MCP server, from Switch Console. How it works is in
[`docs/design/service-connections-v2.md`](../design/service-connections-v2.md),
under Snowflake.

**Status.** Snowflake is listed on the server, but cannot be connected yet:
Switch does not hand a key that never expires to an agent, and a PAT ends on a
date Switch cannot read. The listing says so until that rule changes. This
guide is what a Snowflake administrator does once it can.

## What you need

- A Snowflake account, on a host of the form
  `<organization>-<account>.snowflakecomputing.com` (underscores written as
  hyphens).
- `ACCOUNTADMIN` or a role with `CREATE MCP SERVER` and the privileges below,
  to make the server object and the role. Do not give agents `ACCOUNTADMIN`.

## Make the MCP server

In a database and schema you choose, create the server. Snowflake recommends
exposing a Cortex Agent as its one tool, so agents get one governed interface:

```sql
CREATE MCP SERVER my_db.my_schema.switch_mcp
  FROM SPECIFICATION $$ ... $$;
```

The specification lists the tools. A SQL execution tool's `read_only` setting
defaults to `true`, which allows only `SELECT`; setting it to `false` lets it
run DDL and DML as the role, unless the account parameter
`CORTEX_MCP_SERVER_FORCE_SQL_EXEC_READ_ONLY` is `TRUE`. Leave it at `true` for
agents that should only read.

## A least-privileged role

```sql
CREATE ROLE switch_agent;
GRANT USAGE ON MCP SERVER my_db.my_schema.switch_mcp TO ROLE switch_agent;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_AGENT_USER TO ROLE switch_agent;
GRANT USAGE ON WAREHOUSE my_wh TO ROLE switch_agent;
```

Add `USAGE` on the databases and schemas and `SELECT` on the tables the agents
should read, and on the Cortex Agent or semantic view the server uses. Grant
write privileges only on purpose.

## The token

Make a PAT for a user whose default role is that role, with the role
restriction set to it:

```sql
ALTER USER switch_user ADD PROGRAMMATIC ACCESS TOKEN switch
  ROLE_RESTRICTION = 'SWITCH_AGENT' DAYS_TO_EXPIRY = 30;
```

- A PAT lasts 15 days unless you set otherwise, and at most 365 days unless an
  authentication policy lowers that.
- A PAT needs the user to be under a **network policy** to be used (and to be
  made, for a service user), unless an authentication policy waives it. Allow
  the Switch server's outbound address.
- Snowflake shows the token once. Paste it into Switch Console and nowhere else.

## Connect, and take it back

In Switch Console, open Connectors, then Snowflake, and enter the account (as
in `acme-marketing-test-account`), the database, the schema, the MCP server
name and the token. Switch checks the account and token with Snowflake's REST
API before it stores anything.

Switch cannot revoke a PAT. Disconnecting forgets it; to end it, remove it at
Snowflake:

```sql
ALTER USER switch_user REMOVE PROGRAMMATIC ACCESS TOKEN switch;
```

## Turn it off

Add `snowflake` to `DISABLED_SERVICES`, or set the entry's `enabled: false`.
