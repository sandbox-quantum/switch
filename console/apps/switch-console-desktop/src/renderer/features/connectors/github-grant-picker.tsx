import { RepositoryChecklist } from '@switch-console/chat-ui/components/github-repositories';
import { SegmentedControl } from '@switch-console/chat-ui/primitives/segmented-control';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@switch-console/chat-ui/primitives/select';
import {
  type ConnectedGitHub,
  type GitHubGrantChoice,
  chosenInstallation,
  githubAccessOptions,
  withInstallation,
} from './github-grant';

/**
 * Chooses what an agent's GitHub access names: the account only where the
 * App is on several, the repositories as a checklist, and whether it may
 * push, which the server may allow only reading of (`readOnlyReason`, said
 * beside the choice).
 */
export function GitHubGrantPicker({
  github,
  value,
  readOnlyReason,
  label,
  onChange,
}: {
  github: ConnectedGitHub;
  /** The checklist's heading, naming the agent: "Repositories builder can use". */
  label: string;
  value: GitHubGrantChoice;
  /** Why the server's App lets agents read only; null where pushing can be granted. */
  readOnlyReason: string | null;
  onChange: (choice: GitHubGrantChoice) => void;
}) {
  const installation = chosenInstallation(github, value);

  return (
    <div className="flex flex-col gap-3">
      {github.installations.length > 1 && (
        <Select
          value={value.installationId === null ? null : String(value.installationId)}
          onValueChange={(next) => onChange(withInstallation(value, next ? Number(next) : null))}
        >
          <SelectTrigger aria-label="GitHub account" className="w-full">
            <SelectValue placeholder="Choose a GitHub account">{installation?.account}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {github.installations.map((candidate) => (
              <SelectItem key={candidate.id} value={String(candidate.id)}>
                {candidate.account}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
      {installation && (
        <RepositoryChecklist
          key={installation.id}
          repositories={installation.repositories}
          selected={value.repositoryIds}
          onChange={(repositoryIds) => onChange({ ...value, repositoryIds })}
          label={label}
        />
      )}
      <SegmentedControl
        ariaLabel="Access"
        value={value.access}
        onChange={(access) => onChange({ ...value, access })}
        options={githubAccessOptions(readOnlyReason)}
      />
      {readOnlyReason && (
        <p role="status" className="px-1 text-xs text-foreground-muted">
          {readOnlyReason}
        </p>
      )}
    </div>
  );
}
