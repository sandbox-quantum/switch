# Salesforce on a self-hosted server

Agents can read, query, create and update their owners' Salesforce records once a
Salesforce admin creates an External Client App and the server's operator saves
it. Each person then connects their own Salesforce user from Switch Console and
turns Salesforce on for the agents they choose. How it works is in
[`docs/design/service-connections-v2.md`](../design/service-connections-v2.md),
under Salesforce.

Without the app, Salesforce is listed on the server as not set up.

## What you need

- A **Salesforce org** with API access, and an admin. A free Developer
  Edition org, from developer.salesforce.com/signup, is enough to try it.
- **Switch Console or the agent controller, up to date,** on each machine that
  runs an agent using Salesforce. Agents reach Salesforce through Salesforce's
  own command-line tool, `sf`, which the machine downloads once (about 75 MB)
  and checks against the release Switch pins. An older version is refused a
  Salesforce token, because it cannot hold `sf` to the commands Switch allows.
  macOS and Linux only.
- The server's **`GATEWAY_PUBLIC_URL`**: people are sent back to the server's
  own callback, which Salesforce matches exactly.

## Create the External Client App

In Setup, type `external client` in Quick Find, open **External Client App
Manager**, and choose **New External Client App**:

1. Fill in the basic information, including the required **Contact Email**.
   **Distribution State** stays **Local**.
2. Under **API (Enable OAuth Settings)**, tick **Enable OAuth**.
3. In **Callback URL**, enter the server's callback, exactly:
   ```
   <GATEWAY_PUBLIC_URL>/gateway/service-connections/salesforce/flows/callback
   ```
4. Under **OAuth Scopes**, add **Manage user data via APIs (api)**, **Perform
   requests at any time (refresh_token)** and **Access unique user identifiers
   (openid)**.
5. Under **Security**, tick **Require Secret for Web Server Flow**, and leave
   **Issue JSON Web Token (JWT)-based access tokens for named users**
   unticked: `sf` takes only Salesforce's other kind of token, and Switch
   refuses a sign-in that answers with the JWT kind. A new app has PKCE,
   refresh token rotation and a 30-day idle refresh-token limit on already.
6. Create the app. From its **Settings**, copy the **Consumer Key** and
   **Consumer Secret**.

A new app can take a few minutes to start working (Salesforce says up to 30):
if the check below fails right after you create it, wait and check again.

Salesforce's answer to a sign-in does not say when its token expires, so
Switch asks Salesforce's introspection endpoint each time it gets one. The
token lasts as long as the org's session timeout (Setup, **Session
Settings**), and an agent keeps one it was handed until then, even after its
grant is turned off. Switch hands out no Salesforce token that lasts longer
than 24 hours. To shorten that, shorten the org's session timeout.

## Give Switch the app

In Switch Console, open **Admin** in the sidebar and **Connector apps** under
Server, or in the Switch dashboard open **Connectors** beside Users. Both are
shown to the server's operator only, and only with the server's
`service_connections` flag on. Choose **Set up Salesforce**. The dialog walks the
steps above; paste the **Consumer Key** as the client ID and the **Consumer
Secret** as the client secret, and choose **Check and save**.

Switch checks the consumer key and secret at Salesforce's introspection
endpoint, and refuses a pair Salesforce does not accept. That check cannot see
the callback URL, the scopes, or which kind of token the app issues: connect
once and run a Salesforce command from a session to confirm them. The secret is stored encrypted, like every other stored
credential (see [key rotation](key-rotation.md)), and is in use at once.

### Or, from configuration

The app can be set in the server's configuration instead. **Configuration
wins**: while it is set, Switch uses it, an app saved in the dashboard is
ignored, and saving from the dashboard is refused.

Write it to a JSON file on the server, readable by switch-core alone and never
committed anywhere:

```json
{"client_id": "<consumer key>", "client_secret": "<consumer secret>"}
```

The file must hold exactly those two keys. Then point switch-core at it with an
absolute path and restart it:

```bash
SALESFORCE_CLIENT_CONFIG_PATH=/etc/switch/salesforce-client.json
```

With the Helm chart, put `client.json` in a Secret and name it in
`switchCore.salesforceClientSecret`.

## What people do

1. In Switch Console: Settings, Connections, Salesforce, Connect. The browser
   opens Salesforce's sign-in and consent page and comes back to the server.
2. On an agent's page, the agent's owner turns Salesforce on. The agent acts as
   its owner: what it creates or updates shows in Salesforce as done by them, and
   their permissions, field-level security and sharing apply.
3. Disconnecting removes the connection, and every agent loses Salesforce at
   once. Switch revokes the sign-in at the org's own host, so its refresh token
   stops working. A token already handed to an agent may keep working until it
   expires: whether Salesforce ends it with the sign-in has not been measured. If
   Switch could not reach Salesforce, it says so, and the person revokes the
   sign-in in their Salesforce settings, then **Advanced User Details**, under
   **OAuth Apps**, on the row named after the External Client App.

## Switching it off

Any of these lists Salesforce as unavailable, with its reason, and stops agents'
next token requests:

- add it to `DISABLED_SERVICES`, e.g.
  `DISABLED_SERVICES='{"salesforce": "Paused while we review access."}'`;
- remove its app under Connector apps;
- unset `SALESFORCE_CLIENT_CONFIG_PATH`, where it is set from configuration.

## Limits worth knowing

- A connection reads and writes. The `api` scope reaches everything the
  person can do through Salesforce's APIs, so what an agent can do is held on
  the agent's machine instead: `sf` runs only `data query`, `data search`,
  `data get record`, `data create record`, `data update record`,
  `sobject describe` and `sobject list`, each followed only by its options.
  None of them deletes a record, runs Apex or loads records in bulk.
- A granted agent's token is its owner's own; turning an agent off stops its
  sessions using Salesforce within a minute, and a token already handed out stays
  valid at Salesforce until it expires, as above.
- Every command counts against the org's API request limit.
- A connection made with the earlier `mcp_api` scope has to be connected
  again, through an app with the scopes above.
