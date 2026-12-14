// Goose's model listing as Switch sees it: `goose acp`, then initialize and
// session/new, whose model option lists the models Goose offers (it fetches
// them from the provider for that). Prints the model ids and exits.
import { spawn } from 'node:child_process';

const child = spawn('goose', ['acp'], { stdio: ['pipe', 'pipe', 'inherit'] });
let buffer = '';
let id = 0;
const pending = new Map();
child.stdout.on('data', (chunk) => {
  buffer += chunk;
  let newline;
  while ((newline = buffer.indexOf('\n')) >= 0) {
    const line = buffer.slice(0, newline);
    buffer = buffer.slice(newline + 1);
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      continue;
    }
    if (message.id !== undefined && pending.has(message.id)) {
      pending.get(message.id)(message);
      pending.delete(message.id);
    }
  }
});
const call = (method, params) =>
  new Promise((resolve) => {
    id += 1;
    pending.set(id, resolve);
    child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`);
  });

await call('initialize', { protocolVersion: 1, clientCapabilities: {} });
// Goose fetches the provider's list in the background and offers its built-in
// list meanwhile, so the second session shows what the provider listed.
await call('session/new', { cwd: process.cwd(), mcpServers: [] });
await new Promise((resolve) => setTimeout(resolve, 8000));
const session = await call('session/new', { cwd: process.cwd(), mcpServers: [] });
const result = session.result ?? {};
const option = (result.configOptions ?? []).find(
  (each) => each.id === 'model' || each.category === 'model'
);
const values = (option?.options ?? [])
  .flatMap((each) => each.options ?? [each])
  .map((each) => each.value ?? each.id);
console.log(
  session.error
    ? `session/new error: ${JSON.stringify(session.error)}`
    : `models: ${values.join(', ') || '(none)'} (current ${option?.currentValue ?? '?'})`
);
child.kill();
process.exit(0);
