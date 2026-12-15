# Pi on Gemini in Vertex AI: Pi's `google-vertex` provider (@google/genai in
# Vertex mode, Gemini models only). Two ways in, both run here:
# - Application Default Credentials (a service-account file, project and
#   location): google-auth-library 10.9.1 ignores the file's token_uri and
#   exchanges the key at oauth2.googleapis.com itself, so the gateway can't
#   front it (recorded as a refused CONNECT). The file here is a throwaway key.
# - GOOGLE_CLOUD_API_KEY (a Vertex API key): the gateway's token goes as
#   x-goog-api-key, to /v1/publishers/google/models/{m}:streamGenerateContent
#   with no project or location in the path, so the gateway would add the
#   login's project and region and swap in its OAuth token.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
node -e '
const { generateKeyPairSync } = require("node:crypto");
const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
process.stdout.write(JSON.stringify({ type: "service_account", project_id: "stub-project",
  private_key_id: "stub", private_key: privateKey.export({ type: "pkcs8", format: "pem" }),
  client_email: "stub@stub-project.iam.gserviceaccount.com", client_id: "1",
  token_uri: process.argv[1] + "/token" }));' "$STUB" >"$HOME/sa.json"
export PI_PROVIDER=google-vertex MODEL="${MODEL:-gemini-3.1-pro-preview}"
export SWITCH_PI_GOOGLE_VERTEX_BASE_URL="$STUB" GOOGLE_APPLICATION_CREDENTIALS="$HOME/sa.json" \
  GOOGLE_CLOUD_PROJECT=stub-project GOOGLE_CLOUD_LOCATION=europe-west1
prompt() { pi_prompt; echo "--- with GOOGLE_CLOUD_API_KEY instead"; env -u GOOGLE_APPLICATION_CREDENTIALS GOOGLE_CLOUD_API_KEY=stubkey-vertex bash -c pi_prompt; }
models() { pi_models; }
