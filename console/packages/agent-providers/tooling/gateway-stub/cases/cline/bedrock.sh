# Cline on a Bedrock API key, over ACP: provider `bedrock`, api-key auth (the key as a bearer token), the gateway as `aws.endpoint`.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=bedrock
export CLINE_API_KEY=stubkey-bedrock
export CLINE_MODEL="${MODEL:-eu.anthropic.claude-sonnet-5}"
cline_settings bedrock "{\"model\":\"$CLINE_MODEL\",\"aws\":{\"authentication\":\"api-key\",\"region\":\"eu-central-1\",\"endpoint\":\"$STUB\"}}"
prompt() { cline_acp_prompt; }
