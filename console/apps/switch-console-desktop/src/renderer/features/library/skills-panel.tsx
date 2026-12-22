import { ListToolbar } from '@switch-console/chat-ui/components/list-toolbar';
import {
  SkillAgentsPanel,
  type SkillMenuAction,
  SkillPageHeader,
  SkillPageShell,
  SkillSaveBar,
} from '@switch-console/chat-ui/components/skill-page-layout';
import type { SkillAttachPlaceKind } from '@switch-console/chat-ui/model/skill-attach-picker';
import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  type SkillLimits,
  utf8ByteLength,
} from '@switch-console/chat-ui/model/skill-files';
import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  slugifySkillTitle,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from '@switch-console/chat-ui/model/skill-frontmatter';
import type { SkillPanelAgent } from '@switch-console/chat-ui/model/skill-page';
import { Badge } from '@switch-console/chat-ui/primitives/badge';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@switch-console/chat-ui/primitives/dropdown-menu';
import { SegmentedControl } from '@switch-console/chat-ui/primitives/segmented-control';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowLeft,
  Bot,
  Copy,
  Lock,
  MoreVertical,
  Plus,
  RefreshCw,
  Snowflake,
  Sparkles,
  Trash2,
  Upload,
  Users,
} from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { passesTenantAdminInScope } from '@renderer/features/switch-servers/workspace-admin';
import type { ConfirmActionDialogArgs } from '@renderer/lib/components/confirm-action-dialog';
import { CONSOLE_PARTICIPANT_MARKS } from '@renderer/lib/components/participant-picker';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { SearchInput } from '@renderer/lib/ui/search-input';
import { isCloudMachine, type ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';
import type {
  LibrarySkillAttachedAgent,
  LibrarySkillDetail,
  LibrarySkillSummary,
  SkillScope,
} from '@shared/core/switch-servers/skills';
import {
  type EditableCompanionFile,
  filesMapFromRows,
  hasCompanionFileErrors,
  rowsFromFilesMap,
  SkillFilesEditor,
} from './skill-files-editor';
import { SkillImportDialog } from './skill-import-dialog';
import {
  invalidateSkills,
  isSkillNotFound,
  librarySkillsKey,
  skillDetailKey,
  skillDetailQueryOptions,
  skillsListKey,
  skillsScopeKey,
} from './skill-queries';
import { useConsoleSkillRoomsTab } from './skill-rooms';
import {
  cardAgentsText,
  isShared,
  keptPageText,
  othersAgents,
  othersText,
  readerDeliveryWarning,
  HIDDEN_GROUP_HEADING,
  HIDDEN_GROUP_TEXT,
  HIDDEN_PAGE_TEXT,
  DELETE_FOR_EVERYONE_LABEL,
  offersDeleteForEveryone,
  REMOVED_BY_ADMIN,
  removedPageText,
  removedText,
  SHARED_WHILE_OFF_TEXT,
  SHARING_OFF_LINE,
  SHARING_OFF_REASON,
  skillDate,
  skillOwnerName,
  skillOwnerSearchText,
} from './skill-sharing-model';
import {
  deleteQuestion,
  duplicateToLibrary,
  detachKeptQuestion,
  makePrivateQuestion,
  LoadFailure,
  RemovalNoticeLines,
  removeFromAgentQuestion,
  removeQuestion,
  shareQuestion,
  useSharingState,
  KeptBadge,
  SharedBadge,
  SkillCallout,
  SkillWhen,
} from './skill-sharing-parts';

/** The agent whose Skills section a skill's page was opened from, to go back to. */
export type SkillPageOrigin = { agentId: string; name: string };

const SCOPES = [
  { value: 'all', label: 'All' },
  { value: 'mine', label: 'Mine' },
] as const;

const SCOPE_INTRO: Record<SkillScope, string> = {
  all: 'Your skills, and skills people in the workspace share. Attach any of them to your agents.',
  mine: 'Skills you own. Share one to let everyone in the workspace attach it.',
};

/**
 * Resources → Skills tab: list, create, edit and delete your skills. Where the
 * server can share them (`sharing`), the list also holds the skills other
 * people share, and a skill's page follows whose it is: yours to change, or
 * someone else's to read, attach and duplicate.
 */
export function SkillsPanel({
  serverId,
  workspaceId,
  skillId,
  createNonce,
  importNonce = 0,
  resetNonce = 0,
  supportsImport = true,
  sharing = false,
  mineOnly = false,
  onMineOnlyChange,
  query: controlledQuery,
  onQueryChange,
  fromAgent,
}: {
  serverId: string;
  workspaceId: string | null;
  skillId: string | null;
  /** Incremented by the Resources page header's "New skill" button. */
  createNonce: number;
  /** Incremented by the Resources page header's "Import…" menu item. */
  importNonce?: number;
  /** Incremented when clicking the active Skills tab to return to the list. */
  resetNonce?: number;
  /** Whether the connected server speaks gateway-api >= 17. */
  supportsImport?: boolean;
  /** Whether the connected server can share skills. Without it this is the private-only tab. */
  sharing?: boolean;
  /** Whose skills the list shows. The page holds it, so it survives leaving the tab. */
  mineOnly?: boolean;
  onMineOnlyChange?: (mineOnly: boolean) => void;
  /** Optional controlled search query so it survives navigating into a skill and back. */
  query?: string;
  onQueryChange?: (query: string) => void;
  fromAgent?: SkillPageOrigin;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const confirm = useShowModal('confirmActionModal');
  const [uncontrolledQuery, setUncontrolledQuery] = useState('');
  const query = controlledQuery ?? uncontrolledQuery;
  const setQuery = onQueryChange ?? setUncontrolledQuery;
  const [actionError, setActionError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const lastCreateNonceRef = useRef(createNonce);
  const lastImportNonceRef = useRef(importNonce);
  const lastResetNonceRef = useRef(resetNonce);

  useEffect(() => {
    if (createNonce > lastCreateNonceRef.current) {
      lastCreateNonceRef.current = createNonce;
      setCreating(true);
      if (skillId) navigate('library', { serverId, kind: 'skills' });
    }
  }, [createNonce, navigate, serverId, skillId]);

  useEffect(() => {
    if (importNonce > lastImportNonceRef.current) {
      lastImportNonceRef.current = importNonce;
      setCreating(false);
      setImportOpen(true);
      if (skillId) navigate('library', { serverId, kind: 'skills' });
    }
  }, [importNonce, navigate, serverId, skillId]);

  useEffect(() => {
    if (resetNonce > lastResetNonceRef.current) {
      lastResetNonceRef.current = resetNonce;
      setCreating(false);
    }
  }, [resetNonce]);

  useEffect(() => {
    if (skillId) {
      setCreating(false);
    }
  }, [skillId]);

  const limitsQuery = useQuery({
    queryKey: ['skill-limits', workspaceId],
    queryFn: () => rpc.workspaces.getSkillLimits({ workspaceId: workspaceId as string }),
    staleTime: 60_000,
    enabled: supportsImport && workspaceId !== null,
  });
  const limits = limitsQuery.data ?? DEFAULT_SKILL_LIMITS;

  // A server that can't share is not asked for a scope: it lists the caller's own.
  const scope: SkillScope | null = sharing ? (mineOnly ? 'mine' : 'all') : null;
  const list = useQuery({
    // The Library also lists the copies the person keeps; the attach pickers never do.
    queryKey: scope ? librarySkillsKey(workspaceId ?? '', scope) : skillsListKey(workspaceId ?? ''),
    queryFn: () =>
      rpc.workspaces.listSkills({
        workspaceId: workspaceId as string,
        ...(scope ? { scope, includeKept: true } : {}),
      }),
    enabled: workspaceId !== null,
  });
  // With none of their own, what to say depends on whether anyone shares one.
  const ownNone = scope === 'mine' && list.isSuccess && list.data.length === 0;
  const everything = useQuery({
    queryKey: skillsScopeKey(workspaceId ?? '', 'all'),
    queryFn: () => rpc.workspaces.listSkills({ workspaceId: workspaceId as string, scope: 'all' }),
    enabled: workspaceId !== null && ownNone,
  });

  // Remove and the hidden list are whoever the server's `require_tenant_admin`
  // admits, Org Admins included.
  const admin = sharing && passesTenantAdminInScope(serverId);
  const { sharingOff, settingError, notices, noticesError, retry, dismissNotice } = useSharingState(
    workspaceId,
    sharing
  );
  // What sharing off hides, for an admin to look at and remove.
  const hiddenList = useQuery({
    queryKey: skillsScopeKey(workspaceId ?? '', 'hidden'),
    queryFn: () =>
      rpc.workspaces.listSkills({ workspaceId: workspaceId as string, scope: 'hidden' }),
    enabled: workspaceId !== null && admin && sharingOff,
  });

  const invalidateAll = async () => {
    if (!workspaceId) return;
    await invalidateSkills(queryClient, workspaceId);
  };

  const removeFromList = useMutation({
    mutationFn: (id: string) =>
      rpc.workspaces.deleteSkill({ workspaceId: workspaceId as string, skillId: id }),
    onSuccess: async () => {
      await invalidateAll();
    },
  });

  if (workspaceId === null) return null;

  if (skillId) {
    return (
      <SkillDetailView
        key={skillId}
        workspaceId={workspaceId}
        skillId={skillId}
        supportsImport={supportsImport}
        sharing={sharing}
        admin={admin}
        sharingOff={sharingOff}
        serverId={serverId}
        fromAgent={fromAgent}
        onBack={() => navigate('library', { serverId, kind: 'skills' })}
        onChanged={invalidateAll}
      />
    );
  }

  if (creating) {
    return (
      <SkillEditor
        heading="New skill"
        submitLabel="Create skill"
        supportsFiles={supportsImport}
        limits={limits}
        onBack={() => setCreating(false)}
        onSubmit={async (values) => {
          const created = await rpc.workspaces.createSkill({ workspaceId, input: values });
          await invalidateAll();
          appState.navigation.setLeaveGuard(null);
          setCreating(false);
          navigate('library', { serverId, kind: 'skills', skillId: created.id });
        }}
      />
    );
  }

  const skills = list.data ?? [];
  const q = query.trim().toLowerCase();
  const shown = q
    ? skills.filter(
        (s) =>
          s.title.toLowerCase().includes(q) ||
          s.slug.toLowerCase().includes(q) ||
          s.description.toLowerCase().includes(q) ||
          (sharing && skillOwnerSearchText(s).includes(q))
      )
    : skills;

  // What the card menu starts: the dialog stays up while it runs, and a
  // failure is said above the list once it closes.
  const act = async (work: () => Promise<unknown>, failed: string) => {
    setActionError(null);
    try {
      await work();
    } catch (err) {
      setActionError(failureText(err, failed));
    } finally {
      await invalidateAll();
    }
  };
  const askShare = (skill: LibrarySkillSummary) =>
    confirm({
      ...shareQuestion(skill),
      run: () =>
        act(
          () => rpc.workspaces.shareSkill({ workspaceId, skillId: skill.id }),
          'Could not share the skill.'
        ),
    });
  const askMakePrivate = (skill: LibrarySkillSummary) => {
    const run = () =>
      act(
        () => rpc.workspaces.unshareSkill({ workspaceId, skillId: skill.id }),
        'Could not make the skill private.'
      );
    const question = makePrivateQuestion(skill);
    if (question) confirm({ ...question, run });
    else void run();
  };

  const askRemove = (skill: LibrarySkillSummary) =>
    void askRemoveFromWorkspace(workspaceId, skill, confirm, setActionError, invalidateAll);

  const askDeleteSkill = (skill: LibrarySkillSummary) => {
    if (sharing) {
      confirm({
        ...deleteQuestion(skill),
        run: () =>
          act(
            () => rpc.workspaces.deleteSkill({ workspaceId, skillId: skill.id }),
            'Could not delete skill.'
          ),
      });
      return;
    }
    removeFromList.reset();
    confirm({
      ...deleteQuestion(skill),
      onSuccess: () => removeFromList.mutate(skill.id),
    });
  };

  const failure = sharing
    ? actionError
    : removeFromList.isError
      ? failureText(removeFromList.error, 'Could not delete skill.')
      : null;
  const search = (
    <SearchInput
      containerClassName={sharing ? 'w-full' : undefined}
      value={query}
      onChange={(e) => setQuery(e.target.value)}
      placeholder="Search skills…"
      className="h-8"
    />
  );
  // Someone with no skills of their own is pointed at the ones other people share.
  const othersShare = ownNone && (everything.data?.length ?? 0) > 0;
  const now = new Date();

  return (
    <div className="flex flex-col gap-4">
      {scope ? (
        <ListToolbar
          scope={
            <SegmentedControl
              ariaLabel="Whose skills"
              value={scope}
              onChange={(next) => onMineOnlyChange?.(next === 'mine')}
              options={SCOPES}
            />
          }
          search={search}
        />
      ) : (
        search
      )}
      <p className="text-xs text-foreground-muted">
        {scope ? SCOPE_INTRO[scope] : 'Private skills you can attach to your agents.'}
      </p>

      {failure && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {failure}
        </div>
      )}
      {settingError && <LoadFailure message={settingError} onRetry={retry} />}
      {noticesError && <LoadFailure message={noticesError} onRetry={retry} />}
      <RemovalNoticeLines notices={notices} now={now} onDismiss={dismissNotice} />
      {sharingOff && <SkillCallout icon={Lock}>{SHARING_OFF_LINE}</SkillCallout>}
      {admin && sharingOff && hiddenList.isError && (
        <LoadFailure
          message={failureText(hiddenList.error, 'Could not load the skills sharing off hides.')}
          onRetry={() => void hiddenList.refetch()}
        />
      )}

      {list.isError ? (
        <div className="flex flex-col items-start gap-2 rounded-[11px] border border-border px-4 py-4">
          <p className="text-sm text-foreground-muted">
            {failureText(list.error, 'Could not load skills.')}
          </p>
          <Button size="sm" variant="outline" onClick={() => void list.refetch()}>
            Try again
          </Button>
        </div>
      ) : list.isLoading || (ownNone && everything.isLoading) ? (
        <p className="py-2 text-sm text-foreground-muted">Loading…</p>
      ) : shown.length === 0 ? (
        skills.length === 0 ? (
          <div className="flex flex-col items-start gap-3 rounded-[11px] border border-dashed border-border px-4 py-5">
            <p className="text-sm text-foreground-muted">
              {othersShare
                ? 'You have no skills yet. Write one, or attach a shared skill from All.'
                : 'No skills here yet. Write a reusable skill and attach it to any of your managed agents.'}
            </p>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="outline" onClick={() => setCreating(true)}>
                <Plus className="size-3.5" />
                New skill
              </Button>
              {supportsImport && (
                <Button size="sm" variant="outline" onClick={() => setImportOpen(true)}>
                  <Upload className="size-3.5" />
                  Import…
                </Button>
              )}
            </div>
          </div>
        ) : (
          <p className="py-2 text-sm text-foreground-muted">No skill matches.</p>
        )
      ) : (
        <div
          role="list"
          aria-label="Skills"
          className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-[14px]"
        >
          {shown.map((skill: LibrarySkillSummary) => (
            <SkillCard
              key={skill.id}
              skill={skill}
              sharing={sharing}
              // As the other tabs do: "Yours" marks your cards among everyone's.
              showYours={sharing ? scope === 'all' && skill.canEdit : true}
              now={now}
              onOpen={() => navigate('library', { serverId, kind: 'skills', skillId: skill.id })}
              onShare={() => askShare(skill)}
              onMakePrivate={() => askMakePrivate(skill)}
              onDelete={() => askDeleteSkill(skill)}
              shareBlocked={sharingOff}
              onRemove={
                admin && offersDeleteForEveryone(skill) ? () => askRemove(skill) : undefined
              }
            />
          ))}
        </div>
      )}
      {admin && sharingOff && (hiddenList.data?.length ?? 0) > 0 && (
        <section aria-label={HIDDEN_GROUP_HEADING} className="flex flex-col gap-2">
          <h3 className="text-sm font-medium text-foreground">{HIDDEN_GROUP_HEADING}</h3>
          <p className="text-xs text-foreground-muted">{HIDDEN_GROUP_TEXT}</p>
          <div className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-[14px]">
            {(hiddenList.data ?? []).map((skill) => (
              <SkillCard
                key={skill.id}
                skill={skill}
                sharing={sharing}
                showYours={false}
                now={now}
                onOpen={() => navigate('library', { serverId, kind: 'skills', skillId: skill.id })}
                onShare={() => undefined}
                onMakePrivate={() => undefined}
                onDelete={() => undefined}
                shareBlocked
                onRemove={() => askRemove(skill)}
              />
            ))}
          </div>
        </section>
      )}
      {importOpen && (
        <SkillImportDialog
          workspaceId={workspaceId}
          onClose={() => setImportOpen(false)}
          onImported={async (created) => {
            await invalidateAll();
            setImportOpen(false);
            navigate('library', { serverId, kind: 'skills', skillId: created.id });
          }}
          onReimported={async (updated) => {
            await invalidateAll();
            setImportOpen(false);
            navigate('library', { serverId, kind: 'skills', skillId: updated.id });
          }}
        />
      )}
    </div>
  );
}

/**
 * One skill in the list. Yours carries the menu; someone else's is only opened,
 * and says whose it is and when it last changed.
 */
function SkillCard({
  skill,
  sharing,
  showYours,
  now,
  onOpen,
  onShare,
  onMakePrivate,
  onDelete,
  shareBlocked = false,
  onRemove,
}: {
  skill: LibrarySkillSummary;
  sharing: boolean;
  showYours: boolean;
  now: Date;
  onOpen: () => void;
  onShare: () => void;
  onMakePrivate: () => void;
  onDelete: () => void;
  /** The workspace has sharing off: Share is offered greyed out, with why. */
  shareBlocked?: boolean;
  /** For a workspace admin on a shared skill: "Delete for everyone…". */
  onRemove?: () => void;
}) {
  const mine = skill.canEdit;
  const shared = isShared(skill);
  // A copy the person keeps of a skill someone stopped sharing.
  const kept = skill.kept;
  return (
    <div
      role="listitem"
      data-skill-card={skill.id}
      className="group relative flex h-full min-h-[150px] flex-col rounded-[11px] border border-border bg-background transition-colors hover:border-border-1"
    >
      <button
        type="button"
        aria-label={`Open ${skill.title}`}
        className="focus-visible:ring-ring absolute inset-0 cursor-pointer rounded-[11px] focus-visible:ring-2 focus-visible:outline-none"
        onClick={onOpen}
      />
      <div className="pointer-events-none flex flex-1 flex-col gap-2 p-4">
        <div className={`flex items-center gap-2 ${mine || onRemove ? 'pr-8' : ''}`}>
          <Sparkles className="size-4.5 shrink-0 text-foreground-muted" />
          <h3 className="min-w-0 truncate font-medium text-foreground">{skill.title}</h3>
          {showYours && <Badge variant="secondary">Yours</Badge>}
          {skill.deliveryWarning && (
            <Badge
              variant="outline"
              className="border-amber-500/50 bg-amber-500/10 text-amber-800 emdark:text-amber-200"
            >
              Header error
            </Badge>
          )}
        </div>
        <p className="line-clamp-2 text-sm text-foreground-muted">
          {skill.description || <span className="italic">No description.</span>}
        </p>
        <p className="flex min-w-0 items-center gap-1 text-xs text-foreground-muted">
          <span className="truncate font-mono">{skill.slug}</span>
          <span aria-hidden>·</span>
          {/* The badge marks your own reach; someone else's skill just says it. */}
          {kept ? (
            <KeptBadge />
          ) : !shared ? (
            <span>Private</span>
          ) : mine ? (
            <SharedBadge mine />
          ) : (
            <span>Shared</span>
          )}
          {sharing && skill.hasScripts && (
            <>
              <span aria-hidden>·</span>
              <span className="shrink-0">includes scripts</span>
            </>
          )}
        </p>
        <div className="mt-auto flex flex-col gap-1.5 border-t border-border pt-2.5 text-xs text-foreground-muted">
          {/* Wraps rather than cuts off: when it changed is what matters here. */}
          <span>
            {kept ? (
              <>
                From {skillOwnerName(kept)} · version from {skillDate(skill.updatedAt, now)}
              </>
            ) : mine ? (
              'Owned by you'
            ) : (
              <>
                Owned by {skillOwnerName(skill)} · updated{' '}
                <SkillWhen iso={skill.updatedAt} now={now} />
              </>
            )}
          </span>
          <span className="flex items-center gap-1">
            <Bot className="size-3.5 shrink-0" />
            {cardAgentsText(skill)}
          </span>
        </div>
      </div>
      {(mine || onRemove) && (
        <div className="absolute top-2.5 right-2.5">
          <DropdownMenu>
            <DropdownMenuTrigger
              render={
                <Button
                  variant="ghost"
                  size="sm"
                  className="size-7 p-0"
                  aria-label={`${skill.title} actions`}
                >
                  <MoreVertical className="size-4" />
                </Button>
              }
            />
            <DropdownMenuContent align="end" className="w-max whitespace-nowrap">
              {sharing &&
                mine &&
                (shared ? (
                  <DropdownMenuItem onClick={onMakePrivate}>
                    <Lock className="size-4" />
                    Make private…
                  </DropdownMenuItem>
                ) : (
                  <DropdownMenuItem
                    onClick={onShare}
                    disabled={shareBlocked}
                    title={shareBlocked ? SHARING_OFF_REASON : undefined}
                  >
                    <Users className="size-4" />
                    {shareBlocked ? `Share… (${SHARING_OFF_REASON})` : 'Share…'}
                  </DropdownMenuItem>
                ))}
              {onRemove && (
                <DropdownMenuItem variant="destructive" onClick={onRemove}>
                  <Trash2 className="size-4" />
                  {DELETE_FOR_EVERYONE_LABEL}
                </DropdownMenuItem>
              )}
              {mine && (
                <DropdownMenuItem variant="destructive" onClick={onDelete}>
                  <Trash2 className="size-4" />
                  Delete…
                </DropdownMenuItem>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      )}
    </div>
  );
}

/**
 * Ask a workspace admin before removing a shared skill from the workspace,
 * with the counts the server gives, then remove it and say what happened.
 * A failure, a 403 included, is said where `fail` puts it.
 */
// One removal question at a time: a second click while the counts load asks nothing.
let removalAsking = false;

async function askRemoveFromWorkspace(
  workspaceId: string,
  skill: Pick<LibrarySkillSummary, 'id' | 'title'>,
  confirm: (args: ConfirmActionDialogArgs & { onSuccess?: () => void }) => void,
  fail: (message: string | null) => void,
  changed: () => Promise<void>,
  done?: () => void
): Promise<void> {
  if (removalAsking) return;
  removalAsking = true;
  fail(null);
  let preview;
  try {
    preview = await rpc.workspaces.previewSkillRemoval({ workspaceId, skillId: skill.id });
  } catch (err) {
    fail(failureText(err, 'Could not delete the skill.'));
    return;
  } finally {
    removalAsking = false;
  }
  confirm({
    ...removeQuestion(preview),
    run: async () => {
      try {
        const result = await rpc.workspaces.removeSkillFromWorkspace({
          workspaceId,
          skillId: skill.id,
        });
        toast({ title: removedText(preview.title, result) });
        done?.();
      } catch (err) {
        fail(failureText(err, 'Could not delete the skill.'));
      } finally {
        await changed();
      }
    },
  });
}

type SkillVisibility = LibrarySkillSummary['readVisibility'];

const ERROR_BOX =
  'rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive';

function placeKindFor(agent: ManagedAgentView | undefined): SkillAttachPlaceKind {
  if (agent?.machine && isCloudMachine(agent.machine)) return 'cloud';
  if (agent?.machine?.kind === 'console') return 'console';
  return 'controller';
}

function providerLabelFor(agent: ManagedAgentView | undefined): string {
  return providerDisplayName(agent?.definition?.provider) ?? '';
}

function toPanelAgents(
  attached: readonly LibrarySkillAttachedAgent[],
  managed: readonly ManagedAgentView[]
): SkillPanelAgent[] {
  const byId = new Map(managed.map((each) => [each.agentId, each]));
  return attached.map((each) => {
    const view = byId.get(each.id);
    const oldController =
      each.controllerSupportsSkills === false || view?.controllerSupportsSkills === false;
    return {
      id: each.id,
      name: each.displayName || each.name,
      iconUrl: view?.iconUrl ?? null,
      provider: providerLabelFor(view),
      placeName: view?.machine?.name ?? null,
      placeKind: placeKindFor(view),
      oldController,
    };
  });
}

function SkillDetailView({
  serverId,
  workspaceId,
  skillId,
  supportsImport = true,
  sharing = false,
  admin = false,
  sharingOff = false,
  fromAgent,
  onBack,
  onChanged,
}: {
  serverId: string;
  workspaceId: string;
  skillId: string;
  supportsImport?: boolean;
  sharing?: boolean;
  /** The caller administers the workspace: Delete for everyone on a shared skill. */
  admin?: boolean;
  /** The workspace has sharing off. */
  sharingOff?: boolean;
  fromAgent?: SkillPageOrigin;
  onBack: () => void;
  onChanged: () => Promise<void>;
}) {
  const queryClient = useQueryClient();
  const { notices } = useSharingState(workspaceId, sharing);
  const detail = useQuery(skillDetailQueryOptions(workspaceId, skillId));
  const roomsTab = useConsoleSkillRoomsTab(workspaceId, detail.data);
  const limitsQuery = useQuery({
    queryKey: ['skill-limits', workspaceId],
    queryFn: () => rpc.workspaces.getSkillLimits({ workspaceId: workspaceId as string }),
    staleTime: 60_000,
    enabled: supportsImport && workspaceId !== null,
  });
  const limits = limitsQuery.data ?? DEFAULT_SKILL_LIMITS;
  const [reimportOpen, setReimportOpen] = useState(false);
  const [reimportNonce, setReimportNonce] = useState(0);
  const [hasUnsavedEdits, setHasUnsavedEdits] = useState(false);
  // Set when an attach or a duplicate found the skill is no longer shared.
  const [gone, setGone] = useState(false);
  // The visibility being applied, while the call is out.
  const [switching, setSwitching] = useState<SkillVisibility | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [removingAgentId, setRemovingAgentId] = useState<string | null>(null);
  const [removeAgentError, setRemoveAgentError] = useState<string | null>(null);
  const panelRef = useRef<HTMLElement>(null);
  const managed = useManagedAgents(serverId);
  const confirm = useShowModal('confirmActionModal');
  const attach = useShowModal('attachSkillModal');

  const handleOpenReimport = () => {
    if (!hasUnsavedEdits) {
      setReimportOpen(true);
      return;
    }
    confirm({
      title: 'Discard unsaved edits?',
      description: 'You have unsaved changes to this skill. Re-importing will discard them.',
      cancelLabel: 'Stay',
      confirmLabel: 'Discard and re-import',
      onSuccess: () => {
        setReimportOpen(true);
      },
    });
  };

  if (sharing && (gone || (detail.isError && isSkillNotFound(detail.error)))) {
    // Removed by an admin says so; anything else may simply be private now.
    const removed = notices.find((notice) => notice.skillId === skillId);
    return (
      <div className="flex flex-col gap-3">
        <Button variant="ghost" size="sm" className="w-fit" onClick={onBack}>
          <ArrowLeft className="size-4" />
          Back to skills
        </Button>
        <div className="rounded-[11px] border border-dashed border-border px-4 py-5 text-sm text-foreground-muted">
          {removed ? (
            <>
              <p className="font-medium text-foreground">{REMOVED_BY_ADMIN}</p>
              <p className="mt-1">{removedPageText(removed.removedAt, new Date())}</p>
            </>
          ) : (
            "This skill isn't available. Its owner may have stopped sharing it."
          )}
        </div>
      </div>
    );
  }
  if (detail.isLoading) {
    return <div className="text-muted-foreground py-10 text-center text-sm">Loading skill…</div>;
  }
  if (detail.isError || !detail.data) {
    return (
      <div className="flex flex-col gap-3">
        <Button variant="ghost" size="sm" className="w-fit" onClick={onBack}>
          <ArrowLeft className="size-4" />
          Back to skills
        </Button>
        <div className={ERROR_BOX}>
          {detail.isError ? failureText(detail.error, 'Could not load skill.') : 'Skill not found.'}
        </div>
      </div>
    );
  }

  const skill = detail.data;
  if (sharing && (skill.kept || !skill.canEdit)) {
    return (
      <ReadOnlySkillPage
        serverId={serverId}
        workspaceId={workspaceId}
        skill={skill}
        limits={limits}
        supportsFiles={supportsImport}
        fromAgent={fromAgent}
        admin={admin}
        onBack={onBack}
        onGone={() => setGone(true)}
        onChanged={onChanged}
      />
    );
  }

  const shared = sharing && isShared(skill);
  const askRemove = () =>
    void askRemoveFromWorkspace(workspaceId, skill, confirm, setActionError, onChanged, () => {
      appState.navigation.setLeaveGuard(null);
      onBack();
    });
  const now = new Date();

  // Sharing is applied on its own, apart from Save: it doesn't touch the
  // content, so what is being edited stays as it is.
  const changeVisibility = async (next: SkillVisibility) => {
    setActionError(null);
    setSwitching(next);
    try {
      const updated =
        next === 'public'
          ? await rpc.workspaces.shareSkill({ workspaceId, skillId })
          : await rpc.workspaces.unshareSkill({ workspaceId, skillId });
      queryClient.setQueryData(skillDetailKey(workspaceId, skillId), updated);
      setRemoveAgentError(null);
      await onChanged();
    } catch (err) {
      setActionError(
        failureText(
          err,
          next === 'public' ? 'Could not share the skill.' : 'Could not make the skill private.'
        )
      );
    } finally {
      setSwitching(null);
    }
  };
  const askVisibility = (next: SkillVisibility) => {
    if (next === skill.readVisibility || switching !== null) return;
    if (next === 'public') {
      confirm({ ...shareQuestion(skill), run: () => changeVisibility('public') });
      return;
    }
    const question = makePrivateQuestion(skill);
    if (question) confirm({ ...question, run: () => changeVisibility('private') });
    else void changeVisibility('private');
  };
  const askDelete = () =>
    confirm({
      ...deleteQuestion(skill),
      run: async () => {
        setActionError(null);
        try {
          await rpc.workspaces.deleteSkill({ workspaceId, skillId });
        } catch (err) {
          setActionError(failureText(err, 'Could not delete skill.'));
          return;
        }
        // Leave first: the page of a skill that is gone has nothing to show.
        appState.navigation.setLeaveGuard(null);
        onBack();
        await onChanged();
      },
    });

  const openAttachPicker = () =>
    attach({
      serverId,
      workspaceId,
      skill,
      onSuccess: (result) => {
        setRemoveAgentError(null);
        if (result === 'gone') {
          appState.navigation.setLeaveGuard(null);
          onBack();
        }
        void onChanged();
      },
    });

  const handleDetachAgent = async (agent: SkillPanelAgent) => {
    setRemoveAgentError(null);
    setRemovingAgentId(agent.id);
    try {
      await rpc.workspaces.detachAgentSkill({
        workspaceId,
        agentId: agent.id,
        skillId: skill.id,
      });
      await onChanged();
    } catch (err) {
      setRemoveAgentError(failureText(err, `Could not remove from ${agent.name}.`));
    } finally {
      setRemovingAgentId(null);
    }
  };

  const askDetachAgent = (agent: SkillPanelAgent) =>
    confirm({
      ...removeFromAgentQuestion(skill, agent.name),
      run: () => handleDetachAgent(agent),
    });

  const panelAgents = toPanelAgents(skill.attachedAgents, managed.data ?? []);
  const menuActions: SkillMenuAction[] = [
    ...(supportsImport
      ? [
          {
            id: 'reimport',
            label: 'Re-import…',
            icon: <RefreshCw className="size-4" />,
            onSelect: handleOpenReimport,
          },
        ]
      : []),
    {
      id: 'delete',
      label: 'Delete skill',
      icon: <Trash2 className="size-4" />,
      destructive: true,
      separatorBefore: supportsImport,
      onSelect: askDelete,
    },
    ...(admin && shared && offersDeleteForEveryone(skill)
      ? [
          {
            id: 'remove-everyone',
            label: DELETE_FOR_EVERYONE_LABEL,
            icon: <Trash2 className="size-4" />,
            destructive: true,
            onSelect: askRemove,
          },
        ]
      : []),
  ];

  const meta = (
    <span>
      Owned by you · updated <SkillWhen iso={skill.updatedAt} now={now} />
      {skill.hasScripts && (
        <>
          {' · '}
          <strong className="font-medium text-foreground">includes scripts</strong>
        </>
      )}
    </span>
  );

  return (
    <>
      <SkillPageShell
        header={
          <SkillPageHeader
            backLabel="Skills"
            onBack={onBack}
            title={skill.title}
            slug={skill.slug}
            badges={shared ? <SharedBadge /> : undefined}
            meta={meta}
            attachedCount={panelAgents.length}
            attachedRooms={roomsTab?.count}
            onJumpToAgents={() =>
              panelRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
            }
            actions={
              sharing ? (
                <SegmentedControl
                  ariaLabel="Who can use this skill"
                  value={skill.readVisibility}
                  onChange={askVisibility}
                  options={[
                    {
                      value: 'private',
                      label: 'Private',
                      icon: Lock,
                      disabled: switching !== null,
                      busy: switching === 'private',
                    },
                    {
                      value: 'public',
                      label: 'Shared',
                      icon: Users,
                      // Off, a private skill can't be shared; one already shared
                      // can still be made private.
                      disabled: switching !== null || (sharingOff && !shared),
                      busy: switching === 'public',
                    },
                  ]}
                />
              ) : undefined
            }
            menuActions={menuActions}
          />
        }
        details={
          <div className="flex flex-col gap-4">
            {actionError && <div className={ERROR_BOX}>{actionError}</div>}
            <SkillEditor
              key={`${skill.id}-${reimportNonce}`}
              hideHeader
              heading={skill.title}
              notice={
                sharing ? (
                  <>
                    {shared && sharingOff && (
                      <SkillCallout icon={Lock}>{SHARED_WHILE_OFF_TEXT}</SkillCallout>
                    )}
                    {shared && !sharingOff && (
                      <SkillCallout icon={Users}>
                        Everyone in the workspace can see this skill and attach it to their agents.
                        Only you and your agents can change it.{' '}
                        <strong>Changes you save reach their agents too</strong>
                        {skill.hasScripts ? ', scripts included.' : '.'}
                      </SkillCallout>
                    )}
                    {!shared && sharingOff && (
                      <p className="text-xs text-foreground-muted">{SHARING_OFF_REASON}</p>
                    )}
                  </>
                ) : undefined
              }
              lockedSlug={shared ? skill.slug : undefined}
              submitLabel="Save changes"
              supportsFiles={supportsImport}
              limits={limits}
              deliveryWarning={skill.deliveryWarning}
              onDirtyChange={setHasUnsavedEdits}
              initial={{
                slug: skill.slug,
                title: skill.title,
                description: skill.description,
                content: skill.content,
                files: skill.files,
              }}
              onBack={onBack}
              onSubmit={async (values) => {
                const changes: {
                  slug?: string;
                  title?: string;
                  description?: string;
                  content?: string;
                  files?: Record<string, string>;
                } = {};
                if (values.slug !== skill.slug) changes.slug = values.slug;
                if (values.title !== skill.title) changes.title = values.title;
                if (values.description !== skill.description)
                  changes.description = values.description;
                let syncedInitial = skill.content;
                if (values.slug.trim()) {
                  syncedInitial = setFrontmatterKeyInPlace(
                    syncedInitial,
                    'name',
                    values.slug.trim()
                  );
                }
                if (values.description.trim()) {
                  syncedInitial = setFrontmatterKeyInPlace(
                    syncedInitial,
                    'description',
                    values.description.trim()
                  );
                }
                if (values.content !== skill.content && values.content !== syncedInitial) {
                  changes.content = values.content;
                }
                if (values.files !== undefined) {
                  const prevFiles = skill.files ?? {};
                  const nextKeys = Object.keys(values.files);
                  const prevKeys = Object.keys(prevFiles);
                  const filesChanged =
                    nextKeys.length !== prevKeys.length ||
                    nextKeys.some((k) => values.files?.[k] !== prevFiles[k]);
                  if (filesChanged) changes.files = values.files;
                }
                await rpc.workspaces.updateSkill({ workspaceId, skillId, changes });
                setRemoveAgentError(null);
                await onChanged();
              }}
            />
          </div>
        }
        panel={
          <SkillAgentsPanel
            panelRef={panelRef}
            agents={panelAgents}
            canAttach
            onOpenAttach={openAttachPicker}
            onRemoveAgent={askDetachAgent}
            removingAgentId={removingAgentId}
            removeError={removeAgentError}
            detailsError={managed.isError ? 'Could not load machine details.' : null}
            emptyText="None of your agents have this skill yet."
            othersFooter={
              shared ? (
                othersAgents(skill) > 0 ? (
                  <>
                    Other people&apos;s agents:{' '}
                    <strong className="font-medium text-foreground">
                      {othersText(skill, { other: false })}
                    </strong>
                  </>
                ) : (
                  'No one else has attached it yet.'
                )
              ) : undefined
            }
            serverId={serverId}
            vocabulary="machine"
            marks={CONSOLE_PARTICIPANT_MARKS}
            roomsTab={roomsTab}
          />
        }
      />
      {reimportOpen && (
        <SkillImportDialog
          workspaceId={workspaceId}
          reimportTarget={{
            id: skill.id,
            title: skill.title,
            slug: skill.slug,
          }}
          onClose={() => setReimportOpen(false)}
          onReimported={async () => {
            setHasUnsavedEdits(false);
            await onChanged();
            setReimportNonce((n) => n + 1);
            setReimportOpen(false);
          }}
        />
      )}
    </>
  );
}

/**
 * A skill the caller can read but not change: one someone else shares, or a
 * copy kept after its skill stopped being shared. Nothing here edits, so there
 * is nothing to save and nothing to guard on leaving.
 */
function ReadOnlySkillPage({
  serverId,
  workspaceId,
  skill,
  limits,
  supportsFiles,
  fromAgent,
  admin = false,
  onBack,
  onGone,
  onChanged,
}: {
  serverId: string;
  workspaceId: string;
  skill: LibrarySkillDetail;
  limits: SkillLimits;
  supportsFiles: boolean;
  fromAgent?: SkillPageOrigin;
  /** The caller administers the workspace: Delete for everyone on a shared skill. */
  admin?: boolean;
  onBack: () => void;
  /** The skill turned out to be no longer shared. */
  onGone: () => void;
  onChanged: () => Promise<void>;
}) {
  const { navigate } = useNavigate();
  const queryClient = useQueryClient();
  const attach = useShowModal('attachSkillModal');
  const [duplicating, setDuplicating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [removingAgentId, setRemovingAgentId] = useState<string | null>(null);
  const [removeAgentError, setRemoveAgentError] = useState<string | null>(null);
  const panelRef = useRef<HTMLElement>(null);
  const managed = useManagedAgents(serverId);
  const roomsTab = useConsoleSkillRoomsTab(workspaceId, skill);
  const now = new Date();
  const kept = skill.kept;
  // Seen only because the caller is an admin and sharing is off: Remove is all.
  const hidden = skill.hiddenBySharingOff;
  // A kept copy belongs to whoever holds it; the skill it came from was someone else's.
  const owner = skillOwnerName(kept ?? skill);
  const confirm = useShowModal('confirmActionModal');
  const askRemove = () =>
    void askRemoveFromWorkspace(workspaceId, skill, confirm, setError, onChanged, onBack);
  // A kept copy can't be attached again, so detaching it asks first; off its
  // last agent it is gone, and so is this page.
  const askDetachKept = (agent: SkillPanelAgent) =>
    confirm({
      ...detachKeptQuestion({ ...skill, attachedAgentsCount: skill.attachedAgents.length }),
      run: async () => {
        setError(null);
        try {
          await rpc.workspaces.detachAgentSkill({
            workspaceId,
            agentId: agent.id,
            skillId: skill.id,
          });
        } catch (err) {
          setError(failureText(err, 'Could not detach skill.'));
          return;
        }
        if (skill.attachedAgents.length <= 1) onBack();
        await onChanged();
      },
    });

  const handleDetachAgent = async (agent: SkillPanelAgent) => {
    setRemoveAgentError(null);
    setRemovingAgentId(agent.id);
    try {
      await rpc.workspaces.detachAgentSkill({
        workspaceId,
        agentId: agent.id,
        skillId: skill.id,
      });
      await onChanged();
    } catch (err) {
      setRemoveAgentError(failureText(err, `Could not remove from ${agent.name}.`));
    } finally {
      setRemovingAgentId(null);
    }
  };

  const duplicate = async () => {
    setError(null);
    setDuplicating(true);
    try {
      const copy = await duplicateToLibrary(queryClient, workspaceId, skill);
      navigate('library', { serverId, kind: 'skills', skillId: copy.id });
    } catch (err) {
      if (isSkillNotFound(err)) onGone();
      else setError(failureText(err, 'Could not duplicate the skill.'));
      setDuplicating(false);
    }
  };

  const openAttachPicker = () =>
    attach({
      serverId,
      workspaceId,
      skill,
      onSuccess: (result) => {
        if (result === 'gone') onGone();
        else {
          setRemoveAgentError(null);
          void onChanged();
        }
      },
    });

  const duplicateButton = (
    <Button
      type="button"
      variant={kept ? 'default' : 'outline'}
      size="sm"
      disabled={duplicating}
      onClick={() => void duplicate()}
    >
      <Copy className="size-3.5" />
      {duplicating ? 'Duplicating…' : 'Duplicate to my Library'}
    </Button>
  );
  const toAgent = kept ? fromAgent : undefined;
  const askDetachAgent = (agent: SkillPanelAgent) =>
    confirm({
      ...removeFromAgentQuestion(skill, agent.name),
      run: () => handleDetachAgent(agent),
    });

  const panelAgents = toPanelAgents(skill.attachedAgents, managed.data ?? []);
  const handleBack = toAgent
    ? () =>
        navigate('managedAgent', {
          serverId,
          agentId: toAgent.agentId,
          name: toAgent.name,
          section: 'skills',
        })
    : onBack;
  const menuActions: SkillMenuAction[] =
    admin && !kept
      ? [
          {
            id: 'remove-everyone',
            label: DELETE_FOR_EVERYONE_LABEL,
            icon: <Trash2 className="size-4" />,
            destructive: true,
            onSelect: askRemove,
          },
        ]
      : [];

  return (
    <SkillPageShell
      header={
        <SkillPageHeader
          backLabel={toAgent ? `Back to ${toAgent.name}` : 'Skills'}
          onBack={handleBack}
          title={skill.title}
          slug={skill.slug}
          badges={kept ? <KeptBadge /> : <SharedBadge />}
          attachedRooms={roomsTab?.count}
          meta={
            kept ? (
              <span>
                Owned by {owner} · version from {skillDate(skill.updatedAt, now)}
              </span>
            ) : (
              <span>
                By {owner} · updated <SkillWhen iso={skill.updatedAt} now={now} />
                {skill.hasScripts && (
                  <>
                    {' · '}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
              </span>
            )
          }
          attachedCount={panelAgents.length}
          onJumpToAgents={() =>
            panelRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
          }
          actions={!hidden ? duplicateButton : undefined}
          menuActions={menuActions}
        />
      }
      details={
        <SkillEditor
          key={skill.id}
          readOnly
          hideHeader
          heading={skill.title}
          onBack={handleBack}
          notice={
            <>
              {error && <div className={ERROR_BOX}>{error}</div>}
              {hidden ? (
                <SkillCallout icon={Lock}>{HIDDEN_PAGE_TEXT}</SkillCallout>
              ) : kept ? (
                <SkillCallout icon={Snowflake} tone="amber">
                  <strong>No longer updated.</strong> {keptPageText(kept, now)}
                </SkillCallout>
              ) : (
                <SkillCallout icon={Lock}>
                  Only {owner} can change this skill. Your agents get the updates automatically. To
                  make your own version, duplicate it.
                </SkillCallout>
              )}
            </>
          }
          filesNote={
            skill.hasScripts ? "Includes scripts that run on agents it's attached to." : undefined
          }
          supportsFiles={supportsFiles}
          limits={limits}
          deliveryWarning={skill.deliveryWarning ? readerDeliveryWarning(skill) : null}
          initial={{
            slug: skill.slug,
            title: skill.title,
            description: skill.description,
            content: skill.content,
            files: skill.files,
          }}
        />
      }
      panel={
        <SkillAgentsPanel
          panelRef={panelRef}
          heading={kept ? 'Your agents with this version' : 'Agents with this skill'}
          agents={panelAgents}
          canAttach={!kept && !hidden}
          onOpenAttach={openAttachPicker}
          onRemoveAgent={kept ? askDetachKept : askDetachAgent}
          removingAgentId={removingAgentId}
          removeError={removeAgentError}
          detailsError={managed.isError ? 'Could not load machine details.' : null}
          emptyText={
            kept || hidden
              ? 'None of your agents have this skill.'
              : `None of your agents have this skill yet. Attach it and they get ${owner}'s updates automatically.`
          }
          serverId={serverId}
          vocabulary="machine"
          marks={CONSOLE_PARTICIPANT_MARKS}
          roomsTab={roomsTab}
        />
      }
    />
  );
}

type SkillValues = {
  slug: string;
  title: string;
  description: string;
  content: string;
  files?: Record<string, string>;
};

function filesMapsEqual(a: Record<string, string>, b: Record<string, string>): boolean {
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  return keysA.every((key) => b[key] === a[key]);
}

function SkillEditor({
  heading,
  hideHeader = false,
  notice,
  backLabel = 'Back to skills',
  submitLabel,
  supportsFiles = true,
  limits = DEFAULT_SKILL_LIMITS,
  deliveryWarning,
  initial,
  lockedSlug,
  readOnly = false,
  filesNote,
  onDirtyChange,
  onBack,
  onSubmit,
}: {
  heading: string;
  /** Omit the editor's own back/title bar when `SkillPageHeader` renders it above. */
  hideHeader?: boolean;
  /** Between the heading and the fields: what sharing means for this skill. */
  notice?: ReactNode;
  backLabel?: string;
  submitLabel?: string;
  supportsFiles?: boolean;
  limits?: SkillLimits;
  deliveryWarning?: string | null;
  initial?: SkillValues;
  /**
   * The short name while the skill is shared. It is the skill's name on other
   * people's agents, so nothing here may change it: not the field, and not the
   * `name` line in SKILL.md.
   */
  lockedSlug?: string;
  /** Show the skill without letting anything change. Installs no leave guard. */
  readOnly?: boolean;
  /** A line above the other files, on a skill that is only read. */
  filesNote?: ReactNode;
  onDirtyChange?: (dirty: boolean) => void;
  onBack: () => void;
  onSubmit?: (values: SkillValues) => Promise<void>;
}) {
  const [baseline, setBaseline] = useState<SkillValues | undefined>(initial);
  const [title, setTitle] = useState(initial?.title ?? '');
  const [typedSlug, setSlug] = useState(initial?.slug ?? '');
  const [slugTouched, setSlugTouched] = useState(Boolean(initial?.slug));
  const [description, setDescription] = useState(initial?.description ?? '');
  const [content, setContent] = useState(initial?.content ?? '');
  const [fileRows, setFileRows] = useState<EditableCompanionFile[]>(() =>
    rowsFromFilesMap(initial?.files ?? {})
  );
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [newDirty, setDirty] = useState(false);
  const confirm = useShowModal('confirmActionModal');
  const isNew = initial === undefined;
  const locked = lockedSlug !== undefined;
  // What is typed is kept while the name is locked, so it is there again once
  // the skill is private; until then the locked name is the one that counts.
  const slug = lockedSlug ?? typedSlug;
  const activeFileRows = fileRows.filter((r) => !r.removed);
  const baselineFiles = baseline?.files ?? {};
  const hasFileNetChanges =
    supportsFiles &&
    (activeFileRows.some((r) => !r.path.trim()) ||
      activeFileRows.length !== Object.keys(baselineFiles).length ||
      !filesMapsEqual(filesMapFromRows(fileRows), baselineFiles));
  const hasNetChanges =
    baseline !== undefined &&
    (title !== baseline.title ||
      slug !== baseline.slug ||
      description !== baseline.description ||
      content !== baseline.content ||
      hasFileNetChanges);
  const dirty = isNew ? newDirty : hasNetChanges;

  useEffect(() => {
    if (!dirty) setError(null);
  }, [dirty]);

  const resetToBaseline = () => {
    if (!baseline) return;
    setTitle(baseline.title);
    setSlug(baseline.slug);
    setSlugTouched(Boolean(baseline.slug));
    setDescription(baseline.description);
    setContent(baseline.content);
    setFileRows(rowsFromFilesMap(baseline.files ?? {}));
    setDirty(false);
    setError(null);
    setSaved(false);
  };

  const handleDiscard = () => {
    if (!baseline) return;
    confirm({
      title: 'Discard unsaved changes?',
      description: 'Your unsaved changes to this skill will be lost.',
      cancelLabel: 'Stay',
      confirmLabel: 'Discard',
      onSuccess: () => {
        resetToBaseline();
      },
    });
  };

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  useEffect(() => {
    if (!dirty) return;
    appState.navigation.setLeaveGuard(
      () =>
        new Promise((resolve) =>
          confirm({
            title: 'You have unsaved changes',
            description: 'If you leave now, your changes to this skill will be lost.',
            cancelLabel: 'Stay',
            confirmLabel: 'Discard and leave',
            onSuccess: () => {
              appState.navigation.setLeaveGuard(null);
              setDirty(false);
              resolve(true);
            },
            onClose: () => resolve(false),
          })
        )
    );
    const refuseUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', refuseUnload);
    return () => {
      appState.navigation.setLeaveGuard(null);
      window.removeEventListener('beforeunload', refuseUnload);
    };
  }, [dirty, confirm]);

  // A page only to read says nothing about editing: it can't be edited.
  const nameError = !readOnly && !locked && (slug || dirty) ? validateSkillNameInput(slug) : null;
  const descriptionError =
    !readOnly && (description || dirty) ? validateSkillDescriptionInput(description) : null;
  // SKILL.md may not rename a shared skill either. The text is the person's,
  // so it is left alone and they are told what to put back.
  const writtenName = locked ? parseSkillFrontmatter(content).name : null;
  const nameMismatch = locked && writtenName !== null && writtenName !== lockedSlug;
  const mainBytes = utf8ByteLength(content);
  const syncedInitialContent = (() => {
    if (!initial) return null;
    let next = initial.content;
    if (slug.trim()) next = setFrontmatterKeyInPlace(next, 'name', slug.trim());
    if (description.trim())
      next = setFrontmatterKeyInPlace(next, 'description', description.trim());
    return next;
  })();
  const contentUnchanged =
    initial !== undefined && (content === initial.content || content === syncedInitialContent);
  const mainTooBig = !readOnly && !contentUnchanged && mainBytes > limits.maxSkillBytes;
  const filesHaveErrors =
    supportsFiles && hasCompanionFileErrors(fileRows, content, limits, initial?.files);
  const slugValidationError = validateSkillNameInput(slug);
  const descriptionValidationError = validateSkillDescriptionInput(description);
  const formValid =
    !slugValidationError &&
    !descriptionValidationError &&
    Boolean(content.trim()) &&
    !mainTooBig &&
    !nameMismatch &&
    !filesHaveErrors;
  const saveDisabledReason =
    slugValidationError ??
    (nameMismatch
      ? `The name in SKILL.md must stay ${lockedSlug} while the skill is shared.`
      : null) ??
    descriptionValidationError ??
    (!content.trim() ? 'SKILL.md cannot be empty.' : null) ??
    (mainTooBig ? `SKILL.md exceeds the ${formatSkillBytes(limits.maxSkillBytes)} limit.` : null) ??
    (filesHaveErrors ? 'Fix the file errors above before saving.' : null);

  const handleTitleChange = (next: string) => {
    setTitle(next);
    setDirty(true);
    setSaved(false);
    if (!slugTouched && !locked) {
      const nextSlug = slugifySkillTitle(next);
      setSlug(nextSlug);
      if (nextSlug) {
        setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, 'name', nextSlug) : prev));
      }
    }
  };

  const handleSlugChange = (next: string) => {
    if (locked) return;
    setSlugTouched(true);
    setSlug(next);
    setDirty(true);
    setSaved(false);
    if (next.trim()) {
      setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, 'name', next.trim()) : prev));
    }
  };

  const handleDescriptionChange = (next: string) => {
    setDescription(next);
    setDirty(true);
    setSaved(false);
    if (next.trim()) {
      setContent((prev) =>
        prev ? setFrontmatterKeyInPlace(prev, 'description', next.trim()) : prev
      );
    }
  };

  const handleContentChange = (next: string) => {
    setContent(next);
    setDirty(true);
    setSaved(false);
    const parsed = parseSkillFrontmatter(next);
    if (parsed.hasFrontmatter) {
      if (parsed.name !== null) {
        setSlug(parsed.name);
        setSlugTouched(true);
      }
      if (parsed.description !== null) {
        setDescription(parsed.description);
      }
    }
  };

  const handleBack = () => {
    if (isNew && dirty) {
      confirm({
        title: 'You have unsaved changes',
        description: 'If you leave now, your changes to this skill will be lost.',
        cancelLabel: 'Stay',
        confirmLabel: 'Discard and leave',
        onSuccess: () => {
          appState.navigation.setLeaveGuard(null);
          setDirty(false);
          onBack();
        },
      });
      return;
    }
    onBack();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readOnly || !onSubmit || !formValid) return;
    setError(null);
    setSaved(false);
    setSaving(true);
    try {
      const nextValues: SkillValues = {
        slug: slug.trim(),
        title: title.trim() || slug.trim(),
        description: description.trim(),
        content,
        ...(supportsFiles ? { files: filesMapFromRows(fileRows) } : {}),
      };
      await onSubmit(nextValues);
      if (supportsFiles) {
        setFileRows((prev) => prev.filter((r) => !r.removed));
      }
      setTitle(nextValues.title);
      setSlug(nextValues.slug);
      setDescription(nextValues.description);
      setBaseline(nextValues);
      setDirty(false);
      setSaved(true);
    } catch (err) {
      setError(failureText(err, 'Could not save the skill.'));
    } finally {
      setSaving(false);
    }
  };

  // A field that can't be changed is set back, so it doesn't read as an input.
  const surface = (fixed: boolean) => (fixed ? 'bg-muted/40' : 'bg-background');

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-4">
      {!hideHeader && (
        <div className="flex flex-col gap-1">
          <div>
            <Button type="button" variant="ghost" size="sm" onClick={handleBack}>
              <ArrowLeft className="size-4" />
              {backLabel}
            </Button>
          </div>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <h2 className="text-base font-semibold text-foreground">{heading}</h2>
            </div>
          </div>
        </div>
      )}
      {deliveryWarning && (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-950 emdark:text-amber-100">
          {deliveryWarning}
        </div>
      )}

      {notice}

      {isNew && error && <div className={ERROR_BOX}>{error}</div>}

      <div className="bg-card grid grid-cols-1 gap-4 rounded-lg border border-border p-4 sm:grid-cols-2">
        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          {readOnly ? 'Title' : 'Title (optional)'}
          <input
            type="text"
            value={title}
            disabled={saving}
            readOnly={readOnly}
            onChange={(e) => handleTitleChange(e.target.value)}
            placeholder={readOnly ? undefined : 'Release checklist'}
            className={`border-input rounded-md border px-3 py-2 text-sm text-foreground ${surface(readOnly)}`}
          />
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          Short name
          <span className="relative flex">
            <input
              type="text"
              value={slug}
              disabled={saving}
              readOnly={readOnly || locked}
              onChange={(e) => handleSlugChange(e.target.value)}
              placeholder={readOnly ? undefined : 'release-checklist'}
              className={`border-input w-full rounded-md border px-3 py-2 font-mono text-sm text-foreground ${surface(readOnly || locked)} ${locked ? 'pr-8' : ''}`}
              required={!readOnly}
            />
            {locked && (
              <Lock
                aria-hidden
                className="text-muted-foreground pointer-events-none absolute top-1/2 right-2.5 size-3.5 -translate-y-1/2"
              />
            )}
          </span>
          {locked ? (
            <span className="text-muted-foreground font-normal">
              Locked while the skill is shared: it&apos;s the skill&apos;s name on other
              people&apos;s agents. Make it private to change it.
            </span>
          ) : nameError ? (
            <span className="font-normal text-destructive">{nameError}</span>
          ) : (
            !readOnly && (
              <span className="text-muted-foreground font-normal">
                Synced with frontmatter <code className="font-mono">name</code> (max 64 chars).
              </span>
            )
          )}
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground sm:col-span-2">
          Description
          <input
            type="text"
            value={description}
            disabled={saving}
            readOnly={readOnly}
            onChange={(e) => handleDescriptionChange(e.target.value)}
            placeholder={readOnly ? undefined : 'Steps to verify, tag, and announce a release.'}
            className={`border-input rounded-md border px-3 py-2 text-sm text-foreground ${surface(readOnly)}`}
            required={!readOnly}
          />
          {descriptionError ? (
            <span className="font-normal text-destructive">{descriptionError}</span>
          ) : (
            !readOnly && (
              <span className="text-muted-foreground font-normal">
                This is the only text an agent reads to decide whether to use this skill, so say
                when it should be used. Synced with frontmatter{' '}
                <code className="font-mono">description</code> (max 1024 chars).
              </span>
            )
          )}
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground sm:col-span-2">
          SKILL.md
          <textarea
            value={content}
            disabled={saving}
            readOnly={readOnly}
            onChange={(e) => handleContentChange(e.target.value)}
            rows={14}
            placeholder={
              readOnly
                ? undefined
                : '# Release checklist\n\n1. Check CI is green on main.\n2. Tag the release and post the summary.'
            }
            className={`border-input rounded-md border p-3 font-mono text-xs leading-relaxed text-foreground ${surface(readOnly)}`}
            required={!readOnly}
          />
          {nameMismatch && (
            <span className="font-normal text-destructive">
              The name in SKILL.md must stay <code className="font-mono">{lockedSlug}</code> while
              the skill is shared.
            </span>
          )}
          {mainTooBig ? (
            <span className="font-normal text-destructive">
              SKILL.md is {formatSkillBytes(mainBytes)}. It can be up to{' '}
              {formatSkillBytes(limits.maxSkillBytes)}: move some detail into another file.
            </span>
          ) : (
            !readOnly &&
            !nameMismatch && (
              <span className="text-muted-foreground font-normal">
                Up to {formatSkillBytes(limits.maxSkillBytes)}.
              </span>
            )
          )}
        </label>

        {supportsFiles && (!readOnly || fileRows.length > 0) && (
          <SkillFilesEditor
            rows={fileRows}
            mainContent={content}
            limits={limits}
            unchangedFiles={initial?.files}
            disabled={saving}
            readOnly={readOnly}
            note={filesNote}
            onChange={(next) => {
              setFileRows(next);
              setDirty(true);
              setSaved(false);
            }}
          />
        )}
      </div>

      {!readOnly &&
        (isNew ? (
          <div className="flex items-center justify-end gap-2">
            {saved && <span className="text-muted-foreground text-xs">Saved</span>}
            <Button type="submit" size="sm" disabled={saving || !formValid}>
              {saving ? 'Saving…' : submitLabel}
            </Button>
          </div>
        ) : (
          <SkillSaveBar
            dirty={dirty}
            saving={saving}
            saved={saved}
            canSave={formValid}
            disabledReason={saveDisabledReason}
            error={error}
            onDiscard={handleDiscard}
            submitLabel={submitLabel}
          />
        ))}
    </form>
  );
}
