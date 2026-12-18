# Design playground

A second web client on top of Switch: chat with a designer agent on the left,
see the design on the right. One design is one Switch room of the kind
`design`, which only the playground lists (Switch Console and the dashboard
list rooms of no kind).

It talks to Switch only through the client library,
`console/packages/switch-client`. If it needs something the library lacks, the
library gains it.

## Run it locally

From the repository root, with Switch's local database up (`just up`):

```sh
cp playground/.env.example playground/.env   # then set VITE_DESIGNER_AGENT
just playground-install
just playground-switch     # Switch on :8000, accepting the playground's address
just playground-dev        # the playground on http://localhost:5174
```

Sign in with a Switch account of the local server (`just init-env` prints the
admin's).

`VITE_DESIGNER_AGENT` is the unique name of the agent put in every new design
(the same agent in every design room). It must exist in the workspace and be
one you may add to a room; otherwise "New design" says why and makes no room.
Restart `just playground-dev` after changing it.

`playground-switch` is `just run` with `GATEWAY_EXTRA_ORIGINS` set to the
dashboard's and the playground's dev addresses: Switch refuses sign-ins and
changes from an origin it does not know. If you set `GATEWAY_EXTRA_ORIGINS` in
`.env`, add `http://localhost:5174` there instead.

## Looking at it without a server

`http://localhost:5174/?sample` runs the playground on sample data: a stand-in
for Switch's gateway (`src/sample/gateway.ts`) answers the same routes in the
same shapes, so the screens, the client library and its contracts are all
exercised, with a designer mid-work and a request waiting for an answer.
`?sample=empty` shows the first-run screen. A ribbon says it is sample data.

## How it reaches Switch

The dev server proxies `/gateway` to Switch (`PLAYGROUND_SWITCH_URL`, default
`http://127.0.0.1:8000`), so the page and Switch share an origin and the
browser's Switch sign-in cookie works, as for the dashboard. Serving the
playground from another address needs sign-in for outside apps, which Switch
does not have yet.
