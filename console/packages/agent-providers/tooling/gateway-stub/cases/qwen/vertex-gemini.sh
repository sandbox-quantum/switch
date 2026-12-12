# Qwen Code on Gemini in Vertex AI. Its vertex-ai auth type (picked when GOOGLE_CLOUD_PROJECT and
# GOOGLE_MODEL are set) uses the Google Gen AI SDK, which reads its endpoint from GOOGLE_VERTEX_BASE_URL
# and gets an OAuth token for the credentials in GOOGLE_APPLICATION_CREDENTIALS itself.
#
# - A service account key does not work through a gateway: the bundled google-auth-library ignores the
#   key's token_uri and always exchanges it at oauth2.googleapis.com (and on a box, whose CLIs get
#   HTTPS_PROXY, it fails first with "HttpsProxyAgent is not a constructor").
# - What does: an external_account credential (workload identity federation) whose token_url is the
#   gateway. Qwen posts the subject token (the file's content: the gateway's token) to <gateway>/token
#   and gets back an access token it sends as Bearer. The stub answers /token with a fake one.
# - Vertex express mode also works (GOOGLE_GENAI_USE_VERTEXAI=true, GOOGLE_API_KEY, GOOGLE_MODEL,
#   GOOGLE_VERTEX_BASE_URL, no project): POST /v1beta1/publishers/google/models/{m}:streamGenerateContent
#   ?alt=sse with x-goog-api-key, so the gateway would have to add the project and region to the path.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export GOOGLE_GENAI_USE_VERTEXAI=true GOOGLE_CLOUD_PROJECT=stub-project GOOGLE_CLOUD_LOCATION=europe-west1 \
  GOOGLE_MODEL="${MODEL:-gemini-2.5-pro}" GOOGLE_VERTEX_BASE_URL="$STUB" \
  GOOGLE_APPLICATION_CREDENTIALS="$HOME/gateway-credentials.json"
printf %s stubkey-vertex >"$HOME/gateway-token"
cat >"$GOOGLE_APPLICATION_CREDENTIALS" <<JSON
{
  "type": "external_account",
  "audience": "switch-provider-gateway",
  "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
  "token_url": "$STUB/token",
  "credential_source": { "file": "$HOME/gateway-token" }
}
JSON
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
