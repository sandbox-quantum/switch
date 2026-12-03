# Salesforce on a self-hosted server

Agents can read, query, create and update their owners' Salesforce records once a
Salesforce admin creates an External Client App and the server's operator saves
it. Each person then connects their own Salesforce user from Switch Console and
turns Salesforce on for the agents they choose. How it works is in
[`docs/design/service-connections-v2.md`](../design/service-connections-v2.md),
under Salesforce.

Without the app, Salesforce is listed on the server as not set up.

## What you need

- A **Salesforce org** with hosted MCP servers, and an admin. A free Developer
  Edition org, from developer.salesforce.com/signup, is enough to try it. A
  free trial from salesforce.com is a Starter Edition org, which has no
  Salesforce MCP servers.
- The server's **`GATEWAY_PUBLIC_URL`**: people are sent back to the server's
  own callback, which Salesforce matches exactly.

## Enable the MCP server

In Setup, type `MCP Servers` in Quick Find and open **MCP Servers** under API
Catalog. On the **Salesforce Servers** tab, open **SObject Mutations**
(`platform/sobject-mutations`) and choose **Activate**: create, read, update and
query, with no delete tool. Leave **SObject All** and **SObject Deletes** off.
Salesforce may bill MCP server usage in Flex Credits, and says so on that page.

## Create the External Client App

Connected Apps don't work with hosted MCP servers. In Setup, type
`external client` in Quick Find, open **External Client App Manager**, and choose
**New External Client App**:

1. Fill in the basic information, including the required **Contact Email**.
   **Distribution State** stays **Local**.
2. Under **API (Enable OAuth Settings)**, tick **Enable OAuth**.
3. In **Callback URL**, enter the server's callback, exactly:
   ```
   <GATEWAY_PUBLIC_URL>/gateway/service-connections/salesforce/flows/callback
   ```
4. Under **OAuth Scopes**, add **Access Salesforce hosted MCP servers
   (mcp_api)**, **Perform requests at any time (refresh_token)** and **Access
   unique user identifiers (openid)**.
5. Under **Security**, tick **Require Secret for Web Server Flow** and **Issue
   JSON Web Token (JWT)-based access tokens for named users**. A new app has
   PKCE, refresh token rotation and a 30-day idle refresh-token limit on
   already.
6. Create the app. On its **Policies** tab, choose **Edit**. Under **OAuth
   Policies**, **App Authorization**, **Named User JWT-Based Access Token
   Settings**, choose **Set app-specific token timeout** and pick **2 Hours**.
   Switch never hands an agent a Salesforce token that lasts longer, so
   without this an org whose session timeout is longer than two hours gets no
   Salesforce token at all.
7. From the app's **Settings**, copy the **Consumer Key** and **Consumer
   Secret**.

A new app can take a few minutes to start working (Salesforce says up to 30):
if the check below fails right after you create it, wait and check again.

An agent keeps a Salesforce token it was handed until the token expires, up
to two hours, even after its grant is turned off. To shorten that, pick a
shorter app-specific token timeout, such as 1 Hour or 30 Minutes.

## Give Switch the app

In Switch Console, open **Admin** in the sidebar and **Connector apps** under
Server, or in the Switch dashboard open **Connectors** beside Users. Both are
shown to the server's operator only, and only with the server's
`service_connections` flag on. Choose **Set up Salesforce**. The dialog walks the
steps above; paste the **Consumer Key** as the client ID and the **Consumer
Secret** as the client secret, and choose **Check and save**.

Switch checks the consumer key and secret at Salesforce's introspection
endpoint, and refuses a pair Salesforce does not accept. That check cannot see
the callback URL, the token timeout, or whether SObject Mutations is enabled:
connect once and use a Salesforce tool from a session to confirm them. The secret is stored encrypted, like every other stored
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
   stops working. A token already handed to an agent keeps working until it
   expires, at most two hours: Salesforce does not end issued tokens. If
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

- A connection reads and writes: `mcp_api` reaches whatever SObject Mutations
  does. It cannot delete records.
- A granted agent's token is its owner's own; turning an agent off stops its
  sessions using Salesforce within a minute, and a token already handed out stays
  valid at Salesforce until it expires, up to two hours.
- Hosted MCP calls may count against the org's Flex Credits, depending on its
  licences.
