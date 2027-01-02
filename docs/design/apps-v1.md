# Apps v1

A **app** is everything installed together in a workspace from one
manifest (`apps/bundle.py`). Every part after its slug and name is
optional:

```json
{"slug": "playground", "name": "Design playground", "description": "...",
 "items": {"baseUrl": "https://designs.example.com",
           "types": [{"name": "design", "instructions": "...",
                      "accesses": ["read", "write"]}],
           "relayUrl": "http://store.ns.svc.cluster.local:8300",
           "openPaths": ["/publish.py"], "selfCheckedPaths": ["/v/"]},
 "screens": {"urls": ["https://switch.example.com/playground/"]},
 "rooms": {"kinds": ["design"],
           "actions": [{"name": "new-design", "title": "New design",
                        "agentsMayRun": true, "template": {"version": 2, ...}}]},
 "agents": [{"key": "designer", "description": "...", "instructions": "..."}],
 "settings": {"designerAgent": "designer"}}
```

- `items`: an outside store keeping items in rooms, below. Some content a room
  works on is too large, or too much another service's, for Switch to keep: a
  design, a dataset, a molecule. Switch keeps a pointer to each item placed in
  a room, vouches for the people and agents in the room when they open it, and
  tells the room's clients when it changes. Nothing in Core knows what any
  type of item is; a new app needs no change to Core.
- `screens`: where its web app is served. Single sign-on started with `next`
  under one of them lands back there, and their origins pass the gateway's
  Origin check (`apps/urls.py`).
- `rooms`: the kinds of room it owns (`rooms.metadata.room_kind`), which only
  its actions make, and the actions, each a version 2 template run with the
  caller's inputs (`apps/actions.py`). An action's rooms may hold items of
  the app's own store.
- `agents`: the agents it needs, each with the instructions it brings. v1
  lists them; the workspace points `settings` at an agent of its own (the
  playground's `designerAgent`).
- `settings`: the app's own configuration, stored and shown.

A app may host nothing at all: `"screens": {"hosted": true}` has Switch
serve its web app from an uploaded package, and `"items": {"store": "switch",
"types": [...]}` has Switch keep its items. Both are below, under "Hosted by
Switch".

The design playground is one, kept outside this repository; core's tests
carry a small copy of its manifest (`core/tests/switch_core/apps/playground.json`).

The code is in `core/switch_core/apps/` (`service.Apps` installs and
changes them, `items.RoomItems` keeps items), the routes in
`gateway/apps.py`, `gateway/room_items.py` and `apps/notices.py`.

## What Switch keeps

- `apps` (per workspace): a slug (unique in the workspace, a lowercase
  slug of at most 40 characters), a name and description; for a app with
  a store, its base URL, the secret shared with it (encrypted at rest under
  the server's keys, like every stored credential, and re-encrypted when
  `SECRET_KEYS` rotates) and the item types: for each, a slug `name`,
  `instructions` an agent reads before working with an item of it, and the
  `accesses` a pass for it can grant, `read` and `write` among them; and its
  screens' URLs, room kinds, actions, agents and settings. A app with no
  store has neither address nor secret.
- `room_items` (per workspace): the room, the app, the item's type, `ref`
  (the app's own id for it, unique per app and type), a title, a
  `summary` (a JSON object of at most 4 KiB), the `revision` the app last
  reported (0 when placed) and who placed it. An item goes with its room and
  with its app.

## Who may do what

- **Installing, changing, rotating the secret, removing a app:**
  workspace admins, under Settings → Apps or the routes below. The secret
  is shown once, when it is made: on installing a app with a store, on
  giving one a store, and on rotating it. Changing a app keeps its id, its
  secret and its items. Removing one removes every item it keeps from every
  room.
- **Listing a workspace's apps, and running an action:** anyone in the
  workspace; never a secret. An agent runs an action only where it says
  `agentsMayRun`.
- **Placing, listing and removing a room's items, and a pass to one:** whoever
  is in the room, a person who is a member of it or an agent assigned to it.
  Read and write are alike: being in the room is what a pass takes, for any
  access the item's type lists.

## Routes

People, signed in (`/gateway`, cookie session):

| Route | Body | Answer |
| --- | --- | --- |
| `POST /apps` | the manifest | 201 `{app, secret}` |
| `GET /apps` | | `{apps: [app]}` |
| `GET /apps/{slug}` | | `app` |
| `GET /apps/{slug}/manifest` | | the manifest |
| `PUT /apps/{slug}` | the manifest | `{app, secret}` |
| `POST /apps/{slug}/secret` | | `{app, secret}` |
| `DELETE /apps/{slug}` | | 204 |
| `POST /apps/{slug}/actions/{name}` | `{params}` | 201 `{rooms: [chat]}` |
| `GET /chats/{roomId}/items` | | `{items: [item]}` |
| `POST /chats/{roomId}/items` | `{app, type, ref?, title, summary?}` | `{item}` |
| `DELETE /chats/{roomId}/items/{itemId}` | | 204 |
| `POST /chats/{roomId}/items/{itemId}/pass` | `{access}` | `{pass, url, expiresAt}` |

`app` is `{appId, slug, name, description, store: {baseUrl, kept,
itemTypes, relayUrl, openPaths, selfCheckedPaths} | null, urls, roomKinds,
actions: [{name, title, agentsMayRun, params}], agents, settings,
hosted, liveVersion, previewUrlTemplate, createdAt}`; `secret` is null where
the write made none, and for a store Switch keeps (`kept`), whose secret is
shown to nobody; `item` is
`{itemId, roomId, app: {slug, name, baseUrl, kept}, type, ref, title,
summary, revision, updatedAt}`. For a store Switch keeps, `baseUrl` is where
people's browsers reach it, `<apps address>/apps/v1/kept/<app id>`. A
refusal is `{"detail": {"code", "message"}}`.

Agents: `list_room_items(room_id?)`, `get_item_pass(item_id, access)`,
`add_room_item`, and — for small UTF-8 text files in items Switch keeps
(`page` or `files` kinds) — `list_item_files(item_id, version?)`,
`read_item_file(item_id, path, version?)`,
`write_item_files(item_id, files, replace?, delete?, labels?, content_types?)`,
and `delete_item_file(item_id, path)`; `list_apps` and `run_app_action(app, action,
params)`; for a app Switch hosts, `list_app_versions`,
`get_app_publish_pass` and `request_app_version_live` ("Agents
publishing" below); `connect_to_room` and `get_room_detail` carry `items`,
`item_types`, `room_kind`, `app` and `app_actions`.

## The pass

Each app checks passes itself, so the format is fixed:

```
pass      = "v1." + b64url(payload) + "." + b64url(signature)
payload   = compact UTF-8 JSON:
            {"v": 1, "app", "app_slug", "tenant", "room", "item",
             "ref", "type", "access", "sub", "sub_kind": "user" | "agent",
             "iat", "exp"}
signature = HMAC-SHA256(key = the shared secret as UTF-8 bytes,
                        message = "v1." + b64url(payload))
```

base64url has no padding. `iat` and `exp` are Unix seconds; a pass lasts 300
seconds. `sub` is the person's user id or the agent's id. `app` is the
app's id in the item's workspace and `app_slug` its slug, which a
service installed under one slug in several workspaces checks.

## Agents reach the store through Switch

A store may be reachable only inside the network Switch runs in, while agents
run anywhere Switch is reachable from. So `get_item_pass` answers an agent the
address `<the address its call reached Switch at>/apps/v1/stores/<app
id>`, and Switch forwards what is sent there to the store
(`apps/relay.py`); people are answered the store's `baseUrl`. The manifest
says how (`items`): `relayUrl`, where Switch reaches the store when not at
`baseUrl`; `openPaths`, exact GET paths served with no pass (a publish
script); `selfCheckedPaths`, GET path prefixes the store checks a token of
its own on (view pages it redirects to).

- A request goes through with a pass Switch signed for that app, as
  `Authorization: Bearer <pass>` or as a segment of its path, or as a GET the
  manifest lets through. The store checks the pass too.
- Forwarded: method, path, query, body and a short list of headers.
  Answered: status, body and a short list of headers; a redirect into the
  store, whole address or `/`-path, points at the relay instead. A body
  either way is at most `APP_RELAY_MAX_BYTES` (50 MiB).
- Every answer carries `Content-Security-Policy: sandbox`, nosniff and
  no-referrer, and never the store's cookies, framing or CORS headers, since
  it is served from Switch's own address; a request with the dashboard's
  session cookie is refused.
- Forwarding goes through the outbound policy, so a store at a private
  address must be listed in `OUTBOUND_ALLOWED_PRIVATE_HOSTS`.
- The address is https on a host listed in `TLS_TERMINATED_HOSTS`, or the
  host of an https `GATEWAY_PUBLIC_URL`: where TLS ends in front of Switch
  with no forwarded header it trusts, the agent's request looks like http
  here.
- Links inside a page that start with `/` are not rewritten; pages link
  relatively.

## Change notices

A app tells Switch an item changed with `POST /apps/v1/items/changed`,
on the public side of Switch, beside the messaging webhooks:

```
X-Switch-App:    <app id, or app slug>
X-Switch-Timestamp: <Unix seconds>
X-Switch-Signature: v1=<hex HMAC-SHA256(secret, timestamp + "." + raw body)>

{"item": <room item id>, "revision": <int>, "summary": {...}?, "title": "..."?}
```

`X-Switch-App` may name the app by slug, which is how a service
installed under one slug in several workspaces names itself: a value that is
no app's id is taken as a slug, the workspace is the item's (found from its id across workspaces,
`tenant_of_room_item`), and the notice must be signed with the secret of the
app with that slug there.

A missing or wrong signature, or a timestamp more than 300 seconds from
Switch's clock, is a 401; an unknown app a 404, and so is an item the
app does not keep. A notice whose revision is not newer than the one held
changes nothing and is answered `{"applied": false}`; otherwise
`{"applied": true}`. The two rules together are the replay protection: a
captured notice is refused once its timestamp is old, and while it is fresh,
playing it again changes nothing. A frozen or archived room takes no change
(409 `ROOM_READ_ONLY`).

## Telling clients

Every change to a room's items (placed, changed, removed) is written, in the
transaction that makes it, as a row of its own in the room's history:
`com.switch.item`, from the workspace's system client, carrying the item id
and revision. That row is what wakes the room's chat streams and gives the
change a place clients resume from. `GET /chats/events` sends it as

- `item`: `{roomId, seq, item}`, the item as it is now, or
- `item.removed`: `{roomId, seq, itemId}`, once it is gone from the room,

and nothing else shows it: it is not a message on the messages page or the
stream, not unread, not a last message, not handed to any agent, not relayed
to a messaging platform, and not in an agent's `read_context` or the lookback
that decides follow-ups (`messages/recorded_types.py`, `ROOM_STATE_TYPES`).

## Hosted by Switch

A app's builder may host nothing. Its manifest then says either or both
of:

- `"screens": {"hosted": true}`, with no `urls`: Switch serves its web app
  from a package uploaded for it, in versions (`apps/packages.py`,
  `apps/hosted.py`).
- `"items": {"store": "switch", "types": [...]}`, with no `baseUrl`: Switch
  keeps its items' content itself (`apps/kept_store.py`). A type there may
  say `"kind": "files"`: its items hold files rather than a page (see "Items
  that hold files").

A app that hosts its own screens, its own store, or both, works as it
always has; the two can be mixed either way.

### The apps address

Both need `APPS_URL`, the **apps address**: a public origin on a host
that is not the dashboard's, e.g. `https://apps.example.com`
(`apps/apps_address.py`). What is served there is code a workspace
uploaded or an agent wrote, and a page's reach in a browser goes by its host.
With the setting unset, installing or uploading such a app is refused
(409 `NO_APPS_ADDRESS`) and every other app works. Which address a
request came to is read from its own `Host` header, host and port, because
some deployments serve the dashboard from the API's host and the same process
answers both.

### What Switch keeps for them

- `app_blobs` (per workspace): the bytes of a file, once per SHA-256.
- `app_files` (per workspace): one row per file of a version, `owner`
  `ui:<slug>` for a app's screens or `item:<room item id>` for an item,
  with its version, path, size and content type.
- `app_versions` (per workspace): each uploaded version of a hosted
  app's package, keyed by slug so that one can be uploaded before the
  app is installed: its number, a note, the manifest it carried, how many
  files and bytes, and who uploaded it (a person or an agent).
- `apps.hosted`, `apps.live_version` (the version served, null until
  one is made live) and `apps.kept`. A kept store's address is not the
  manifest's to give: installing, changing or declaring the app writes
  `apps.base_url` as where people's browsers reach the store, `<apps
  address>/apps/v1/kept/<app id>`, so that "has a store" stays "has a
  base URL and a secret" and a client that expects a store's address has
  one. The manifest reads back `"store": "switch"` and the views show that
  address with `kept: true`. A secret is still made and kept encrypted, and
  passes are signed with it as for any store; no answer shows it, nobody
  outside Switch having a use for it.

Removing a app deletes its versions, its screens' files and its items'
files; removing an item deletes the item's files; bytes no file points at are
deleted then too. An item that goes with its room leaves its files until the
next such sweep in the workspace.

Limits, each refused by name and nothing cut short: a package or an item's
version is at most `APP_RELAY_MAX_BYTES` (50 MiB), zipped and unpacked,
holds at most 2000 files, and a path in it is at most 300 characters. A zip
holds no symbolic link, no absolute path, no `..` and no backslash.

### Packages, versions and going live

A package is a zip with the manifest as `app.json` at its top, saying
`"screens": {"hosted": true}`, and the built app under `ui/`, `ui/index.html`
among it; a folder zipped whole is taken too. Instructions are written into
the manifest: a package has no `instructionsFile`. Workspace admins:

| Route | Body | Answer |
| --- | --- | --- |
| `POST /apps/packages` | multipart: `package`, the zip; `note`? | 201 `version` |
| `GET /apps/drafts` | | `{drafts: [{slug, name, versions, latest: version}]}` |
| `GET /apps/{slug}/versions` | | `{versions: [version], liveVersion}` |
| `POST /apps/{slug}/versions/{n}/live` | | `{app, secret}` |
| `DELETE /apps/{slug}/versions/{n}` | | 204 |

`version` is `{slug, version, note, files, bytes, publishedBy: {kind, id,
name}, createdAt, live, previewUrl}`. `previewUrl` ends in `?ticket=<preview
ticket>` ("Hosted screens" below), so the admin it is answered to opens the
preview without being signed in on the apps address; `previewUrlTemplate`
and an agent's `preview_url` are the address alone.

Uploading checks the package as an install would and keeps it as the slug's
next version. It changes nothing that is live and needs no app installed;
a slug with versions and no app is a draft. Making a version live
installs the app from that version's manifest, or changes the installed
one to it (its id, secret and items stay), and serves that version from then
on; going back to an older version is the same call. The live version cannot
be deleted.

### Agents publishing

An agent publishes too, for its owner, under the rule a person's upload is
held to: any owned agent starts a app under a slug nobody has used and
adds versions to a app its owner made (they, or an agent of theirs,
uploaded its first version); only a workspace admin's agent gives a package
to anyone else's. What it uploads is its owner's draft, on their Apps page.
Asking for a version to go live stays a workspace admin's agent's; any other
agent's call is refused with a sentence to pass on, and its owner asks an
admin, who sees every draft.

- `list_app_versions(app)`, for the app's maker's agent or an
  admin's: `{versions: [{version, note, files, bytes,
  published_by, created_at, live, preview_url}], live_version}`.
- `get_app_publish_pass(app)`: `{pass, url, expires_at}`, a five-minute
  pass for that slug, which need not be installed, and `<the address the
  call reached Switch at>/apps/v1/packages`. The pass is
  `pp1.<payload>.<signature>`, payload `{tenant, slug, owner, agent,
  agent_name, exp}`, signed with a key derived from the server's own
  (`apps/publishing.py`).
- `request_app_version_live(app, version)`: applies nothing. The
  request is held for the agent's owner in the room the agent is connected
  to, as its other requests are (`agent_change_requests.py`), under
  `app:<slug>`, so it waits beside a change to the agent itself. The
  notice says the version and its note, what is live now or that this
  installs the app, and what the manifest changes: item types, room
  kinds and actions added or removed, whether Switch hosts its screens, and
  its store. The owner answers `!agent-change app:<slug> confirm`, or
  presses Approve; Switch then checks they still administer the workspace
  and that the app is as they were shown it, and makes the version live.
  A secret the install makes is not posted in the room.

| Route | |
| --- | --- |
| `GET /apps/v1/packages/publish.py` | the publish script, open |
| `POST /apps/v1/packages[?note=]` | `Authorization: Bearer <publish pass>`, the package's zip as the body; 201 `{slug, version, files, bytes, preview_url}` |

The upload is a draft published by the agent, and is refused unless the
package's slug is the pass's and, for an agent whose owner is no admin, the
app is one its owner made or a new one. A refusal is `{"detail": "<why>"}`, which is
what the publish script prints.

### Hosted screens

```
GET <apps address>/apps/<tenant id>/<slug>/<path>        the live version
GET <apps address>/apps/<tenant id>/<slug>/@<n>/<path>   version n, live or not
```

That first address is the app's one `urls` entry, worked out when it is
installed. A path that names no file and has no dot in its last part is
answered the version's `index.html`. `index.html` is `no-cache`, anything
under `assets/` immutable, and the ETag is the file's SHA-256.

**Served only where the request's host is the apps address's**; on any other
host these paths are 404. This is the boundary: a hosted app's code never
runs on the dashboard's host. The app calls `/gateway` on its own host, which
the same process answers; `<apps address>/apps/` is among the URLs the Origin
check and the sign-in landing take whatever is installed, so a first
version's preview signs in and calls the gateway like any app's screens.

A version by its number is a preview, served only to a person signed in on
the apps address who administers the workspace, or to the holder of a
preview ticket: otherwise 401 with nobody signed in and 404 for anyone else,
both a line of plain text saying so. A preview is never kept by a shared
cache (`private, no-cache`). The live version is served to anyone.

An admin looking at versions is signed in on the dashboard, not on the apps
address, so the gateway's admin routes answer each `previewUrl` with a
ticket (`apps/preview_tickets.py`):
`pv1.<payload>.<signature>`, payload `{tenant, slug, version, exp}`, signed
with the key publish passes are signed with, and good for an hour. Only
those routes hand one out. `GET …/@<n>/<path>?ticket=<ticket>` with a ticket
for that workspace, app and version is answered 303 to the same path
without the query, setting the ticket as the cookie `switch_preview`
(`HttpOnly`, `SameSite=Lax`, for an hour, its path that version's
`/apps/<tenant id>/<slug>/@<n>/`); the cookie then opens that version and no
other, and the draft's own code never sees the ticket. A ticket that is
expired, forged, or for another workspace, app or version is ignored,
and the session decides as above.

### The kept store

Under `/apps/v1/kept/<app id>`, beside the relay, with the contract an
outside store of pages offers, so an item's instructions read the same:

| Route | |
| --- | --- |
| `GET /publish.py` | the publish script, open |
| `POST /items/{ref}/versions` | `Authorization: Bearer <write pass>`, a zip with `index.html` at its top; 201 `{version, files, bytes}` |
| `GET /view/{pass}[/{path}][?version=]` | 303 to the latest version, or the one named, under `/v/{token}/` |
| `GET /v/{token}/{path}` | a file of that version |
| `GET /export/{pass}?name=&version=` | the latest version, or the one named, as `<name>-v<n>.zip` |

A publish is stored as the item's next version (`revision + 1`) and the
item's room is told in the same transaction, with summary `{version, files,
bytes}`. A view token (`vt1.<payload>.<signature>`) names one item and one
version for an hour, signed with a key derived from the app's secret. A
refusal is `{"detail": "<why>"}`, which is what the publish script prints.

`get_item_pass` answers an agent `<the address its call reached Switch
at>/apps/v1/kept/<app id>`, and the gateway answers a person `<apps
address>/apps/v1/kept/<app id>`. The relay forwards nothing for a kept
store.

Every answer carries nosniff and no-referrer, and a sandbox by host:

- on the apps address, `Content-Security-Policy: sandbox allow-scripts
  allow-forms allow-modals allow-popups`: the page runs, with no origin of
  its own, so it reads no cookie and no storage of that host and its requests
  carry no session;
- on any other address, `Content-Security-Policy: sandbox`: inert, as the
  relay makes its answers, and a request carrying the dashboard's session
  cookie is refused.

### Items that hold files

A type of a kept store may say `"kind": "files"` in the manifest (`"page"`,
or nothing, is the above). An item of such a type holds no page: it holds
files, put, replaced and removed one at a time, each at a path within the
item and with free `labels` (up to 20 short strings) the app gives
meaning to, such as which file is the preview of which. Switch reads none of
them. The routes are beside the kept store's and take the same passes
(`apps/item_files.py`):

| Route | |
| --- | --- |
| `GET /files.py` | the script agents list, upload, download and delete with, open |
| `GET /items/{ref}/files` | bearer pass; `{revision, files: [{path, size, contentType, labels, updatedAt}]}` |
| `POST /items/{ref}/uploads` | bearer write pass, `{path, size, contentType?, labels?}`; 201 `{upload, method, url, headers, expiresAt}` |
| `PUT /uploads/{upload}` | the bytes, where `url` points at Switch |
| `POST /items/{ref}/uploads/{upload}/complete` | bearer write pass; the file |
| `DELETE /items/{ref}/files/{path}` | bearer write pass |
| `GET /file/{pass}/{path}` | the file, or a 303 to it; `?download=1` for a download |

An upload is three steps: start it, send the bytes to `url` with `method` and
`headers`, complete it. Completing puts the file in the item, in place of the
one at its path if any, gives the item its next revision with summary
`{files, bytes}` and tells the room, in one transaction. An upload never
completed lapses after an hour.

Where the bytes go is the server's choice, and the three steps are the same
either way:

- **No object store** (the default): `url` is this store's own
  `/uploads/{upload}`, relative; the bytes pass through Switch into
  `app_blobs`, and a file is at most `APP_RELAY_MAX_BYTES`.
- **An object store** (`APP_S3_BUCKET`, `apps/object_storage.py`):
  `url` is a link signed for one object, for an hour, with the size and type
  as part of what is signed, and `GET /file` answers a 303 to a signed link
  to it. The bytes never pass through Switch, a file may be as large as
  `APP_FILE_MAX_BYTES` (5 GiB), and the bucket answers range requests, so
  a video seeks. Completing checks the object is there and of the size
  asked. A key is `<prefix>/<workspace id>/items/<item id>/<random>`: a
  workspace's objects are one prefix, and a path someone chose is never part
  of a key. Browsers send files from the apps address, so the bucket's CORS
  rules must allow `PUT` from it.

A file is never served as a page: only types a browser shows without running
anything (images bar SVG, video, audio, PDF, plain text) are served to be
shown, and every other is `application/octet-stream` as a download.

An object nothing points at any more (its file replaced or deleted, its item
or app removed, its upload lapsed) is written to
`app_object_deletions` in the transaction that dropped the pointer, and
deleted in the object store after it commits; what cannot be deleted then
stays queued. A workspace that is deleted has everything under its prefix
deleted.

Pages, and hosted apps' packages, stay in the database whatever the
server has.

### Known limits

- Items that hold files: one file is one PUT, so 5 GiB at most (no multipart
  upload); a file's labels are set when it is uploaded and changed by
  uploading it again; replacing a file keeps no history; an organization's
  export lists files kept in an object store but does not carry their bytes;
  the objects of an item that went with its room are deleted at the next
  sweep in its workspace (the next file deleted there), not at once.
- A hosted app gets the person's ordinary Switch session on the apps
  address: not limited to one workspace, and shared by every hosted app of
  the server. Per-app addresses and a per-app key are the next step before
  apps from anywhere else are hosted.
- A version that is not live is served at its `@<n>` address to the
  workspace's admins alone, with that same session. Whoever can upload a
  version can therefore have code run as an admin who opens its preview.
- An agent's `preview_url` carries no ticket, so the admin it is passed to
  opens it from the dashboard's list of versions, or is signed in on the
  apps address already; a draft of a app not installed yet has no live
  page there to sign in on.
- A preview ticket is the whole of the access it gives: whoever is handed
  the address with it sees that version for the hour.
- Files live in Postgres, and each is read whole to be served; object storage
  is a later change behind the same stores.
- Passes are still HMAC with the app's secret.
- Uploads in one workspace are serialised.
- The slugs `drafts` and `packages` are taken by the routes above.

## Installing a app locally

```
just app-register path/to/app.json            # prints APP_ID, APP_SLUG and, for a store, APP_SECRET
just app-register path/to/app.json --replace  # change it to the file: id, secret and items stay
```

The script lets an agent name `instructionsFile`, a file beside the manifest,
in place of `instructions`.

## Moving from apps

Apps were apps' screens, rooms and settings, kept apart. Migration
`a8f3c6d1e2b7` folds each app that named exactly one app into it (the
app keeps its id, so its store, passes and items carry on, and takes the
app's slug and name where free) and copies any other as a app with no
store; `apps` is dropped.

## Not done in v1

- Passes are HMAC with the shared secret; a app can mint its own. Signing
  with a key only Switch holds is the next step.
- Removing a app removes its items without an `item.removed` frame.
- A app's agents are listed, not created or bound: the workspace names
  its own agent in the app's settings.
- Item changes are kept as rows in the room's history, so a workspace's
  retention window deletes them with its messages (the items themselves stay);
  the retention preview counts them as messages.
