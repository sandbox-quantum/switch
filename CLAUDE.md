# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## This repository is public

Everything you write here is world-readable, permanently, including in git
history — a later commit cannot take it back. Keep internal detail out of it:

- **No credentials or tokens**, not even expired or "test" ones, and not in
  fixtures. A secret committed here is a secret to rotate, not to delete.
- **No internal infrastructure**: hostnames, IPs, cluster or account names,
  bucket names, ARNs, internal URLs. Test fixtures use obvious placeholders.
- **No personal data**: individual email addresses, Slack ids, employee names.
  Prefer a role address to a person's.
- **Keep internal tooling in `internal/`**, which is untracked and stays that
  way. Do not reference internal-only systems from tracked files.
- **Ticket keys** (`CHOO-…`) are fine in source comments and design notes as
  traceability, but write so the comment stands on its own without the ticket —
  a reader outside the company cannot open it. Keep them out of user-facing
  docs and the changelog.

## Project Overview

Switch is an AI agent orchestration and governance platform. It onboards, orchestrates, and secures third-party AI agents using a Postgres-backed message store as the internal message bus. Agents register via the Agent Bridge API and communicate through Switch rooms, with collaboration bridges to external platforms (Slack, Mattermost, Discord, Teams, Telegram).

The target architecture is documented in `docs/`.

## Switch Console

`console/` is a local-first desktop app (Electron; a fork, upstream
attribution in `console/NOTICE`) for managing the local AI coding-agent sessions that
participate in Switch. The upstream app is built around coding workflows
(projects → sessions → conversations); Switch Console is being reworked
around **Switch agents and their sessions** — which rooms an agent belongs to and
is connected to, its config (working dir, identity), and scheduling: e.g.
auto-starting a session when a Slack user addresses an agent that has no live
session, and viewing all sessions in one place. Every provider runs through a
native SDK or protocol adapter in a long-running session host
(`console/docs/sdk-sessions.md`); there is no terminal or prompt injection. It
has its own `console/CLAUDE.md` (→ `AGENTS.md`); read that before working in the app.

## Common Commands

```bash
# Dependencies
uv sync --project core           # install/update Python dependencies

# Local dev infrastructure (Docker Compose)
just init-env                    # first-time setup — generate .env with random secrets
just up                          # start the supporting stack (Postgres) in Docker
just run                         # run switch-core locally (:8000)
just down                        # stop the supporting stack

# Database migrations
just migrate                     # alembic upgrade head
just migration "description"     # alembic revision --autogenerate -m "description"

# Linting & type checking
just format                      # ruff format + ruff check --fix
just check                       # ruff format --check + ruff check (CI mode)
just typecheck                   # mypy core/switch_core/

# Tests
just test                        # pytest core/tests/
just test -k "test_name"         # run specific test
```

## Architecture

**Directory:** `core/switch_core/` — the main Python service package (import root `switch_core`, distribution name `switch-core`). The repo top level splits into three code trees: `core/` (backend package + tests), `gateway/` (operator dashboard frontend), and `console/` (desktop app).

**Module layout:**
- `config.py` — Pydantic `BaseSettings`; all config from environment variables
- `db/` — Database layer
  - `base.py` — SQLAlchemy `DeclarativeBase`
  - `engine.py` — async engine and session factory
  - `models.py` — SQLAlchemy table definitions
  - `stores/` — query methods and domain-specific data access
- `migrations/` — Alembic migrations (`env.py`, `versions/`)
- `room_service.py` / `rooms_yaml.py` — Room lifecycle, configuration, provisioning
- `clients/` — room participants: `actor.py` (identity, membership, writes: `HumanActor`, `AgentActor`, `SystemActor`) and `consumer.py` (the `Consumer` delivery loop and hooks), subclassed by `CommandConsumer` (`command_consumer.py`) and `WorkspaceConsumer` (`workspace_consumer.py`)
- `delivery/` decides who a row is for: `addressing.py` (the rules), `router.py` (`MessageRouter`, which decides every row for every agent in its room as the row is written, in the same transaction) and `recipient.py` (`AgentRecipient`, one agent's decisions and the replies posted on its behalf)
- `bridges/` — External integrations
  - `agent/` — Agent Bridge (HTTP API, MCP server); `protocol/agent_core.py` is `AgentCore`, `protocol/agent_connections.py` holds each `AgentConnection`
  - `collaboration/` — Collaboration Bridge: one `CollaborationCore` per workspace, driving a `PlatformAdapter` (Slack, Mattermost, Discord, Teams, Telegram)
  - `resource/` — Resource Bridge (platform resource management)
- `gateway/` — Management API for the frontend

**Key patterns:**
- Async throughout: all I/O is async (DB, external APIs)
- Dependency injection: stores and services are injected, not global singletons
- Session management: API endpoints use middleware-provided sessions; background work creates sessions explicitly
- Every room participant is an actor writing to the `messages` table through the transport port; only a participant that reads the room has a consumer. Human actors (one `HumanActor` per platform user) read nothing, because the bridge's `WorkspaceConsumer` reads for the whole workspace. Agents read nothing either: the router decides, as each row is written, which agents it is for and stores their own events with it

**The message bus is PostgreSQL** (`transport/postgres.py`). Switch once ran on a
Matrix homeserver; that is gone, and no Matrix server or client library is
involved. A send is an `INSERT` into `messages`, with a per-room advisory lock
assigning `seq` (`db/stores/message_store.py`). The `messages_notify` trigger
calls `pg_notify('switch_message', …)` with the room, `seq` and row id, delivered
on commit (`db/notify_ddl.py`). Every row is written by the router
(`delivery/router.py`), which decides in the same transaction which agents in
the room it is for and stores their own events (`agent_events`) with it. One
`MessageListener` (`messages/notify.py`) holds a dedicated `LISTEN` connection
and wakes the subscribers for that room; each client then reads the rows after
its own cursor, 200 at a time. The notification is a wake-up, never the
payload. Membership changes reach every
process through a `NOTIFY` trigger on `client_rooms` and the signal bus
(`signals.py`, `transport/membership_signals.py`); presence (`transport/ephemeral.py`)
fans out locally and across replicas over the same signal bus
(`ephemeral.event`), drained in per-room order. Names such as
the `matrix_room_id` / `matrix_user_id` columns and wire fields, the
`@localpart:server` id shape and `m.room.message` content types are kept as
stable identifiers and wire shapes, not as a sign that Matrix is in use. In
Python they are `transport_room_id` / `transport_user_id`, and the server name
is `ID_SERVER_NAME` (`MATRIX_SERVER_NAME` is still read, with a warning).

## The Switch skill

Every agent session is started by Switch Console, its sidecar on an SSH host,
or the headless agents controller (`console/packages/agent-controller`); there
are no connector plugins and no standalone runtime. Each session gets the Switch MCP
tools from its own session host, and the room-workflow skill from Console:
`console/packages/plugins/src/switch-skill/SKILL.md` is the single copy,
exported as `@switch-console/plugins/switch-skill`. OpenCode loads it as a
skill file; Codex gets it as developer instructions; Claude Code, Cursor,
Antigravity and Junie get it (without its frontmatter) as system context.

When you change how agents interact with Switch — new/changed MCP tools, in-room
commands, room workflow, event delivery, or anything an agent needs to know —
update that file. It covers every host, so host-specific behavior is named in
the text rather than split into copies.
`core/tests/switch_core/bridges/agent/test_mcp_tool_surface.py` checks its
`## Tool index` against the tools the server registers.

## Code Style

- All import statements must be at the top of files, not inside functions. Use `TYPE_CHECKING` guards to break circular imports.
- Ruff for formatting and linting (`select = ["E", "F", "I", "UP"]`). Line length is not enforced (`E501` ignored).
- mypy with `ignore_missing_imports = true`.
- **Avoid optional parameters and defaults unless truly needed.** Making a parameter optional (e.g., `config: dict | None = None`) hides the caller's responsibility to provide a value. If every call site will pass the argument, make it required. Use defaults only for genuinely optional behavior, not to paper over incomplete call sites.
- **Don't add comments that narrate the change.** Don't drop in multi-line comments explaining what a fix did or why it changed (that belongs in the commit message/PR, not the code). Comments should explain non-obvious intent that stands on its own over time — not document this edit. When in doubt, leave no comment.
- **Reuse existing UI patterns, components, and styles** before making new ones.

## Error Handling Philosophy: Fail Loud, Never Fake

Prefer a visible failure over a silent fallback.

- Never silently swallow errors to keep things "working."
  Surface the error. Don't substitute placeholder data.
- Fallbacks are acceptable only when disclosed. Show a
  banner, log a warning, annotate the output.
- Design for debuggability, not cosmetic stability.

Priority order:
1. Works correctly with real data
2. Falls back visibly — clearly signals degraded mode
3. Fails with a clear error message
4. Silently degrades to look "fine" — never do this

Concrete rules:
- **Missing required config → raise immediately.** Don't log-and-skip when a value is needed for the system to function. If the admin password or shared secret is absent, that's a startup error, not a "skip this step" situation.
- **Don't return booleans for operations that can fail.** Raise a descriptive exception. Callers should not have to check `if not result:` — they should get an error they can't ignore.
- **`logger.info` is not an error signal.** Use `logger.warning` for degraded-but-functional, `logger.error` for broken-but-continuing, and raise for broken-and-should-stop.
- **Catch-and-log is acceptable in event loops** (e.g. a transport's delivery loop) where one bad event should not crash the client. Everywhere else, let exceptions propagate.

## Testing

Prefer tests that check what Switch promises over tests that check how one
function does it. In order of preference, when the behaviour is more than one
function's:

1. **A property**: a claim in `properties/catalog/`, checked by a Hypothesis
   machine on real Postgres (`core/tests/switch_core/properties/`), a Quint
   model (`properties/specs/`), or a pure property over many generated inputs.
   Reach for one when the behaviour crosses processes, tenants, the bridge,
   the message bus, leases or retries. The bugs there are orderings and
   interleavings that no hand-written case thinks of.
2. **An end-to-end scenario**: the fast lane in `console/tooling-e2e/src/fast/`
   (`just e2e-fast`), against a real stack, for a user-visible flow across
   the gateway, core and a platform.
3. **A unit test**: for pure logic (parsing, mapping, formatting, error
   classification), or as a quick regression pin beside one of the above.

**Default-on rule for stateful and distributed paths:** When a change touches
`delivery/`, `transport/`, `signals`, `ownership`/leases,
`bridges/collaboration/`, `session_activity/`, `retention`, `authz`/tenancy, or
`deploy/hosted/`, check `properties/catalog/` first and add or extend a
property, state machine, or fast-lane scenario — or state explicitly in the PR
why a unit test suffices. A fix for a race, a lost or duplicated message, a
cross-tenant read, or a stale cache must come with a check that would have found
it. Pure single-function logic (parsing, formatting, error mapping) can still
use a unit test.

A new checker counts only once it has been seen to fail: plant the bug it is
meant to catch, see it fail, and revert. Say what you planted in the PR.

Tests live in `core/tests/switch_core/`, mirroring the module structure, and
use pytest with pytest-asyncio. Tests that touch the database run against a
real PostgreSQL instance, not mocks and not SQLite. For how to write and run
each kind, use the `testing` skill (`.claude/skills/testing/SKILL.md`).

## Reference Documentation

- **The published docs at https://docs.switchagents.ai are the source of truth**
  for what users are told: read https://docs.switchagents.ai/llms.txt (every
  page, one line each) and fetch the pages you need, or add the docs MCP server
  at https://docs.switchagents.ai/mcp. Their Internals section covers
  architecture and the agent protocol.
- For offline use, `just docs` downloads
  https://docs.switchagents.ai/llms-full.txt (the whole site in one file) to
  `docs/llms-full.txt`, which is gitignored. The docs are not copied into this
  repository; edit them in the docs repository.
- `docs/old/ARCHITECTURE.md` — historical system overview from when Switch ran
  on Matrix. Much of it no longer matches the code; read it for background only.
- `docs/old/api/AGENT_PROTOCOL.md` — the original design of the agent↔Switch
  protocol (connections, the event stream, room slots, failure handling). Parts
  are out of date; where it and the code disagree, the code in
  `core/switch_core/bridges/agent/` is right.
- `docs/old/bridges/` — collaboration bridge setup: `README.md` plus one page each
  for Slack, Mattermost, Discord, Teams, and Telegram
- `docs/old/airtable-setup.md` — offering Airtable on a self-hosted server:
  registering and publishing the Airtable OAuth integration, its redirect
  URL and scopes, saving it under Connector apps or in
  `AIRTABLE_CLIENT_CONFIG_PATH`, and switching it off
- `docs/old/asana-setup.md` — offering Asana on a self-hosted server:
  registering the Asana MCP app, its redirect URLs and distribution, saving
  it under Connector apps or in `ASANA_CLIENT_CONFIG_PATH`, and switching it
  off
- `docs/old/bigquery-setup.md` — offering BigQuery on a self-hosted server:
  registering the Google Cloud OAuth app, redirect URI, user IAM roles,
  saving it under Connector apps or in `BIGQUERY_CLIENT_CONFIG_PATH`, and
  switching it off
- `docs/old/salesforce-setup.md` — offering Salesforce on a self-hosted
  server: the SObject Mutations MCP server, the External Client App, its
  callback URL and scopes, saving it under Connector apps or in
  `SALESFORCE_CLIENT_CONFIG_PATH`, and switching it off
- `docs/old/GATEWAY_OIDC_SETUP.md` — configuring the gateway's bring-your-own
  OIDC browser sign-in (variables, redirect URI, WorkOS Connect setup)
- `docs/old/workos-directory.md` — keeping organizations in WorkOS
  (`ORGANIZATION_DIRECTORY=workos`): what it needs, linking organizations and
  existing accounts with `switch-link-workos`, what a sign-in and the mirror
  bring in or take away, and what is not done yet
- `docs/old/google-workspace-setup.md` — offering Google Workspace on a
  self-hosted server: registering the Google app (Internal or External), its
  redirect URI, saving it under Connectors or in
  `GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH`, and switching it off
- `docs/old/github-app-setup.md` — offering GitHub on a self-hosted server:
  creating the GitHub App, saving it under Connectors or in configuration,
  which wins, rotating its secret or key, and replacing it
- `docs/old/LOCAL_DEVELOPMENT.md` — running Switch locally for development:
  `just` recipes, which port serves what, connecting Switch Console to a
  local server
- `docs/old/observability.md` — what switch-core reports about itself and how
  to turn it on: the metric catalogue and why attributes are declared, the
  split between the liveness and readiness routes and why only the database
  gates readiness, what the process reports in place of an infrastructure
  agent, and what tracing still needs. Monitors and dashboards are not in
  this repository: they are maintained with the deployment's infrastructure.
  Add a new metric to the catalogue here, and its monitors and panels there.
- `docs/old/multi-tenancy.md` — why Switch is multi-tenant the way it is: the
  tenant model, sign-in and onboarding, one official messaging app per
  platform, and the phased plan the work follows. Phases 0 and 1 are built,
  and most of Phase 2; read the code, not this, for what exists today.
- `docs/old/multi-tenancy-phase2-tenants.md` — several workspaces per person:
  how a request picks its tenant, the tenant and invitation API, workspace
  roles, and how sign-up works (§9a)
- `docs/old/multi-tenancy-phase1-db.md` — the Phase 1 database schema as built:
  tables, per-tenant uniqueness, and how a request's tenant is bound
- `docs/old/key-rotation.md` — the server's keys (`SECRET_KEYS`): what each
  derived key protects, moving a deployment off `JWT_SECRET_KEY`, and the
  rotation runbook
- `docs/design/data-retention.md` — what Switch deletes: the per-workspace
  message-retention window, the orphaned-file sweep, the leftover records
  pruned after a grace period, how erasing a person works, and a GDPR design
  note for what is not built (export, audit-log horizon)
- `docs/design/test-suite-consolidation.md` — cleaning up the existing core
  test suite now that properties check the same behaviour: the gates a
  deletion must pass (mutation parity, PR-gating checkers only), the phases
  by area, and progress
- `docs/design/property-testing-v1.md` — the plan for property-based testing:
  the catalog of properties in `properties/`, the model, code, system and UI
  checkers that hold Switch to them, and the first slice
- `docs/old/rds-migration.md` — moving a deployment's Postgres to RDS: the
  proposal and the cutover runbook

There is no separate schema, room-design, HTTP-API or MCP-surface document. Read
those from the code: `core/switch_core/db/models.py` for the schema,
`core/switch_core/room_service.py` for room provisioning and lifecycle,
`core/switch_core/bridges/agent/api/handlers.py` for the HTTP surface, and
`core/switch_core/bridges/agent/operations/definitions.py` for the agent tool
surface — one definition serves both the MCP server
(`bridges/agent/mcp/server.py`) and the HTTP front door
(`bridges/agent/api/operations.py`), so the two cannot drift.
