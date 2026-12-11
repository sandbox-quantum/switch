# Goose on Vertex AI (Claude): its native `gcp_vertex_ai` provider, with a throwaway service
# account whose token_uri is the stub. Goose has no Vertex host setting: it calls
# https://<GCP_LOCATION>-aiplatform.googleapis.com (or the global host) itself, so the
# proxy variables run-case.sh sets show the host it insists on as a refused CONNECT.
export GOOSE_PROVIDER=gcp_vertex_ai
export GOOSE_MODEL="${MODEL:-claude-sonnet-5}"
export GCP_PROJECT_ID=stub-project
export GCP_LOCATION=europe-west1
node /opt/gateway-stub/cases/goose/fake-sa.mjs "$HOME/sa.json" "$STUB"
export GOOGLE_APPLICATION_CREDENTIALS="$HOME/sa.json"
export GCP_MAX_RETRIES=0
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
