# Risky Area: Updater And Packaging

## Main Files

- `src/main/core/updates/update-service.ts`
- `src/main/core/updates/release-feed.ts` — finds the newest Switch Console release on the build's channel
- `src/main/core/updates/controller.ts`
- `src/main/core/updates/dev-harness.ts` — `SWITCHDASH_FAKE_UPDATE` replay
- `scripts/merge-mac-update-manifest.ts` — the merged macOS channel manifest
- `build/`
- `package.json`
- `electron-builder.config.ts`
- `electron-builder.canary.config.ts`
- `.github/workflows/switch-console-release.yml` — the release pipeline (repo root, **not** under `console/`)
- `.github/workflows/switch-console-keep-latest.yml` — hands GitHub's Latest mark back to Switch Console after another component's release takes it

There is no `scripts/release/` directory. Releasing is done by the GitHub Actions
workflow above, which calls `electron-builder` directly; the packaging, notarization and
finalize steps are workflow jobs rather than TypeScript entry points.

## Rules

- avoid changing updater defaults casually
- treat signing, notarization, packaging targets, and native rebuild flow as release-critical
- keep build output directories and packaging config stable unless the task is explicitly about release behavior

## Update Feed / Publishing Strategy

The release pipeline publishes to **GitHub Releases** only. The Cloudflare R2 feed that
ran alongside it during the migration is gone: neither electron-builder config has a
`generic` publish block, and there is no R2 upload step.

### One feed

electron-builder emits channel manifests named by the publish provider's `channel`:

- Stable: `provider: github` (`releaseType: 'release'`) has no explicit channel → defaults to `latest` → emits `latest*.yml`.
- Canary: `provider: github` (`releaseType: 'draft'`) sets `channel: 'canary'` → emits `canary*.yml`.

The release repo is `sandbox-quantum/switch`, public, so the updater reads the feed
with no credential.

### Draft until every platform has uploaded

The workflow does **not** let electron-builder publish (`--publish never`). Instead:

1. `create-release` opens the GitHub Release as a **draft**. A draft is invisible to
   electron-updater — `/releases/latest` skips drafts — so no client can see a
   half-uploaded release.
2. Each platform job builds, then `gh release upload`s its installers **and** its
   electron-updater channel manifest — except macOS, whose two jobs upload installers
   only and leave the manifest to `merge-mac-manifest` (see below).
3. `publish-release` runs last. It **verifies every expected channel manifest is
   present** and refuses to publish if any is missing, leaving the release a draft with
   an error naming what's absent. For macOS it also checks the manifest names both
   architectures, since presence alone cannot tell a merged manifest from a
   single-arch one.

That last step is the guard worth knowing about: binaries published against a stale or
missing channel manifest produce sha512 checksum failures on client download, so the
pipeline would rather stay a draft than publish an inconsistent release.

### macOS: one manifest, two architectures

macOS ships two builds, arm64 and x64, and they share a **single** channel file.
electron-builder suffixes the channel file per architecture on Linux only
(`latest-linux-arm64.yml`); on macOS every architecture writes `latest-mac.yml`.
There is no `latest-mac-x64.yml` to reach for, and giving one architecture its own
`channel` would not help either — `update-service.ts` calls `setFeedURL` with a bare
provider descriptor, so whatever channel the packaged `app-update.yml` carries is
discarded at runtime (canary sets its own `channel` in that descriptor).

So the release workflow builds each architecture on a runner of that architecture,
neither job publishes a manifest, and `merge-mac-manifest` combines the two into one
`latest-mac.yml` listing both. That is the shape electron-updater expects: its mac path
filters the manifest's `files` by whether the file name contains `arm64` — Intel drops
those entries, Apple silicon (including under Rosetta) prefers them.

Two consequences worth holding on to:

- **`arm64` in the file name is the routing rule.** Rename the macOS artifacts without
  it and every Mac is offered the wrong build.
- **The failure mode is silent.** An architecture missing from the manifest still passes
  the version check and only fails at download, with
  `ERR_UPDATER_NO_FILES_PROVIDED` — which a background check surfaces as a tinted
  sidebar indicator and nothing else. Hence the both-architectures check in
  `publish-release` rather than trusting the upload steps.

### `UPDATE_CHANNEL` is a log label, not a feed selector

`UPDATE_CHANNEL` (`src/shared/app-identity.ts`) is `'v1-stable'` / `'v1-canary'` — naming
inherited from the retired R2 bucket. It is passed **only** to `log.info` calls in
`update-service.ts` for diagnostics. It is **not** passed to `autoUpdater.channel` and not
used to build a feed URL. Do not wire it into feed selection on the assumption that a
constant named "channel" must be one.

### Update channels on GitHub

Neither channel uses electron-updater's GitHub provider. `release-feed.ts` lists releases through the GitHub API and picks the newest published release on the build's channel, and `update-service.ts` points the **generic** provider at that release's download URL:

- **Stable**: the newest published, non-prerelease `switch-console-v<semver>` tag. The generic provider's default channel is `latest`, so it fetches `latest*.yml` from there.
- **Canary**: the newest published `v*-canary.*` tag, with `channel: 'canary'`, so it fetches `canary*.yml` (named by `channel: 'canary'` in `electron-builder.canary.config.ts`).

Why not the GitHub provider: the repo publishes the releases of every Switch component — core (`switch-v*`), the agents controller, and Switch Console — and the provider cannot tell them apart.

- For stable it reads the release GitHub marks Latest. A core release is published with that mark, carries no installers or channel files, and every check then fails with `Cannot find latest-mac.yml in the latest release artifacts ... HttpError: 404`.
- With `allowPrerelease` it finds a prerelease through `releases.atom`, which lists only the ten newest releases of the repo. The agents controller publishes a prerelease for every build on main, several a day, so canaries fall out of the feed within hours and the provider fails with `ERR_UPDATER_NO_PUBLISHED_VERSIONS`.

Do not switch back to it while the repo publishes other components' releases.

Builds up to 0.42.0 still use the GitHub provider for stable, and the README's download links point at `/releases/latest/download/...`, so Switch Console must keep the Latest mark. `switch-console-release.yml` sets it when it publishes a stable release, and `switch-console-keep-latest.yml` hands it back whenever another release is published or edited into it.

- Canary publishes to GitHub as prereleases. `ALLOW_PRERELEASE` in `update-service.ts` is driven by `IS_CANARY` so canary clients accept prerelease versions automatically.
- The `publish-release` workflow job runs after all platform builds complete to flip the draft GitHub release to published. Until that job finishes the release remains a draft and is invisible to electron-updater clients.

## Authenticating the updater

Nothing to authenticate: the release repo is public, so the feed and the release-notes
API are both read anonymously.

If a credential is ever needed here again, hand it to `autoUpdater.setFeedURL(...)`
rather than exporting `GH_TOKEN`. Switch Console's environment is inherited by every
child process it spawns — including `gh` itself, which prefers `GH_TOKEN` over its
keyring — so a token parked there outlives the login it came from and shadows the next
one until the app restarts.

## When an install does not happen

On macOS, Squirrel.Mac replaces the running bundle after the app hands over, and a
failure there can be silent: the app relaunches on the old version. So
`update-service.ts` treats an install as unconfirmed until the next launch:

- `pending-install.ts` records the **target version** and the version that hands
  over. The handover waits for this write. The next launch shows "didn't install"
  only when the app comes back on the version that handed over. Any other version
  means an install happened, by the updater or by hand.
- An updater error while installing, a handover that throws, and the two-minute
  restart guard all end in the same `install-failed` state. None of them goes back
  to "ready to install", because restarting again fails the same way. A failed
  check does not replace this state, and the failed version is not downloaded
  again.
- Before the download, `install-preflight.ts` checks that the bundle is not
  translocated. It does not check ownership or write access: Squirrel.Mac asks for
  an admin password when it cannot write the bundle, and the next launch reports
  an install that still failed.
- After an install fails, the updater no longer installs on quit, so the quit
  from "Download manually" does not start a second, silent install. On macOS,
  Squirrel.Mac can already hold a staged update, so this is not complete there.
- `install-failed` offers "Download manually" (`manual-download.ts`), which opens the
  newest release on the build's channel and quits. The link is read from GitHub,
  never built from a version: both channels look up the newest release tag on the
  channel, as the update check does. A version can name a release that is gone, because the
  workflow prunes old canaries and the dev harness invents versions. A check that
  finds the same version again keeps showing the failure; a newer version is
  offered as usual.

## Current Notes

- macOS and Linux release builds rebuild native modules for the target Electron version,
  on a runner of the architecture they are building for — `npmRebuild` is off, so a
  cross-built package carries the build machine's `.node` files and dies on first use
- changelog and auto-update behavior are separate but related surfaces in the app
