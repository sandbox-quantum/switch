# Goose on a Bedrock API key: its native `aws_bedrock` provider (the AWS Rust SDK), which
# takes the key as AWS_BEARER_TOKEN_BEDROCK and the runtime endpoint from the SDK's own
# AWS_ENDPOINT_URL_BEDROCK_RUNTIME. No IAM credentials anywhere.
# stub-models: eu.anthropic.claude-sonnet-5
export GOOSE_PROVIDER=aws_bedrock
export GOOSE_MODEL="${MODEL:-eu.anthropic.claude-sonnet-5}"
export AWS_REGION=eu-central-1
export AWS_BEARER_TOKEN_BEDROCK=stubkey-bedrock
export AWS_ENDPOINT_URL_BEDROCK_RUNTIME="$STUB"
export AWS_EC2_METADATA_DISABLED=true
export BEDROCK_MAX_RETRIES=0
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
