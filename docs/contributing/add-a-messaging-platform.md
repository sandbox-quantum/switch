# Add a messaging platform

A messaging platform (Slack, Teams, Telegram, …) connects to Switch through a
**collaboration bridge**. Adding one takes three things and nothing else:

1. **An adapter folder**: `core/switch_core/bridges/collaboration/<key>/`
2. **One registration line** in `core/switch_core/bridges/collaboration/platforms.py`
3. **A docs page**: `docs/messaging-platforms/<key>.md`

You don't edit Console, telemetry, the session contract or the gateway. They
all read what your adapter declares about itself. If you find yourself editing
one of them for your platform, stop and ask in the PR: it means something is
still hardcoded and should be fixed once for everyone.

`core/tests/switch_core/bridges/collaboration/dummy_platform/` is a complete
minimal example of both kinds of platform (one that dials out, one that
receives webhooks). Read it alongside this page.

## 1. Pick a key

The key identifies your platform everywhere: a bridge's `type`, a telemetry
value, the surface recorded on an answered approval card. It must be 2-32
characters long, use only lowercase letters, digits and underscores, and start
with a letter. Examples: `google_chat`, `whatsapp`, `email`. Registration
refuses anything else.

## 2. The adapter folder

```
core/switch_core/bridges/collaboration/<key>/
  __init__.py
  adapter.py   # the adapter and its connection config
  icon.svg     # the platform's logo
```

### The connection config

A pydantic model that subclasses `BridgeConnectionConfig`. Its fields *are* the
connect form: Console builds the form from this model's JSON schema, so the
field titles, descriptions and defaults are what an operator sees.

- Console masks a field whose name contains `token`, `password`, `secret`,
  `api_key`, `private_key` or `credential`. For any other secret field, add
  `Field(json_schema_extra={"format": "password"})`.
- Hide fields that shouldn't appear on the form with `SkipJsonSchema[...]`.
- Validate early. A config the adapter can't use should fail here, not at
  start.

### The adapter

Subclass `PlatformAdapter` (`bridges/collaboration/adapter.py`). The lifecycle
builds it as `YourAdapter(config=<your validated config>)`.

**Declare who you are.** All of these are class attributes:

| Attribute | Required | What it does |
|---|---|---|
| `display_name` | yes | How a person names the platform ("Microsoft Teams"). Console labels it with this, and cards say an answer came "from" it. Registration refuses an adapter without one. |
| `docs_slug` | no | The page under the published messaging-apps docs. Leave it `None` until the page is published there; Console then links to the docs index. |
| `icon.svg` | no | Shipped in your folder and served to Console, which draws it as an image. Without one Console uses a generic icon. Rename it with `icon_file` if you must. |

**Implement the basics.** These are abstract and every platform must provide
them:

- `start(on_message, on_command, on_agent_joined, on_user_joined, on_app_joined)`
  and `stop()`: connect, and hand inbound events to those callbacks.
- `send_message`, `update_message`, `delete_message`, `send_typing`: post as an
  agent, edit, delete and show typing.
- `create_channel`, `get_channel_type`, `add_agents_to_channel`,
  `add_users_to_channel`, `get_channel_agent_names`: channels and membership.
- `create_agent_identity`, `remove_agent_identity`: give an agent its own name
  and avatar on the platform, where the platform allows it.
- `translate_inbound` and `_render_outbound`: convert between the platform's
  markup and Switch Markdown.

**Everything else has a working default.** Admin messages, approval and
question cards, attachments, reactions, deeplinks and directory search all fall
back to plain text, or say clearly that they're unsupported. Override one only
when the platform can do better. Read the docstring of each method before
overriding it: many spell out guarantees the callers rely on.

**Switch off what the platform can't do.** Capability flags are class
attributes, so Switch and Console can answer before a connection exists:

| Flag | Default | Set it to False when |
|---|---|---|
| `supports_channel_creation` | True | the bot can't create a chat (Telegram) |
| `supports_directory_search` | True | the bot can only see people who have spoken to it |
| `renders_custom_url_schemes` | True | the platform only linkifies http(s) |
| `draws_session_activity` | False | set it to True only if you implement the rich session cards |

There are more flags (reactions, mentions, recovery). Each one is documented
where it is declared.

**Say what your failures mean.** When a bridge fails, telemetry reports one of
`auth_failed`, `network`, `platform_error`, `config_invalid` or `unknown`.
There are two ways to get this right:

- Raise `BridgeCredentialError` when the platform rejects the credentials, and
  `BridgeOperationError` when it refuses an operation. Both are classified for
  you.
- Or override `classify_failure(exc)` to map your SDK's own exceptions, and
  return `None` for anything that isn't yours.

Never classify by matching words in an exception's message or class name.

**Check credentials before saving.** Override `verify_credentials(config)` to
make a cheap authenticated call and raise `BridgeCredentialError` with the
platform's explanation. Without it, a wrong token looks like success and fails
hours later. If your config contains URLs that Switch itself calls, also
override `outbound_urls(config)` so the deployment's outbound policy can check
them.

**Links must be https.** `channel_deeplink` and `home_deeplink` must return
https URLs. Console opens only http(s) links for platforms it has no
special handling for.

### Works on several pods

switch-core can run as several pods on one database. One pod holds each
bridge (`core/switch_core/ownership.py`); the others run a quiet copy of it, to
serve the requests and webhooks that reach them. So:

- **Long-lived connections run only on the pod holding the lease.** Set
  `keeps_quiet_unless_listening = True`, and when `self._listening` is False
  (`set_listening`, called before `start`) open nothing the platform delivers
  events over: no socket, no polling, no subscription kept alive. Only call the
  platform's API. Webhooks are fine on any pod.
- **Drop duplicates using the platform's event id.** Set `message_ref` to the
  platform's own id for the post, the same on every delivery, and
  `external_event_id` on webhooks (section 3). A second delivery then writes
  nothing, whichever pod it reaches.
- **Keep no state in one process that another pod needs.** Memory is lost when
  the bridge moves to another pod, and the other pods never see it. Keep such
  state in the database, or make it safe to lose.
- **Write rows through the transport.** Hand what arrives to the callbacks
  given to `start`, and never write to the database yourself: the router
  decides each row as it is written (`core/switch_core/delivery/router.py`), and
  a row written any other way reaches no agent.

### State that survives a restart

Some state belongs to the adapter rather than to the operator's settings: a
stream position to resume from, a code the adapter issued. Set
`persists_adapter_state = True` to keep it between runs in the bridge's
`adapter_state`, which is not part of the connection config, is never
returned by the API and goes with the connection.

- Before `start`, the lifecycle hands the stored value to `set_adapter_state`;
  read it back as `self.adapter_state`.
- Save with `await self.update_adapter_state(changes)`, which writes `changes`
  over the stored value as it stands when the save's turn comes, so two tasks
  saving different keys (a stream position, a code) both land. Use
  `save_adapter_state(state)` only to replace the whole value on purpose: a
  whole value built from an earlier `self.adapter_state` puts back whatever a
  save in between changed. Either writes only while this process still holds
  the bridge, and raises when it can't, so save from the holder and handle
  the failure.

### Platforms anyone can reach

On some platforms anyone who knows the bot's number can write to it or add it
to a group (Signal). There, a stranger's activity must not make rooms, and
greeting every stranger can cost the number its standing with the platform.
These class attributes and one method handle it in core:

| Attribute | Default | What it does |
|---|---|---|
| `rooms_only_for_linked_members` | False | A new channel becomes a room only when the person whose message, command, join or add it was is a verified linked member of the bridge's workspace: someone who confirmed that chat account on this connection. Anyone else's makes no room, and is counted in `switch.messaging.events_ignored` with reason `not_linked_member`. Before accepting an invite, or staying in a group it would otherwise leave, the adapter asks `await self.is_linked_member(external_user_id)`, which core wires up before `start`. |
| `lobby_notice_every_seconds` | 600 | How often, at most, one person writing in a buddy-chat DM (`direct_chats_are_buddy_chats`) is sent the lobby notice telling them how to link. Per sender. |
| `lobby_notices_per_day` | None | How many lobby notices the bridge sends in a day across everyone, or None for no cap. Set it where messaging new contacts counts against the bot. Counted in memory, so a restart or a move to another pod counts from nothing. |

Override `async may_greet(external_user_id) -> bool` to spare some people the
lobby notice altogether. It is True by default. Signal returns False for
anyone the phone has a name for (an address-book name or a Signal
nickname), who know its owner rather than being strangers, and for everyone
when it can't read its contacts. A verified linked member is never held to
the daily cap or `may_greet`: both are for strangers. Where there is a cap,
a stranger's notice about a channel message is posted in that channel
rather than sent to them directly.

## 3. Receiving events over webhooks (optional)

Some platforms can't keep a connection open to Switch: email, SMS, WhatsApp,
Google Chat. Instead they call an address for every event. To support that:

1. Set `receives_webhooks = True`.
2. Implement `verify_webhook(request)`. Check the request against **this
   connection's own secret**, from your config: an HMAC header over
   `request.body`, a signed token, or a token in the query string for a GET
   address check. Raise `WebhookAuthenticityError` if it doesn't prove itself.
   Don't read or log the body before this passes.
3. Implement `parse_webhook(request)`. It returns an `InboundWebhook`:
   - Set `external_event_id` to the platform's delivery id. That is what makes
     a retried delivery recognisable, so it's handled once.
   - For a request that is the platform checking the address (a challenge to
     echo back), set `handshake` to the text to answer with, and nothing is
     dispatched.
   - Set `answers_inline=False`. Events are acknowledged first and handled
     after; an event that expects its answer in the HTTP response (as a Teams
     card press does) isn't supported on a connection's own address yet.
   - Raise `WebhookPayloadError` for a body you can't read.
   - No I/O here.
4. Implement `dispatch_event(envelope_type, payload)`. It runs in the
   background, after the platform has been answered. Turn the payload into
   `InboundMessage` etc. and call the callbacks you were given in `start`.

Each connection then receives events at:

```
https://<MESSAGING_PUBLIC_URL>/messaging/bridges/<bridge id>/events
```

Switch shows that address on the connection, for the operator to paste into
the platform's settings.

Some platforms take the address through their API rather than a settings page
(Telegram's `setWebhook`, for example). The adapter is given the address
before `start` as `self.webhook_url` (`set_webhook_url`), so it can register
the address itself. That value is `None` when the deployment has no
`MESSAGING_PUBLIC_URL`; raise `BridgeOperationError` from `start` in that case,
because no event could ever arrive. Both GET and POST reach your adapter. Switch answers
immediately and hands the event over in the background, so a slow agent turn
never makes the platform time out and retry.

### Exposing it over public HTTPS

The platform calls that address from the internet, so the deployment needs:

- `MESSAGING_PUBLIC_URL` set to the public origin (scheme and host, no path,
  must be https). This is the same setting the one-click Slack app uses.
  Without it, the connection shows no address.
- The `/messaging` path prefix routed to switch-core (port 8000) on that host,
  with a browser-trusted certificate. If you already route it for the Slack
  app, you're done; see `deploy/remote/helm/switch/samples/ingress.example.yaml`.
- For local development, a tunnel works: `cloudflared tunnel --url
  http://localhost:8000` or `ngrok http 8000`. Set `MESSAGING_PUBLIC_URL` to the
  https URL it prints.

Status codes are answered for the platform's retry logic: 200 when handled,
401 for a bad signature, 400 for an unreadable body, 404 for an address with no
webhook bridge behind it, and 503 (retry later) while the bridge is stopped.

## An official app (optional)

Everything above is a platform each workspace connects with an app of its
own. A server can also offer one **official app** for every workspace, which
Console lists under "Connect with official Switch app". That is an
installer (`MessagingAppInstaller`, `bridges/collaboration/install.py`): one
per deployment, registered only when the server's own app credentials are
configured, and its last act is to render the grant into the connection
config your adapter already takes. Read the module's docstring before
writing one. There are three kinds:

- **OAuth**: the admin approves the app on the platform's own page and comes
  back with a code (Slack, Microsoft Teams, Discord).
- **Claim** (`installs_by_claim`): someone adds the bot to a chat and posts a
  code there (Telegram).
- **Link** (`installs_by_link`): the server holds the platform account
  itself, as a linked device of the team's phone, and the admin scans a QR
  code with that phone (Signal). `GET /gateway/messaging-apps` lists such a
  platform under `linkable`, the link routes are the same for every platform
  (`/gateway/messaging-apps/{platform}/links`), and Console and the dashboard
  draw one shared panel for it: the code and its countdown, then the phone's
  confirmation. A linkable platform needs no Console code of its own, but it
  needs all of these on the server:
  - its installer sets `installs_by_link = True`, and its `release` lets go
    of the account's keys on every disconnect;
  - a `DeviceLinks` (`bridges/collaboration/device_links.py`) that starts,
    reads and cancels a link, put in the `device_links` map that `main.py`
    hands the gateway, keyed by the platform. Register it wherever the
    platform is offered, with or without the server's own app, since a
    workspace may link a phone to an account of its own; the link routes
    answer 404 for a platform with none;
  - its adapter registered (section 4), and its feature flag on where it has
    one: a platform whose adapter isn't registered is neither listed nor
    linked.

A connection on an official app that shares one connection to the platform
(Telegram's bot, Signal's daemon) is handed it before `start`, through
`attach_shared_connection`.

## 4. Register it

Add one line to `PLATFORMS` in
`core/switch_core/bridges/collaboration/platforms.py`:

```python
PlatformRegistration("google_chat", GoogleChatAdapter, GoogleChatConnectionConfig),
```

That publishes your platform to the gateway's platform list (and so to
Console's connect form, labels and icons), to telemetry, and to the session
renderers.

## 5. Tests

Put them in `core/tests/switch_core/bridges/collaboration/test_<key>_*.py`. At a
minimum:

- **Config**: valid configs parse; each invalid one is refused with a clear
  message.
- **Inbound**: a representative platform payload becomes the right
  `InboundMessage` (channel, sender, text, thread, attachments), and your own
  bot's messages are ignored.
- **Outbound**: `send_message`, `update_message` and `delete_message` make the
  right platform calls, with markup rendered by `_render_outbound`.
- **Failures**: `classify_failure` maps your SDK's real exception types
  (construct the real classes, don't guess them).
- **Webhooks**, if you receive them: a correctly signed request is accepted,
  one signed with another secret is refused, a malformed body is refused, a
  retried delivery carries the same `external_event_id`, and the address check
  echoes its challenge.

Mock the platform's HTTP API at the transport level, not the adapter's own
methods. `test_platform_self_contained.py` shows how to drive the webhook
route end to end.

## 6. The docs page

Write `docs/messaging-platforms/<key>.md` for the operator connecting it:

- what to create on the platform side (app, bot, token), step by step
- which permissions or scopes it needs, and why
- what each connection field means
- for webhook platforms: where to paste the address, and the HTTPS requirement
  above
- what doesn't work on this platform (the capability flags you turned off)

Once the page is published on the docs site, set `docs_slug` to its slug.

## Opening the PR

Fill in the **Adding or changing a messaging platform** section of the pull
request template: your adapter's test summary and a short video of the
platform working. [Adding support for a new messaging platform](new-messaging-platform.md)
lists exactly what the video has to show.
