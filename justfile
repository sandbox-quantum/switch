# Switch development commands.
# Install just: brew install just
# Usage: just <recipe>   (run `just` with no args to list all recipes)

set dotenv-load := true

# ── List available recipes ─────────────────────────────────────────────────────
default:
    @just --list

# ── Environment setup ──────────────────────────────────────────────────────────
# Generate a .env from .env.example with freshly generated secrets. The example
# ships every secret field BLANK on purpose so no known default credential (the
# old admin/admin) can reach a running stack; this recipe fills them with random
# values. Refuses to clobber an existing .env so it never rotates live secrets.
init-env:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -e .env ]; then
      echo "✋ .env already exists — refusing to overwrite it." >&2
      echo "   Delete it first if you really want to regenerate every secret." >&2
      exit 1
    fi
    cp .env.example .env
    deploy/local/generate-env-secrets.sh .env local
    echo "✅ Wrote .env with freshly generated secrets."
    echo "   Gateway admin login: $(grep '^GATEWAY_ADMIN_EMAIL=' .env | cut -d= -f2-) / $(grep '^GATEWAY_ADMIN_PASSWORD=' .env | cut -d= -f2-)"
    echo "   The stack binds to 127.0.0.1 only (set SWITCH_BIND_ADDR to expose Switch; Postgres stays on loopback)."

# ── Dev infrastructure ─────────────────────────────────────────────────────────
# Refuses an `.env` written before the two-role split, rather than starting a
# stack that cannot work. Without DB_OWNER_USER the postgres container comes up
# with an empty POSTGRES_USER, and the failure surfaces several steps later as
# something that looks unrelated. `just init-env` fills both for a new `.env`
# and deliberately never touches an existing one, so an `.env` from before this
# change is the ordinary case rather than an exotic one — worth one check here
# instead of a puzzle for whoever hits it.
up:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${DB_OWNER_USER:-}" ] || [ -z "${DB_OWNER_PASSWORD:-}" ]; then
      echo "✋ No DB_OWNER_USER / DB_OWNER_PASSWORD in .env." >&2
      echo "   Switch runs as a restricted database role now, and the schema" >&2
      echo "   owner is configured separately. Add both (see .env.example)," >&2
      echo "   set DB_USER=switch_app, and run 'just reset' so the Postgres" >&2
      echo "   volume is rebuilt with the runtime role created — 'init-db'" >&2
      echo "   only creates it on a fresh volume." >&2
      echo "   docs/old/LOCAL_DEVELOPMENT.md, 'Two database roles, not one'." >&2
      exit 1
    fi
    docker compose -f deploy/local/docker-compose.yml --project-directory . up -d --build

down:
    docker compose -f deploy/local/docker-compose.yml --project-directory . down

reset:
    docker compose -f deploy/local/docker-compose.yml --project-directory . down -v

# Start the decision service auto-route asks (with its model server): Qwen on
# CPU by default, `gpu` for Qwen on an NVIDIA GPU, or `strands` for Strands
# Decider 4B (the production default; an NVIDIA GPU with 24 GB). GPU modes are
# Linux only. Weights download once into a volume.
# docs/old/LOCAL_DEVELOPMENT.md, "Auto-route locally".
decision-up mode="cpu":
    #!/usr/bin/env bash
    set -euo pipefail
    service=decision
    case "{{mode}}" in
      cpu) profile=decision ;;
      gpu) profile=decision-gpu ;;
      strands) profile=decision-strands-gpu service=decision-strands ;;
      *) echo "usage: just decision-up [cpu|gpu|strands]" >&2; exit 2 ;;
    esac
    if [ "$profile" = decision-strands-gpu ]; then
      echo "Strands Decider: the first start downloads about 17 GB, then loads it;"
      echo "this waits until the model server is up (minutes)."
    fi
    docker compose -f deploy/local/docker-compose.yml --project-directory . --profile "$profile" up -d --build --wait "$service"
    port="${DECISION_PORT:-8230}"
    echo "Decision service: http://localhost:$port (curl http://localhost:$port/health)"
    if [ "$profile" = decision ]; then
      echo "⚠ CPU model server: each decision takes several seconds, well over the"
      echo "  one-second target a GPU meets. Fine for trying auto-route out."
    fi
    echo "Point switch-core at it in .env, then restart 'just run':"
    echo "  DECISION_ENDPOINT_URL=http://localhost:$port"
    echo "  DECISION_TIMEOUT_SECONDS=30"
    echo "  FEATURE_FLAGS_ENABLED=follow_the_conversation,decision_routing (plus any you had)"

decision-down:
    docker compose -f deploy/local/docker-compose.yml --project-directory . --profile decision --profile decision-gpu --profile decision-strands-gpu stop decision decision-model decision-model-gpu decision-strands decision-model-strands

# ── Run switch-core locally ────────────────────────────────────────────────────
# The Python project lives in core/; `--project core` selects that environment
# while keeping the repo root as the working directory. Tool configs are passed explicitly since the repo root no longer
# holds pyproject.toml / alembic.ini.
run:
    GATEWAY_COOKIE_SECURE="${GATEWAY_COOKIE_SECURE:-false}" uv run --project core python -m switch_core.main

# ── Run switch-core as a stand-in for Switch Cloud ────────────────────────────
# For testing Switch Console against this checkout instead of whatever a shared
# deployment runs. Needs `just up` first. Invitation e-mails go to the Mailpit
# catcher, and their links point at :8000 so that pasting one into the Console
# matches the stand-in. `just gateway-dev` on :5173 can sign in to it too.
# docs/old/LOCAL_DEVELOPMENT.md, "A local Switch Cloud".
# Run switch-core as Switch Cloud, with invitation e-mail caught at :8025
local-cloud:
    docker compose -f deploy/local/docker-compose.yml --project-directory . --profile mail up -d mailpit
    GATEWAY_SMTP_HOST=127.0.0.1 GATEWAY_SMTP_PORT=1025 GATEWAY_SMTP_TLS=none \
    GATEWAY_SMTP_USERNAME= GATEWAY_SMTP_PASSWORD= \
    GATEWAY_SMTP_FROM="Switch <invites@switch.local>" \
    FRONTEND_BASE_URL=http://localhost:8000 GATEWAY_COOKIE_SECURE=false \
    GATEWAY_EXTRA_ORIGINS='["http://localhost:5173"]' \
    uv run --project core python -m switch_core.main

# Run Switch Console with "Switch Cloud" pointing at `just local-cloud`, in
# its own data directory so other dev builds' databases are left alone
local-cloud-console:
    cd console && SWITCH_CLOUD_URL=http://localhost:8000 SWITCH_CONSOLE_USER_DATA_DIR=switchdash-local-cloud pnpm dev

# Made with `switch-accounts create`, in no workspace: invite it from one (the
# e-mail lands in Mailpit), or give it an address at a domain a workspace is
# open to. The password is asked for twice on a terminal, or read from a
# pipe; it is never taken from the command line.
#   just local-cloud-user ada@switch.local "Ada Lovelace"
#   printf '%s' "$PASSWORD" | just local-cloud-user ada@switch.local "Ada Lovelace"
# Create an account on `just local-cloud` to sign in with
local-cloud-user email name:
    uv run --project core switch-accounts create {{ quote(email) }} --name {{ quote(name) }}

# ── Format code with ruff ──────────────────────────────────────────────────────
# Run from the repo root so ruff's hierarchical config discovery applies the
# right config per file (core/, the sub-projects that carry their own, and
# the root ruff.toml fallback).
format:
    uv run --project core ruff format .
    uv run --project core ruff check --fix .

# ── Check code with ruff (no changes) ─────────────────────────────────────────
check:
    uv run --project core ruff format --check .
    uv run --project core ruff check .

# ── Run mypy type checks ──────────────────────────────────────────────────────
typecheck:
    uv run --project core mypy --config-file core/pyproject.toml core/switch_core/

# ── Regenerate everything declared in artifacts.yaml ──────────────────────────
# artifacts.yaml is the only authored copy of what each artifact is and what it
# speaks. Each artifact needs it compiled in, so the per-language modules are
# generated rather than kept in step by hand.
artifacts:
    uv run --project core python scripts/gen_artifacts.py

# ── Verify the registry, the generated modules and the declared versions ──────
# Fails when artifacts.yaml changed without regenerating, when a generated
# module was hand-edited, or when a file a packaging ecosystem owns (pyproject,
# package.json) disagrees with the registry.
artifacts-check:
    uv run --project core python scripts/gen_artifacts.py --check

# ── Record the official templates' revisions, at release time ─────────────────
# Adds a revision to revisions.json for each official template (switch-buddy,
# the Switch expert) whose files changed since its last one; commit it with the
# version bump. The release workflow refuses a release tag while any changed.
record-template-revisions:
    uv run --project core python -m switch_core.official_templates.revisions record-all

# ── Build the Teams app package an operator uploads ───────────────────────────
# Every route into a tenant wants a .zip — Developer Portal Import app, Upload a
# custom app, the admin centre — and none takes a bare manifest.json. Pass the
# Azure Bot app id and it fills the three places it has to match.
#   just teams-app-package --app-id <guid> --public-host teams.example.com
teams-app-package *args:
    uv run --project core python scripts/build_teams_app_package.py {{ args }}

# ── Run alembic migrations ─────────────────────────────────────────────────────
migrate:
    uv run --project core alembic -c core/alembic.ini upgrade head


# ── Generate a new alembic migration ──────────────────────────────────────────
migration msg:
    uv run --project core alembic -c core/alembic.ini revision --autogenerate -m "{{ msg }}"

# ── Run tests ──────────────────────────────────────────────────────────────────
# Six workers by default, each with a Postgres container of its own: on a
# 10-core machine more workers only wait on the databases sharing the cores
# (13.7k tests took 9 min at 6, 10 at 10 and 14 at 14). `worksteal` lets an
# idle worker take tests queued behind a slow one. SWITCH_TEST_WORKERS sets
# the count, `0` runs in one process.
test_workers := env("SWITCH_TEST_WORKERS", "6")

test *args:
    uv run --project core pytest -c core/pyproject.toml core/tests/ -n {{ test_workers }} --dist worksteal {{ args }}

# ── Test suite consolidation (docs/design/test-suite-consolidation.md) ───────
# `test-baseline` runs both core suites once under coverage with per-test
# contexts and JUnit timings, into build/test-suite/. It takes longer than
# `just test`. `test-inventory` reads that run, if there is one, and writes one
# row per test file. `mutation-parity` checks that a smaller selection of tests
# still kills every mutant the old one killed. None of their output is committed.

# Measure both core suites under coverage, with per-test contexts and timings
test-baseline:
    mkdir -p build/test-suite
    COVERAGE_FILE=build/test-suite/core.coverage uv run --frozen --project core pytest -c core/pyproject.toml core/tests/ -n {{ test_workers }} --dist worksteal --timeout 300 -p no:cacheprovider --junitxml build/test-suite/core.junit.xml --cov core/switch_core --cov deploy/hosted/controller/src --cov-context=test --cov-report=
    cd deploy/hosted/controller && COVERAGE_FILE=../../../build/test-suite/controller.coverage uv run --frozen --extra test pytest -p no:cacheprovider --junitxml ../../../build/test-suite/controller.junit.xml --cov src --cov-context=test --cov-report=

# One row per test file: cost, database use, mocks, unique coverage
test-inventory *args:
    uv run --frozen --project core scripts/test_suite/inventory.py {{ args }}

# Check that a smaller test selection kills every mutant the old one killed
mutation-parity *args:
    uv run --frozen --project core scripts/test_suite/mutation_parity.py {{ args }}

# ── Property catalog ───────────────────────────────────────────────────────────
# `just properties` checks the catalog in properties/catalog against the checkers'
# tags (nothing runs); `just properties table` prints each property by level.
properties command="check":
    uv run --no-project --with 'pyyaml>=6,<7' --with 'pydantic>=2,<3' python properties/gate/gate.py {{ command }}

# `just properties-machine` runs the Hypothesis state machines over the real router
# and event buffer (`nightly` for the long search) and checks the assertions the
# server logged while they ran.
properties-machine profile="ci":
    properties/run-machine.sh {{ profile }}

# `just properties-model` has TLC search every state the Quint models in
# properties/specs can reach in their bounds, and checks each invariant in all of
# them (`--deep` adds the bounds that take minutes); `just properties-mutants`
# checks that each invariant fails on the bug it is there for. Both need quint
# (`npm install --global @informalsystems/quint`) and Java.
properties-model *args:
    python3 properties/specs/run.py verify {{ args }}

properties-mutants:
    python3 properties/specs/run.py mutants

# `just properties-http` fuzzes the gateway from its OpenAPI schema with
# Schemathesis, as people in two workspaces (minutes; needs Docker). The
# failures accepted for now are in properties/http/baseline.json.
properties-http *args:
    uv run --project core --group schemathesis pytest -c core/pyproject.toml \
      core/tests/switch_core/properties/test_http_surface.py -m schemathesis \
      -p no:cacheprovider {{ args }}

# ── End-to-end proof for "follow the conversation" ─────────────────────────────
# Plays every journey as two people in a fresh local Mattermost against
# switch-core from this checkout, then writes a report with the server's log
# line for each message, plus screenshots. Needs Docker and Chrome, and your
# local stack stopped. `--video` also records a captioned demo (needs ffmpeg);
# `--keep` leaves it running to try by hand. Output: build/e2e/follow-the-conversation.
e2e-follow-ups *args:
    core/tests/e2e/follow_the_conversation/run.sh {{ args }}

# ── End-to-end harness, fast lane, on a throwaway stack ────────────────────────
# Fresh Postgres and Mattermost, switch-core from this checkout, then the
# provider-free scenarios in console/tooling-e2e, then teardown. Needs Docker
# and your local stack stopped. `--keep` leaves it running; `--replicas 2` runs
# two switch-core processes behind HAProxy; arguments after `--` go to vitest.
# Output: build/e2e/ephemeral.
e2e-fast *args:
    console/tooling-e2e/scripts/ephemeral-stack.sh {{ args }}

# ── End-to-end harness, provider lane, on a throwaway stack ────────────────────
# As e2e-fast, plus a headless agent controller that runs the agent's sessions
# with a real provider CLI (installed and signed in, or its key in the file
# SWITCH_E2E_PROVIDER_ENV_FILE names). SWITCH_E2E_AGENT_TYPE picks the provider.
# Spends real model calls.
e2e-provider *args:
    SWITCH_E2E_LANE=provider console/tooling-e2e/scripts/ephemeral-stack.sh {{ args }}

# ── End-to-end harness, browser lane, on a throwaway stack ─────────────────────
# As e2e-fast, plus the gateway UI built from gateway/ and served on :4173, then
# the browser scenarios in headless Chromium (installed by Playwright on first
# run). Screenshots of failed pages: build/e2e/ephemeral/screenshots.
e2e-browser *args:
    SWITCH_E2E_LANE=browser console/tooling-e2e/scripts/ephemeral-stack.sh {{ args }}

# ── End-to-end harness, explore lane, on a throwaway stack ─────────────────────
# As e2e-browser, but Bombadil drives the gateway UI at random for
# SWITCH_E2E_EXPLORE_TIME_LIMIT (default 5m), checking the properties in
# console/tooling-e2e/src/explore/spec/gateway.ts in every state. Its trace:
# build/e2e/ephemeral/explore, read with `bombadil browser inspect`.
e2e-explore *args:
    SWITCH_E2E_LANE=explore console/tooling-e2e/scripts/ephemeral-stack.sh {{ args }}

# ── End-to-end harness, agentic lane, on a throwaway stack ─────────────────────
# As e2e-provider, then the scenario files in console/tooling-e2e/agentic: a
# driver model plays the human, a judge model grades the conversation. Needs
# SWITCH_E2E_DRIVER_MODEL, SWITCH_E2E_JUDGE_MODEL (exact model ids) and
# SWITCH_E2E_AGENTIC_BUDGET_USD. Spends real model calls, up to that limit.
e2e-agentic *args:
    SWITCH_E2E_LANE=agentic console/tooling-e2e/scripts/ephemeral-stack.sh {{ args }}

# ── Regenerate the server surface the E2E coverage gate reads ─────────────────
# Every agent operation and gateway route, written to
# console/tooling-e2e/surface/server-surface.json. CI fails when it is stale;
# after regenerating, the gate (pnpm test in console/tooling-e2e) says what a
# new operation or route needs: a scenario, or an exemption with its reason.
# Regenerate the server surface snapshot the E2E coverage gate reads
e2e-surface:
    uv run --project core python scripts/e2e_surface.py

# ── Run integration tests (real Postgres via testcontainers) ───────────────────
# DOCKER_HOST is auto-resolved from the active docker context in conftest, so this
# works under Docker Desktop / OrbStack / colima without extra setup.
test-integration *args:
    uv run --project core pytest -c core/pyproject.toml core/tests/integration -m integration {{ args }}

# ── Run the connection-model benchmark (real Postgres, real socket) ────────────
# Reports connection/process/CPU/RSS/latency figures for the revision it is run
# on. It measures rather than asserts, so it is excluded from `just test`.
bench *args:
    uv run --project core pytest -c core/pyproject.toml core/tests/benchmarks -m benchmark -s {{ args }}

# ── Gateway UI ─────────────────────────────────────────────────────────────────
gateway-install:
    cd gateway && npm install

gateway-dev:
    cd gateway && npm run dev

gateway-build:
    cd gateway && npm run build

gateway-test:
    cd gateway && npm test

# ── Design playground ─────────────────────────────────────────────────────────
# A web client built only on console/packages/switch-client (playground/README.md).

playground-install:
    cd playground && npm install

# Serves the playground on :5174, proxying /gateway to Switch on :8000.
playground-dev:
    cd playground && npm run dev

playground-typecheck:
    cd playground && npm run typecheck

# `just run`, also taking sign-ins and changes from the playground's dev address.
# Install its app once (`just app-register playground/app.json`, after the
# design store's plug-in) so single sign-on lands back in it.
playground-switch:
    GATEWAY_EXTRA_ORIGINS='["http://localhost:5173","http://localhost:5174"]' just run

# ── Design store (the playground's plug-in) ──────────────────────────────────
# Register it first with `just plugin-register design-store/plugin.json`.

# Serves the design store on :8300 with design-store/.env.
design-store-dev:
    cd design-store && uv run --env-file .env uvicorn design_store.app:default_app --factory --port 8300

design-store-test:
    cd design-store && uv run pytest -q

# Create the local accounts the dev role switcher signs in as, one per
# permission level (operator, org admin, workspace admin, member), and save
# their logins where `just gateway-dev` serves them to it. Needs `just up`
# and `just run`; safe to run again.
seed-dev-roles:
    uv run --project core python scripts/seed_dev_roles.py

# Register a plugin with the local Switch on :8000 as the .env's gateway admin,
# from its manifest (see scripts/plugins/register.py), and print PLUGIN_ID,
# PLUGIN_SLUG and PLUGIN_SECRET for the plugin's configuration. Needs `just up`
# and `just run`. Pass --replace after the manifest to register it again.
plugin-register manifest *args:
    python3 scripts/plugins/register.py --switch http://127.0.0.1:8000 --email "$GATEWAY_ADMIN_EMAIL" --password "$GATEWAY_ADMIN_PASSWORD" --manifest {{ manifest }} {{ args }}

# Install an app in the local Switch on :8000 as the .env's gateway admin, from
# its manifest (see scripts/apps/register.py), replacing one installed under
# the same slug. Register the plug-ins it names first. Needs `just up` and
# `just run`.
app-register manifest:
    python3 scripts/apps/register.py --switch http://127.0.0.1:8000 --email "$GATEWAY_ADMIN_EMAIL" --password "$GATEWAY_ADMIN_PASSWORD" --manifest {{ manifest }}

# ── Standalone deployment (all-in-one Docker, no host toolchain) ──────────────
# Repo users build from source: the build override re-adds the `build:` blocks
# so images come from the working tree, not GHCR. All profiles are enabled to
# bring up the full all-in-one stack (core + gateway).
standalone-up:
    docker compose -f deploy/local/standalone-docker-compose.yml -f deploy/local/standalone-docker-compose.build.yml --profile gateway --project-directory . up -d --build

standalone-down:
    docker compose -f deploy/local/standalone-docker-compose.yml --profile gateway --project-directory . down

standalone-reset:
    #!/usr/bin/env bash
    set -euo pipefail
    read -r -p "⚠️  This deletes ALL standalone data volumes (rooms, messages, agents, users). Continue? [y/N] " ans
    [[ "$ans" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 1; }
    docker compose -f deploy/local/standalone-docker-compose.yml --profile gateway --project-directory . down -v

# ── Documentation ──────────────────────────────────────────────────────────────
# The docs are published at https://docs.switchagents.ai; read them there.
# Download the whole site as one Markdown file (docs/llms-full.txt, gitignored) for offline use
docs:
    curl -fsSL https://docs.switchagents.ai/llms-full.txt -o docs/llms-full.txt.tmp || { rm -f docs/llms-full.txt.tmp; exit 1; }
    mv docs/llms-full.txt.tmp docs/llms-full.txt
    @echo "Wrote docs/llms-full.txt"
