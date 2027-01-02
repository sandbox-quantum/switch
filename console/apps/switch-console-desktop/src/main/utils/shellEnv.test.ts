import type * as FsModule from 'fs';
import * as fs from 'fs';
import * as net from 'net';
import * as path from 'path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { detectSshAuthSock } from './shellEnv';

const mocks = vi.hoisted(() => ({
  existsSync: vi.fn<(p: string) => boolean>(),
  statSync: vi.fn(),
  lstatSync: vi.fn<(p: fs.PathLike) => fs.Stats>(),
}));

vi.mock('fs', async (importOriginal) => {
  const actual = await importOriginal<typeof FsModule>();
  mocks.lstatSync.mockImplementation((p) => actual.lstatSync(p));
  return {
    ...actual,
    existsSync: mocks.existsSync,
    statSync: mocks.statSync,
    lstatSync: mocks.lstatSync,
  };
});

const WINDOWS_AGENT_PIPE = '\\\\.\\pipe\\openssh-ssh-agent';
const originalPlatform = Object.getOwnPropertyDescriptor(process, 'platform');
const originalEnv = { ...process.env };
const originalCwd = process.cwd();

afterEach(() => {
  if (originalPlatform) Object.defineProperty(process, 'platform', originalPlatform);
  for (const key of Object.keys(process.env)) {
    if (!(key in originalEnv)) {
      delete process.env[key];
    }
  }
  for (const [key, value] of Object.entries(originalEnv)) {
    if (value !== undefined) {
      process.env[key] = value;
    }
  }
  process.chdir(originalCwd);
  vi.clearAllMocks();
});

function setPlatform(platform: NodeJS.Platform): void {
  Object.defineProperty(process, 'platform', { value: platform, configurable: true });
}

function listenUnixSocket(socketPath: string): Promise<net.Server> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(socketPath, () => resolve(server));
  });
}

function closeServer(server: net.Server): Promise<void> {
  return new Promise((resolve) => server.close(() => resolve()));
}

describe('detectSshAuthSock on Windows', () => {
  it('returns the OpenSSH named pipe, which is not a socket to statSync', () => {
    setPlatform('win32');
    delete process.env.SSH_AUTH_SOCK;
    mocks.existsSync.mockImplementation((p) => p === WINDOWS_AGENT_PIPE);

    expect(detectSshAuthSock()).toBe(WINDOWS_AGENT_PIPE);
  });

  it('returns undefined when the agent pipe is absent, without globbing POSIX paths', () => {
    setPlatform('win32');
    delete process.env.SSH_AUTH_SOCK;
    mocks.existsSync.mockReturnValue(false);

    expect(detectSshAuthSock()).toBeUndefined();
    expect(mocks.statSync).not.toHaveBeenCalled();
  });

  it('still prefers an inherited SSH_AUTH_SOCK', () => {
    setPlatform('win32');
    process.env.SSH_AUTH_SOCK = '\\\\.\\pipe\\custom-agent';

    expect(detectSshAuthSock()).toBe('\\\\.\\pipe\\custom-agent');
    expect(mocks.existsSync).not.toHaveBeenCalled();
  });
});

describe.skipIf(process.platform === 'win32')('detectSshAuthSock on POSIX', () => {
  let testRoot: string;
  let fakeTmp: string;
  let fakeHome: string;
  let servers: net.Server[];

  beforeEach(async () => {
    const actualFs = await vi.importActual<typeof FsModule>('fs');
    mocks.lstatSync.mockImplementation((p) => actualFs.lstatSync(p));
    testRoot = actualFs.mkdtempSync('/tmp/sh-env-');
    fakeTmp = path.join(testRoot, 'tmp');
    fakeHome = path.join(testRoot, 'home');
    actualFs.mkdirSync(fakeTmp, { mode: 0o700 });
    actualFs.mkdirSync(fakeHome, { mode: 0o700 });
    setPlatform('linux');
    delete process.env.SSH_AUTH_SOCK;
    process.env.TMPDIR = fakeTmp;
    process.env.HOME = fakeHome;
    servers = [];
  });

  afterEach(async () => {
    for (const s of servers) {
      await closeServer(s);
    }
    const actualFs = await vi.importActual<typeof FsModule>('fs');
    actualFs.rmSync(testRoot, { recursive: true, force: true });
  });

  it('discovers a valid user-owned SSH agent socket in TMPDIR', async () => {
    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o700 });
    const sockPath = path.join(agentDir, 'agent.100');
    servers.push(await listenUnixSocket(sockPath));

    expect(detectSshAuthSock()).toBe(sockPath);
  });

  it('does not resolve glob patterns relative to process.cwd()', async () => {
    const cwdDir = path.join(testRoot, 'cwd');
    const rogueRelDir = path.join(cwdDir, fakeTmp.slice(1), 'ssh-0123456789');
    fs.mkdirSync(rogueRelDir, { recursive: true, mode: 0o700 });
    const rogueSock = path.join(rogueRelDir, 'agent.1');
    servers.push(await listenUnixSocket(rogueSock));

    process.chdir(cwdDir);

    expect(detectSshAuthSock()).toBeUndefined();
  });

  it('rejects sockets owned by another user', async () => {
    const actualFs = await vi.importActual<typeof FsModule>('fs');
    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o700 });
    const sockPath = path.join(agentDir, 'agent.100');
    servers.push(await listenUnixSocket(sockPath));

    const currentUid = process.getuid!();
    mocks.lstatSync.mockImplementation((p) => {
      const st = actualFs.lstatSync(p);
      if (String(p) === sockPath) {
        return Object.assign(Object.create(Object.getPrototypeOf(st)), st, {
          uid: currentUid + 1,
        });
      }
      return st;
    });

    expect(detectSshAuthSock()).toBeUndefined();
  });

  it('rejects sockets inside group- or world-writable directories', async () => {
    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o777 });
    fs.chmodSync(agentDir, 0o777);
    const sockPath = path.join(agentDir, 'agent.100');
    servers.push(await listenUnixSocket(sockPath));

    expect(detectSshAuthSock()).toBeUndefined();
  });

  it('rejects symlinked sockets and symlinked parent directories', async () => {
    const realDir = path.join(testRoot, 'real');
    fs.mkdirSync(realDir, { mode: 0o700 });
    const targetSock = path.join(realDir, 'target.sock');
    servers.push(await listenUnixSocket(targetSock));

    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o700 });
    const symlinkSock = path.join(agentDir, 'agent.100');
    fs.symlinkSync(targetSock, symlinkSock);

    expect(detectSshAuthSock()).toBeUndefined();

    fs.rmSync(agentDir, { recursive: true, force: true });
    const realAgentDir = path.join(realDir, 'agent-holder');
    fs.mkdirSync(realAgentDir, { mode: 0o700 });
    servers.push(await listenUnixSocket(path.join(realAgentDir, 'agent.200')));
    fs.symlinkSync(realAgentDir, agentDir);

    expect(detectSshAuthSock()).toBeUndefined();
  });

  it('accepts a 0666 socket inside a 0700 user-owned directory (macOS launchd pattern)', async () => {
    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o700 });
    fs.chmodSync(agentDir, 0o700);
    const sockPath = path.join(agentDir, 'agent.100');
    servers.push(await listenUnixSocket(sockPath));
    fs.chmodSync(sockPath, 0o666);

    expect(detectSshAuthSock()).toBe(sockPath);
  });

  it('rejects a world-writable socket inside a traversable (0755) directory', async () => {
    const agentDir = path.join(fakeTmp, 'ssh-0123456789');
    fs.mkdirSync(agentDir, { mode: 0o755 });
    fs.chmodSync(agentDir, 0o755);
    const sockPath = path.join(agentDir, 'agent.100');
    servers.push(await listenUnixSocket(sockPath));
    fs.chmodSync(sockPath, 0o666);

    expect(detectSshAuthSock()).toBeUndefined();
  });
});
