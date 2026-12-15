# Cline on Gemini through Vertex AI, over ACP: provider `vertex` in Vertex's API-key ("express") mode, which
# Cline uses when its settings name no `gcp.projectId`: the key (CLINE_API_KEY) goes as `x-goog-api-key` and no
# Google token exchange happens. The gateway is the `baseUrl` (the Google publisher root, project and region in
# its path, as @ai-sdk/google-vertex takes it). With a projectId instead, Cline exchanges
# GOOGLE_APPLICATION_CREDENTIALS for a token as in vertex-claude.sh (VERTEX_GEMINI_PROJECT=1 tries that).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=vertex
export CLINE_API_KEY=stubkey-vertex
export CLINE_MODEL="${MODEL:-gemini-2.5-pro}"
if [ -n "${VERTEX_GEMINI_PROJECT:-}" ]; then
  fake_external_account
  gcp='{"projectId":"stub-project","region":"europe-west1"}'
else
  gcp='{"region":"europe-west1"}'
fi
cline_settings vertex "{\"model\":\"$CLINE_MODEL\",\"gcp\":$gcp,\"baseUrl\":\"$STUB/v1/projects/stub-project/locations/europe-west1/publishers/google\"}"
prompt() { cline_acp_prompt; }
