/**
 * Utilities for detecting the SSH agent socket when the app is launched
 * from a GUI and may not have inherited it from the user's shell session.
 */

import { execSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

/**
 * Windows' OpenSSH agent listens on a named pipe, not a Unix socket, so
 * `statSync().isSocket()` is false for it and the glob fallbacks below (which
 * split on '/') cannot describe it either.
 */
const WINDOWS_OPENSSH_AGENT_PIPE = '\\\\.\\pipe\\openssh-ssh-agent';

/**
 * Common SSH agent socket locations to check as fallback
 */
function getCommonSshAgentLocations(): ReadonlyArray<{ path: string; description: string }> {
  const home = process.env.HOME || os.homedir();
  const tmp = process.env.TMPDIR || os.tmpdir();
  return [
    // macOS launchd
    { path: '/private/tmp/com.apple.launchd.*/Listeners', description: 'macOS launchd' },
    // 1Password SSH agent (macOS)
    {
      path: path.join(home, 'Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock'),
      description: '1Password SSH agent',
    },
    // Generic temp directory patterns
    { path: path.join(tmp, 'ssh-??????????', 'agent.*'), description: 'OpenSSH temp' },
    // User's .ssh directory
    { path: path.join(home, '.ssh', 'agent.*'), description: 'User SSH directory' },
    // Linux keyring
    { path: path.join(tmp, 'keyring-*/ssh'), description: 'GNOME Keyring' },
    // GnuPG agent SSH support
    { path: path.join(home, '.gnupg', 'S.gpg-agent.ssh'), description: 'GnuPG agent' },
  ];
}

/**
 * Checks if a path is a trusted socket file owned by the current user
 */
function isSocketFile(filePath: string): boolean {
  try {
    if (!path.isAbsolute(filePath)) {
      return false;
    }

    const currentUid = typeof process.getuid === 'function' ? process.getuid() : undefined;
    if (currentUid === undefined) {
      return false;
    }

    const parentDir = path.dirname(filePath);
    const dirStats = fs.lstatSync(parentDir);
    if (dirStats.isSymbolicLink() || !dirStats.isDirectory()) {
      return false;
    }
    if (dirStats.uid !== currentUid || (dirStats.mode & 0o022) !== 0) {
      return false;
    }

    const stats = fs.lstatSync(filePath);
    if (stats.isSymbolicLink() || !stats.isSocket()) {
      return false;
    }
    if (stats.uid !== currentUid) {
      return false;
    }
    // Reject world-writable sockets when the parent directory is accessible to
    // other users (macOS launchd creates `Listeners` as 0666 inside a 0700 dir).
    if ((dirStats.mode & 0o077) !== 0 && (stats.mode & 0o002) !== 0) {
      return false;
    }

    return true;
  } catch {
    return false;
  }
}

/**
 * Expands glob patterns to find matching paths
 */
function expandGlob(pattern: string): string[] {
  try {
    if (!path.isAbsolute(pattern)) {
      return [];
    }

    // Simple glob expansion for patterns like /tmp/ssh-*/agent.*
    const parts = pattern.split('/');
    let matches: string[] = ['/'];

    for (const part of parts) {
      if (!part) continue;

      if (part.includes('*') || part.includes('?')) {
        // This part has wildcards
        const regex = new RegExp(
          '^' +
            part
              .replace(/[.+^${}()|[\]\\]/g, '\\$&')
              .replace(/\*/g, '.*')
              .replace(/\?/g, '.') +
            '$'
        );
        const newMatches: string[] = [];

        for (const currentPath of matches) {
          try {
            const entries = fs.readdirSync(currentPath);
            for (const entry of entries) {
              if (regex.test(entry)) {
                newMatches.push(path.join(currentPath, entry));
              }
            }
          } catch {}
        }

        matches = newMatches;
      } else {
        // Regular path component
        matches = matches.map((m) => path.join(m, part));
      }
    }

    return matches.filter((m) => m !== '' && m !== '/');
  } catch {
    return [];
  }
}

/** The Windows OpenSSH agent's named pipe when the agent is running. */
export function detectWindowsOpenSshAgentPipe(): string | undefined {
  return fs.existsSync(WINDOWS_OPENSSH_AGENT_PIPE) ? WINDOWS_OPENSSH_AGENT_PIPE : undefined;
}

/**
 * Detects the SSH_AUTH_SOCK environment variable.
 *
 * In normal operation, resolveUserEnv() (called at startup) will have already
 * merged SSH_AUTH_SOCK from the login shell into process.env, so the first
 * check here returns immediately. The remaining steps are fallbacks for
 * environments where resolveUserEnv() timed out, was skipped (AppImage, CI),
 * or the user's shell simply doesn't export SSH_AUTH_SOCK (e.g. custom
 * socket managers like 1Password).
 *
 * @returns The path to the SSH agent socket, or undefined if not found
 */
export function detectSshAuthSock(): string | undefined {
  // Fast path — set by resolveUserEnv() at startup in the common case.
  if (process.env.SSH_AUTH_SOCK) {
    return process.env.SSH_AUTH_SOCK;
  }

  if (process.platform === 'win32') {
    return detectWindowsOpenSshAgentPipe();
  }

  // macOS launchd (fast, no shell spawn)
  if (process.platform === 'darwin') {
    try {
      const result = execSync('launchctl getenv SSH_AUTH_SOCK', {
        encoding: 'utf8',
        timeout: 1000,
      });
      const socket = result.trim();
      if (socket) {
        return socket;
      }
    } catch {
      // launchctl detection failed
    }
  }

  // Check common socket locations as fallback
  for (const location of getCommonSshAgentLocations()) {
    try {
      if (location.path.includes('*') || location.path.includes('?')) {
        const matches = expandGlob(location.path);
        for (const match of matches) {
          if (isSocketFile(match)) {
            return match;
          }
        }
      } else if (isSocketFile(location.path)) {
        return location.path;
      }
    } catch {
      // Continue to next location
    }
  }

  return undefined;
}
