# Pi has no Claude-on-Vertex: its `google-vertex` provider is Gemini only
# (@google/genai, generateContent), and its catalog lists no Claude model. A
# Claude id is sent as a Gemini call to publishers/google, which Vertex refuses.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=google-vertex MODEL="${MODEL:-claude-sonnet-5}"
export SWITCH_PI_GOOGLE_VERTEX_BASE_URL="$STUB" GOOGLE_CLOUD_API_KEY=stubkey-vertex \
  GOOGLE_CLOUD_PROJECT=stub-project GOOGLE_CLOUD_LOCATION=europe-west1
prompt() { pi_prompt; }
models() { pi_models; }
