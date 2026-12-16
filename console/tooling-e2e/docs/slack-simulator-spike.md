# Simulated Slack Bridge Spike: `brekkylab/backlot` Evaluation

## Purpose

Evaluate whether [`brekkylab/backlot`](https://github.com/brekkylab/backlot) can
serve as the simulated Slack backend for Switch's `agentic` E2E lane, running
against Switch's real `SlackAdapter`
(`core/switch_core/bridges/collaboration/slack/adapter.py`) with no mocks inside
Switch.

## Switch `SlackAdapter` Required Surface

Auditing `core/switch_core/bridges/collaboration/slack/adapter.py` yields the
following required Web API and inbound event capabilities:

- **Auth:** `auth.test` (validating `team_id` / `enterprise_id` and `user_id` / `bot_id`).
- **Channel lifecycle:** `conversations.create`, `conversations.archive`,
  `conversations.info`, `conversations.invite`, `conversations.kick`,
  `conversations.members`, `conversations.open`, `conversations.setTopic`,
  `conversations.history`, `conversations.replies`.
- **Users & groups:** `users.list`, `users.info`, `usergroups.create` (optional
  when `agent_usergroups=False`), `views.publish`.
- **Messages & status cards:** `chat.postMessage` (preserving `username`,
  `icon_url`, `thread_ts`, and Block Kit `blocks`), `chat.update` (updating
  Block Kit status cards and interactive approval cards in place),
  `chat.delete`, `chat.postEphemeral`, `reactions.add`, `reactions.remove`.
- **Attachments:** `files.getUploadURLExternal`, `files.completeUploadExternal`,
  `files_upload_v2`.
- **Inbound event delivery:** either Socket Mode WebSocket or signed HTTP Events
  API webhooks (`X-Slack-Signature` + `X-Slack-Request-Timestamp`), which
  `SlackConnectionConfig(event_delivery="webhook")` already supports natively.
- **Fault injection (for Slack-specific E2E checks):** configurable
  `429 Too Many Requests` with `Retry-After` to exercise `Cooldown` /
  `PlatformThrottled` backoff.

## `brekkylab/backlot` Audit (`backlot/routers/slack.py`)

### Supported

- `api.test`, `auth.test`
- `conversations.list`, `conversations.info`, `conversations.history`,
  `conversations.replies`, `conversations.members`
- `users.list`, `users.info`
- `chat.postMessage`, `chat.postEphemeral`, `chat.update`, `chat.delete`,
  `chat.getPermalink`
- `reactions.add`, `reactions.remove`, `reactions.get`, `reactions.list`
- `search.messages`, `search.files`, `search.all`

### Missing / Incompatible for Switch's `SlackAdapter`

1. **No channel lifecycle writes:** `conversations.create`, `conversations.archive`,
   `conversations.invite`, `conversations.kick`, `conversations.open`, and
   `conversations.setTopic` are not implemented. Switch cannot provision, bind,
   or clean up Slack channels against `backlot`.
2. **Per-agent identity and Block Kit `blocks` are discarded:**
   `backlot/routers/slack.py` explicitly ignores `username`, `icon_url`, and
   `icon_emoji` on `chat.postMessage`, and discards caller-supplied `blocks`
   (re-synthesizing blocks from `text` on read-back). Switch relies on
   `username`/`icon_url` for per-agent identity and Block Kit `blocks` for
   status cards and request cards.
3. **No file upload endpoints:** `files.getUploadURLExternal` and
   `files.completeUploadExternal` are not implemented.
4. **No inbound event delivery:** `backlot` is a request/response Web API
   emulator only — it provides neither a signed HTTP Events API webhook
   dispatcher nor a Socket Mode server.
5. **No `usergroups.create` or `views.publish`.**
6. **No `429 Retry-After` fault injection.**

## Decision

### 1. Slack Bridge Simulator: **No-Go for `backlot`; Go for an in-repo Fake Slack HTTP Server**

Because Switch's `SlackAdapter` depends on channel lifecycle writes, preserved
`username`/`icon_url`/Block Kit `blocks`, signed HTTP Events API webhooks, and
`429 Retry-After` fault injection, wrapping `backlot` would require shimming the
majority of the Slack write and event surface anyway.

Instead, PR 4 will add a lightweight, in-repo Fake Slack HTTP server (~300–400
LOC) wired into `ephemeral-stack.sh`:

- Point Switch's real `SlackAdapter` at it via the operator environment variable
  `SLACK_API_BASE_URL` (added in this PR; defaults to Slack's production URL
  when unset, and cannot be overridden via API input).
- Configure the test Slack bridge with `event_delivery="webhook"` and
  `agent_usergroups=False`, so the Fake Slack server posts real HMAC-SHA256
  signed Events API callbacks directly to Switch's existing HTTP Events API
  endpoint.
- Store full message state (`text`, `blocks`, `username`, `icon_url`,
  `thread_ts`, reactions, edits, deletes) and expose a small harness control API
  to post as simulated humans, poll bot posts/status cards (`SlackPlatform`
  implementing `ChatPlatform`), and inject `429 Retry-After` faults.

### 2. Future Connector Environments: **Go (Deferred) for `backlot`**

`backlot` remains a strong candidate for **simulated external-connector
environments** (GitHub, Gmail, Google Drive, Jira, Notion, and S3 with ACLs and
MCP) when testing Switch agents that interact with external SaaS tools in CI.
