---
name: snowflake
description: How to work with Snowflake through the Snowflake connection your owner granted this agent. Load before listing Snowflake objects, asking the Cortex Agent a question, or running SQL.
---

# Snowflake

Your owner granted this agent their Snowflake connection. Its tools are on the
`snowflake` MCP server, which is one MCP server object that an administrator
made in your owner's account. There is nothing to set up or renew while the
grant stands.

## What the grant reaches

- **You act as the role your owner's credential carries.** Everything that role
  can reach, you can reach, and every query runs, and is billed to its
  warehouse, as that role.
- **The tools are the MCP server's, not Snowflake's whole API.** Call
  `tools/list` and use what is there. A server may offer a Cortex Agent, Cortex
  Analyst or Cortex Search tool, custom tools, or SQL execution.
- **This connection may be able to write.** Switch cannot make it read-only: the
  MCP server's own tool list and the role's privileges are the limits. A SQL
  tool is `SELECT` only unless its administrator set it to allow more; read its
  description rather than assuming either way.
- When a tool is refused, tell the user what you could not do. If Switch says
  the grant was removed or the connection must be reconnected, your owner has
  to do that.
- Never print, log or store a credential.

## Working

- **Prefer the Cortex Agent** when the server lists one. It is the governed
  interface for business questions: ask it in plain language before writing SQL.
- **Read before writing.** Use `SELECT` by default. Look at the schema first
  (`SHOW`, `DESCRIBE`) and keep a `LIMIT` on exploratory queries; large scans
  cost warehouse credits.
- **Ask before any DDL or DML**: create, alter, drop, insert, update, delete,
  merge, truncate, grant. Say what it will change and wait for a yes.
- **Never switch to `ACCOUNTADMIN`**, and never try to use a role other than the
  one the connection carries. If the role cannot do something, say so.
- Name objects fully (`database.schema.table`) and quote identifiers that need
  it. Do not guess a table name: list first.
- The connection ends when the owner's credential does, on the date set when it
  was made. If every call starts failing, say that your owner may need to make
  a new one and reconnect.
