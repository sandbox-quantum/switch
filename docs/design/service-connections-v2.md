# Service connections: v2, services beyond GitHub

Status: built (Phases 1 and 2). This note covers what v2 adds to
[`service-connections-v1.md`](service-connections-v1.md): any OAuth vendor
whose tools are its own MCP servers or its command-line tool, and any vendor
people connect with a key they paste, connected, granted and called from a
session on generic parts. Atlassian (Jira), Linear, Google Workspace, Airtable and
Datadog are live; Datadog was built as the first key, and signs in at the
site people pick now that keys are refused (see [Keys](#keys) and
[Datadog](#datadog)). v1's tables,
broker checks, agent routes, token cache and redaction carry over unchanged;
GitHub works as it did.

## What changes from v1

| v1 | v2 |
|---|---|
| One adapter, GitHub's, built by hand in `main.py` | Built from the catalog (`connections/registry.py`): each enabled entry names its `adapter`, `github`, the generic `oauth`, or `api_key` |
| Catalog `connection.yaml` v2 | v3: `adapter`, `token`, `auth.oauth`, `auth.identity`, `mcp` or `cli` (below) |
| Every token minted per issue, at most an hour | `minted` (GitHub) or `pass_through`: the owner's own access token, with the catalog's lifetime cap |
| Grants with a level, tools and resources | A pass-through grant is **on or off**: it takes the connection's level |
| Connecting through GitHub's own flow | A generic flow for `oauth` entries; GitHub keeps its own |
| No vendor tools in a session | One loopback MCP server per granted vendor server, run by the session host |
| A service is set up or not | `DISABLED_SERVICES` switches one off, with a reason people see |

## Catalog v3

```yaml
slug: atlassian
enabled: true
adapter: oauth                # github | oauth
auth:
  type: oauth
  refresh: rotating           # rotating | reusable
  oauth:
    registration: dynamic     # dynamic: Core registers its own client
                              # static: the operator's, saved in the dashboard or named
                              # by <PREFIX>_CLIENT_CONFIG_PATH (client_settings)
    redirect: [loopback, core]   # loopback (Switch Console) and/or core (Core's
                                 # callback); a server picks with SERVICE_SIGN_IN_REDIRECT
    loopback_ports: [39231, 39232, 39233, 39234, 39235]
    prompt: consent           # sent with every authorization
    # authorization_params: { access_type: offline }   # also sent with every
    #   authorization; only keys Core does not set itself (access_type,
    #   include_granted_scopes)
    revocation_discovered: true   # or revocation_url: https://…; with neither,
                                  # remove_access: where people remove Switch
    # revocation_ends_tokens: true   # revoking the sign-in ends its tokens too
    #   (Google's, GitLab's); unsaid, they are taken to live until they expire
  identity:                   # GET with the token; dotted paths in its JSON
    url: https://api.atlassian.com/me
    account_id: account_id
    label: email
    # mcp_tool: whoami        # in place of url: call this read-only
    #                         #   tool on the entry's MCP server
    # arguments: { query: me }  # with mcp_tool only: fixed arguments for
    #                           #   the tool, in place of {}
token: { kind: pass_through, max_lifetime: 28800 }
# token.note: shown in Switch Console beside how long agent access lasts, for
#   a vendor that limits it further (Sentry)
mcp:
  servers:
    - { name: atlassian, url: "https://mcp.atlassian.com/v2/mcp" }
access:
  read:  { scopes: [...] }
  write: { scopes: [...] }
tools: { mode: pass_through } # the vendor's tool list as it is, until classified (`listed`)
```

The loader stays strict and refuses an entry whose fields contradict its
adapter: a GitHub entry with MCP servers, a pass-through GitHub token, an
`oauth` entry without its client, identity or tools, a minted token that
outlives an hour, and so on. Without `authorization_url` and `token_url`, the
endpoints are discovered from the first MCP server: the metadata its 401 names
(RFC 9728), else the well-known addresses, then the authorization server's
metadata (RFC 8414), which must offer PKCE with S256. A dynamically registered
client always discovers. Placeholder entries keep their short form.

An `oauth` entry's MCP server may name a `read_url`: the same server in the
vendor's own read-only mode, differing from `url` only in its query (Supabase's
`?read_only=true`). A read grant is given it in place of `url`. It is for a
vendor whose tools both read and write, such as a SQL tool, where no list of
tools by level could hold a grant to reading, and only for an entry that also
has a write level. A pass-through grant takes its connection's level, so a
read-level connection's grants call the read-only server.

An identity path may index a list with `0`, for a vendor that answers with the
one account a sign-in reaches inside a list (Supabase's organizations, since
its sign-in picks one). The list must hold exactly that entry: an answer with
none or several fails the sign-in rather than picking one.

The adapter is named for how it signs in, `oauth`, not for how its tools are
reached. Its entry delivers its tools one of two ways, never both: the vendor's
MCP servers (`mcp`), or the vendor's command-line tool (`cli`), which the
session host runs as one Switch tool:

```yaml
cli:
  name: example            # the tool's name in the session, beside `switch`
  binary: excli            # run directly, never through a shell
  token_env: EXCLI_TOKEN   # set only in that run's environment
  config_env: EXCLI_CONFIG_DIR   # where the tool has one: a folder per session
  allow: [items, boards]   # a command's first argument must be one of these
  commands:                # optional: the only commands, word for word, each
    - [items, list]        # followed only by its options
    - [items, get, record]
  deny: [auth, --profile]  # first arguments, and flags refused anywhere
  path_flags: { --upload: read, --output: write, -o: write }
  path_args: [{ after: +put, direction: read }]   # `excli +put <file>`
  output_cap_bytes: 65536  # more goes to a file
  timeout_s: 120
  token_refused:           # how a run says the vendor refused its token,
    exit_code: 1           # so the session host asks again and retries once
    json_path: error.code  # in the JSON the tool writes to standard output
    value: 401
```

An entry with a `cli` has no MCP server to discover from, so it names its
`authorization_url` and `token_url` (and `revocation_url`, where the vendor has
one), and its client is the operator's (`registration: static`). No two
entries may give a session a server of the same name.

A static client is the server operator's, and comes from one of two places
(`connections/app_credentials.py`): a row saved from the dashboard's Connector
apps page (`service_app_credentials`, its secret encrypted with the keyring),
or the JSON file `<PREFIX>_CLIENT_CONFIG_PATH` names, holding `client_id` and
`client_secret` and nothing else. Configuration wins where both are set. With
neither, the service is shown as not set up on this server, and people are told
to ask whoever runs it; a file set but unusable stops the server, and a saved
row that cannot be used leaves the service not set up, with the reason on the
operator's page. A saved client is checked with the vendor before it is stored
and is in use at once. Each connection records the client it signed in through
(`service_connections.oauth_client_id`), so one made through a client the
operator has since replaced is told to reconnect rather than refused by the
vendor.

### Choices before a sign-in

A vendor with regional deployments has a different MCP server, account API
and authorization server at each site. Its entry lists what the person picks
before signing in, as fields from a fixed list (an `api_key` entry's choice
fields, never a secret), and names them in its URLs:

```yaml
auth:
  oauth:
    registration: dynamic
    redirect: [loopback]
    choices:
      - { name: site, label: Example site, secret: false,
          choices: [example.com, eu.example.com] }
  identity:
    url: "https://api.{site}/me"
mcp:
  servers:
    - { name: example, url: "https://mcp.{site}/v1/mcp" }
```

Any URL an OAuth entry names may hold `{name}` for one of its choices: its MCP
servers' (which a dynamically registered client's endpoints are discovered
from), its identity's, and its `authorization_url`, `token_url` and
`revocation_url`. The loader refuses a template naming anything else, a
choice that is secret or has no list, and any template at all in an entry
without choices.

`GET /gateway/service-connections` answers each entry's choices as
`sign_in_choices` (name, label, help and list, as a key form's fields; null
for an entry without), and Switch Console's Connect dialog shows a picker for
each above its Connect button, starting on the connection's own choice when
the person connects again. Switch Console sends what was picked with the
start of the sign-in
(`POST /gateway/service-connections/{service}/flows` with
`choices: {site: ...}`), and sends no `choices` for an entry without, as a
server from before them takes a start. Core refuses, with 422, a start that leaves one out,
picks a value not in its list, or names a choice the entry does not have. The
flow keeps the choices in `sign_in_flows.details`, and every step of the
sign-in calls the URLs rendered with them. The connection keeps them twice:
in `service_connections.choices`, from which the grants answer gives a
session the MCP server at the connection's own site, and in its encrypted
secret, so a refresh or a revocation calls the site the sign-in was made at
without another read. A connection made with a choice the catalog no longer
offers must reconnect.

A client Core registers is registered once per choice: each site is another
authorization server with its own registration endpoint. Its row in
`service_oauth_clients` is keyed by the service and `choice`, the picked
values as one string (a lone choice's value, or compact JSON of several in
the order of their names), so one site's client never replaces another's,
and a connection is held against the client for its own choice. A static
client is the one client at every choice; checking it asks the vendor at the
first of each list only, and says so.

An entry without choices behaves as it always has: its connections keep `{}`,
and its one registered client stays under the empty choice.

Each connection also records how it was made, `service_connections.method`:
`oauth` for a sign-in, `keys` for pasted keys (Datadog's connections from
before the column read so), and `token` for a pasted token (below).
`GET /gateway/service-connections` answers each connection's `method` and
`choices`, null where the person has not connected it. Each entry offers the
ways it connects (`ConnectionDefinition.methods`: `keys` for an `api_key`
entry; `oauth`, and each pasted method it lists, for an OAuth entry). A
connection made in a way its entry no longer offers, as Datadog's keys once
Datadog signed in, reads as needing reconnecting, a grant on it is refused,
and asking for its token is refused before anything it holds is used; its
row is left as it is, so an entry that offers that way again takes the
connection back.

A connection made before its OAuth entry asked for a choice it now needs
(Datadog's keys, pasted before Datadog asked for a site, which sits only
inside what they hold) is treated the same way, with `reconnect_code`
`choices_missing` and "Datadog was connected before it asked for a site.
Connect it again.": nothing it holds is read to fill the choice in. What a
disconnect, or a connect that replaces a connection, says Switch could not
revoke follows the row's `method`, which the broker hands the adapter beside
the secret, so such keys say they are pasted keys rather than a sign-in.

### Choices an app pins

Some vendors put the customer's account in the host: Snowflake's account is
`https://{account}.snowflakecomputing.com`, with its own authorization
server, and its OAuth client is made inside that account. A choice from a
fixed list cannot name an account, and a free-text URL would let anyone
point Core at any host. So a choice may instead be typed to a `pattern`:

```yaml
auth:
  oauth:
    registration: static
    authorization_url: https://{account}.example.com/oauth/authorize
    token_url: https://{account}.example.com/oauth/token
    choices:
      - { name: account, label: Account, secret: false,
          pattern: "[a-z0-9]+(-[a-z0-9]+)+" }
mcp:
  servers:
    - { name: example, url: "https://{account}.example.com/api/{database}/mcp" }
```

Such a choice is **pinned by the app**: whoever saves the entry's static
client (the server's operator, or an organization admin for the
organization's own app) types it with the client ID and secret. It is kept
with the app, in the row's `settings["choices"]`, or in the client's
configuration file as `"choices": {...}` beside `client_id` and
`client_secret`. People who sign in never type or pick it: `sign_in_choices`
offers each pinned choice as its one value (`pinned: true`), and leaves it
out while no app pins it. A start that names another value is refused with
422. Because the secret and the account come from the same row, a client's
secret is only ever sent to the token URL of the account it was made in.

The rules:

- Only a `registration: static` entry takes a pinned choice: a client Core
  registers has no app to pin it.
- A URL may hold a pinned choice only as a whole host label followed by at
  least two labels the template fixes (`{account}.example.com`), or as a
  whole path segment. The loader refuses it beside other text, in a domain
  of one label, in the query, and anywhere else. The pattern is matched in
  full, must compile, and must not match an empty value.
- Each value is checked against its pattern and its place each time it is
  used: when the app is saved (before the vendor is asked), when it is
  loaded, and before every URL is rendered. In a host it must be one DNS
  label and never an `xn--` label, which can spell a look-alike; in a path,
  one unreserved segment that is not `.` or `..`. A stored value changed
  behind the check reaches no host.
- Core's outbound client already follows no redirects and refuses private,
  loopback and link-local addresses (`outbound.py`). The session host checks
  a granted MCP server's address again before it calls it: HTTPS, the
  default port, no user, a host name of two or more DNS labels, none of them
  `xn--`, and not an IP address.
- The account id is `<host>:<vendor id>` (`ConnectionDefinition.tenant_of`:
  the host of the first URL with a pinned choice in its host, or else the
  pinned values), and the label names the host, since a vendor's user ids
  are its own only inside one account. A connection made for other values
  than the app now pins must reconnect: its status is
  `needs_reauthorization` with reason `choices_changed`, and its grants stop.
  A save that changes the pinned values is refused with 409 unless it says
  `replace`; the dialogs first show how many people must reconnect
  (`/impact?new_pins=true`).
- A URL whose authority has user info or a port holds no pinned choice in
  its host.
- The connector-apps API takes `choices` with a save (left out, the saved
  ones stay) and answers each app's `choice_fields` and saved `choices`. The
  dashboard's and Switch Console's app dialogs ask for them beside the
  client ID and secret.
- An entry whose every choice is pinned asks people nothing, so it can be
  connected from the web dashboard where its sign-ins return to Core.

A list choice and a pinned choice may sit in the same entry.

### Pasted credentials beside a sign-in

A vendor whose people can also make a credential of their own (a personal
access token, or an API key and an application key) lists it on its OAuth
entry, beside the sign-in:

```yaml
auth:
  oauth:
    choices:
      - { name: site, label: Example site, secret: false,
          choices: [example.com, eu.example.com] }
  identity:
    url: "https://api.{site}/me"
  paste:                        # at most two: token and keys
    - name: token               # what service_connections.method records
      label: Personal access token
      fields:                   # what is pasted: every field secret
        - { name: pat, label: Personal access token, secret: true }
      headers: { Authorization: "Bearer {pat}" }    # the fields and choices
      expires: vendor           # its vendor ends it on the date it was made for
      alias: "^(expat_[a-z0-9]+)_"   # optional: the part the vendor shows people
      help_url: https://docs.example.com/tokens
    - name: keys
      label: API and application keys
      fields:
        - { name: api_key, label: API key, secret: true }
        - { name: application_key, label: Application key, secret: true }
      headers: { X-Api-Key: "{api_key}", X-App-Key: "{application_key}" }
      expires: never            # offered only with ALLOW_NON_EXPIRING_KEYS
token: { kind: pass_through, max_lifetime: 3600 }   # the sign-in's token only
```

A field may not be named `token` (a template's `{token}` is the whole token
handed out) or after a choice, and every field goes in some header. The
site is the sign-in's choice, picked once for every method. The loader
refuses a method on an entry without MCP servers or on any adapter but
`oauth`, and the entry's `max_lifetime`, still at most seven days, bounds
only the sign-in's own token.

- **Connecting.** `PUT /gateway/service-connections/{service}/paste` with
  `{"method": "token", "fields": {"pat": "..."}, "choices": {"site": "..."}}`.
  Core holds the fields and choices to the entry, then makes an MCP
  `initialize` at the entry's first MCP server, rendered for the site, with
  the method's headers: a vendor that grants MCP by scope answers it with
  the narrowest credential that can use MCP at all. A refusal is a 422 that
  says so; nothing is stored. The entry's identity call is then made with the
  same headers. Where it answers, its id and label name the connection; where
  the credential may not read the account, the credential's SHA-256 is the
  account id, and the label is the token's `alias` match (a public prefix
  such as `expat_ab12`) or "<Service> keys · <site>". The connection is at
  the write level (`KEY_CONSENT`): it reaches whatever the credential allows,
  so a grant on it is on or off. One account is linked to one person in a
  workspace, and pasting again or signing in replaces it in place. The answer
  is `{warning, external_identity, method, choices}`.
- **The services list** carries `paste`, the methods the server offers for
  each service (`method`, `label`, `fields`, `help_url`, `expires` and
  `access_note`), and, for each connection, `access_note` ("Reaches what your
  token allows.", null for a sign-in) and, where its status says it must be
  reconnected, `reconnect_code` and `reconnect_reason`.
- **Expiry.** Switch neither asks for nor stores the credential's end date:
  its vendor enforces it. Every token request makes the same MCP `initialize`
  in place of a refresh, under the connection's lock. A 401 marks the
  connection `needs_reauthorization` with `token_refused`, and the list's
  `reconnect_reason` says a new one must be pasted; an unreachable vendor is
  a retryable 503 that marks nothing.
- **Issuing.** The token is the api_key shape,
  `{"secret": {fields}, "public": {choices}}`, and the grant's MCP servers
  carry the method's header templates, which the session host renders. The
  answer's `expires_at` and `expires_in` are null, `use_until` is an hour
  after the issue, and the broker's "more than `max_lifetime` left" check
  does not apply. Its issuance record is live for that hour, which is what a
  withdrawal's warning names.
- **Never-expiring keys.** `ALLOW_NON_EXPIRING_KEYS`, off by default, offers
  `expires: never` methods. Off, they are left out of `paste`, a paste with
  one is refused (403 `forbidden`), and a connection made with one while it
  was on reads as `needs_reauthorization` (`method_not_offered`), is left out
  of a session's grants, and is refused at issue and grant time. A
  never-expiring key can only be revoked at the vendor. The setting also
  takes a comma-separated list of connectors (`marketo`), which allows such
  keys for those alone. An `api_key` entry's key is handed to agents only
  where the setting allows its connector and its entry gives it a
  `max_lifetime`; otherwise it is refused (`key_never_expires`).
- **Disconnecting** forgets the credential and says that only the vendor
  can revoke it.
- **Switch Console** offers each method under the sign-in ("Use a token
  instead", "Use API keys instead"), on a paste step with the sign-in's own
  pickers above the method's fields, and one line on how long each way
  lasts: the sign-in's token's lifetime, "refreshed by Switch"; "on the date
  you set in <Service>" for `expires: vendor`; "Never expires; only
  <Service> can revoke it" for `expires: never`. A connector's page shows
  `access_note` in place of the level, and for `token_refused` offers "Paste
  a new one", which opens the paste step on the connection's method.

## Tokens

The broker holds every token to its entry's `max_lifetime`, and a minted one to
the hour, as before, except a credential pasted in place of a sign-in, whose
end only its vendor knows (see "Pasted credentials beside a sign-in"). For a
pass-through service:

- The adapter hands out the owner's cached access token, never `revocable`:
  revoking it alone would end the owner's connection. An adapter that offers it
  as revocable is refused.
- Core renews it while 15 minutes remain, ten more than the agent host's own
  five, so the host does not ask again on every use.
- The token answer (contract §5) gains `expires_in`, the remaining life as Core
  counts it, and `use_until`, the earlier of the expiry and an hour from now.
  The agent host times its cache from when the answer arrived and asks again
  five minutes before `use_until`, so the grant checks run at least hourly
  whatever the vendor's lifetime. It does not hand out a token past
  `use_until` while Core cannot be reached.

An entry whose vendor's token answer carries no `expires_in` names
`auth.oauth.token_expiry: introspection` (Salesforce's opaque tokens). Core
then asks `introspection_url` (RFC 7662) about each access token it is given,
at sign-in and at every refresh, and counts the lifetime from its `exp`. An
answer that is not active asks for a new sign-in; one with no `exp` fails; and
a token answer that does carry `expires_in` is refused, since it is not the
kind of token the entry was written for. Nothing is assumed.

A removed grant stops a running session within a minute: the agent host reads
the grants again at most every 30 seconds while it holds a token, drops one
whose grant has moved on or gone, and the next ask is refused. While Core
cannot be reached that check cannot run, and `use_until` bounds it to the
hour. A token already handed out stays valid at the vendor until it expires:
for a pass-through service nothing can revoke the owner's token alone (for
Google, revoking it would end the owner's whole sign-in), so its issuance
record is marked withdrawn and the change's `warning` says until when it may
keep working, up to the entry's `max_lifetime` (an hour for Google, eight
hours for Atlassian, whose tokens cannot be asked for shorter). A disconnect,
or a reconnect that replaces the sign-in, also revokes the sign-in itself
where the vendor allows it. Where that ends its tokens too
(`revocation_ends_tokens`, Google's and GitLab's), and the revocation succeeded, the
warning leaves the service out.

## Connecting

Routes under `/gateway/service-connections/{service}/flows`: start, authorize,
callback, complete, status and drop.
Switch Console starts a flow with a one-time state, its listener's port and a
completion secret. Core keeps the PKCE verifier and exchanges the code, so
neither Console nor the browser holds a token. The browser comes back the way
the server names for the service where it can offer it, else the first way the
catalog allows that it can:

- **loopback**: straight to Console's listener on 127.0.0.1. With
  `loopback_ports`, only on one of them; Console listens on the first free one.
- **core**: to Core's callback (needs `GATEWAY_PUBLIC_URL`), which sends the
  browser straight on to Console's listener with the code. A cookie set as the
  browser left through Core ties it to that browser, and the callback takes a
  flow's code once; a page is shown only when the return cannot be verified
  or the consent was cancelled.

A sign-in the gateway starts (`POST …/flows/web`) always comes back to Core's
callback, so an entry signs in on the web wherever it lists `core` and the
server has `GATEWAY_PUBLIC_URL`. The way back below is Console's.

A deployment names the way back per service in `SERVICE_SIGN_IN_REDIRECT`, JSON
such as `{"atlassian":"core"}`; a service it does not name comes back the first
way its entry lists, which for an entry listing both is loopback. A slug not in
the catalog, or a way its entry does not list, stops the server as it starts;
the config itself checks only the slug's shape, so reading it (as a migration
does) never loads the catalog. `core` on a server without `GATEWAY_PUBLIC_URL`
is a warning at startup: the service signs in through loopback where its entry
lists loopback; otherwise it cannot be connected until `GATEWAY_PUBLIC_URL` is
set. Every replica needs the same value, because they share one registered
client per service and choice, and replicas that differ keep replacing it.
To change the value, restart every replica together (scale down, then up),
not as a rolling update; otherwise people may have to reconnect more than once.
Some vendors take Core's callback,
`<GATEWAY_PUBLIC_URL>/gateway/service-connections/<service>/flows/callback`,
only once their admin has allow-listed it (for Atlassian, an admin of each
site people sign in to; for Datadog, an admin of each organization, under
the MCP OAuth redirect URLs in Organization Settings), so that comes first; until then the vendor shows its
own error page, which never reaches Switch, and the start answers the callback
(`callback_url`) for Console's Connect dialog to show under its spinner with
the line "If <Service> shows an error, an admin must allow-list this URL at
<Service>." Core's callback is registered wherever the entry lists it and the
server has a public URL, beside Console's listener where the entry lists
loopback, whichever way the server names: every vendor measured registers
both (Atlassian, Bitbucket, Trello, Pendo, Datadog, Cloudflare, Notion, Sentry
and Supabase, 2026-12-07), and those with an allow-list check it at sign-in,
not at registration. Setting or removing `GATEWAY_PUBLIC_URL` therefore
registers a new client at the next connect, and every connection to that
service on the server reads as needing to reconnect, once; naming a way back
no longer does. For a client the
operator registers, Connector apps lists the same addresses.

Console's listener brings Console to the front as the code arrives, and
posts it back with the completion secret; in that one step Core exchanges
it, reads the account, refuses an account already linked to another person
in the workspace, and writes the connection through `broker.connect()`.
There is no confirm step: the person chose the account at the vendor. The
flow then reads `connected` (with the account and any warning) or `failed`
(with the reason), holding no token, until Console drops it or it expires.
The consent recorded is what the vendor granted: write where every write
scope was granted, else read. A vendor whose consent page offers levels the
scopes asked for cannot tell apart, and whose token answers with its own
list of permissions, is read by markers instead,
`access.consent: {read: <scope>, write: <scope>}`: write where the token's
`scope` holds the write marker, read where it holds only the read marker, and
the sign-in is refused where it holds neither. Only an OAuth entry with both
levels names markers. Flows are rows in `sign_in_flows`, so any process can
take any step: ten minutes each, at most 256 per workspace, one per person.

A dynamically registered client is the deployment's own, kept in
`service_oauth_clients` (one row per service and choice, encrypted with the
keyring, re-encrypted at key rotation, no tenant). Registration asks for a
public client with the entry's scopes, Console's listener where the entry lists
loopback, and Core's callback only where sign-ins come back through it, under a
lock held in the database, and is repeated when the registration endpoint,
redirects or scopes change. A secret a
vendor issues to such a client anyway is not used.

## Sessions

The grants answer gains `mcp_servers` (contract §5). For each, the session host
(`host/vendor-mcp.ts`) serves an MCP server on loopback, behind a bearer made
for the run, given to the coding tool under the server's own name beside
Switch's. Every list and call asks the agent host for the token over the pipe,
adds it to the session's redactions, and calls the vendor over HTTPS with
redirects refused. A 401 asks again, naming the refused token, and retries once.
A vendor has 20 s to list its tools and two minutes per call, so a slow or
failing vendor is one failed server and the Switch tools keep working.

The session's loopback token endpoint, which GitHub's helpers use, serves only
services with a helper on the machine. No other service's token is ever in the
coding tool's environment, arguments or files.

Only text reaches the coding tool: anything else a vendor tool answers is
replaced by a line saying what was left out.

The grants answer also gains `cli_tools`. For each, the session host
(`host/vendor-cli.ts`) serves one tool on loopback, under the entry's `cli.name`,
taking `{args}`: the command line after the binary, one argument per item. The
host runs the vendor's binary itself:

- **Checked first, never a shell.** The first argument must be allowed and not
  denied; a denied flag is refused in any form (`--f`, `--f=v`, `-fv`); short
  options may not be combined, so no path flag hides in a cluster; `--` is
  refused. A positional file (`path_args`) must come right after its word,
  wherever that word stands, so no option can stand between them. Every path
  is checked against the session's folder before anything else: nothing runs,
  and no token is asked for, for a refused command.
- **A folder of its own.** Each run works in a fresh folder holding only an
  empty `.env` (a tool that loads `.env` from its folder or a parent's finds
  that one and stops) and the files staged for it. A path flag's file must be
  inside the session's folder once symbolic links are resolved: a file read is
  copied in, a file written is moved out once the run succeeds. Anything else
  the run leaves, such as a download, moves to `.switch/<tool>/` in the
  session's folder, which git ignores, and the answer says where.
- **The token, and nothing else.** The run's environment holds the token in
  `token_env`, or what the entry's `env` templates make of it, a configuration
  folder and home kept for the session, and the host's own proxy and
  certificate-authority settings; nothing of the coding tool's. An `oauth`
  entry's `env` may name `{access_token}` and, where the entry keeps the
  sign-in's `instance_url` (`revocation_domain`), `{instance_url}`: Core then
  hands the session host both as one value, as it does an API key's fields,
  and a connection made before Core kept the address must be connected again.
- **Listed commands.** Where the entry has `commands`, a run must begin with
  one of them, word for word, and its next argument must be an option. This
  is for a tool that reads its command from every word before the first
  option, in any order (`sf data query`, `sf data delete record`): an allowed
  first word alone would let a further word name another command. A session
  host says it enforces this when it asks for a token (`cli_commands=true`),
  and Core refuses one that does not, as it does for tool levels. The token is asked for on every run, added to the session's
  redactions, and scrubbed from the output.
- **Refused, timed out, too long.** A run that ends as `token_refused` says is
  run once more on a token asked for again, naming the refused one. A run past
  `timeout_s` is stopped. Output past `output_cap_bytes` is saved to
  `.switch/<tool>/` and its path returned with the start of it; past 64 MiB the
  run is stopped.

The binary is the entry's pinned build (`cli.release`): a version and, per
machine (`<platform>-<arch>`, as Node names them), an archive's URL, its
SHA-256 and the binary's path inside it. On a tool's first use on a machine,
the session host (`host/cli-binaries.ts`) downloads its archive over HTTPS,
keeps it only if the SHA-256 matches, unpacks it with the system's `tar` (which
reads `.zip` too on Windows) and installs it under
`~/.local/state/switch/tools/<binary>/<sha256>/`, once per machine. Upgrading a
tool is a catalog change; a machine without a build is told so when the tool
is called. What each install found (installed, failed, no build here) is kept
in that folder's `status.json`, and the agent controller reports it with `git`
and `gh` in its status (`ok`, `missing` or `unsupported`).

Pinning the build in the catalog means Core names a binary that session hosts
run. The SHA-256 is what holds it: a host runs only an archive that matches the
hash shipped in the catalog, never a newer one a vendor publishes.

## Grants

A pass-through service's grant names no level, tools or resources: the broker
gives it the connection's level and refuses one that names any, and issuing
reads the level from the connection as it is now, so reconnecting read-only
narrows every grant at once.

An OAuth entry whose MCP tools are listed by level (`tools: { mode: listed }`)
is the exception: its grants still hand the agent the owner's own token, but
each names a level, Read by default, and may name tools like any other grant.
The session host serves the vendor's MCP servers to the session and calls the
vendor itself, so the token never reaches the CLI. For such a grant, the
grants list carries `listed_tools`, the tools its level and tool choice give.
The host lists only those, and refuses a call to any other without sending it
to the vendor. A vendor tool on neither list is offered to no grant, so a tool
the vendor adds stays hidden until the entry lists it. This holds a grant to
reading where the vendor's own consent cannot be read back (Stripe). It is
Switch's check, not the vendor's: the token itself can still do what the
connection allows. Such an entry names a read and a write level, takes no
pasted credential, and the catalog says so as `grant_levels`, for Console to
show a Read or Read and write choice under the switch. A write grant still
needs a write connection. Console and the dashboard show such a service as a
switch beside GitHub's grant and repository picker, saying that the agent acts
as its owner there, that off stops its sessions within a minute, and, for a
token that lives longer than an hour, that a token already handed out may
keep working until it expires.

An entry may instead take its levels from the vendor's own tool annotations
(`tools: { mode: vendor_labels }`). Its grants name a level, as above, but no
tools: the grants list carries `vendor_read_only`, true for a read grant, and
the host then offers only the tools the vendor's `tools/list` annotates
`readOnlyHint: true`, refusing a call to any other. A write grant is offered
every tool. A tool without the annotation counts as write, so a tool the vendor
adds lands on the safe side and the entry needs no change. The annotations are
the vendor's, not Switch's, and the MCP specification calls them hints, so the
catalog says so as `levels_from_vendor` and Console tells people. The entry may
name `never`, tools no grant is offered whatever their annotation (money
movement); the grants list carries them as `withheld_tools`.
`GET /gateway/service-connections/{service}/tool-levels` reads the vendor's
tool list with the owner's own token, under the MCP identity call's limits,
and answers what each level offers (`read`, `write`, `never`); the grant card
shows it under the level choice, read only when opened.

`GET /gateway/service-connections/{service}/agents` lists the caller's own
agents in the workspace, each with whether it holds a grant on the service and
whether others can address it, for the "used by" list and the checklist
Console offers after connecting. Another member's agents never appear; an
unknown or placeholder slug is 404.

"Others can address it" (`addressing_open`, here and on the agent's grants
list) is true for an open policy, for a rule that admits every person or a
person by an identity the owner has not claimed, and for a rule that names any
agent, by id or `"*"` (`AddressingPolicy.admits_others` in `addressing.py`).
The owner's own agents (`owner_agents`) do not count: they already act for the
owner, so the default policy, "you and your agents", raises no warning. An
agent is not the person, though: whoever addressed the owner's other agent can
have it pass the request on, and the grant is then used for them. Nothing
refuses that path, which an `owner_agents` rule admits; "Make owner-only", in
Console and the dashboard alike, sets the owner alone, which closes it.
Carrying the originating person on agent-to-agent messages, so that "you and
your agents" can be safe for an agent with grants, is a later follow-up.

## Switching connections on

Connections are always on. The `service_connections` feature flag that once
held the whole feature back is still accepted in `FEATURE_FLAGS_ENABLED`, so a
deployment that lists it keeps starting, and is always reported on. GitHub's
own connect routes and the older catalog (`/gateway/provider-connections`, for
a Console from before connections) stay for older Consoles.

## Switching a service off

`DISABLED_SERVICES` is JSON, `{"<slug>": "<reason>"}`; an empty reason reads
"Switched off on this server." A switched-off service is listed with its
reason and cannot be connected, granted or issued a token (403 `forbidden`);
disconnecting still works. A slug outside the catalog stops the server.

## Switching a service on for a workspace

A workspace admin switches each catalog service on or off for the workspace
(`GET` and `PUT /gateway/workspace/services[/{service}]`, admins only,
and the operator in a workspace they belong to). A service with no setting
takes the workspace's default, `tenants.services_on_by_default`, which is on:
a new workspace starts with every catalog service on until an admin switches
one off. A row is written only when an
admin touches the switch, and each change is audited
(`workspace_service.enabled` / `.disabled`).
The list carries `connected_members` and `granted_agents`, what Console shows
before an admin confirms switching off.

Off, nobody in the workspace can start a sign-in, paste a key, connect, grant
or be issued a token for the service: 403 `forbidden`, "Atlassian is not
enabled in this workspace. Ask a workspace admin; they switch it on under
Connectors in Switch Console." The server's own `DISABLED_SERVICES` reason is
checked first. A sign-in that completes after the switch is refused and
revoked at the vendor. Grants are kept, but the grants list a session reads
leaves the service out, so a running session loses the service within half a
minute, as it does a removed grant: its host restarts it without the service.
A token already handed out may be used until that restart, except GitHub's,
which the switch queues and revokes before it answers (`warning` when some
could not be yet; the five-minute tick keeps trying). A pass-through token is
marked withdrawn, and the `warning` says until when it may keep working. On
again, the grants come back with no re-grant.

The service list (`GET /gateway/service-connections`) carries
`workspace_enabled` per service. Like the switch, the list exists only with
the flag on.

Beside `unavailable_reason`, the sentence people read, each entry carries
`unavailable_code`, null when the service can be granted, so a client can say
what each person can do about it (`UnavailableCode` in
`connections/broker.py`):

- `coming_soon`: the catalog has it switched off.
- `switched_off`: the operator switched it off (`DISABLED_SERVICES`).
- `needs_https`: its app can't work on this server: GitHub's App needs
  `GATEWAY_PUBLIC_URL` to be https, or loopback http (`localhost`,
  `127.0.0.1` or `::1`, as on a server Switch Console runs at
  `http://127.0.0.1`), and it is plain http to another host.
- `app_not_set_up`: its app is the operator's to set up, under Admin →
  Connector apps, and is not (`server_setup_needed` is true for exactly this).
- `not_set_up`: nothing on this server connects it, and no app would.
- `not_fully_set_up`: it can be connected but not granted: its app lacks a
  part (a GitHub App configured with no signing key).
- `key_never_expires`: it connects with a key that never expires
  (`token.max_lifetime: null`), which Switch never hands to an agent, so it
  can be neither connected nor granted. One already connected can still be
  disconnected, and an existing grant is refused at issue time (403
  `forbidden`).

`get_my_context`'s `services` carry the same code.

## Keys

For a vendor whose people connect with a key rather than a sign-in (PagerDuty,
Snowflake and the like, and Datadog until it signed in), an entry names
`adapter: api_key`:

```yaml
adapter: api_key
auth:
  type: api_key
  refresh: none                 # a key is used as it is
  api_key:
    fields:                     # 1 to 4; at least one secret
      - { name: api_key, label: API key, secret: true, help: Where to make it. }
      - name: site              # not secret: a choice, never free text
        label: Site
        secret: false
        choices: [example.com, eu.example.com]
      # or a value held to a pattern (an account, a subdomain), in place of
      # choices: `pattern: "[a-z0-9][a-z0-9-]{0,62}"`, matched in full
    identity:                   # checks the key, before anything is stored
      method: GET               # or POST, with a JSON body or a form
      url: "https://api.{site}/me"          # a URL names choices and patterns
      headers: { X-Api-Key: "{api_key}" }
      account_id: user.id       # optional: without it, the key's SHA-256
      label: user.email         # optional: without it, the name and choices
    help_url: https://docs.example.com/keys
token: { kind: pass_through, max_lifetime: null }   # null: never handed to an agent
mcp:
  servers:
    - name: example
      url: "https://mcp.{site}/mcp"
      headers: { Authorization: "Token token={api_key}" }
# or cli: with env: { EXAMPLE_KEY: "{api_key}" } in place of token_env
tools: { mode: pass_through }
```

The loader refuses a template naming an unknown field, a URL naming a secret
one, a server without headers, an entry naming `access` (a key reaches
whatever its vendor let it), and a `max_lifetime` other than null or at most
an hour.

**A field held to a pattern** is typed freely, so a URL may hold it only where
it can pick an account and never another host: as a whole host label followed
by labels the template fixes (`https://{account}.example.com/...`, at least a
domain and its suffix), or as a whole path segment (`.../v1/{database}/...`).
The loader refuses it anywhere else: beside other text in a label or segment,
in the domain itself, or in the query. Its pattern must compile and must not
match an empty value. When someone connects, Core holds the value to the
pattern in full and, whatever the pattern allows, to one DNS label where it is
a host label and one unreserved path segment where it is a segment.

**A key is handed to an agent only where the server allows it.** It does not
expire and only its vendor can revoke it, so whatever ran beside the agent
could keep it for good, past a removed grant or a disconnect. An entry whose
`max_lifetime` is null never hands its key out. One whose `max_lifetime` is
at most an hour (Marketo) hands it to the agent's session host where
`ALLOW_NON_EXPIRING_KEYS` is `true` or names the connector; the host asks
again within that hour, so a removed grant or a disconnect stops it there.
Anywhere else the broker refuses to issue one (403 `forbidden`), the services
list marks it `key_never_expires`, and it can be neither connected nor
granted; one already connected can be disconnected.

- **Connecting.** Switch Console shows the entry's fields (the services list
  carries them as `key`) and sends them to
  `PUT /gateway/service-connections/{service}/key`. Core holds each field to
  the entry (a choice among its choices, a pattern field to its pattern and
  its place in the URL, a secret one printable line without spaces), makes
  the identity call, and stores the fields encrypted only when
  the vendor accepts them; a refusal names the fields to check. One account
  is linked to one person in a workspace, as for a sign-in. Re-pasting
  replaces the key in place, keeping the grants.
- **The token.** The connection's secret is compact JSON,
  `{"public": {...}, "secret": {...}}`, the shape a session host would render
  into its templates.
- **Sessions.** The host renders each MCP server's `url` and `headers`, or the
  tool's `env`, from the token, and redacts every secret field on its own as
  well as the whole token. The key never reaches the coding tool.
- **Grants** are on or off, as for any pass-through service, at the highest
  level: what the agent can do is what the key allows.
- **Disconnecting** forgets the key, and says that only the vendor can revoke
  it. Keys do not expire and are not refreshed.

Datadog was the first entry built this way. Its remote MCP server takes an
API key and an application key in headers named with underscores
(`DD_API_KEY`, `DD_APPLICATION_KEY`), unlike its REST API's hyphens. Refused
with every key, it now signs in instead (see [Datadog](#datadog)). Marketo is
the shipped entry connected with a key: Adobe's MCP server takes the client
ID, client secret and Munchkin ID in three headers, and the identity call
POSTs a form to the instance's `identity/oauth/token`, so the secret stays
out of URLs.

## Adding a connector

A connector is a catalog entry and a skill, with no code, when the vendor fits
one of three shapes. Pick the first that fits:

1. **A remote MCP server with OAuth** (Atlassian, Datadog, Linear): `adapter: oauth`
   with `mcp`. Where the vendor offers dynamic client registration, nothing is
   set up on the server (`registration: dynamic`); otherwise each server's
   operator registers an OAuth app and saves it under Connectors in the
   dashboard, or names it in `<PREFIX>_CLIENT_CONFIG_PATH`
   (`registration: static`). Where the vendor's API refuses its MCP tokens
   (Sentry), the account is read from a tool on the MCP server
   (`identity.mcp_tool`). A vendor with a deployment per region names its
   sites as [choices before the sign-in](#choices-before-a-sign-in).
2. **A command-line tool with OAuth** (Google Workspace): `adapter: oauth` with
   `cli`, a pinned release per platform with its SHA-256, and the allow and
   deny lists that keep it to the vendor's own commands.
3. **A key**: `adapter: api_key`, above, with `mcp` or `cli`. Its key reaches
   agents only where `ALLOW_NON_EXPIRING_KEYS` allows the connector and the
   entry gives it a `max_lifetime` of at most an hour.

Then:

- `connections/catalog/<slug>/connection.yaml`, and `skill/SKILL.md` with
  `name: <slug>` and a description in its frontmatter. The skill describes
  tasks, tools and limits, never credentials: the loader refuses one that
  mentions an access token, an API key, `GH_TOKEN` or `gh auth`.
- No two entries may give a session a server of the same name, and none may
  be named `switch`.
- Tests: the shipped entry's values in `tests/switch_core/connections/
  test_loader.py`, and anything the adapter does differently in its own tests.
- QA by hand against the real vendor, from Switch Console (which starts every
  connect): connect, grant to an agent, use the tools in a session, check the
  token appears nowhere in the transcript or the room, turn the grant off and
  check the session stops within a minute, disconnect. A vendor without
  dynamic registration needs a development OAuth app of the tester's own.
- Say in the entry's comments what the vendor needs turned on (Datadog's MCP
  access) and anything measured rather than documented (a token's lifetime).

## Shared OAuth catalog opt-ins

`auth.identity.mcp_tool` names an MCP tool that identifies the account. An
entry names exactly one of `url`, `mcp_tool` or `introspection: true`. A
`url` is for an authenticated JSON GET. Entries with a `url` keep their REST
identity.

Before Core calls the tool, it checks these things:

- Exactly one tool on the server has the name.
- The tool has `readOnlyHint: true`.
- Its `inputSchema` has `type: object`.
- Its `required` is absent or a list. Each name in the list is a key of the
  entry's `arguments`. Without `arguments`, the list is empty.
- With `arguments`, its `properties` is an object that declares each key. A
  declared key has no `type`, or `type: string`.

Core reads nothing else in the schema and runs no JSON Schema validator. On a
small hostile schema, a validator can spend minutes of CPU time and block
Core's event loop. If a check fails, sign-in fails with `needs_arguments`,
and Core does not call the tool. A tool that still refuses its arguments
fails when Core calls it, with `tool_error`: an `isError` result or a
JSON-RPC invalid-params error.

This check only shows that the schema needs no argument that the entry does
not give. It does not show that the tool only reads. That rests on
`readOnlyHint: true` and on the catalog review of the tool an entry names.
The MCP specification calls tool annotations untrusted.

`auth.identity.arguments` is for a tool that identifies the caller only when
it is told to, such as a user lookup that takes "me". The loader accepts it
only with `mcp_tool`. It has 1 to 4 keys. Each key matches
`^[A-Za-z_][A-Za-z0-9_]{0,63}$`. Each value is a string of 1 to 64
characters, with no `{` or `}` and no control characters. The values are
fixed catalog text, never from a person or from the vendor, so the loader
refuses a template. An entry gives only a value that the vendor documents as
the caller, and cites that documentation in its YAML comment. A value that
names another account would sign the person in as that account.

Core calls the tool with the entry's `arguments`, or with `{}` without
them. Core does not check the result against the
tool's `outputSchema`, because the MCP SDK's check can fetch a remote `$ref`.
Core's own checks apply instead. The result must be one JSON object, from
`structuredContent` or from one text block. Each `account_id` path must give
a string with at least one character that is not a space, or an integer.
Missing ids, arrays and results with several accounts fail sign-in. Core never
picks the first account.

`account_id` is one path, or a list of 2 to 8 paths, for example
`[userId, hubId]`. Core percent-encodes each part of a list and joins the
parts with `:`. So a separator in a vendor id cannot make two accounts look
the same. The single-path form keeps the vendor id unchanged. The two forms
give different ids for the same account, so an entry chooses its form once.

The MCP identity call has these limits:

- 15 seconds for the whole call.
- 1 MiB per response, and 4 MiB for all responses together.
- 20 pages of `tools/list`. A repeated cursor fails.
- 64 KiB for the tool's result.
- No redirects, and no compressed responses.

The identity call reaches only the addresses that Core's outbound policy
allows. So a self-hosted MCP server on a private address must be listed in
`OUTBOUND_ALLOWED_PRIVATE_HOSTS`.

A failure of the tool checks or of the result names one reason code:
`tool_not_found`, `not_read_only`, `needs_arguments`, `tool_error`,
`bad_result` or `protocol_error`. A response over a limit gives `bad_result`.
An answer that is not valid MCP, or a redirect, gives `protocol_error`.

Other failures have no reason code:

- A 401 from the MCP server. The person must reconnect.
- A timeout, a 429, a 5xx, a network error or a host that does not resolve.
  The person can try again.
- Any other 4xx. The message gives the status, for example "would not say
  whose sign-in this is (HTTP 403)".
- An MCP server address that the outbound policy refuses.
- A Core HTTP client that is not held to the outbound policy. Core then sends
  no request.

Core reports an HTTP error on `tools/call` only when the 15-second limit
ends.

Every message is fixed text and never holds vendor text.

Core drops the vendor's log notifications. While the call runs, Core replaces
each log record from the MCP SDK with a fixed line.

`auth.identity.introspection: true` is for a vendor whose MCP tokens reach no
account endpoint. Core sends the token to the `introspection_endpoint` in the
discovered metadata (RFC 7662). Core authenticates there as it does at the
token endpoint. Only an answer with `active: true` names an account. If the
metadata has no introspection endpoint, Core refuses the sign-in before the
person consents.

The introspection request does not have the MCP identity call's limits. It
has these:

- 20 seconds for each connect, read and write, from Core's HTTP client for
  services. No limit applies to the whole request.
- 64 KiB for the answer.
- No redirects.
- Only the addresses that Core's outbound policy allows.

Core never reads the ids in the token response, because nothing checks that
response against the token later. The introspection answer is the vendor's
live answer for the token. With a list `account_id` such as
`[workspace_id, user_id]`, the same person in two workspaces has two account
ids. A person still has one connection for each service, so connecting the
second workspace replaces the first.

For a server whose OAuth endpoints Core discovers, Core reads `resource` from
the protected-resource metadata. If the metadata names none, Core uses the
configured MCP URL. Core accepts the value only if it has the MCP URL's
scheme (https), host and port. A URL without a port has port 443. The value
must have no query and no fragment. Its path must be the MCP URL's path, or a
parent path on a segment boundary. So `/v1` covers `/v1/mcp`, but `/mcp` does
not cover `/mcp2`. Otherwise sign-in fails before Core reads the metadata's
authorization servers. The path rule is the MCP Python SDK's. RFC 9728 §3.3 wants
an exact match, but Airtable advertises its origin for its `/mcp` server. Core
sends the accepted value in the authorization request, the code exchange and
every refresh.

`auth.oauth.introspection_url` changes how a static client is checked when
it is saved. The usual check sends the token endpoint a made-up code and
reads the refusal. A vendor that gives every made-up code the same answer,
whatever the client, names its introspection endpoint instead (Salesforce
answers `unknown_error`). The check then asks there about a made-up token,
with the client's id and secret. An inactive token (RFC 7662) or
`unsupported_token_type` means the vendor took the client; `invalid_client`
or `invalid_client_id` means it did not; any other answer fails the check.
Nothing is mapped to success. This way does not see the redirect URI, so the
entry's `unchecked` says to confirm it. Only a static entry without choices
names one.

`access.unscoped: true` is only for vendors that advertise and document no
OAuth scopes. The catalog entry must cite that evidence in a YAML comment.
Only an OAuth entry can be unscoped, and its Read and Write scope lists must
be empty. The authorization request omits `scope`, and consent always records
Write, never Read. The opt-in does not make the tools read-only. An unscoped
entry has no access profiles, and no access profile can be unscoped. Entries
without the opt-in still need non-empty scopes. Only listing the entry's
tools (see Grants) holds a grant to a narrower level.

An OAuth entry may offer a `write` level and no `read` level, for a vendor
whose scopes cannot make a sign-in read-only (Sentry and GitLab). Every
sign-in asks for the write scopes, and one that comes back with fewer is
refused rather than recorded as Read, so nothing calls such a connection
read-only. Consent markers and the other adapters still need a read level, an
access profile names the same levels as its entry, and every entry offers at
least one.

Neither feature enables a connector. Each connector supplies its own verified
identity mapping, evidence comments, skill, tests and live acceptance.

## Atlassian

Built from a sign-in run against a test Atlassian Cloud site with default MCP
settings:

- Atlassian offers only dynamic registration, so Core registers its client.
  Refresh works with the client id alone.
- A sign-in returns to Core's own address only where an organization admin has
  added it, so Atlassian connects through Switch Console, in loopback mode,
  unless the server names `core` for it in `SERVICE_SIGN_IN_REDIRECT` once
  Core's callback has been added. Atlassian matches the loopback port exactly,
  hence the five fixed ports.
- Consenting to Jira's scopes alone fails after Accept unless the request also
  carries the identity scopes, `offline_access` and `prompt=consent`. Atlassian
  reflects the result: a read-only sign-in still lists `executeWrite` and
  `executeDestructive`, but `discover` returns no write operations and
  `getAccessibleAtlassianResources` reports each product as read-only.
- Access tokens live 8 hours; refresh tokens rotate.
- The default server lists a few tools, `discover`, and `executeRead`,
  `executeWrite` and `executeDestructive`; those pass through unchanged.
- Jira's and Confluence's scopes are asked for (`read`, `search` and, for
  writing, `write`, each `:agent-interface`). Not Rovo's cross-product search
  (`search:rovo`) or Teamwork Graph (`read:all:twg`), whose every call spends
  the organization's Rovo credits. Four Confluence write tools (infographics
  and apps on a page) spend them too, 15-30 credits a request; tools pass
  through unclassified, so a write grant offers them, and the skill tells the
  agent to use them only when asked. A person who connected before Confluence
  was added connects again to consent to its scopes; until then Atlassian
  shows no Confluence tools.

To connect: Connectors in Switch Console, then Atlassian. Nothing
needs configuring on the server. To roll back, add `atlassian` to
`DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Bitbucket

Bitbucket Cloud is carried by Atlassian's MCP server (`https://mcp.atlassian.com/v2/mcp`);
there is no separate Bitbucket server. It is its own catalog entry, not part of
`atlassian`, so a person can grant an agent Jira and Confluence without
repositories, or the reverse. The entry repeats Atlassian's sign-in (dynamic
registration, PKCE, loopback ports 39231-39235 or Core's callback, `prompt:
consent`, rotating refresh, identity from `api.atlassian.com/me`, 8-hour pass-through
tokens) and names its MCP server `bitbucket`, because a session cannot hold two
servers with one name.

- **Scopes.** Read asks for the identity scopes and
  `read:bitbucket:agent-interface`; write adds `write:bitbucket:agent-interface`.
  No Jira, Confluence, Rovo search or Teamwork Graph scope. Atlassian's
  supported-tools page lists the read group as reads only (repositories, files,
  commits, pull requests, pipelines and their logs, deployments, environments),
  so the read level is read-only at the vendor.
- **Write** can create, update, merge, approve, decline and comment on pull
  requests, create branches and commits, and run a pipeline, which deploys where the
  repository's pipeline does. Tools pass through unclassified, so the skill
  tells the agent to confirm first, and to ask before every merge, decline or
  pipeline run however the request is put. Without that, a live agent merged
  a pull request when asked to "get it into main".
- **Needs** a Bitbucket workspace linked to an Atlassian organization. An
  unlinked workspace cannot be chosen at consent.
- **Measured on a live sign-in** (December 2026). Dynamic registration answers
  `token_endpoint_auth_method: none` but still returns a client secret, which
  Core does not use; Bitbucket and Atlassian each register their own client.
  The consent screen has a Bitbucket workspace picker, a site picker for Jira
  and Confluence that says permissions are blocked for those sites, and Read
  and Write boxes, both ticked. Unticking Write gives a read-only token: only
  read operations in `discover`, and `executeWrite` refused for insufficient
  scope. No Jira or Confluence operation answers either token. Tokens last
  28800 s; a refresh rotates the refresh token, but the old one keeps working
  for a while. Revoking on disconnect ends the access token too.
- **Reconnecting at a lower level** does not reach a token already passed to a
  session: it keeps writing until the agent next gets a token. Turning the
  grant off and on ends it at once.

To connect: Connectors in Switch Console, then Bitbucket. To roll back, add
`bitbucket` to `DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Datadog

Built from Datadog's public MCP and OAuth metadata at each of its sites, and
tested live at US1: the sign-in with Full and Limited access, a pasted token,
and pasted keys, each with an agent reading monitors through Switch:

- Each site is a Datadog of its own: its own accounts, MCP server and
  authorization server. The person picks theirs before signing in, from the
  seven public sites (`datadoghq.com`, `us3.datadoghq.com`,
  `us5.datadoghq.com`, `datadoghq.eu`, `ap1.datadoghq.com`,
  `ap2.datadoghq.com`, `uk1.datadoghq.com`); government sites offer no MCP
  server. Every URL in the entry names the site: the MCP server,
  `https://mcp.{site}/v1/mcp`, and the identity call,
  `https://api.{site}/api/v2/current_user`.
- The MCP server's 401 names its resource metadata, which names the MCP
  server itself as the authorization server; that server's metadata, on the
  MCP host, names endpoints on the site's app host. Discovery needs nothing
  of its own.
- Datadog offers only dynamic registration, of a public client (PKCE S256,
  no secret), so Core registers one at each site people sign in at. The one
  scope is `mcp_all`. Datadog's consent page calls every client "Datadog
  Generic MCP Client", whatever name it registered.
- The consent page offers Full access or Limited (read-only) access, and the
  token's `scope` lists every permission given, never `mcp_all`, with
  `mcp_write` only for Full. The entry's consent markers read the level from
  it: `write` with `mcp_write`, `read` with `mcp_read` alone, refused with
  neither. Write tools are listed either way, and an organization admin can
  hide them for everyone with the MCP Write Access switch; the skill says so.
- Access tokens live 3,599 seconds; refresh tokens are reused, never rotated.
  Datadog advertises no revocation, so a disconnect says where to remove the
  sign-in in Datadog (Personal Settings, Authorized Apps).
- The account is the user in the organization signed in to (`data.id`), named
  by their email; one person in two organizations is two accounts. Connectors
  shows the site beside the email.
- A sign-in comes back to Switch Console on five fixed ports, which Datadog
  takes from any organization; it adds `site`, `domain`, `dd_oid` and
  `dd_org_name` to the redirect, which neither Console's listener nor Core's
  callback reads. Core's callback works only once an organization admin has
  added it to the MCP OAuth redirect URLs in Organization Settings; then the
  server may name `core` for datadog in `SERVICE_SIGN_IN_REDIRECT` (see
  [Connecting](#connecting)).
- In place of the sign-in, a person may paste a personal access token
  (field `pat`, sent as a bearer, `expires: vendor`) or an API key and an
  application key (in `DD_API_KEY` and `DD_APPLICATION_KEY`, as Datadog's
  MCP server reads them, `expires: never`, so offered only with
  `ALLOW_NON_EXPIRING_KEYS`). A token with `user_access_read` is named by its
  Datadog user; one without, by its public part (`ddpat_…`), and keys by
  "Datadog keys · <site>" where the identity call does not answer with
  them. The token's scopes are `mcp_read`, and `mcp_write` for writes.
- A connection made with keys, when Datadog was connected with keys, has no
  site but inside the keys it holds. It reads as needing reconnecting
  (`choices_missing`) and is never used, whether or not the server allows
  keys that never expire; it is not filled in. Disconnecting or replacing it
  says Switch has forgotten the pasted keys but cannot revoke them.

To connect: Connectors in Switch Console, then Datadog. Nothing needs
configuring on the server. To roll back, add `datadog` to
`DISABLED_SERVICES`.

## Linear

Linear's official remote MCP server, `https://mcp.linear.app/mcp`, with no
new adapter code:

- Linear's MCP server offers OAuth 2.1 with dynamic client registration, so
  Core registers its client and nothing is set up on the server.
- A sign-in returns through Core where `GATEWAY_PUBLIC_URL` is set, and
  otherwise straight to Switch Console on one of five fixed loopback ports.
  `prompt=consent` is sent on every connect, but Linear shows no consent
  screen when the browser's Linear login approved the client before
  (measured). A reconnect then signs in as that login, in the workspace it
  picked then.
- Switch asks for the write level (`read write`) on every connect, and a
  grant is on or off, so a connection can read and write. The read level
  (`read` alone) is what Linear enforces: such a token lists only the
  read-only tools (measured). The scope decides, not the separate
  `/mcp/readonly` URL. `admin` (workspace settings) is never asked for. A
  write token still lists the tools that add and remove team members and
  change their roles (measured). Without `admin`, Linear does not count a
  workspace admin as owner of every team, so those act only as far as the
  person's own team role allows.
- Linear's GraphQL API answers an MCP token 401, so the account is read from
  the MCP server. Core calls `GetCurrentUser`, which is read-only and needs
  no argument. Measured, it answers `{ user: { id, name, timezone, status } }`
  when no fields are selected; the email comes only through an object
  `select`, which identity arguments cannot carry. The account is that
  user's `id`, labelled by its name. The same login has a different id in
  each Linear workspace. Linear's earlier snake_case tools (`get_user`
  asked for "me", and a `whoami` that was not read-only) were replaced by
  PascalCase ones in December 2026.
- Linear's access tokens live 86100 seconds (measured `expires_in`, first
  token and after a refresh), hence `max_lifetime: 86100`. An agent's copy
  may outlive a removed grant by up to that long, though agents ask again
  hourly. Refresh tokens rotate. The old refresh token still works for a
  short time after the rotation (measured; the time was not measured).
- A disconnect revokes at the revocation endpoint the authorization server
  advertises.
- Tools pass through unchanged. The skill has the agent read before writing,
  search before creating, confirm before changing status, assignee or
  priority, and close, archive or delete only an item the user named.

To connect: Connectors in Switch Console, then Linear. Nothing needs
configuring on the server. To roll back, add `linear` to
`DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Amplitude

Amplitude's official remote MCP server, in two regions, with no new adapter
code. Built from Amplitude's published metadata and tested live in the US
region: connect, reconnect, an agent reading and writing through Switch,
the grant turned off, and a disconnect.

- Each region is an Amplitude of its own: its own accounts, MCP server and
  authorization server, on the MCP host itself. The person picks
  `amplitude.com` (US) or `eu.amplitude.com` (EU) before signing in, and
  every URL names it: `https://mcp.{region}/mcp` and the identity call.
  Signing in at the wrong region fails or shows no projects.
- Dynamic registration in each region: Core registers a public client
  (`token_endpoint_auth_method: none`, no secret), and nothing is set up on
  the server.
- The scopes are `all:read`, `all:write` and `offline_access`, and a
  sign-in is granted all three. Amplitude's role permissions Use MCP (read)
  and Use MCP (write) also decide what each person may do, admins too, and
  an organization admin can turn MCP off. Whether an `all:read` token lists
  only read-only tools was not measured.
- The account is read from Amplitude's Developer API, `GET
  https://developer-api.{region}/v1/context`, which takes the MCP token
  (measured): the organization and the login (`data.principal.org_id`,
  `data.principal.login_id`), so one person in two organizations is two
  accounts.
- Access tokens live 86400 seconds (measured `expires_in`), hence
  `max_lifetime: 86400`. Refresh tokens rotate: a refresh returns a new
  one, and the old refresh token then answers `invalid_grant` and the old
  access token 401.
- Amplitude's metadata lists only `client_secret_post` for revocation, but
  it takes a revocation from the public client. Revoking the refresh token
  ends the access token too (`revocation_ends_tokens: true`).

To connect: Connectors in Switch Console, then Amplitude. Nothing needs
configuring on the server. To roll back, add `amplitude` to
`DISABLED_SERVICES`.

## Trello

Trello's official remote MCP server (`https://mcp.trello.com/v1`), with no new
adapter code. Built from sign-in runs against personal Trello accounts with one
workspace, and tested through Switch Console: connect, an agent reading and
writing through Switch, the grant turned off, and a disconnect.

- Trello signs in through a path-specific Atlassian issuer that offers
  dynamic registration, so Core registers its client. A client registered with
  the portless loopback redirect signed in on a port it never named, so the
  entry fixes no ports.
- Trello grants reading and writing each as a whole group. Leaving out a read
  scope stops consent at "Permissions are blocked for these workspaces", with
  Accept disabled. The message says to ask an admin, but no admin setting caused
  it, and none needed changing: asking for exactly the board, organization,
  member, Inbox and Planner reads signed in with the organization's default
  Atlassian MCP server settings, and gave 9 read tools.
- Writes are dropped without an error. With every read present, asking for
  `write:board:trello` alone, or for every write except
  `write:organization:trello`, gave a token whose `scope` listed only the reads,
  and 9 read tools. All 12 advertised scopes gave every write and 15 tools. So
  the write level includes organization write, and Core reads the level from
  the token's `scope`, which listed what was granted in every run.
- Access tokens are JWTs that live 8 hours. Refresh tokens rotate, though the
  previous one still worked straight after a refresh, and the refresh answer
  gives no lifetime for them. Revoking a sign-in ends its refresh token at once
  (403); its access token still answered MCP `initialize` straight after in two
  of three runs, so the entry does not set `revocation_ends_tokens`.
- `api.atlassian.com/me` accepts the token and returns the account id and email.
- The consent page has a Read and a Write box. Switch asks for all 12 scopes,
  and a person who unticks Write gets a read connection (8 scopes, 9 read
  tools).

To connect: Connectors in Switch Console, then Trello. Nothing needs
configuring on the server. To roll back, add `trello` to `DISABLED_SERVICES`.

## Airtable

Built from sign-in runs against free Airtable accounts; the operator's setup
is in [`docs/old/airtable-setup.md`](../old/airtable-setup.md).

- Each server's operator registers an Airtable OAuth integration and saves it
  under Connector apps, or names it in `AIRTABLE_CLIENT_CONFIG_PATH`. The
  browser comes back to Core's own callback, as Google's does, so the server
  needs `GATEWAY_PUBLIC_URL` and nothing listens on people's computers; a
  loopback redirect would work on any server, but the operator chose the
  https callback. The Connector apps entry lists the callback and the scopes
  the integration must tick, and is checked with a made-up code and verifier
  sent to the callback: Airtable
  answers `invalid_grant` for the right client ID and secret, `invalid_client`
  otherwise, and compares the redirect only with a real code, so the first
  connection confirms it. Airtable offers dynamic registration, but
  files the registered client under the Builder Hub of the first person to
  authorize it. There it stays limited to development, so Airtable refuses
  everyone else ("cannot be used outside of development"), and deleting it
  leaves Core with a client Airtable refuses on its own consent page, where
  Core never sees the error. An integration the operator owns and publishes
  (support email, privacy policy, terms of service) avoids both.
- The endpoints are discovered from the MCP server, whose 401 names its
  metadata, which lists `client_secret_basic` and `none` as the token
  endpoint's methods. An integration with a secret must send it as HTTP
  Basic: in the body Airtable refuses it, even when right (`invalid_client`).
  The adapter sends a secret as Basic wherever the metadata lists Basic and
  not `client_secret_post`, and in the body everywhere else, Google included.
  Airtable asks for the PKCE verifier before it looks at the client.
- Airtable's consent screen chooses bases, interfaces and workspaces, not
  scopes: a person cannot leave the write scopes out, at sign-in or later. So
  every connection is granted the write level, and what an agent reaches is
  narrowed on Airtable's side, by the bases shared and the person's base role.
- Not asked for: `schema.bases:write`. Without it Airtable refuses creating or
  changing tables and fields, though its server lists those tools anyway.
  `data.records:write` includes deleting records.
- Access tokens live 60 minutes, and no `offline_access` is needed for a
  refresh token. Each refresh returns a new refresh token and ends the
  previous access token at once, so a host still holding it is refused once
  and asks again. whoami (`api.airtable.com/v0/meta/whoami`) accepts the MCP
  server's token; it returns no email without a scope the server does not
  offer, so a connection is named by its account id.
- Airtable has no revocation endpoint. Each sign-in is its own grant there,
  and the integration reaches every base any of a person's grants shared, so
  a sign-in Switch drops (a disconnect, a reconnect, one a switched-off
  workspace refuses) still works and widens the next. Its entry's
  `remove_access`, which an OAuth entry without revocation must have, tells
  the person to revoke it under Integrations, Third-party integrations.
- `list_secrets` is account-wide and returns each automation secret's id, name
  and creation time, never its value.
- On Enterprise plans an admin may allowlist third-party clients by client id:
  the operator's integration has one, the same for everyone on the server. Not
  tried: no Enterprise account was at hand.

To connect: Connectors in Switch Console, then Airtable. To roll
back, add `airtable` to `DISABLED_SERVICES`, remove its client under
Connector apps or unset `AIRTABLE_CLIENT_CONFIG_PATH`, or set the entry's
`enabled: false`.

## Asana

Built from contributors' sign-in runs against free Asana accounts; the
operator's setup is in [`docs/old/asana-setup.md`](../old/asana-setup.md).

- Asana's V2 MCP server (`mcp.asana.com/v2/mcp`) has no dynamic registration.
  The first version, at `/mcp`, registered clients itself and was shut down
  in November 2026. Each server's operator registers an app of the "MCP app"
  type in Asana's developer console and saves it under Connector apps, or
  names it in `ASANA_CLIENT_CONFIG_PATH`. An API app's sign-ins are refused by
  the MCP server. The app's distribution decides which workspaces may sign
  in, and Switch cannot see it, so Connector apps asks the operator to
  confirm the type and distribution before the check.
- Sign-ins come back to Core's callback where the server names `core`, else
  to Switch Console. Asana compares the whole redirect URL, the port
  included, so the entry fixes three loopback ports and the app registers
  each. Asana's token endpoint answers `invalid_grant` to a made-up code
  whatever is wrong with the client, so the app check cannot fail a broken
  one; the entry's `unchecked` says so with every check.
- The endpoints are discovered from `app.asana.com`, which the
  protected-resource metadata names. MCP apps have no scopes:
  `scopes_supported` is `["default"]` and Asana's guide says to send
  `default` or nothing, so the entry is `access.unscoped`, sends no scope, and
  every connection is granted the write level. What an agent reaches is the
  person's own Asana permissions, in one workspace.
- A sign-in reaches one workspace, picked on Asana's consent page. The
  account is the user's gid, which is the same in every workspace, so a
  reconnect to another workspace keeps the account and its grants.
- Asana skips its consent page when the browser's login approved the app
  before, even after a revocation, and then signs in to the workspace
  picked last time. The entry sends `prompt=consent`, which shows the page
  and its workspace switcher on every connect (measured).
- An agent that holds a token from before a reconnect keeps it until its
  `use_until`, at most an hour, and so keeps the earlier workspace: Switch
  cannot revoke that one sign-in without ending the new one
  (`revocation_ends_grant`). Disconnecting revokes them all.
- MCP-app tokens work only with the MCP server: `/api/1.0/users/me` answers
  401. The account comes from the read-only `get_me` tool, with no
  arguments, read at `data.gid` and labelled by `data.email`. `get_user` is
  not used: it takes an optional user to look up.
- Access tokens live 3600 s, the first and each refreshed one. A refresh
  returns no new refresh token, and the same one keeps working. Revoking at
  the advertised endpoint ends the access tokens, and every other sign-in the
  same person made through the same app, so a reconnect does not revoke the
  sign-in it replaces (`revocation_ends_grant`).
- Asana answers a token it no longer takes with a tool error
  (`{"error": "unauthorized"}`), not HTTP 401, so a session host that holds
  such a token does not ask for a new one until its `use_until`.
- Tools pass through unchanged. The separately licensed Command server
  (`/v2/command/mcp`) is not part of the entry.

To connect: Connectors in Switch Console, then Asana. To roll back, add
`asana` to `DISABLED_SERVICES`, remove its client under Connector apps or
unset `ASANA_CLIENT_CONFIG_PATH`, or set the entry's `enabled: false`.

## Cloudflare

Built from Cloudflare's API MCP server's published source
([cloudflare/mcp](https://github.com/cloudflare/mcp)) and its authorization
server's metadata, then measured from Switch Console against a free account
on 2026-12-03. That account had no zone, so DNS records and Worker routes
were not tried.

- **One server, the whole API.** `mcp.cloudflare.com/mcp` serves Cloudflare's
  whole API in Code Mode: `search` finds endpoints in its OpenAPI description,
  `execute` runs a short JavaScript function that calls them, `docs` searches
  the documentation and `whoami` names the account. The product servers
  (`observability.mcp.cloudflare.com` and the rest) each need a sign-in of
  their own, so one connection would be several; the API server alone covers
  DNS, Workers and their logs, and scopes narrow it.
- **Dynamic registration, any loopback port.** The authorization server
  (workers-oauth-provider) offers RFC 7591 registration, PKCE S256 only, and
  takes a loopback redirect on any port (RFC 8252), so the entry fixes none.
  A registration answers with a public client
  (`token_endpoint_auth_method: none`, grants `authorization_code` and
  `refresh_token`), and every later sign-in reuses it. Sign-ins come back to
  Switch Console, which needs no `GATEWAY_PUBLIC_URL`. Cloudflare ties a
  sign-in to the browser that started it: once a newer one is started, an
  older consent tab answers `invalid_request`.
- **Tokens of its own.** The server issues its own tokens and keeps the
  Cloudflare one behind them, so `api.cloudflare.com/client/v4/user` refuses
  the token Switch holds. Its `whoami` tool says whose a token is: it
  answers exactly `id` (`user:<id>`) and `email`, and the entry reads the
  account from it (`mcp_tool`, under Adding a connector). Access tokens live
  an hour, on sign-in and on each refresh. Refresh tokens rotate: Cloudflare
  keeps the newest and the one before it, using the previous one again voids
  the newest, and one two refreshes old answers `invalid_grant`. A second
  refresh within about 10 s answers 429, which Core reports as unavailable
  and retries on the next issue. A refresh does not end earlier access tokens
  at the MCP server, but their Cloudflare calls fail once the grant is
  refreshed again.
- **Scopes are a starting point.** Core asks for the write level on every
  connect. Cloudflare's consent page starts on "Requested scopes", with
  presets beside it (Minimal, Read only, Full access) and an Advanced box to
  edit the scopes as text; deleting the four `.write` scopes there gives a
  read connection. The granted scopes come back with the token and decide
  the level recorded. A person who widens
  a read sign-in gets a read connection whose token reaches further, as with
  any vendor whose consent screen can widen. The skill tells the agent not to
  rely on a refusal. Required by the server whatever is asked:
  `offline_access`, `user:read`, `account:read`. Read adds `zone.read` (listing
  zones), `dns.read`, `workers-scripts.read`, `workers-routes.read` and
  `workers-observability.read`; write adds the matching `.write` scopes. A
  Workers Logs query (`POST .../workers/observability/telemetry/query`)
  works with `workers-observability.read` alone, although the API
  description lists the write permission for it. Not asked
  for: `zone.write` (creating and deleting zones), `workers-scripts.admin`,
  and `logs.write`, which sets up Logpush jobs that copy logs to a
  destination outside Cloudflare. A refused call's error names the permission
  it needed (a Worker change on a read connection answered 403, and the
  server named `workers-scripts.write`); Switch does not step up, so the
  owner connects again.
- **Revocation.** The metadata advertises RFC 7009 revocation at the token
  endpoint. Revoking ends the grant and every access token issued under it:
  within 5 s of a disconnect, and of a reconnect that replaces a sign-in, the
  old access token answers 401 at the MCP server and the old refresh token
  `invalid_grant` ("Grant not found"). The new sign-in keeps working, so the
  entry has `revocation_ends_tokens` and not `revocation_ends_grant`. The
  server does not then revoke its own Cloudflare sign-in behind the grant,
  which nothing Switch held can reach.

To connect: Connectors in Switch Console, then Cloudflare. Nothing
needs configuring on the server. To roll back, add `cloudflare` to
`DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Google Workspace

Drive, Docs, Sheets, Slides and Calendar; not Gmail. Google's Workspace MCP
servers are in developer preview, whose terms forbid offering them to people
outside the company running them, so a session reaches Google through `gws`
([googleworkspace/cli](https://github.com/googleworkspace/cli)), Google's
command-line tool for its generally available APIs, run by the session host as
the `gws` tool on the `google-workspace` server (`cli`, above). The token
reaches the `gws` run's environment, for that run only, and never the coding
tool.

Built from a spike against a test Workspace with an Internal app:

- **Its own client per server.** Each server's operator registers an internal
  Google app, a Web client whose redirect is Core's callback,
  `<GATEWAY_PUBLIC_URL>/gateway/service-connections/google-workspace/flows/callback`,
  and saves it under Connectors in the dashboard, or names its settings in
  `GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH`
  ([operator setup](../old/google-workspace-setup.md)). Without either, Google
  Workspace is listed as not set up on this server.
- **Offline access.** Google returns a refresh token only for
  `access_type=offline`, and on a later sign-in only with `prompt=consent`;
  both go with every authorization. Refresh tokens are reusable.
- **The account chooser first.** `prompt` also carries `select_account`, so a
  browser signed in to another Google account (a personal one, or another
  organization's) does not pick it unasked. `prompt` takes several values,
  space-separated, as OAuth writes them.
- **Tokens.** Access tokens lived 3,599 s, so `max_lifetime` is 3,600: a
  token handed out never has more than an hour left, and one Google issued
  for longer is refused rather than handed out.
- **The account** is OpenID's `sub`, labelled by `email`, from userinfo.
- **Scopes as Google names them.** Google answers with full scope URLs
  (`email` comes back as `.../auth/userinfo.email`), and the level is read by
  comparing them, so the entry names them that way. A person who unticks the
  write scopes connects read-only, and Google refuses every change.
- **Re-linking cannot narrow.** While the app holds access, Google's consent
  shows what it already has, with nothing to untick: connecting read-only after
  read and write takes a disconnect first.
- **Disconnecting revokes** at `oauth2.googleapis.com/revoke`, which ends every
  token of the person's sign-in to that app, so the entry says
  `revocation_ends_tokens` and the disconnect's warning does not name Google
  Workspace once the revocation succeeded.
- **`gws` 0.22.5,** pinned per machine; the Linux builds are the musl ones,
  which run on glibc and musl systems alike, and Windows has an x64 build only.
  Its first argument is a service (`drive`, `docs`, `sheets`, `slides`,
  `calendar`) or `schema`; `auth`, `gmail`, `admin`, `chat`, `--api-version`
  (and `drive:v2` and the like) and `--sanitize` are refused. `--upload`,
  `--output`/`-o` and `drive +upload <file>` are its local files. A refused
  token ends a run with exit 1 and Google's 401.
- **`gws` reads a `.env`** from its working folder or the nearest parent with
  one, which could point it at a proxy; each run's folder holds an empty
  `.env` of its own, which stops the search.

Another process running as the same user could read the token from a `gws`
run's environment while it runs, or replace what that run executes. Keeping
the token out of `gws` altogether (a credential proxy in the session host) is a
later spike.

Self-hosted servers come first. Switch's hosted service lists Google Workspace
as unavailable through its own deployment settings, not this repository:
`DISABLED_SERVICES` `{"google-workspace": "<the reason people see>"}`.

To roll back: add `google-workspace` to `DISABLED_SERVICES`, set the entry's
`enabled: false`, or remove its client (under Connectors, or by unsetting
`GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH`). Each lists
it as unavailable, with its reason, and the next token request fails.

### Google's products as separate connectors

Each Google product is a connector of its own: `google-drive`, `google-docs`, `google-sheets`,
`google-slides` and `google-calendar`. A person connects only the product an
agent needs, and Google's consent page lists only that product's scope.

- **One app.** Each entry names `shares_app: google-workspace`: it signs in
  through Google Workspace's client, from configuration, saved under Connector
  apps or saved by an organization, and comes back to Google Workspace's
  callback, so the operator registers and saves one client and one redirect
  URI. The loader refuses an entry that shares an app but differs from its
  owner in registration, client settings, redirect, endpoints, revocation or
  choices. The flow keeps which callback it uses (`callback_service`).
- **Its own sign-in and token.** No `include_granted_scopes` is asked for, so
  each product's sign-in gets a token holding that product's scopes only, even
  for an account already connected to another product.
- **Levels before connecting.** A sign-in asks for the level the person picks
  (`level` on the flow's start, one of the entry's `connect_levels`); with
  none, the highest, as before levels. Read asks for the product's read-only
  scope, Read and write for its write scope, which reads too. Calendar's
  write level also asks for `calendar.readonly`: `calendar.events` reaches
  events alone, not the calendar list, settings or free/busy.
  Only an entry that sets `pick_level_at_connect` (the five products) offers
  the choice; every other entry is signed in to at its highest level.
- **Drive on a server without Google's security assessment** takes the
  `drive-file` profile, which names the write level alone: `drive.file`
  reads and writes the same files, so a read level would only be a label.
  The profile's `limit` line goes to clients as `access_limit`, which the
  dashboard and Console show beside a Limited badge.
- **Revocation.** Google revokes an account's whole grant to the client's
  project, so disconnecting one product must not revoke while the same account
  keeps another connected through the same project; that check compares across
  services.
- **The old entry** names the five in `replaced_by`: it is no longer connected
  anew, with a sentence naming them, while its connections and grants keep
  working until their owners move.

They ask Google for no scope Google Workspace doesn't (Calendar's read level
is `calendar.readonly`), so an app set up for Google Workspace needs nothing
more. A product not named in `SERVICE_ACCESS_PROFILES` takes the profile
chosen for `google-workspace` where it has one of that name, so a server on
`drive-file` keeps Google Drive on `drive.file` too. Each product has its
own switch: a migration copied every workspace's and organization's setting
on Google Workspace to the products once, and they don't follow it after.
`DISABLED_SERVICES` naming Google Workspace still keeps them off, unless it
names a product itself.

## BigQuery

Google's remote BigQuery MCP server, `https://bigquery.googleapis.com/mcp`,
with a Web client the operator registers:

- **Its own client per server.** Google offers no dynamic registration, so
  each server's operator registers a Google app with a Web client
  (`registration: static`, `BIGQUERY_CLIENT_CONFIG_PATH`, Helm
  `switchCore.bigqueryClientSecret`; [operator setup](../old/bigquery-setup.md)).
  It is a setting of its own, not Google Workspace's, so the two consent
  screens stay apart; one Web client can serve both.
- **Both ways back.** Core's callback where the server has
  `GATEWAY_PUBLIC_URL`, so a sign-in can also start in the dashboard, else
  Switch Console's listener (`redirect: [core, loopback]`). A Web client takes
  `http://127.0.0.1` redirect URIs and matches the port, so the five ports are
  fixed, Atlassian's.
- **Sign-in, refresh and revocation are Google's**, as for Google Workspace:
  offline access with `prompt: consent select_account`, reusable refresh
  tokens, hour-long access tokens, the account from userinfo's `sub`, and
  `revocation_ends_grant` and `revocation_ends_tokens`, since Google ends the
  account's whole grant to the client. While an External app is in Testing, a
  refresh token lasts 7 days.
- **One level, read and write.** The server's protected-resource metadata lists
  one scope, `bigquery`, and its `execute_sql` runs any SQL, DDL and DML
  included (`execute_sql_readonly` runs `SELECT` only; its tool annotations say
  so). Scopes cannot make a connection read-only and OAuth tools pass through,
  so both levels name the same scopes and Console labels every connection
  "Read and write". The person's IAM roles narrow it on Google's side. Google
  lets the person untick `bigquery` on its consent screen; that sign-in is
  refused, as granting less than a level needs.
- **Queries cost money.** Every query is billed to the named project as the
  person, at least 10 MB for each table it reads. The skill steers agents to
  `execute_sql_readonly`, table metadata first, and `LIMIT`.

Self-hosted servers come first. Switch's hosted service keeps BigQuery off
through its own deployment settings until Google has verified an app for the
`bigquery` scope.

To connect: Connectors in Switch Console, then BigQuery. To roll back, add
`bigquery` to `DISABLED_SERVICES`, remove its client (under Connector apps, or
by unsetting `BIGQUERY_CLIENT_CONFIG_PATH`), or set the entry's
`enabled: false`.

## Notion

Built from sign-in runs against a Notion workspace through Notion's hosted MCP
server, with a dynamically registered public client:

- Notion offers dynamic registration and takes the loopback redirect on any
  port, so Core registers its client and Notion connects through Switch
  Console. Its consent screen asks the person to tick that they trust the
  loopback address before they can continue.
- A Notion MCP token reaches neither Notion's REST API (`/v1/users/me`
  answers 401) nor the MCP server's `/userinfo` (403, `insufficient_scope`).
  Notion's authorization server advertises an `introspection_endpoint` that
  takes a public client's id alone, and its answer for a live token has
  `active: true`, our `client_id`, `workspace_id` and `user_id`. The account
  is the two ids. A person has one Notion connection. Connecting another
  workspace replaces it, and grants made for the first workspace fail until
  the person grants them again. The answer names neither by name, so the
  connection is labelled with the workspace's id. The token response carries
  the same ids, but it is never read for identity, since nothing checks it
  against the token later.
- Notion has one scope, `default`, and its consent screen picks a workspace,
  not scopes or pages, so every connection is granted the write level and
  reaches what the person can reach in that workspace.
- Access tokens live 8 hours; each refresh returns a new refresh token.
  Revocation is at the token endpoint, as the metadata advertises; revoking
  the refresh token makes the access token inactive at once.
- The server listed 77 tools, read-only and destructive ones annotated as
  such; they pass through. Some (Notion's own agents, suggested edits) need a
  paid plan or Notion AI and say so when refused. The skill keeps the agent to reading, editing with
  confirmation, and deleting only what the user named.

To connect: Settings, Connections in Switch Console, then Notion. Nothing
needs configuring on the server. To roll back, add `notion` to

## Sentry

Built from sign-ins against sentry.io with a test organization:

- Sentry's MCP server (`mcp.sentry.dev/mcp`) offers dynamic registration,
  PKCE S256 and revocation at its token endpoint, so Core registers its client
  and nothing is set up on the server. It connects through Switch Console in
  loopback mode, on Atlassian's five ports.
- The token answer names nobody, and `sentry.io/api/0/users/me/` answers an
  MCP token with 401: the token works with the MCP server alone. So the
  account is read from the server's own `whoami` tool (`identity.mcp_tool`).
  Core lists the server's tools, checks that `whoami` is read-only
  (`readOnlyHint: true`) and needs no argument, calls it, and reads
  `user.id` and `user.email` from its structured answer.
- The first access token lives 3600 s. Sentry's MCP server never refreshes
  upstream: a refresh re-issues a token that lives as long as the person's
  30-day Sentry token has left (`tokenExchangeCallback` in getsentry/sentry-mcp).
  That outlives the entry's `max_lifetime`, and a pass-through token may be
  capped at 7 days at most, so the broker withholds it (503, retryable) and
  hands it out only in its last hour (about day 30). The broker refreshes a
  pass-through token 15 minutes before it expires, so a request after about
  minute 45 gets the refusal; a token an agent already holds works until it
  expires. Agents have Sentry for up to an hour after each sign-in. The cap
  stays: raised for one vendor, a grant turned off would leave an agent's
  copy valid for weeks. The entry's `token.note` says so, and Switch Console
  shows it on Sentry's page and before connecting, so nobody expects more.
- For another hour, the owner disconnects and connects again. A disconnect
  deletes every agent's Sentry grant, so the owner then turns Sentry on again
  for each agent.
- Sentry's consent screen asks which skills to allow: Inspect Issues & Events
  (read-only tools), Seer, Triage Issues, and Manage Projects & Teams. The
  token's scopes are the same four (`org:read`, `project:write`,
  `team:write`, `event:write`) whatever is chosen. The choice limits the tools
  on Sentry's side, and Sentry remembers it for the next sign-in. A read level
  cannot be asked for by scope, so every connection is granted the write
  level, and a person who wants a read-only agent allows Inspect alone.
  `alerts:write` is not asked for, but `project:write` still lets tools
  create, change and delete alert rules. No admin scope is asked for, so
  Sentry refuses to delete projects and teams.
- Tools pass through unchanged.
- Sentry.io only: a self-hosted Sentry is not part of this entry.

To connect: Settings, Connections in Switch Console, then Sentry. Nothing
needs configuring on the server. To roll back, add `sentry` to
`DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Pendo

Built from Pendo's public OAuth metadata at its five regions, and tested live
with a US trial subscription from Switch Console:

- Each region is a Pendo of its own: its own subscriptions, MCP server and
  authorization server. The person picks theirs before signing in
  (`app.pendo.io`, `us1.app.pendo.io`, `app.eu.pendo.io`, `app.jpn.pendo.io`,
  `app.au.pendo.io`). The MCP server is `https://{site}/mcp/v0/shttp`, and one
  sign-in reaches every subscription the person has in that region. A token
  from one region gets 401 at the others; at a region where the person has no
  account, Pendo's sign-in page refuses them.
- Pendo offers dynamic registration of a public client and PKCE S256, so Core
  registers its client at each region and nothing is set up on the server.
- Identity: the MCP server has no tool that names the caller, and Pendo
  offers no introspection and no id_token. Userinfo,
  `https://{site}/oauth/v1/userinfo`, needs the `read:me` scope and answers
  `userId`, `email`, `firstName` and `lastName`. Asked with the RFC 8707
  `resource` of the MCP server, Pendo grants only that resource's scopes and
  drops `read:me` before its consent screen. So the entry sets
  `omit_resource`: Core names no resource, and one token carries
  `mcp:tools`, `mcp:resources` and `read:me` and works at both. That token
  is bound to no one resource, which a reviewer must accept for this entry.
- The scopes cannot make a sign-in read-only, so every connection is granted
  the write level. A subscription admin turns the MCP server on (Settings,
  Subscription settings, AI access), read-only tools first and write tools
  as a separate switch.
- Pendo takes a loopback redirect without approval. Any other redirect's
  scheme and host must be approved by a Pendo organization admin (Settings,
  Organization settings, OAuth approvals), so Core's callback works only
  once the server's public host is approved.
- Access tokens live 3600 seconds, first and refreshed. Refresh tokens
  rotate, and a refresh also ends the previous access token at once, so an
  agent holding it gets a 401 and asks again.
- Pendo advertises no revocation endpoint. A sign-in ends when the OAuth
  maximum session length a subscription admin set runs out (7 days on a
  trial), and a refresh does not extend it, so a disconnect says so.
- Tools pass through unchanged. The skill has the agent read before writing,
  search before creating, confirm before changing segments, feedback or
  ideas, and touch a guide only when the user named it, since guides reach
  real users.

To connect: a Pendo admin turns the MCP server on, then Connectors in Switch
Console, then Pendo. Nothing needs configuring on the server. To roll back,
add `pendo` to `DISABLED_SERVICES`, or set the entry's `enabled: false`.

## Salesforce

Agents reach Salesforce through Salesforce's own command-line tool, `sf`,
pinned and run by the session host; the operator's setup is in
[`salesforce-setup.md`](../old/salesforce-setup.md). An earlier entry used
Salesforce's hosted SObject Mutations MCP server, whose `mcp_api` scope not
every org offers to a new External Client App.

- A Salesforce admin creates an External Client App with the scopes `api`,
  `refresh_token` and `openid`, and each server's operator saves it
  (`registration: static`, `SALESFORCE_CLIENT_CONFIG_PATH`, Helm
  `switchCore.salesforceClientSecret`).
- Sign-ins return to Core's own callback (`redirect: [core]`), as Google's and
  Airtable's do, so the server needs `GATEWAY_PUBLIC_URL`. Salesforce matches
  the callback URL exactly.
- `sf` takes a token from its environment only when it is Salesforce's opaque
  kind: `SF_TARGET_ORG` holds the token and `SF_ORG_INSTANCE_URL` the org's
  address (measured with a made-up token, which reached the org and was
  refused as `INVALID_SESSION_ID`, exit code 1; that is the entry's
  `token_refused`). A JWT-based token is not taken, so the app leaves
  JWT-based access tokens off. Nothing is written to disk for it.
- An opaque token's answer has no `expires_in`, so the entry names
  `token_expiry: introspection` (see Tokens). The token lives for the org's
  session timeout, and `max_lifetime: 86400` is Salesforce's longest. Not yet
  measured against an org: that introspection answers `exp` for these tokens.
- `api` reaches everything the person can do through Salesforce's APIs, so no
  scope makes a sign-in read-only or keeps it from deleting: the entry offers
  a write level alone, and the session host holds `sf` to seven commands
  (`commands`): `data query`, `data search`, `data get record`,
  `data create record`, `data update record`, `sobject describe` and
  `sobject list`. None deletes, runs Apex or loads in bulk. `--target-org`,
  `--flags-dir` and `--use-tooling-api` are refused, so a run cannot name
  another org, read its options from a file, or reach the Tooling API.
- The run's environment also sets `SF_CONTENT_TYPE=JSON` (answers in JSON),
  `SF_DISABLE_AUTOUPDATE` and `SF_REDIRECTED` (the pinned build never updates
  itself or hands over to another one; `SF_AUTOUPDATE_DISABLE` alone does not
  stop it), `SF_USE_GENERIC_UNIX_KEYCHAIN` (no macOS keychain prompt) and
  turns telemetry and the log file off.
- The release is Salesforce's own archive with its bundled Node, about 75 MB
  to download and 320 MB unpacked, for macOS and Linux. Windows is left out:
  its launcher is a `.cmd` script, which cannot be run without a shell.
- Identity: `/services/oauth2/userinfo`, with `openid`; `user_id` is the
  account and `email` the label.
- Checking the app: the token endpoint answers a made-up code with
  `unknown_error` whatever the secret or callback URL, so the entry names
  `introspection_url`, where a right consumer key and secret get
  `unsupported_token_type` and anything else `invalid_client`.
- Revoking: `login.salesforce.com` answers a revocation with a 302 to the
  org's pod and revokes nothing; the org's own My Domain host revokes the
  sign-in. The entry names `revocation_domain: salesforce.com`: the token
  response's `instance_url`, held to an https host under that domain, is kept
  with the sign-in and replaces the origin of `revocation_url`, so a token
  response cannot send the refresh token anywhere else. Whether that also
  ends an opaque token already issued is not measured, so
  `revocation_ends_tokens` stays off.
- Sandboxes (`test.salesforce.com`) are not part of this entry.
- A connection made with `mcp_api` has to be connected again.

To connect: Settings, Connections in Switch Console, then Salesforce. To roll
back, add `salesforce` to `DISABLED_SERVICES`, set the entry's `enabled: false`,
or remove its app.

## Snowflake

The Snowflake-managed MCP server, on the pinned account above. The
community's earlier Snowflake work (a programmatic access token, held to a
pattern) gave the pattern field this is built on; a token is still not
offered, since it lives up to a year and Switch never hands an agent a
long-lived key.

- Each account is its own authorization server and takes no dynamic
  registration. An account administrator creates the MCP server, a role with
  `USAGE` on it, on a warehouse and on only the objects its tools need, and a
  security integration (`OAUTH_CLIENT = CUSTOM`, confidential, refresh
  tokens issued, `OAUTH_USE_SECONDARY_ROLES = NONE`, the role in
  `ALLOWED_ROLES_LIST`). Its client ID and secret, from
  `SYSTEM$SHOW_OAUTH_CLIENT_SECRETS`, are saved as the app with four pinned
  choices: `account` (the org-account identifier, a host label), and
  `database`, `schema` and `server` (path segments of the MCP server).
- Sign-ins return to Core's own callback: Snowflake takes only TLS redirect
  URIs unless the integration allows others.
- The endpoints are named: `/oauth/authorize` and `/oauth/token-request` on
  the account's host. The MCP server advertises protected-resource metadata
  only where External OAuth is bound.
- Scopes: `refresh_token` and `session:role:all`, the person's default role.
  The token answer names the role it signed in under (`session:role:<ROLE>`,
  measured), not `session:role:all`, so the level sets `granted_scopes:
  [refresh_token]`: the scopes a token answer must name to reach it.
  The role decides what the server's tools may do, so there is one level,
  labelled "Read and write".
- Identity: Snowflake has no call that names the token's user without running
  SQL, which trial accounts refuse through the MCP server. The token
  response names it (`username`) when a code is exchanged, so the entry
  reads it there (`identity.token_response`). The account id is
  `<account host>:<username>`.
- No revocation endpoint: an administrator removes a person's sign-ins with
  `ALTER USER ... REMOVE DELEGATED AUTHORIZATIONS`, or disables the
  integration.
- Documented, to measure on a real account: access tokens last 10 minutes
  (an integration may set up to an hour, so `max_lifetime: 3600`), refresh
  tokens 90 days and reused unless the integration makes them single-use,
  and `username` in the token response.
- Not offered: legacy locator hosts with a region, PrivateLink hosts,
  `snowflakecomputing.cn`, External OAuth, and tokens.
## Supabase

Built from sign-in runs against a free Supabase organization through
Supabase's hosted MCP server, with dynamically registered clients:

- Supabase offers dynamic registration. Asked for a public client, it answers
  with a secret that never expires and names no authentication method, so the
  secret goes as HTTP Basic. It matches a loopback redirect exactly, port
  included (one without the registered port is refused), so Supabase connects
  through Switch Console on the same five fixed ports as Atlassian.
- Its consent screen picks one organization and grants every scope asked for,
  with nothing to untick. Supabase's `/v1/profile` refuses OAuth tokens, so the
  account is the organization, read as `0.id` from `/v1/organizations`, which
  must list exactly one.
- Access tokens live 24 hours, and each refresh returns a new refresh token;
  a spent one is answered 404, and the access token it replaced answers 401. Supabase advertises no revocation endpoint, so
  disconnecting says where to remove Switch: the organization's settings,
  OAuth Apps, Authorized apps.
- Scopes: read covers organizations, projects, databases, logs and edge
  functions; write adds database and edge function writes. Not asked for:
  `projects:write` (creating, pausing and restoring projects, which can add to
  the bill), `secrets:read` (the projects' keys), `environment` (development
  branches, billed by the hour) and `storage` (off by default on the server).
- The server lists 37 tools, 23 with `?read_only=true` (measured 4 Dec; 31
  and 19 on 7 Nov, before the notebook tools), which also runs SQL in
  a read-only transaction. With only the read scopes, the normal server refuses
  `execute_sql` outright for want of `database:write`, so a read grant is
  given the read-only server (`read_url`). Supabase grants every scope asked
  for and Switch Console asks for the write level, so connections today are
  read and write.
- Supabase asks for confirmation through MCP elicitation forms (destructive
  SQL, notebooks, a new project's cost). Switch's session hosts do not show
  them: destructive SQL runs without one, and `delete_notebook` is refused
  (measured 4 Dec). The skill's own confirmation is the only check, so it
  asks before any drop or delete, and the person deletes notebooks in the
  dashboard.

To connect: Connectors in Switch Console, then Supabase. Nothing needs
configuring on the server. To roll back, add `supabase` to
`DISABLED_SERVICES`, or set the entry's `enabled: false`.


## Stripe

Built from sign-in runs against Stripe sandboxes through Stripe's hosted MCP
server, with dynamically registered clients:

- Stripe's only scope is `mcp`. Its consent page picks accounts or sandboxes
  and sets Read or Write for each, but the token's scope is `mcp` either way,
  and under Read the server still lists `stripe_api_write`; a write then
  answers 403 `insufficient_scope` (measured 7 Dec). Switch cannot read the
  choice back, so every connection is recorded as write.
- The levels follow Stripe's own annotations (`vendor_labels`), so the level
  is each grant's and the entry names no tool by level. A sandbox's tool list
  on 8 Dec had 13 tools: nine annotated read-only, which a Read grant is
  offered, `stripe_api_write` and `atlas_company_formation` annotated
  destructive, and `send_stripe_feedback` and `stripe_implementation_planner`
  with neither. Every change to Stripe data goes through `stripe_api_write`.
  The Treasury money tools (`send_money`, `transfer_money`,
  `convert_currency`, `setup_recipient`) and `atlas_company_formation` are
  `never` offered. A grant made before the entry had levels was stored at its
  connection's level, write, so it keeps Read and write.
- Not done yet: reading Stripe's 403 back to mark a connection read-only,
  passing Stripe's `error_description` to the agent, and a live-mode policy
  from `livemode`.

## Not yet

- Shared workspace connections: every connection is a person's own. A
  workspace signs in through its organization's app where it saved one, else
  the deployment's one client per vendor. A workspace's switch only turns a
  service on or off.
- A pinned choice typed by the person connecting, for a vendor with no admin
  step, and a client ID metadata document for a vendor that takes one.
- `grants.changed` on the agent and controller streams: a grant change reaches
  a running session within half a minute, by the host reading the grants
  again, not at once.
- Tool classification by level, and read-only grants narrower than the
  connection.
- Tool-list prefetch and per-user call limits; each call now opens its own MCP
  session at the vendor.
- Connecting Atlassian from the web dashboard.
- Connecting any service from the web dashboard: Switch Console starts every
  sign-in, Google Workspace's included, though Google's comes back through
  Core.
- Google Workspace on Switch's hosted service, which waits on Google's review
  of Switch's own app.
- Keeping a CLI vendor's token out of the CLI's process (a credential proxy).
- Live runs against a real Jira site, a real Google Workspace and a real
  Datadog organization stay manual and outside CI, which tests `gws`'s
  handling against a stand-in, never the real binary, and Datadog's sign-in
  against a stand-in for each of its sites.
- Connecting a key from the web dashboard: Switch Console starts it, as every
  connect.
