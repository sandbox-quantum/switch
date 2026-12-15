# Shared by the Qwen Code cases: a headless turn, and the models an ACP session offers.
# Qwen Code has no model-listing command; `models` opens an ACP session (as Switch does) and prints
# the session's model list, which shows whether Qwen asks the provider for its models.
qwen_prompt() { qwen -p "$PROMPT" --approval-mode yolo --output-format text; }
qwen_acp_models() {
  node -e '
    const { spawn } = require("node:child_process");
    const child = spawn("qwen", ["--acp"], { stdio: ["pipe", "pipe", "inherit"] });
    let buffer = ""; let id = 0; const waiting = new Map();
    child.stdout.on("data", (chunk) => {
      buffer += chunk;
      for (let i; (i = buffer.indexOf("\n")) >= 0; ) {
        const line = buffer.slice(0, i); buffer = buffer.slice(i + 1);
        try { const m = JSON.parse(line); if (m.id !== undefined && waiting.has(m.id)) waiting.get(m.id)(m); } catch {}
      }
    });
    const call = (method, params) => new Promise((resolve) => { const n = ++id; waiting.set(n, resolve);
      child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id: n, method, params }) + "\n"); });
    (async () => {
      await call("initialize", { protocolVersion: 1, clientCapabilities: {} });
      const session = await call("session/new", { cwd: process.cwd(), mcpServers: [] });
      const models = session.result?.models;
      console.log(JSON.stringify(session.error ?? { current: models?.currentModelId, available: models?.availableModels?.map((m) => m.modelId) }));
      child.kill();
    })();
  '
}
export -f qwen_prompt qwen_acp_models
