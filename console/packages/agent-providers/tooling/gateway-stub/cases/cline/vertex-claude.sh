# Cline on Claude through Vertex AI, over ACP: provider `vertex`, `gcp.projectId`/`gcp.region`, the gateway as
# `baseUrl` (the Vertex Anthropic publisher's models root, as @ai-sdk/google-vertex/anthropic takes it). For a
# Claude model Cline always gets a Google access token itself (google-auth-library, GOOGLE_APPLICATION_CREDENTIALS)
# and sends it as Bearer; a service account's `token_uri` is ignored, but an `external_account` credential's
# `token_url` is not, so the token exchange goes to the stub too. CLINE_API_KEY only passes the ACP gate.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
fake_external_account
export CLINE_PROVIDER=vertex
export CLINE_API_KEY=stubkey-vertex
export CLINE_MODEL="${MODEL:-claude-sonnet-5@default}"
cline_settings vertex "{\"model\":\"$CLINE_MODEL\",\"gcp\":{\"projectId\":\"stub-project\",\"region\":\"europe-west1\"},\"baseUrl\":\"$STUB/v1/projects/stub-project/locations/europe-west1/publishers/anthropic/models\"}"
prompt() { cline_acp_prompt; }
