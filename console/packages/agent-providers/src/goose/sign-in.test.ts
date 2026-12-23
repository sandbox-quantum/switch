import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { writeNodeCli } from '../testing/node-cli';
import { checkGooseSignIn, gooseKeyReadiness, parseGooseInfo, verifyGooseSignIn } from './sign-in';

const info = (configuration: string, configDir = '/home/u/.config/goose') =>
  `goose Version:\n  Version:                  1.62.0\n\nPaths:\nConfig dir:              ${configDir}                              \nConfig yaml:             ${configDir}/config.yaml                  missing (can create)\n\ngoose Configuration:\n${configuration}  extensions:\n    developer:\n      enabled: true\n`;

function parsed(configuration: string) {
  const result = parseGooseInfo(info(configuration));
  if ('status' in result) throw new Error(result.message);
  return result;
}

describe('reading goose info -v', () => {
  it('reads the provider, the model and the config directory', () => {
    expect(parsed('  GOOSE_MODEL: gemini-3.5-flash\n  GOOSE_PROVIDER: google\n')).toMatchObject({
      provider: 'google',
      model: 'gemini-3.5-flash',
      configDir: '/home/u/.config/goose',
    });
  });

  it('is signed out without a provider and a model, and not Goose at all for another goose', () => {
    expect(parseGooseInfo(info(''))).toMatchObject({ status: 'unauthenticated' });
    expect(parseGooseInfo(info('  GOOSE_PROVIDER: google\n'))).toMatchObject({
      status: 'unauthenticated',
    });
    expect(
      parseGooseInfo('goose: unknown command "info"\nUsage: goose [OPTIONS] DRIVER DBSTRING')
    ).toMatchObject({
      status: 'unknown',
      message:
        'The `goose` on PATH is not the Goose agent CLI. Install Goose from https://goose-docs.ai.',
    });
  });
});

describe('looking for the provider’s key', () => {
  const anthropic = parsed('  GOOSE_MODEL: claude-sonnet-5\n  GOOSE_PROVIDER: anthropic\n');

  it('finds it in the environment or in secrets.yaml, reading nothing of it out', () => {
    const fromEnv = gooseKeyReadiness(anthropic, { ANTHROPIC_API_KEY: 'sk-placeholder' }, null);
    expect(fromEnv).toMatchObject({ status: 'authenticated' });
    expect(fromEnv.message).not.toContain('placeholder');
    expect(
      gooseKeyReadiness(anthropic, {}, 'OPENAI_API_KEY: x\nANTHROPIC_API_KEY: "sk-placeholder"\n')
    ).toMatchObject({
      status: 'authenticated',
      message:
        "Uses anthropic (claude-sonnet-5), with the ANTHROPIC_API_KEY in Goose's secrets.yaml.",
    });
    // An empty value, or the key only in a comment, is no key.
    for (const secrets of [
      'ANTHROPIC_API_KEY: \n',
      'ANTHROPIC_API_KEY: ""\n',
      '# ANTHROPIC_API_KEY: x\n',
    ])
      expect(gooseKeyReadiness(anthropic, {}, secrets).status).not.toBe('authenticated');
  });

  it('cannot confirm a key that may be in the system keyring', () => {
    const result = gooseKeyReadiness(anthropic, {}, null);
    expect(result.status).toBe('unconfirmed');
    expect(result.message).toContain('system keyring');
  });

  it('is signed out without the key when the keyring is off, by the environment or the config', () => {
    expect(gooseKeyReadiness(anthropic, { GOOSE_DISABLE_KEYRING: '1' }, null)).toMatchObject({
      status: 'unauthenticated',
      message:
        'Goose uses anthropic but has no ANTHROPIC_API_KEY: set it in the environment, or run goose configure on this device.',
    });
    expect(
      gooseKeyReadiness(
        parsed('  GOOSE_DISABLE_KEYRING: true\n  GOOSE_MODEL: m\n  GOOSE_PROVIDER: anthropic\n'),
        {},
        null
      ).status
    ).toBe('unauthenticated');
  });

  it('needs no key for a local model server or an OpenAI-compatible endpoint of its own', () => {
    expect(
      gooseKeyReadiness(parsed('  GOOSE_MODEL: qwen3\n  GOOSE_PROVIDER: ollama\n'), {}, null)
    ).toMatchObject({ status: 'authenticated' });
    expect(
      gooseKeyReadiness(
        parsed('  GOOSE_MODEL: m\n  GOOSE_PROVIDER: openai\n'),
        { OPENAI_HOST: 'http://127.0.0.1:8080' },
        null
      )
    ).toMatchObject({ status: 'authenticated' });
  });

  it('signs in to Amazon Bedrock with the AWS credentials in its environment, or cannot confirm them', () => {
    const bedrock = parsed(
      '  GOOSE_MODEL: anthropic.claude-sonnet-5\n  GOOSE_PROVIDER: aws_bedrock\n'
    );
    expect(
      gooseKeyReadiness(bedrock, { AWS_PROFILE: 'dev', AWS_REGION: 'eu-west-1' }, null)
    ).toMatchObject({
      status: 'authenticated',
      message:
        'Uses aws_bedrock (anthropic.claude-sonnet-5), with the AWS credentials in AWS_PROFILE.',
    });
    expect(gooseKeyReadiness(bedrock, { AWS_REGION: 'eu-west-1' }, null).status).toBe(
      'unconfirmed'
    );
  });

  it('cannot confirm the login of a provider it does not know', () => {
    expect(
      gooseKeyReadiness(parsed('  GOOSE_MODEL: m\n  GOOSE_PROVIDER: databricks\n'), {}, null)
    ).toMatchObject({ status: 'unconfirmed' });
  });
});

describe('asking goose itself', () => {
  let dir: string;
  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), 'goose-sign-in-'));
  });
  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  it('reads secrets.yaml beside the config goose info -v names', async () => {
    const configDir = join(dir, 'config');
    await mkdir(configDir);
    await writeFile(join(configDir, 'secrets.yaml'), 'ANTHROPIC_API_KEY: sk-placeholder\n');
    const binaryPath = await writeNodeCli(
      dir,
      'goose',
      `if (process.argv.slice(2).join(' ') !== 'info -v') process.exit(2);
process.stdout.write(${JSON.stringify(info('  GOOSE_MODEL: m\n  GOOSE_PROVIDER: anthropic\n', configDir))});`
    );
    expect(await checkGooseSignIn({ binaryPath, cwd: dir, env: {} })).toMatchObject({
      status: 'authenticated',
    });
  });

  it('sends one prompt in chat mode, saving no session and loading none of its extensions', async () => {
    const args = join(dir, 'args.json');
    const binaryPath = await writeNodeCli(
      dir,
      'goose',
      `require('node:fs').writeFileSync(${JSON.stringify(args)}, JSON.stringify({ args: process.argv.slice(2), mode: process.env.GOOSE_MODE }));
process.stdout.write(${JSON.stringify(
        await readFile(
          join(import.meta.dirname, '../testing/fixtures/sign-in/goose/1.62.0/run-bad-key.stdout'),
          'utf8'
        )
      )});
process.exit(1);`
    );
    expect(
      await verifyGooseSignIn({ binaryPath, cwd: dir, env: { PATH: process.env.PATH ?? '' } })
    ).toMatchObject({ status: 'unauthenticated' });
    const ran = JSON.parse(await readFile(args, 'utf8')) as { args: string[]; mode: string };
    expect(ran.mode).toBe('chat');
    expect(ran.args.slice(0, 7)).toEqual([
      'run',
      '--no-session',
      '--no-profile',
      '--max-turns',
      '1',
      '--output-format',
      'json',
    ]);
  });
});
