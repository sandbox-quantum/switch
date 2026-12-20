import { exec } from 'node:child_process';
import { access, readFile, realpath, stat, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { extname, isAbsolute, join, resolve, sep } from 'node:path';
import type { IDisposable, IInitializable } from '@switch-console/shared';
import { app, dialog, shell } from 'electron';
import {
  freshReplayDirName,
  readsUserDataDirEnv,
  USER_DATA_DIR_ENV,
  userDataDirName,
} from '@main/app/user-data-dir';
import { getMainWindow } from '@main/app/window';
import { events } from '@main/lib/events';
import { log } from '@main/lib/logger';
import { buildExternalToolEnv } from '@main/utils/childProcessEnv';
import { isAllowedExternalUrl } from '@main/utils/external-url-policy';
import { appPasteChannel, appRedoChannel, appUndoChannel } from '@shared/events/appEvents';
import {
  getAppById,
  getResolvedLabel,
  OPEN_IN_APPS,
  type OpenInAppId,
  type PlatformConfig,
  type PlatformKey,
} from '@shared/openInApps';
import {
  checkCommand,
  checkMacApp,
  checkMacAppByName,
  checkMacMdfindQuery,
  listInstalledFontsAll,
  resolveAppVersion,
} from './utils';

const FONT_CACHE_TTL_MS = 5 * 60 * 1_000;
const MAX_AUDIO_FILE_BYTES = 20 * 1024 * 1024;

/**
 * The schemes "Open in" may hand to the OS: those of its own URL templates
 * (Warp's), and no others. Kept apart from the `openExternal` allowlist so
 * that adding Warp here does not let every caller launch Warp actions.
 */
const OPEN_IN_URL_PROTOCOLS: ReadonlySet<string> = new Set(
  Object.values(OPEN_IN_APPS).flatMap((openInApp) =>
    Object.values(openInApp.platforms).flatMap((config) =>
      (config?.openUrls ?? []).map((template) => new URL(template).protocol)
    )
  )
);

/**
 * Characters cmd.exe acts on or expands (even inside quotes) when executing
 * commands via a Windows shell.
 */
const CMD_METACHARACTERS = /["&|<>^%!]/;

const OPEN_IN_PLACEHOLDER = /\{\{(path|path_raw|path_url)\}\}/g;

/**
 * Fill every placeholder of an "Open in" template in one pass, so text the
 * folder name brings with it (a literal `{{path_raw}}`, say) is never itself
 * read as a placeholder. A template naming a placeholder it is not given
 * fails rather than running with the text left in.
 */
export function fillOpenInTemplate(
  template: string,
  values: Partial<Record<'path' | 'path_raw' | 'path_url', string>>
): string {
  return template.replace(OPEN_IN_PLACEHOLDER, (placeholder, name: keyof typeof values) => {
    const value = values[name];
    if (value === undefined) throw new Error(`"Open in" template has no value for ${placeholder}.`);
    return value;
  });
}

const AUDIO_MIME_TYPES: Record<string, string> = {
  '.aac': 'audio/aac',
  '.flac': 'audio/flac',
  '.m4a': 'audio/mp4',
  '.mp3': 'audio/mpeg',
  '.oga': 'audio/ogg',
  '.ogg': 'audio/ogg',
  '.opus': 'audio/ogg',
  '.wav': 'audio/wav',
  '.webm': 'audio/webm',
};

class AppService implements IInitializable, IDisposable {
  private cachedAppVersion: string | null = null;
  private cachedAppVersionPromise: Promise<string> | null = null;
  private cachedInstalledFonts: { fonts: string[]; fetchedAt: number } | null = null;
  private _unsubscribes: Array<() => void> = [];

  initialize(): void {
    void this.getCachedAppVersion();

    this._unsubscribes = [
      events.on(appUndoChannel, () => {
        getMainWindow()?.webContents.undo();
      }),
      events.on(appRedoChannel, () => {
        getMainWindow()?.webContents.redo();
      }),
      events.on(appPasteChannel, () => {
        getMainWindow()?.webContents.paste();
      }),
    ];
  }

  dispose(): void {
    for (const unsub of this._unsubscribes) unsub();
    this._unsubscribes = [];
  }

  getCachedAppVersion(): Promise<string> {
    if (this.cachedAppVersion) return Promise.resolve(this.cachedAppVersion);
    if (!this.cachedAppVersionPromise) {
      this.cachedAppVersionPromise = resolveAppVersion().then((version) => {
        this.cachedAppVersion = version;
        return version;
      });
    }
    return this.cachedAppVersionPromise;
  }

  async listInstalledFonts(
    refresh?: boolean
  ): Promise<{ fonts: string[]; cached: boolean; error?: string }> {
    const now = Date.now();
    if (
      !refresh &&
      this.cachedInstalledFonts &&
      now - this.cachedInstalledFonts.fetchedAt < FONT_CACHE_TTL_MS
    ) {
      return { fonts: this.cachedInstalledFonts.fonts, cached: true };
    }
    try {
      const fonts = await listInstalledFontsAll();
      this.cachedInstalledFonts = { fonts, fetchedAt: now };
      return { fonts, cached: false };
    } catch (error) {
      return {
        fonts: this.cachedInstalledFonts?.fonts ?? [],
        cached: Boolean(this.cachedInstalledFonts),
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }

  async checkInstalledApps(): Promise<Record<string, boolean>> {
    const platform = process.platform as PlatformKey;
    const availability: Record<string, boolean> = {};

    for (const openInApp of Object.values(OPEN_IN_APPS)) {
      const platformConfig = openInApp.platforms[platform];
      if (!platformConfig && !openInApp.alwaysAvailable) {
        availability[openInApp.id] = false;
        continue;
      }
      if (openInApp.alwaysAvailable) {
        availability[openInApp.id] = true;
        continue;
      }
      try {
        let isAvailable = false;
        if (platformConfig?.bundleIds) {
          for (const bundleId of platformConfig.bundleIds) {
            if (await checkMacApp(bundleId)) {
              isAvailable = true;
              break;
            }
          }
        }
        if (!isAvailable && platformConfig?.appNames) {
          for (const appName of platformConfig.appNames) {
            if (await checkMacAppByName(appName)) {
              isAvailable = true;
              break;
            }
          }
        }
        if (!isAvailable && platformConfig?.checkCommands) {
          for (const cmd of platformConfig.checkCommands) {
            if (await checkCommand(cmd)) {
              isAvailable = true;
              break;
            }
          }
        }
        if (!isAvailable && platformConfig?.mdfindQuery && platform === 'darwin') {
          isAvailable = await checkMacMdfindQuery(platformConfig.mdfindQuery);
        }
        availability[openInApp.id] = isAvailable;
      } catch (error) {
        log.error(`Error checking installed app ${openInApp.id}:`, error);
        availability[openInApp.id] = false;
      }
    }

    return availability;
  }

  async openExternal(url: string): Promise<void> {
    if (!url || typeof url !== 'string') throw new Error('Invalid URL');
    let parsedUrl: URL;
    try {
      parsedUrl = new URL(url);
    } catch {
      throw new Error('Invalid URL format');
    }
    if (!isAllowedExternalUrl(url)) {
      throw new Error(
        `Protocol "${parsedUrl.protocol}" is not allowed. Only http, https, ` +
          `slack, mattermost, discord, msteams and tg URLs are permitted.`
      );
    }
    await shell.openExternal(url);
  }

  quit(): void {
    app.quit();
  }

  /** Restart on a brand-new, empty data folder; the next normal launch is back on the real one. */
  relaunchAsFreshInstall(): void {
    if (!readsUserDataDirEnv()) {
      throw new Error('Replay as a fresh install is only available in dev and Canary builds.');
    }
    process.env[USER_DATA_DIR_ENV] = freshReplayDirName(userDataDirName(), Date.now());
    log.info('Relaunching as a fresh install', { userDataDir: process.env[USER_DATA_DIR_ENV] });
    // before-quit ends in app.exit(0), which honours the relaunch scheduled here.
    app.relaunch();
    app.quit();
  }

  async openIn(args: { app: OpenInAppId; path: string }): Promise<void> {
    const { path: target, app: appId } = args;

    if (!target || typeof target !== 'string' || !appId) {
      throw new Error('Invalid arguments');
    }

    const platform = process.platform as PlatformKey;
    const appConfig = getAppById(appId);
    if (!appConfig) throw new Error('Invalid app ID');

    const platformConfig = appConfig.platforms?.[platform];
    const label = getResolvedLabel(appConfig, platform);

    if (!platformConfig && !appConfig.alwaysAvailable) {
      throw new Error(`${label} is not available on this platform.`);
    }

    if (!isAbsolute(target)) throw new Error(`${target} is not an absolute path.`);
    const isDirectory = (await stat(target)).isDirectory();

    await this.openInLocal({ appId, label, target, isDirectory, platformConfig });
  }

  /**
   * Hand a folder to the app the person picked. "Open in" names a folder, and
   * whatever it is given is opened, so it never opens anything that would run:
   * a file is only shown in the file manager, and so is a macOS bundle (an
   * `.app`, a `.prefPane`), which is a folder the OS launches when opened.
   */
  private async openInLocal(args: {
    appId: OpenInAppId;
    label: string;
    target: string;
    isDirectory: boolean;
    platformConfig: PlatformConfig | undefined;
  }): Promise<void> {
    const { appId, label, target, isDirectory, platformConfig } = args;

    if (appId === 'finder') {
      if (!isDirectory || (await isMacBundle(target))) {
        shell.showItemInFolder(target);
        return;
      }
      const errorMessage = await shell.openPath(target);
      if (errorMessage) throw new Error(errorMessage);
      return;
    }

    if (!isDirectory) throw new Error(`${target} is not a folder.`);

    if (platformConfig?.openUrls) {
      // A URL takes the path encoded, whichever placeholder names it: raw, a
      // `?` or `#` in a folder name would end the query and change the action.
      const encoded = encodeURIComponent(target);
      for (const urlTemplate of platformConfig.openUrls) {
        const url = fillOpenInTemplate(urlTemplate, { path_url: encoded, path: encoded });
        if (!OPEN_IN_URL_PROTOCOLS.has(new URL(url).protocol)) {
          throw new Error(`Refusing to open ${url}: not a scheme "Open in" uses.`);
        }
        try {
          await shell.openExternal(url);
          return;
        } catch {
          // try next URL
        }
      }
      throw new Error(
        `${label} is not installed or its URI scheme is not registered on this platform.`
      );
    }

    const quoted = (p: string) =>
      process.platform !== 'win32' ? `'${p.replace(/'/g, "'\\''")}'` : `"${p.replace(/"/g, '""')}"`;
    const commands: string[] = platformConfig?.openCommands ?? [];
    if (process.platform === 'win32' && CMD_METACHARACTERS.test(target)) {
      throw new Error(
        `${label} cannot be opened safely on a folder whose name contains & | < > ^ % ! or ".`
      );
    }
    const command = commands
      .map((cmd) => fillOpenInTemplate(cmd, { path: quoted(target), path_raw: target }))
      .join(' || ');

    if (!command) throw new Error('Unsupported platform or app');

    await new Promise<void>((resolve, reject) => {
      exec(command, { cwd: target, env: buildExternalToolEnv() }, (err) => {
        if (err) return reject(err);
        resolve();
      });
    });
  }

  async openSelectDirectoryDialog(args: {
    title: string;
    message: string;
    defaultPath?: string;
  }): Promise<string | undefined> {
    const result = await dialog.showOpenDialog(getMainWindow()!, {
      title: args.title,
      properties: ['openDirectory'],
      message: args.message,
      defaultPath: args.defaultPath,
    });
    if (result.canceled) return undefined;
    return result.filePaths[0];
  }

  /** Write `content` to the path the user picks in the OS save dialog. Null when the user cancels. */
  async saveTextFile(args: {
    title: string;
    defaultPath?: string;
    content: string;
  }): Promise<string | null> {
    const result = await dialog.showSaveDialog(getMainWindow()!, {
      title: args.title,
      defaultPath: args.defaultPath,
    });
    if (result.canceled || !result.filePath) return null;
    await writeFile(result.filePath, args.content, 'utf8');
    return result.filePath;
  }

  async openSelectAudioFileDialog(args: {
    title: string;
    message: string;
  }): Promise<string | undefined> {
    const result = await dialog.showOpenDialog(getMainWindow()!, {
      title: args.title,
      properties: ['openFile'],
      message: args.message,
      filters: [
        {
          name: 'Audio',
          extensions: ['aac', 'flac', 'm4a', 'mp3', 'oga', 'ogg', 'opus', 'wav', 'webm'],
        },
        { name: 'All files', extensions: ['*'] },
      ],
    });
    if (result.canceled) return undefined;
    return result.filePaths[0];
  }

  async openSelectSkillFileDialog(args: {
    title: string;
    message: string;
  }): Promise<string | undefined> {
    const result = await dialog.showOpenDialog(getMainWindow()!, {
      title: args.title,
      properties: ['openFile'],
      message: args.message,
      filters: [{ name: 'Skill files', extensions: ['zip', 'md'] }],
    });
    if (result.canceled) return undefined;
    return result.filePaths[0];
  }

  async readAudioFileDataUrl(filePath: string): Promise<string> {
    if (!filePath || typeof filePath !== 'string') throw new Error('Invalid audio path');

    const resolvedPath = await realpath(resolve(filePath));
    const resolvedHome = resolve(homedir());
    const homePrefix = resolvedHome.endsWith(sep) ? resolvedHome : `${resolvedHome}${sep}`;
    if (!resolvedPath.startsWith(homePrefix) && resolvedPath !== resolvedHome) {
      throw new Error('Audio file must be located within the user home directory');
    }

    // The file read is the one the path resolves to, so its name is the one
    // checked: a link named `.mp3` can point at anything.
    const extension = extname(resolvedPath).toLowerCase();
    const mimeType = AUDIO_MIME_TYPES[extension];
    if (!mimeType) throw new Error('Unsupported audio file type');

    const fileStat = await stat(resolvedPath);
    if (!fileStat.isFile()) throw new Error('Audio path is not a file');
    if (fileStat.size > MAX_AUDIO_FILE_BYTES) throw new Error('Audio file is larger than 20 MB');

    const file = await readFile(resolvedPath);
    return `data:${mimeType};base64,${file.toString('base64')}`;
  }
}

/** A macOS bundle: a folder the OS launches or installs, rather than shows, when it is opened. */
async function isMacBundle(target: string): Promise<boolean> {
  if (process.platform !== 'darwin') return false;
  return access(join(target, 'Contents', 'Info.plist')).then(
    () => true,
    () => false
  );
}

export const appService = new AppService();
