/**
 * Each provider's sign-in check, read against what its CLI really printed.
 *
 * The files under `testing/fixtures/sign-in/<provider>/<version>/` were
 * captured from that version of the CLI on macOS (arm64), run with an empty
 * home and environment, and never signed in. A login came only from a key in
 * the environment; "signed in" and "bad key" runs went to a local endpoint
 * that answers every request with "OK" and refuses any key containing "bad".
 * Placeholder keys only; paths are rewritten to `/home/user`, `/work` and
 * `/opt/node/lib`; the network probes of droid's connectivity check and the
 * events of Copilot's that carry its own prompt and tool list were cut. The
 * versions are the ones these checks were last written against:
 *
 * | Provider | Version | Captured with |
 * |---|---|---|
 * | Pi | 1.8.0 | `pi --list-models` (PI_OFFLINE=1), `pi auth check --provider <p> --json --no-refresh` |
 * | Copilot CLI | 1.0.124 | `copilot -p … --output-format json …` (as `verifyCopilotSignIn`); `config.json` after `copilot login --device-code` with `storeTokenPlaintext` |
 * | Kiro CLI | 3.10.0 | `kiro-cli whoami [--format json]`; `kiro-cli chat --list-models --format json` with a key |
 * | Factory Droid | 1.30.0 | `droid doctor --checks auth --json`, and `--checks connectivity,auth` |
 * | Goose | 1.62.0 | `goose info -v`; `goose run --no-session --no-profile --max-turns 1 --output-format json -t …` |
 * | Qwen Code | 0.29.7 | ACP `initialize` then `session/new` |
 * | Cline CLI | 3.0.76 | `~/.cline/data/settings/providers.json`; ACP `session/new` and `session/prompt` (each capture's `session/new` answer cut to a few models) |
 * | Junie | 26.12.1 (4289.3), and 26.9.7 (3110.7) | ACP `session/new` and its notifications; `junie --output-format json --task …` |
 * | Mistral Vibe | 3.2.2 | ACP `_auth/status`; `vibe -p … --max-turns 1 --output json` (as `verifyVibeSignIn`; the answered prompt went to Devstral 2 on a Bedrock endpoint named in Vibe's config, the refused key to Mistral's API) |
 * | DeepSeek Harness | 0.2.2-rc.5 and 0.2.1-rc.5 | `dsh --profile headless [--patch …] --json …` |
 *
 * A capture from a version a check does not know must never read as signed
 * in: the last block feeds every reader every other CLI's output.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import type { AcpConnection } from './acp/hooks';
import type { AcpSessionResult } from './acp/protocol';
import {
  clineAcpSignIn,
  clineTestReadiness,
  parseClineSignIn,
  type ClineTestExchange,
} from './cline/cline-adapter';
import { parseCopilotConfig, parseCopilotTestReply } from './copilot/sign-in';
import { parseDshTestReply } from './deepseek-harness/deepseek-harness-acp';
import { parseDroidDoctor } from './droid/droid-adapter';
import { gooseKeyReadiness, parseGooseInfo, parseGooseRunReply } from './goose/sign-in';
import {
  junieByokModel,
  junieReadiness,
  junieSessionReport,
  parseJunieTaskReply,
} from './junie/junie-adapter';
import { kiroKeyTestReadiness, parseKiroWhoami } from './kiro/kiro-acp';
import { parseVibeAuthStatus, parseVibeTestReply } from './mistral-vibe/mistral-vibe-acp';
import { parsePiAuthCheck, parsePiModelList, piAuthReadiness } from './pi/sign-in';
import { parseQwenSessionNew, QWEN_OAUTH_ENDED, QWEN_SIGN_IN } from './qwen/qwen-acp';
import type { ProviderReadiness } from './readiness';
import { JsonRpcError } from './transport/stdio-json-rpc';

const FIXTURES = join(import.meta.dirname, 'testing', 'fixtures', 'sign-in');
const fixture = (path: string) => readFileSync(join(FIXTURES, path), 'utf8');
/** The JSON-RPC message with `id` in a captured ACP exchange. */
function message(
  path: string,
  id: number
): { result?: unknown; error?: { code: number; message: string } } {
  const line = fixture(path)
    .split('\n')
    .filter(Boolean)
    .map((text) => JSON.parse(text) as { id?: number })
    .find((parsed) => parsed.id === id);
  if (!line) throw new Error(`${path} has no message ${id}`);
  return line as { result?: unknown; error?: { code: number; message: string } };
}

describe('Pi 1.8.0', () => {
  it('lists the providers it has a credential for, offline', () => {
    expect(parsePiModelList(fixture('pi/1.8.0/list-models-anthropic.stdout')).status).toBe(
      'authenticated'
    );
    expect(
      parsePiModelList(
        fixture('pi/1.8.0/list-models-none.stdout'),
        fixture('pi/1.8.0/list-models-none.stderr')
      ).status
    ).toBe('unauthenticated');
  });

  it('reads each answer of pi auth check: ready with a key or an account, not ready, invalid', () => {
    const answer = (name: string) =>
      parsePiAuthCheck(fixture(`pi/1.8.0/auth-check-${name}.stdout`));
    expect(answer('ready-api-key')).toEqual({
      status: 'ready',
      provider: 'anthropic',
      authType: 'api_key',
    });
    expect(
      piAuthReadiness([
        { provider: 'anthropic', check: answer('ready-api-key') },
        { provider: 'openai-codex', check: answer('ready-oauth') },
      ])
    ).toMatchObject({
      status: 'authenticated',
      message: 'Signed in to anthropic with an API key, openai-codex with an account.',
    });
    expect(piAuthReadiness([{ provider: 'anthropic', check: answer('not-ready') }])).toMatchObject({
      status: 'unauthenticated',
    });
    const invalid = piAuthReadiness([{ provider: 'anthropic', check: answer('invalid') }]);
    expect(invalid.status).toBe('unauthenticated');
    expect(invalid.message).toContain('invalid_state');
  });
});

describe('Copilot CLI 1.0.124', () => {
  const reply = (name: string, stderr = true, givenToken = false) =>
    parseCopilotTestReply(
      fixture(`copilot/1.0.124/prompt-${name}.stdout`),
      stderr ? fixture(`copilot/1.0.124/prompt-${name}.stderr`) : '',
      givenToken
    );

  it('reads a test prompt answered', () => {
    expect(reply('byok-ok', false)).toMatchObject({ status: 'authenticated' });
  });

  it('reads a test prompt refused: signed out, a token GitHub rejects, a provider key refused', () => {
    expect(reply('signed-out')).toMatchObject({ status: 'unauthenticated' });
    const token = reply('bad-token');
    expect(token.status).toBe('unauthenticated');
    expect(token.message).toContain('401');
    const key = reply('byok-bad-key');
    expect(key.status).toBe('unauthenticated');
    expect(key.message).toContain('Authentication failed with provider');
  });

  it('says a token given through Switch was not accepted, and what a valid one is, with no terminal advice', () => {
    // A token not shaped like a GitHub one is ignored, so it reads as no sign-in at all.
    for (const name of ['signed-out', 'bad-token']) {
      const refused = reply(name, true, true);
      expect(refused).toMatchObject({
        status: 'unauthenticated',
        message:
          "GitHub Copilot didn't accept the token it was given. Give it a fine-grained GitHub personal access token with the Copilot Requests permission.",
      });
      expect(refused.message).not.toMatch(/copilot login|COPILOT_|GH_TOKEN/);
    }
    // A machine's own login still gets the terminal's advice.
    expect(reply('signed-out').message).toContain('Run copilot login on this device');
  });

  it('says a classic token given through Switch is not taken', () => {
    const stderr =
      'Error: Classic Personal Access Tokens (ghp_) are not supported by Copilot.\n\nThe COPILOT_GITHUB_TOKEN environment variable contains a classic PAT.\n';
    expect(parseCopilotTestReply('', stderr, true)).toMatchObject({
      status: 'unauthenticated',
      message:
        "GitHub Copilot doesn't take a classic personal access token (ghp_…). Give it a fine-grained GitHub personal access token with the Copilot Requests permission.",
    });
  });

  it('reads the config.json a first launch writes as signed out', () => {
    const config =
      '// User settings belong in settings.json.\n// This file is managed automatically.\n{\n  "firstLaunchAt": "2026-03-11T00:00:00.000Z"\n}\n';
    expect(parseCopilotConfig(config, 'config.json').status).toBe('unauthenticated');
  });

  it('reads a login saved in plain text (storeTokenPlaintext) as signed in, and without its token as unconfirmed', () => {
    const config = fixture('copilot/1.0.124/config-plaintext.json');
    expect(parseCopilotConfig(config, 'config.json')).toMatchObject({
      status: 'authenticated',
      message: 'Signed in to https://github.com as octocat.',
    });
    const withoutToken = config.replace(/"authTokens": \{[\s\S]*?\r?\n {2}\},\r?\n/, '');
    expect(withoutToken).not.toContain('token-placeholder');
    expect(parseCopilotConfig(withoutToken, 'config.json').status).toBe('unconfirmed');
  });
});

describe('Kiro CLI 3.10.0', () => {
  it('reads whoami signed out and with an API key', () => {
    expect(parseKiroWhoami(fixture('kiro/3.10.0/whoami-signed-out.stdout'))?.status).toBe(
      'unauthenticated'
    );
    expect(parseKiroWhoami(fixture('kiro/3.10.0/whoami-api-key.stdout'))).toMatchObject({
      status: 'authenticated',
      message: 'Signs in with the Kiro API key it was given; Recheck tries it with Kiro.',
    });
    expect(parseKiroWhoami(fixture('kiro/3.10.0/whoami-text-signed-out.stdout'))?.status).toBe(
      'unauthenticated'
    );
    expect(parseKiroWhoami(fixture('kiro/3.10.0/whoami-text-api-key.stdout'))?.status).toBe(
      'authenticated'
    );
  });

  it('reads a key Kiro turns down, and one it could not send, from listing the models', () => {
    expect(
      kiroKeyTestReadiness({
        ok: false,
        stdout: '',
        stderr: fixture('kiro/3.10.0/list-models-bad-key.stderr'),
      })
    ).toMatchObject({ status: 'unauthenticated' });
    expect(
      kiroKeyTestReadiness({
        ok: false,
        stdout: '',
        stderr: fixture('kiro/3.10.0/list-models-offline.stderr'),
      })
    ).toMatchObject({ status: 'unknown' });
  });
});

describe('Factory Droid 1.30.0', () => {
  it('reads doctor’s auth check signed out', () => {
    expect(parseDroidDoctor(fixture('droid/1.30.0/doctor-auth-signed-out.stdout'))).toEqual({
      kind: 'signed-out',
    });
    expect(
      parseDroidDoctor(fixture('droid/1.30.0/doctor-connectivity-auth-signed-out.stdout'))
    ).toEqual({ kind: 'signed-out' });
  });

  it('tries a FACTORY_API_KEY only with its connectivity checks, and reads a rejected one', () => {
    expect(parseDroidDoctor(fixture('droid/1.30.0/doctor-auth-api-key.stdout'))).toEqual({
      kind: 'key-untried',
    });
    expect(
      parseDroidDoctor(fixture('droid/1.30.0/doctor-connectivity-auth-bad-key.stdout'))
    ).toEqual({
      kind: 'rejected',
      detail: 'FACTORY_API_KEY is set but the Factory API rejected it',
    });
  });
});

describe('Goose 1.62.0', () => {
  it('reads info -v with nothing configured as signed out', () => {
    expect(parseGooseInfo(fixture('goose/1.62.0/info-unconfigured.stdout'))).toMatchObject({
      status: 'unauthenticated',
    });
  });

  it('reads the provider, the model and where its config is, then looks for the key', () => {
    const info = parseGooseInfo(fixture('goose/1.62.0/info-openai-keyring-off.stdout'));
    if ('status' in info) throw new Error(info.message);
    expect(info).toMatchObject({
      provider: 'openai',
      model: 'gpt-4o',
      configDir: '/home/user/.config/goose',
    });
    expect(gooseKeyReadiness(info, {}, null)).toMatchObject({ status: 'unauthenticated' });
    expect(gooseKeyReadiness(info, { OPENAI_API_KEY: 'placeholder' }, null)).toMatchObject({
      status: 'authenticated',
    });
    expect(gooseKeyReadiness(info, {}, 'OPENAI_API_KEY: placeholder\n')).toMatchObject({
      status: 'authenticated',
      message: "Uses openai (gpt-4o), with the OPENAI_API_KEY in Goose's secrets.yaml.",
    });
  });

  it('reads a test prompt answered, refused, and one that could not reach the provider', () => {
    expect(parseGooseRunReply(fixture('goose/1.62.0/run-ok.stdout'), '')).toMatchObject({
      status: 'authenticated',
    });
    const refused = parseGooseRunReply(
      fixture('goose/1.62.0/run-bad-key.stdout'),
      fixture('goose/1.62.0/run-bad-key.stderr')
    );
    expect(refused.status).toBe('unauthenticated');
    expect(refused.message).toContain('401 Unauthorized');
    expect(parseGooseRunReply(fixture('goose/1.62.0/run-unreachable.stdout'), '')).toMatchObject({
      status: 'unknown',
    });
    // Amazon Bedrock with no AWS credentials: Goose stops before the turn.
    const noCredentials = parseGooseRunReply(
      fixture('goose/1.62.0/run-bedrock-no-credentials.stdout'),
      ''
    );
    expect(noCredentials.status).toBe('unauthenticated');
    expect(noCredentials.message).toContain('Failed to load AWS credentials');
  });
});

describe('Qwen Code 0.29.7', () => {
  it('reads an empty session refused for want of a sign-in or with Qwen OAuth, and one made with a key', () => {
    const refused = message('qwen/0.29.7/session-new-signed-out.jsonl', 2).error!;
    expect(parseQwenSessionNew(new JsonRpcError(refused.code, refused.message))).toMatchObject({
      status: 'unauthenticated',
      message: QWEN_SIGN_IN,
    });
    const oauth = message('qwen/0.29.7/session-new-qwen-oauth.jsonl', 2).error!;
    expect(parseQwenSessionNew(new JsonRpcError(oauth.code, oauth.message))).toMatchObject({
      status: 'unauthenticated',
      message: QWEN_OAUTH_ENDED,
    });
    expect(
      parseQwenSessionNew(message('qwen/0.29.7/session-new-openai-key.jsonl', 2).result as never)
    ).toMatchObject({ status: 'authenticated', message: 'Signed in to Qwen Code (test-model).' });
  });
});

/**
 * A capture of Cline's ACP answers (`session/new`, then `session/prompt`) as
 * `verifyClineSignIn` collects them; text that is no such capture gives an
 * empty exchange.
 */
function clineExchange(text: string): ClineTestExchange {
  const exchange: ClineTestExchange = {};
  for (const line of text.split('\n')) {
    let message: {
      result?: AcpSessionResult & { stopReason?: unknown };
      error?: { code: number; message: string; data?: unknown };
    };
    try {
      message = JSON.parse(line) as typeof message;
    } catch {
      continue;
    }
    if (message?.error)
      exchange.error = new JsonRpcError(
        message.error.code,
        message.error.message,
        message.error.data
      );
    else if (typeof message?.result !== 'object' || message.result === null) continue;
    else if (typeof message.result.sessionId === 'string') exchange.session = message.result;
    else if (message.result.configOptions) exchange.selected = message.result;
    else if ('stopReason' in message.result) exchange.prompt = message.result;
  }
  return exchange;
}

describe('Cline CLI 3.0.76', () => {
  it('reads providers.json with no sign-in, and a key for a provider ACP does not use', () => {
    for (const name of ['providers-signed-out', 'providers-openai-compatible']) {
      const text = fixture(`cline/3.0.76/${name}.txt`);
      expect(clineAcpSignIn(text)).toBeNull();
      expect(parseClineSignIn(text, name).status).toBe('unauthenticated');
    }
  });

  it('reads a test prompt answered, and refused for a Cline key or a model key', () => {
    expect(
      clineTestReadiness(clineExchange(fixture('cline/3.0.76/acp-bedrock-key-ok.jsonl')))
    ).toMatchObject({
      status: 'authenticated',
      message: 'Signed in, and answered a test prompt.',
    });
    const cline = clineTestReadiness(
      clineExchange(fixture('cline/3.0.76/acp-cline-key-rejected.jsonl'))
    );
    expect(cline.status).toBe('unauthenticated');
    expect(cline.message).toContain('Unauthorized');
    expect(cline.message).not.toContain('Request ID');
    // Bedrock's refusal comes as "Authentication required", Anthropic's as an internal error.
    expect(
      clineTestReadiness(clineExchange(fixture('cline/3.0.76/acp-bedrock-key-rejected.jsonl')))
    ).toMatchObject({
      status: 'unauthenticated',
      message: 'Cline could not answer a test prompt: Authentication required: Forbidden',
    });
    expect(
      clineTestReadiness(clineExchange(fixture('cline/3.0.76/acp-anthropic-key-rejected.jsonl')))
    ).toMatchObject({
      status: 'unauthenticated',
      message: 'Cline could not answer a test prompt: Internal error: invalid x-api-key',
    });
    expect(
      clineTestReadiness(clineExchange(fixture('cline/3.0.76/acp-signed-out.jsonl')))
    ).toMatchObject({ status: 'unauthenticated' });
  });

  it('says when Cline would run on another model than the one the login names', () => {
    const exchange = clineExchange(fixture('cline/3.0.76/acp-bedrock-unknown-model.jsonl'));
    expect(clineTestReadiness(exchange, 'eu.anthropic.claude-made-up-9', 'bedrock')).toMatchObject({
      status: 'unconfigured',
      loginHelps: false,
      message:
        "Cline doesn't run eu.anthropic.claude-made-up-9 for bedrock: it would use minimax.minimax-m2.5 instead, so this login isn't used. Give it a model Cline lists for bedrock.",
    });
    // A model it does not list, selected over ACP, it runs as given (gemini-2.5-flash, 16 Dec).
    expect(
      clineTestReadiness(
        clineExchange(fixture('cline/3.0.76/acp-gemini-unlisted-model-selected.jsonl')),
        'gemini-2.5-flash',
        'gemini'
      )
    ).toMatchObject({ status: 'authenticated' });
    // The model Cline lists is the one it runs on.
    expect(
      clineTestReadiness(
        clineExchange(fixture('cline/3.0.76/acp-bedrock-key-ok.jsonl')),
        'eu.anthropic.claude-sonnet-5',
        'bedrock'
      ).status
    ).toBe('authenticated');
  });
});

describe('Junie', () => {
  /** A connection that answers `session/new` and then replays a captured session's notifications. */
  function replay(path: string): AcpConnection {
    const lines = fixture(path)
      .split('\n')
      .filter(Boolean)
      .map((text) => JSON.parse(text) as { id?: number; method?: string; params?: unknown });
    const handlers = new Map<string, ((params: unknown) => void)[]>();
    return {
      onNotification: (method: string, handler: (params: unknown) => void) => {
        handlers.set(method, [...(handlers.get(method) ?? []), handler]);
      },
      request: (async () => {
        for (const { method, params } of lines.filter((line) => line.method))
          setImmediate(() => handlers.get(method!)?.forEach((handler) => handler(params)));
        return lines.find((line) => line.id === 2)?.['result' as never];
      }) as never,
    };
  }

  it('26.12.1: reads an empty session’s report of no sign-in as signed out', async () => {
    const report = await junieSessionReport(
      replay('junie/26.12.1/acp-signed-out.jsonl'),
      '/work',
      200,
      50
    );
    expect(report.status?.kind).toBe('none');
    expect(junieReadiness(report).status).toBe('unauthenticated');
  });

  it('26.9.7, which reports no sign-in at all: does not know, and does not say signed in', async () => {
    const report = await junieSessionReport(
      replay('junie/26.9.7/acp-signed-out.jsonl'),
      '/work',
      200,
      50
    );
    expect(report.status).toBeNull();
    expect(junieReadiness(report).status).toBe('unknown');
  });

  it('26.12.1: reads a task refused for no sign-in, a key it cannot read and a key Anthropic refuses', () => {
    for (const name of ['task-no-sign-in', 'task-malformed-key', 'task-bad-anthropic-key'])
      expect(
        parseJunieTaskReply(fixture(`junie/26.12.1/${name}.stdout`), '', 'junie')
      ).toMatchObject({
        status: 'unauthenticated',
      });
    const provider = parseJunieTaskReply(
      fixture('junie/26.12.1/task-bad-anthropic-key.stdout'),
      '',
      'model-provider'
    ).message;
    expect(provider).toContain('Anthropic: invalid x-api-key');
    expect(provider).toMatch(/^Junie's model provider didn't accept the key it was given/);
    const junie = parseJunieTaskReply(
      fixture('junie/26.12.1/task-malformed-key.stdout'),
      '',
      'junie'
    );
    expect(junie.message).toMatch(/^Junie didn't accept the API key it was given/);
    expect(junie.message).toContain('Give it a valid Junie API key.');
    expect(junie.message).not.toMatch(/run junie|JUNIE_/);
  });

  it('26.12.1: reads a task answered as signed in', () => {
    expect(parseJunieTaskReply(fixture('junie/26.12.1/task-ok.stdout'), '', 'junie')).toMatchObject(
      {
        status: 'authenticated',
      }
    );
  });

  it('26.12.1: reads the model a session on an Anthropic key of its own runs on', () => {
    const session = message('junie/26.12.1/acp-anthropic-key.jsonl', 2).result as {
      configOptions: Parameters<typeof junieByokModel>[0];
    };
    expect(junieByokModel(session.configOptions)).toBe('claude-sonnet-5');
    const signedOut = message('junie/26.12.1/acp-signed-out.jsonl', 2).result as {
      configOptions: Parameters<typeof junieByokModel>[0];
    };
    expect(junieByokModel(signedOut.configOptions)).toBeUndefined();
  });
});

describe('Mistral Vibe 3.2.2', () => {
  it('reads _auth/status signed out and with a key in the environment', () => {
    expect(
      parseVibeAuthStatus(message('mistral-vibe/3.2.2/auth-status-signed-out.stdout', 2).result)
    ).toMatchObject({ status: 'unauthenticated' });
    expect(
      parseVibeAuthStatus(message('mistral-vibe/3.2.2/auth-status-api-key.stdout', 2).result)
    ).toMatchObject({
      status: 'authenticated',
      message: 'Signs in with the MISTRAL_API_KEY it was given.',
    });
    expect(
      parseVibeAuthStatus(message('mistral-vibe/3.2.2/auth-status-other-provider.stdout', 2).result)
    ).toMatchObject({
      status: 'authenticated',
      message: "Runs on a model provider from Vibe's config, with its key.",
    });
  });

  it('reads a test prompt answered and one refused for its key', () => {
    expect(
      parseVibeTestReply(true, fixture('mistral-vibe/3.2.2/prompt-ok.stdout'), '', true)
    ).toMatchObject({ status: 'authenticated' });
    const refused = parseVibeTestReply(
      false,
      '',
      fixture('mistral-vibe/3.2.2/prompt-bad-key.stderr'),
      false
    );
    expect(refused.status).toBe('unauthenticated');
    expect(refused.message).toContain('Invalid API key (from env var MISTRAL_API_KEY)');
    // A key given through Switch: not accepted, with no terminal advice or variable names.
    const given = parseVibeTestReply(
      false,
      '',
      fixture('mistral-vibe/3.2.2/prompt-bad-key.stderr'),
      true
    );
    expect(given).toMatchObject({
      status: 'unauthenticated',
      message: "Mistral didn't accept the API key it was given. Give it a valid Mistral API key.",
    });
  });
});

describe('DeepSeek Harness', () => {
  for (const version of ['0.2.2-rc.5', '0.2.1-rc.5'])
    it(`${version}: reads a test prompt answered and one refused for its key`, () => {
      const dir = `deepseek-harness/${version}`;
      expect(parseDshTestReply(fixture(`${dir}/headless-ok.stdout`), '')).toMatchObject({
        status: 'authenticated',
      });
      const refused = parseDshTestReply(
        fixture(`${dir}/headless-bad-key.stdout`),
        fixture(`${dir}/headless-bad-key.stderr`)
      );
      expect(refused.status).toBe('unauthenticated');
      expect(refused.message).toContain('invalid x-api-key');
    });

  it('0.2.2-rc.5: does not take a provider it could not reach for a sign-out', () => {
    expect(
      parseDshTestReply(fixture('deepseek-harness/0.2.2-rc.5/headless-unreachable.stdout'), '')
    ).toMatchObject({ status: 'unknown' });
  });

  it('0.2.2-rc.5: reads no key at all as signed out', () => {
    const dir = 'deepseek-harness/0.2.2-rc.5';
    expect(
      parseDshTestReply(
        fixture(`${dir}/headless-no-key.stdout`),
        fixture(`${dir}/headless-no-key.stderr`)
      )
    ).toMatchObject({
      status: 'unauthenticated',
      message: expect.stringContaining('no API key for provider route'),
    });
  });

  it('0.2.2-rc.5: reads a key the model provider of a given route refused as signed out', () => {
    const dir = 'deepseek-harness/0.2.2-rc.5';
    const refused = parseDshTestReply(
      fixture(`${dir}/headless-route-bad-key.stdout`),
      fixture(`${dir}/headless-route-bad-key.stderr`),
      true
    );
    expect(refused.status).toBe('unauthenticated');
    expect(refused.message).toContain('AccessDeniedException: Invalid API Key format');
    expect(refused.message).toContain('Give it a key that works.');
    expect(refused.message).not.toContain('dsh web');
  });
});

describe('a capture a reader does not know', () => {
  const captures: Record<string, string> = Object.fromEntries(
    [
      'pi/1.8.0/list-models-none.stdout',
      'pi/1.8.0/auth-check-ready-api-key.stdout',
      'copilot/1.0.124/prompt-byok-ok.stdout',
      'kiro/3.10.0/whoami-api-key.stdout',
      'droid/1.30.0/doctor-auth-api-key.stdout',
      'goose/1.62.0/run-ok.stdout',
      'goose/1.62.0/info-openai-keyring-off.stdout',
      'qwen/0.29.7/session-new-openai-key.jsonl',
      'cline/3.0.76/acp-bedrock-key-ok.jsonl',
      'cline/3.0.76/providers-openai-compatible.txt',
      'junie/26.12.1/acp-signed-out.jsonl',
      'junie/26.12.1/task-ok.stdout',
      'mistral-vibe/3.2.2/auth-status-api-key.stdout',
      'mistral-vibe/3.2.2/prompt-ok.stdout',
      'deepseek-harness/0.2.2-rc.5/headless-ok.stdout',
    ].map((path) => [path, fixture(path)])
  );
  /** Each reader, and the captures from its own CLI it knows. */
  const readers: {
    name: string;
    own: string;
    read: (text: string) => ProviderReadiness | undefined;
  }[] = [
    {
      name: 'Pi auth check',
      own: 'pi/',
      read: (text) => piAuthReadiness([{ provider: 'p', check: parsePiAuthCheck(text) }]),
    },
    {
      name: 'Copilot test prompt',
      own: 'copilot/',
      read: (text) => parseCopilotTestReply(text, '', false),
    },
    {
      name: 'Copilot config',
      own: 'copilot/',
      read: (text) => parseCopilotConfig(text, 'config.json'),
    },
    { name: 'Kiro whoami', own: 'kiro/', read: (text) => parseKiroWhoami(text) },
    {
      name: 'Droid doctor',
      own: 'droid/',
      read: (text) =>
        parseDroidDoctor(text).kind === 'signed-in'
          ? { status: 'authenticated', message: '', models: [] }
          : undefined,
    },
    {
      name: 'Goose test prompt',
      own: 'goose/1.62.0/run',
      read: (text) => parseGooseRunReply(text, ''),
    },
    {
      name: 'Cline test prompt',
      own: 'cline/3.0.76/acp',
      read: (text) => clineTestReadiness(clineExchange(text)),
    },
    {
      name: 'Cline providers.json',
      own: 'cline/3.0.76/providers',
      read: (text) => parseClineSignIn(text, 'providers.json'),
    },
    { name: 'Junie task', own: 'junie/', read: (text) => parseJunieTaskReply(text, '', 'junie') },
    {
      name: 'Vibe _auth/status',
      own: 'mistral-vibe/',
      read: (text) => {
        try {
          return parseVibeAuthStatus(
            (JSON.parse(text) as { result?: unknown }).result ?? JSON.parse(text)
          );
        } catch {
          return parseVibeAuthStatus(undefined);
        }
      },
    },
    {
      name: 'Vibe test prompt',
      own: 'mistral-vibe/3.2.2/prompt',
      read: (text) => parseVibeTestReply(true, text, '', true),
    },
    {
      name: 'DeepSeek Harness test prompt',
      own: 'deepseek-harness/',
      read: (text) => parseDshTestReply(text, ''),
    },
  ];

  for (const reader of readers)
    it(`${reader.name} reads no other CLI’s output as signed in`, () => {
      for (const [path, text] of Object.entries(captures)) {
        if (path.startsWith(reader.own)) continue;
        expect(reader.read(text)?.status, path).not.toBe('authenticated');
      }
    });
});
