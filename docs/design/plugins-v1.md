# Plugins v1: items kept outside Switch

Some content a room works on is too large, or too much another service's, for
Switch to keep: a design, a dataset, a molecule. A **plugin** keeps it: an
outside service that owns one or more types of item. Switch keeps a pointer to
each item placed in a room, vouches for the people and agents in the room when
they open it, and tells the room's clients when it changes. Nothing in Core
knows what any type of item is; a new plugin needs no change to Core.

The code is in `core/switch_core/plugins/`, the routes in
`gateway/plugins.py`, `gateway/room_items.py` and `plugins/notices.py`.

## What Switch keeps

- `plugins` (per workspace): a slug (unique in the workspace, a lowercase
  slug of at most 40 characters), a name, a base URL, the secret shared with
  the plugin (encrypted at rest under the server's keys, like every stored
  credential, and re-encrypted when `SECRET_KEYS` rotates), and the item types:
  for each, a slug `name`, `instructions` an agent reads before working with an
  item of it, and the `accesses` a pass for it can grant, `read` and `write`
  among them.
- `room_items` (per workspace): the room, the plugin, the item's type, `ref`
  (the plugin's own id for it, unique per plugin and type), a title, a
  `summary` (a JSON object of at most 4 KiB), the `revision` the plugin last
  reported (0 when placed) and who placed it. An item goes with its room and
  with its plugin.

## Who may do what

- **Registering, rotating the secret, removing a plugin:** workspace admins.
  The secret is shown once, when it is made. Removing a plugin removes every
  item it keeps from every room.
- **Listing a workspace's plugins:** anyone in the workspace; never a secret.
- **Placing, listing and removing a room's items, and a pass to one:** whoever
  is in the room, a person who is a member of it or an agent assigned to it.
  Read and write are alike: being in the room is what a pass takes, for any
  access the item's type lists.

## Routes

People, signed in (`/gateway`, cookie session):

| Route | Body | Answer |
| --- | --- | --- |
| `POST /plugins` | `{slug, name, baseUrl, itemTypes: [{name, instructions, accesses}]}` | 201 `{plugin, secret}` |
| `GET /plugins` | | `{plugins: [plugin]}` |
| `POST /plugins/{slug}/secret` | | `{plugin, secret}` |
| `DELETE /plugins/{slug}` | | 204 |
| `GET /chats/{roomId}/items` | | `{items: [item]}` |
| `POST /chats/{roomId}/items` | `{plugin, type, ref?, title, summary?}` | `{item}` |
| `DELETE /chats/{roomId}/items/{itemId}` | | 204 |
| `POST /chats/{roomId}/items/{itemId}/pass` | `{access}` | `{pass, url, expiresAt}` |

`plugin` is `{pluginId, slug, name, baseUrl, itemTypes, createdAt}`; `item` is
`{itemId, roomId, plugin: {slug, name, baseUrl}, type, ref, title, summary,
revision, updatedAt}`. A refusal is `{"detail": {"code", "message"}}`.

Agents: `list_room_items(room_id?)` and `get_item_pass(item_id, access)`;
`connect_to_room` and `get_room_detail` carry `items` and `item_types`.

## The pass

Each plugin checks passes itself, so the format is fixed:

```
pass      = "v1." + b64url(payload) + "." + b64url(signature)
payload   = compact UTF-8 JSON:
            {"v": 1, "plugin", "tenant", "room", "item", "ref", "type",
             "access", "sub", "sub_kind": "user" | "agent", "iat", "exp"}
signature = HMAC-SHA256(key = the shared secret as UTF-8 bytes,
                        message = "v1." + b64url(payload))
```

base64url has no padding. `iat` and `exp` are Unix seconds; a pass lasts 300
seconds. `sub` is the person's user id or the agent's id.

## Change notices

A plugin tells Switch an item changed with `POST /plugins/v1/items/changed`,
on the public side of Switch, beside the messaging webhooks:

```
X-Switch-Plugin:    <plugin id>
X-Switch-Timestamp: <Unix seconds>
X-Switch-Signature: v1=<hex HMAC-SHA256(secret, timestamp + "." + raw body)>

{"item": <room item id>, "revision": <int>, "summary": {...}?, "title": "..."?}
```

A missing or wrong signature, or a timestamp more than 300 seconds from
Switch's clock, is a 401; an unknown plugin a 404, and so is an item the
plugin does not keep. A notice whose revision is not newer than the one held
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

## Registering a plugin locally

```
just plugin-register path/to/manifest.json            # prints PLUGIN_ID, PLUGIN_SLUG, PLUGIN_SECRET
just plugin-register path/to/manifest.json --replace  # remove and register again
```

## Not done in v1

- Passes are HMAC with the shared secret; a plugin can mint its own. Signing
  with a key only Switch holds is the next step.
- Removing a plugin removes its items without an `item.removed` frame.
- Item changes are kept as rows in the room's history, so a workspace's
  retention window deletes them with its messages (the items themselves stay);
  the retention preview counts them as messages.
