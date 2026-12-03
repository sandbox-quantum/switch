# Asana on a self-hosted server

Agents can read and update tasks, projects and comments in their owners'
Asana workspace once the server's operator registers an Asana MCP app. Each
person then connects their own Asana account from Switch Console, picking one
workspace, and turns Asana on for the agents they choose. How it works is in
[`docs/design/service-connections-v2.md`](../design/service-connections-v2.md),
under Asana.

Without the app, Asana is listed on the server as not set up.

## What you need

- An **Asana account** to own the app. Use one that belongs to the
  organization rather than to one person: deleting the app ends every
  connection on the server.
- The server's **`GATEWAY_PUBLIC_URL`**, for sign-ins that come back to the
  server. Sign-ins from Switch Console come back to Console itself, so a
  server without a public URL can offer Asana too.

## Register the app

Asana's MCP server has no dynamic client registration, so an app you register
is the only way in. In Asana's developer console
(`https://app.asana.com/0/my-apps`), choose **Create new app**:

1. Choose **MCP app** as its type. An API app is a different kind of app, and
   Asana's MCP server refuses its sign-ins.
2. **Redirect URLs**: add each of these, exactly. Asana compares the whole
   URL, the port included:
   ```
   <GATEWAY_PUBLIC_URL>/gateway/service-connections/asana/flows/callback
   http://127.0.0.1:39231/switch-services/callback
   http://127.0.0.1:39232/switch-services/callback
   http://127.0.0.1:39233/switch-services/callback
   ```
   The last three are for signing in from Switch Console. Leave out the first
   if the server has no public URL.
3. **Manage distribution**: choose the workspaces whose members will connect,
   or **Any workspace**. A person outside them is refused at sign-in. With
   **Specific workspaces** and none chosen, everyone is refused.
4. Copy the **Client ID** and **Client secret**.

MCP apps have no scopes to choose. Asana's consent page asks to read and to
create and change tasks, projects and comments, so every connection can
write, within the person's own Asana permissions.

## Give Switch the client

In Switch Console, open **Admin** in the sidebar and **Connector apps** under
Server, or in the Switch dashboard open **Connectors**. Choose
**Set up Asana**, follow the steps, paste the client ID and secret, confirm
the app's type and distribution, and choose **Check and save**.

Switch cannot check the client: Asana's token endpoint refuses a made-up code
the same way whatever is wrong with the client ID, the secret or the redirect
URLs. Connect once to confirm, as someone in a workspace the app is
distributed to.

### Or, from configuration

Write the app's client ID and secret to a JSON file on the server, readable
by switch-core alone and never committed anywhere:

```json
{"client_id": "<client id>", "client_secret": "<client secret>"}
```

Then point switch-core at it with an absolute path and restart it:

```bash
ASANA_CLIENT_CONFIG_PATH=/etc/switch/asana-client.json
```

With the Helm chart, put `client.json` in a Secret and name it in
`switchCore.asanaClientSecret`. While the variable is set, Switch uses it and
refuses a client saved in the dashboard.

## What people do

1. In Switch Console: Connectors, Asana, Connect. The browser opens Asana's
   consent page, where the person picks one workspace.
2. On an agent's page, the agent's owner turns Asana on. The agent acts as its
   owner, in that workspace only: what it creates, changes or comments on
   shows in Asana as done by them.
3. To work in another workspace, the person connects again and picks it on
   Asana's consent page. A connection reaches one workspace at a time. An
   agent session that is already running keeps the earlier workspace until
   its access ends, at most an hour later; disconnecting ends it at once.

Disconnecting revokes the sign-in at Asana, which also ends the tokens agents
hold.

## Switching it off

Any of these lists Asana as unavailable, with its reason, and stops agents'
next token requests:

- add it to `DISABLED_SERVICES`, e.g.
  `DISABLED_SERVICES='{"asana": "Paused while we review access."}'`;
- remove its client under Connector apps;
- unset `ASANA_CLIENT_CONFIG_PATH`, where it is set from configuration.
