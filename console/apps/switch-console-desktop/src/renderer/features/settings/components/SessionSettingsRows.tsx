import { InfoTooltip } from '@switch-console/chat-ui/primitives/info-tooltip';
import { Switch } from '@switch-console/chat-ui/primitives/switch';
import React from 'react';
import { useSessionSettings } from '@renderer/features/sessions/hooks/useSessionSettings';
import { ResetToDefaultButton } from './ResetToDefaultButton';
import { SettingRow } from './SettingRow';

export const AutoGenerateSessionNamesRow: React.FC = () => {
  const sessionSettings = useSessionSettings();

  return (
    <SettingRow
      title="Auto-generate session names"
      description="Automatically suggests a session name when creating a new session."
      control={
        <>
          <ResetToDefaultButton
            visible={sessionSettings.isFieldOverridden('autoGenerateName')}
            defaultLabel="on"
            onReset={sessionSettings.resetAutoGenerateName}
            disabled={sessionSettings.loading || sessionSettings.saving}
          />
          <Switch
            checked={sessionSettings.autoGenerateName}
            disabled={sessionSettings.loading || sessionSettings.saving}
            onCheckedChange={sessionSettings.updateAutoGenerateName}
          />
        </>
      }
    />
  );
};

export const AutoTrustWorktreesRow: React.FC = () => {
  const sessionSettings = useSessionSettings();

  return (
    <SettingRow
      title={
        <div className="flex items-center gap-1.5">
          Auto-trust worktree directories
          <InfoTooltip
            label="More info about auto-trust worktrees"
            content="Applies to Claude Code, Codex and Cursor. Writes trust entries before launching. GitHub Copilot asks no trust of a folder in Switch's sessions."
          />
        </div>
      }
      description="Skip the folder trust prompt in supported CLIs for new sessions."
      control={
        <>
          <ResetToDefaultButton
            visible={sessionSettings.isFieldOverridden('autoTrustWorktrees')}
            defaultLabel="on"
            onReset={sessionSettings.resetAutoTrustWorktrees}
            disabled={sessionSettings.loading || sessionSettings.saving}
          />
          <Switch
            checked={sessionSettings.autoTrustWorktrees}
            disabled={sessionSettings.loading || sessionSettings.saving}
            onCheckedChange={sessionSettings.updateAutoTrustWorktrees}
          />
        </>
      }
    />
  );
};

export const PreserveSessionNameCapitalizationRow: React.FC = () => {
  const sessionSettings = useSessionSettings();

  return (
    <SettingRow
      title="Preserve session name capitalization"
      description="Keep uppercase letters in generated and manually entered session names. Defaults to lowercase."
      control={
        <>
          <ResetToDefaultButton
            visible={sessionSettings.isFieldOverridden('preserveNameCapitalization')}
            defaultLabel="off"
            onReset={sessionSettings.resetPreserveNameCapitalization}
            disabled={sessionSettings.loading || sessionSettings.saving}
          />
          <Switch
            checked={sessionSettings.preserveNameCapitalization}
            disabled={sessionSettings.loading || sessionSettings.saving}
            onCheckedChange={sessionSettings.updatePreserveNameCapitalization}
          />
        </>
      }
    />
  );
};
