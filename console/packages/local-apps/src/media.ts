import { execFile } from 'node:child_process';
import { stat } from 'node:fs/promises';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

/**
 * Platform inline media targets so Slack, Discord, Mattermost, Telegram,
 * Switch Chat, and WhatsApp all accept review bundles inline.
 */
export const VISUAL_SIZE_LIMITS = {
  'image/png': 5 * 1024 * 1024,
  'image/gif': 5 * 1024 * 1024,
  'video/mp4': 16 * 1024 * 1024,
} as const;

export type VisualArtifactKind = keyof typeof VISUAL_SIZE_LIMITS;

export interface FfmpegReadiness {
  available: boolean;
  version?: string;
  error?: string;
}

/**
 * Verify that `ffmpeg` is available on PATH (required for turntable MP4/GIF
 * encoding on unattended hosts). Fails loudly with a descriptive error when
 * missing rather than silently dropping turntable attachments.
 */
export async function checkFfmpegAvailable(ffmpegBin = 'ffmpeg'): Promise<FfmpegReadiness> {
  try {
    const { stdout } = await execFileAsync(ffmpegBin, ['-version'], { timeout: 5_000 });
    const firstLine = stdout.split(/\r?\n/, 1)[0]?.trim();
    return { available: true, version: firstLine || 'ffmpeg' };
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
    return {
      available: false,
      error: `ffmpeg is required on PATH for turntable captures but could not be executed: ${msg}`,
    };
  }
}

export async function validateVisualArtifactSize(
  filePath: string,
  kind: VisualArtifactKind
): Promise<{ ok: true; bytes: number } | { ok: false; bytes: number; limitBytes: number }> {
  const info = await stat(filePath);
  const limitBytes = VISUAL_SIZE_LIMITS[kind];
  if (info.size > limitBytes) {
    return { ok: false, bytes: info.size, limitBytes };
  }
  return { ok: true, bytes: info.size };
}
