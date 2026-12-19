# Design store

The design playground's plug-in: it keeps each design's built pages and
serves them to whoever holds a pass from Switch. It is a plug-in like any
other: Switch knows it only through its registration (`plugin.json`), and
this service imports nothing from Switch, so it can move elsewhere.

## What it does

- `POST /items/{ref}/versions` with `Authorization: Bearer <write pass>` and a
  zip of the built page as the body (an `index.html` at the top, or in one
  top folder). The page is kept as the item's next version, then Switch is
  told the item changed (`POST /plugins/v1/items/changed`, signed with the
  plug-in's secret over a timestamp and the body).
- `GET /view/{pass}/` redirects a holder of a read or write pass to a view
  address of the store's own, `/v/{token}/`, which serves the version that
  was the latest then. The token is bound to that item and version, reads
  only, and lasts an hour (`DESIGN_STORE_VIEW_TTL_S`), so a page that loads
  files later keeps working after the pass's five minutes. It can never be
  used to upload.
- Pages are served with `frame-ancestors` set to the playground's origin,
  `Referrer-Policy: no-referrer` (their address carries a token), and
  `Access-Control-Allow-Origin: *`, because the playground frames them
  sandboxed without an origin of their own, which makes their module scripts
  and fetches cross-origin.

Passes are checked here with the plug-in's shared secret; the format is in
`design_store/passes.py`. The store knows itself either by its registration's
id (`DESIGN_STORE_PLUGIN_ID`, registered by hand in one workspace) or, when
the plug-in is declared in Switch's configuration and so exists in every
workspace under one secret, by its slug (`DESIGN_STORE_PLUGIN_SLUG`): it then
takes passes naming that slug and sends it in its change notices.

## Run it locally

```sh
just plugin-register design-store/plugin.json   # prints PLUGIN_ID and PLUGIN_SECRET
cp design-store/.env.example design-store/.env  # put them in
just design-store-dev                           # http://localhost:8300
```

Tests: `just design-store-test`.
