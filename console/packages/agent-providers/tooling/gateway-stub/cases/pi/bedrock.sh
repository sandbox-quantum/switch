# Pi on a Bedrock API key: Pi's `amazon-bedrock` provider (Converse stream,
# AWS SDK) sends AWS_BEARER_TOKEN_BEDROCK as a bearer token, and takes a
# baseUrl that is not a standard bedrock-runtime host as the client endpoint.
# The AWS SDK's Bedrock runtime client speaks HTTP/2 by default, which an
# HTTP/1.1 server (the stub, the gateway) answers with "Protocol error":
# AWS_BEDROCK_FORCE_HTTP1=1 makes Pi use HTTP/1.1.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=amazon-bedrock MODEL="${MODEL:-eu.anthropic.claude-sonnet-5}"
export SWITCH_PI_AMAZON_BEDROCK_BASE_URL="$STUB" AWS_BEARER_TOKEN_BEDROCK=stubkey-bedrock AWS_REGION=eu-central-1 \
  AWS_BEDROCK_FORCE_HTTP1=1
prompt() { pi_prompt; }
models() { pi_models; }
