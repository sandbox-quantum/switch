import {
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  slugifySkillTitle,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from '@switch-console/chat-ui/model/skill-frontmatter';
import { Badge } from '@switch-console/chat-ui/primitives/badge';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@switch-console/chat-ui/primitives/dropdown-menu';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowLeft,
  Bot,
  MoreVertical,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
  TrendingUp,
  Upload,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { SearchInput } from '@renderer/lib/ui/search-input';
import {
  MAX_SKILL_BYTES,
  MAX_SKILL_TOTAL_BYTES,
  skillBundleTotalBytes,
  utf8ByteLength,
} from '@shared/core/skills/validation';
import type { LibrarySkillDetail, LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import {
  type EditableSkillFile,
  SkillFilesSection,
  activeFilesRecord,
  hasFileValidationErrors,
  makeEditableFiles,
} from './skill-files-section';
import { SkillImportDialog } from './skill-import-dialog';
import {
  formatAgentChipUses,
  formatSkillCardUsage,
  formatSkillDetailUsage,
} from './skill-usage-format';

export const skillsListKey = (workspaceId: string) => ['library-skills', workspaceId] as const;
export const skillDetailKey = (workspaceId: string, skillId: string) =>
  ['library-skill', workspaceId, skillId] as const;

/**
 * Resources → Skills tab: list, create, edit, import, re-import and delete
 * your private multi-file skills.
 */
export function SkillsPanel({
  serverId,
  workspaceId,
  skillId,
  createNonce,
  importNonce = 0,
  importSupported = true,
  savedBySupported = true,
  usageSupported = false,
  resetNonce = 0,
}: {
  serverId: string;
  workspaceId: string | null;
  skillId: string | null;
  /** Incremented by the Resources page header's "New skill" button. */
  createNonce: number;
  /** Incremented by the Resources page header's "Import…" menu item. */
  importNonce?: number;
  /** Whether the connected server speaks gateway-api >= 16. */
  importSupported?: boolean;
  savedBySupported?: boolean;
  /** Whether the connected server speaks gateway-api >= 18 (30-day usage analytics). */
  usageSupported?: boolean;
  /** Incremented when clicking the active Skills tab to return to the list. */
  resetNonce?: number;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const confirm = useShowModal('confirmActionModal');
  const [query, setQuery] = useState('');
  const [creating, setCreating] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [detailReloadNonce, setDetailReloadNonce] = useState(0);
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
      if (creating) {
        void appState.navigation.whenLeaveAllowed('library', { serverId, kind: 'skills' }, () => {
          setCreating(false);
          setImportOpen(true);
        });
      } else {
        setImportOpen(true);
      }
    }
  }, [importNonce, creating, serverId]);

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

  const list = useQuery({
    queryKey: skillsListKey(workspaceId ?? ''),
    queryFn: () => rpc.workspaces.listSkills({ workspaceId: workspaceId as string }),
    enabled: workspaceId !== null,
  });

  const invalidateAll = async () => {
    if (!workspaceId) return;
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: skillsListKey(workspaceId) }),
      queryClient.invalidateQueries({ queryKey: ['library-skill', workspaceId] }),
      queryClient.invalidateQueries({ queryKey: ['agent-skills', workspaceId] }),
    ]);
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
      <>
        <SkillDetailView
          key={`${skillId}-${detailReloadNonce}`}
          workspaceId={workspaceId}
          skillId={skillId}
          importSupported={importSupported}
          savedBySupported={savedBySupported}
          usageSupported={usageSupported}
          onBack={() => navigate('library', { serverId, kind: 'skills' })}
          onChanged={invalidateAll}
        />
        {importOpen && importSupported && (
          <SkillImportDialog
            workspaceId={workspaceId}
            onClose={() => setImportOpen(false)}
            onImported={async (imported) => {
              setImportOpen(false);
              queryClient.setQueryData(skillDetailKey(workspaceId, imported.id), imported);
              await invalidateAll();
              if (imported.id === skillId) {
                setDetailReloadNonce((n) => n + 1);
              }
              navigate('library', { serverId, kind: 'skills', skillId: imported.id });
            }}
          />
        )}
      </>
    );
  }

  if (creating) {
    return (
      <SkillEditor
        heading="New skill"
        submitLabel="Create skill"
        importSupported={importSupported}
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
          s.description.toLowerCase().includes(q)
      )
    : skills;

  const askDeleteSkill = (skill: LibrarySkillSummary) => {
    removeFromList.reset();
    confirm({
      title: `Delete "${skill.title}"?`,
      description:
        skill.attachedAgentsCount > 0
          ? `This will detach it from ${skill.attachedAgentsCount} ${skill.attachedAgentsCount === 1 ? 'agent' : 'agents'} and permanently delete the skill.`
          : 'This skill will be permanently deleted.',
      cancelLabel: 'Cancel',
      confirmLabel: 'Delete',
      onSuccess: () => removeFromList.mutate(skill.id),
    });
  };

  return (
    <div className="flex flex-col gap-4">
      <SearchInput
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder="Search skills…"
        className="h-8"
      />
      <p className="text-xs text-foreground-muted">Private skills you can attach to your agents.</p>

      {removeFromList.isError && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {failureText(removeFromList.error, 'Could not delete skill.')}
        </div>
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
      ) : list.isLoading ? (
        <p className="py-2 text-sm text-foreground-muted">Loading…</p>
      ) : shown.length === 0 ? (
        skills.length === 0 ? (
          <div className="flex flex-col items-start gap-3 rounded-[11px] border border-dashed border-border px-4 py-5">
            <p className="text-sm text-foreground-muted">
              No skills here yet. Write a reusable skill and attach it to any of your managed
              agents.
            </p>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="outline" onClick={() => setCreating(true)}>
                <Plus className="size-3.5" />
                New skill
              </Button>
              {importSupported && (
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
            <div
              role="listitem"
              key={skill.id}
              data-skill-card={skill.id}
              className="group relative flex h-full min-h-[150px] min-w-0 flex-col rounded-[11px] border border-border bg-background transition-colors hover:border-border-1"
            >
              <button
                type="button"
                aria-label={`Open ${skill.title}`}
                className="focus-visible:ring-ring absolute inset-0 cursor-pointer rounded-[11px] focus-visible:ring-2 focus-visible:outline-none"
                onClick={() => navigate('library', { serverId, kind: 'skills', skillId: skill.id })}
              />
              <div className="pointer-events-none flex min-w-0 flex-1 flex-col gap-2 p-4">
                <div className="flex flex-wrap items-center gap-2 pr-8">
                  <Sparkles className="size-4.5 shrink-0 text-foreground-muted" />
                  <h3 className="min-w-0 truncate font-medium text-foreground">{skill.title}</h3>
                  <Badge variant="secondary">Yours</Badge>
                </div>
                <p className="line-clamp-2 text-sm text-foreground-muted">
                  {skill.description || <span className="italic">No description.</span>}
                </p>
                <p className="flex min-w-0 items-center gap-1 text-xs text-foreground-muted">
                  <span className="truncate font-mono">{skill.slug}</span>
                  <span aria-hidden>·</span>
                  <span>Private</span>
                </p>
                <div className="mt-auto flex min-w-0 flex-col gap-1.5 border-t border-border pt-2.5 text-xs text-foreground-muted">
                  <span className="truncate">
                    {savedBySupported && skill.savedByAgentName
                      ? `Owned by you · saved by ${skill.savedByAgentName}`
                      : 'Owned by you'}
                  </span>
                  <span className="flex items-center gap-1">
                    <Bot className="size-3.5" />
                    {skill.attachedAgentsCount === 0
                      ? 'In no agents'
                      : skill.attachedAgentsCount === 1
                        ? 'In 1 agent'
                        : `In ${skill.attachedAgentsCount} agents`}
                  </span>
                  {usageSupported &&
                    typeof skill.usage30dCount === 'number' &&
                    (() => {
                      const usage = formatSkillCardUsage(
                        skill.usage30dCount,
                        skill.lastUsedAt,
                        skill.createdAt,
                        undefined,
                        skill.usageCountedSince,
                        skill.hasUntrackedAgents
                      );
                      return (
                        <span
                          title={usage.text}
                          onClick={() =>
                            navigate('library', { serverId, kind: 'skills', skillId: skill.id })
                          }
                          className={`pointer-events-auto relative z-10 flex min-w-0 cursor-pointer items-center gap-1 ${
                            usage.tone === 'amber' ? 'text-amber-700 dark:text-amber-400' : ''
                          }`}
                        >
                          <TrendingUp className="size-3.5 shrink-0" />
                          <span className="min-w-0 flex-1 truncate">{usage.text}</span>
                        </span>
                      );
                    })()}
                </div>
              </div>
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
                    <DropdownMenuItem variant="destructive" onClick={() => askDeleteSkill(skill)}>
                      <Trash2 className="size-4" />
                      Delete…
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            </div>
          ))}
        </div>
      )}
      {importOpen && importSupported && (
        <SkillImportDialog
          workspaceId={workspaceId}
          onClose={() => setImportOpen(false)}
          onImported={async (imported) => {
            setImportOpen(false);
            await invalidateAll();
            navigate('library', { serverId, kind: 'skills', skillId: imported.id });
          }}
        />
      )}
    </div>
  );
}

function SkillDetailView({
  workspaceId,
  skillId,
  importSupported,
  savedBySupported,
  usageSupported,
  onBack,
  onChanged,
}: {
  workspaceId: string;
  skillId: string;
  importSupported: boolean;
  savedBySupported: boolean;
  usageSupported: boolean;
  onBack: () => void;
  onChanged: () => Promise<void>;
}) {
  const detail = useQuery({
    queryKey: skillDetailKey(workspaceId, skillId),
    queryFn: () => rpc.workspaces.getSkill({ workspaceId, skillId }),
  });
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [reimportOpen, setReimportOpen] = useState(false);
  const [reimportNonce, setReimportNonce] = useState(0);

  const remove = useMutation({
    mutationFn: () => rpc.workspaces.deleteSkill({ workspaceId, skillId }),
    onSuccess: async () => {
      await onChanged();
      appState.navigation.setLeaveGuard(null);
      onBack();
    },
  });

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
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {detail.isError ? failureText(detail.error, 'Could not load skill.') : 'Skill not found.'}
        </div>
      </div>
    );
  }

  const skill = detail.data;
  const importedAt = skill.importedAt ?? skill.createdAt;
  const subtitleLine =
    savedBySupported && skill.savedByAgentName ? (
      <>
        Saved by <strong className="font-medium text-foreground">{skill.savedByAgentName}</strong>{' '}
        {new Date(skill.updatedAt).toLocaleDateString()}
      </>
    ) : skill.sourceUrl ? (
      <>
        Imported from{' '}
        <a
          href={skill.sourceUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="underline hover:text-foreground"
        >
          {skill.sourceUrl.replace(/^https?:\/\//, '')}
        </a>{' '}
        on {new Date(importedAt).toLocaleDateString()}
      </>
    ) : null;
  const usageLine =
    usageSupported && typeof skill.usage30dCount === 'number'
      ? formatSkillDetailUsage(
          skill.usage30dCount,
          skill.lastUsedAt,
          skill.createdAt,
          undefined,
          skill.usageCountedSince,
          skill.hasUntrackedAgents
        )
      : null;
  const combinedSubtitle =
    subtitleLine || usageLine ? (
      <span className="flex flex-col gap-0.5">
        {subtitleLine && <span>{subtitleLine}</span>}
        {usageLine && (
          <span
            className={
              usageLine.tone === 'amber' ? 'text-amber-700 dark:text-amber-400' : undefined
            }
          >
            {usageLine.text}
          </span>
        )}
      </span>
    ) : null;
  const trustBanner =
    skill.trustStatus === 'alerted' || skill.trustStatus === 'errored' ? (
      <div className="flex flex-col gap-2">
        {skill.trustStatus === 'alerted' ? (
          <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200">
            <strong>Switch Trust flagged this skill when it was saved.</strong>{' '}
            {skill.trustNote ? `${skill.trustNote}. ` : ''}
            It&apos;s saved and agents can use it.
          </div>
        ) : skill.trustStatus === 'errored' ? (
          <div className="bg-muted/40 text-muted-foreground rounded-md border border-border px-3 py-2 text-xs">
            Switch Trust couldn&apos;t fully check this skill when it was saved.{' '}
            {skill.trustNote ? `${skill.trustNote} ` : ''}
            It&apos;s saved as is.
          </div>
        ) : null}
      </div>
    ) : null;

  return (
    <div className="flex flex-col gap-6">
      {remove.isError && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {failureText(remove.error, 'Could not delete skill.')}
        </div>
      )}
      <SkillEditor
        key={`${skill.id}-${reimportNonce}`}
        heading={skill.title}
        subtitle={combinedSubtitle}
        headerAction={
          importSupported ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 px-2.5 text-xs"
              onClick={() => setReimportOpen(true)}
            >
              <RefreshCw className="size-3.5" />
              Re-import…
            </Button>
          ) : null
        }
        topBanner={trustBanner}
        submitLabel="Save changes"
        importSupported={importSupported}
        initial={{
          slug: skill.slug,
          title: skill.title,
          description: skill.description,
          content: skill.content,
          files: skill.files,
        }}
        onBack={onBack}
        onSubmit={async (values) => {
          await rpc.workspaces.updateSkill({ workspaceId, skillId, changes: values });
          await onChanged();
        }}
        footerLeft={
          confirmDelete ? (
            <div className="flex items-center gap-2">
              <span className="text-xs text-destructive">
                {skill.attachedAgents.length > 0
                  ? `Detach from ${skill.attachedAgents.length} ${skill.attachedAgents.length === 1 ? 'agent' : 'agents'} and delete?`
                  : 'Delete this skill?'}
              </span>
              <Button
                type="button"
                variant="destructive"
                size="sm"
                disabled={remove.isPending}
                onClick={() => remove.mutate()}
              >
                {remove.isPending ? 'Deleting…' : 'Confirm delete'}
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => setConfirmDelete(false)}
              >
                Cancel
              </Button>
            </div>
          ) : (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="text-destructive hover:text-destructive"
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 className="size-4" />
              Delete skill
            </Button>
          )
        }
      />

      <div className="bg-card rounded-lg border border-border p-4">
        <h3 className="text-sm font-medium text-foreground">
          Attached agents ({skill.attachedAgents.length})
        </h3>
        {skill.attachedAgents.length === 0 ? (
          <p className="text-muted-foreground mt-1 text-xs">
            Not attached to any agent yet. Open an agent&apos;s Skills section to attach it.
          </p>
        ) : (
          <ul className="mt-2 flex flex-wrap gap-2">
            {skill.attachedAgents.map((agent) => (
              <li
                key={agent.id}
                className="bg-muted/40 inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-foreground"
              >
                <Bot className="text-muted-foreground size-3.5" />
                {agent.displayName || agent.name}
                {usageSupported &&
                  (agent.usageTracked === false || typeof agent.usage30dCount === 'number') && (
                    <span className="text-muted-foreground">
                      · {formatAgentChipUses(agent.usage30dCount ?? 0, agent.usageTracked)}
                    </span>
                  )}
                {agent.controllerSupportsSkills === false && (
                  <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-900 dark:text-amber-200">
                    not active yet
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
      {reimportOpen && importSupported && (
        <SkillImportDialog
          workspaceId={workspaceId}
          reimportTarget={skill}
          onClose={() => setReimportOpen(false)}
          onImported={async (_updated: LibrarySkillDetail) => {
            setReimportOpen(false);
            await onChanged();
            setReimportNonce((n) => n + 1);
          }}
        />
      )}
    </div>
  );
}

function SkillEditor({
  heading,
  subtitle,
  headerAction,
  topBanner,
  submitLabel,
  importSupported = true,
  initial,
  onBack,
  onSubmit,
  footerLeft,
}: {
  heading: string;
  subtitle?: React.ReactNode;
  headerAction?: React.ReactNode;
  topBanner?: React.ReactNode;
  submitLabel: string;
  importSupported?: boolean;
  initial?: {
    slug: string;
    title: string;
    description: string;
    content: string;
    files?: Record<string, string>;
  };
  onBack: () => void;
  onSubmit: (values: {
    slug: string;
    title: string;
    description: string;
    content: string;
    files?: Record<string, string>;
  }) => Promise<void>;
  footerLeft?: React.ReactNode;
}) {
  const [title, setTitle] = useState(initial?.title ?? '');
  const [slug, setSlug] = useState(initial?.slug ?? '');
  const [slugTouched, setSlugTouched] = useState(Boolean(initial?.slug));
  const [description, setDescription] = useState(initial?.description ?? '');
  const [content, setContent] = useState(initial?.content ?? '');
  const [fileRows, setFileRows] = useState<EditableSkillFile[]>(() =>
    makeEditableFiles(initial?.files ?? {})
  );
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const confirm = useShowModal('confirmActionModal');
  const isNew = initial === undefined;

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

  const nameError = slug || dirty ? validateSkillNameInput(slug) : null;
  const descriptionError = description || dirty ? validateSkillDescriptionInput(description) : null;
  const mainBytes = utf8ByteLength(content);
  const mainOverLimit = mainBytes > MAX_SKILL_BYTES;
  const totalBytes = skillBundleTotalBytes(content, activeFilesRecord(fileRows));
  const totalOverLimit = totalBytes > MAX_SKILL_TOTAL_BYTES;
  const filesInvalid = importSupported && hasFileValidationErrors(fileRows);
  const formValid =
    !validateSkillNameInput(slug) &&
    !validateSkillDescriptionInput(description) &&
    Boolean(content.trim()) &&
    !mainOverLimit &&
    !totalOverLimit &&
    !filesInvalid;

  const handleTitleChange = (next: string) => {
    setTitle(next);
    setDirty(true);
    setSaved(false);
    if (!slugTouched) {
      const nextSlug = slugifySkillTitle(next);
      setSlug(nextSlug);
      if (nextSlug) {
        setContent((prev) => (prev ? setFrontmatterKeyInPlace(prev, 'name', nextSlug) : prev));
      }
    }
  };

  const handleSlugChange = (next: string) => {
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
    if (!formValid) return;
    setError(null);
    setSaved(false);
    setSaving(true);
    try {
      await onSubmit({
        slug: slug.trim(),
        title: title.trim() || slug.trim(),
        description: description.trim(),
        content,
        ...(importSupported ? { files: activeFilesRecord(fileRows) } : {}),
      });
      setFileRows((prev) =>
        prev
          .filter((row) => !row.removed)
          .map((row) => (row.isNew ? { ...row, isNew: false } : row))
      );
      setDirty(false);
      setSaved(true);
    } catch (err) {
      setError(failureText(err, 'Could not save skill.'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <div>
          <Button type="button" variant="ghost" size="sm" onClick={handleBack}>
            <ArrowLeft className="size-4" />
            Back to skills
          </Button>
        </div>
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-foreground">{heading}</h2>
            {subtitle && <p className="text-muted-foreground truncate text-xs">{subtitle}</p>}
          </div>
          {headerAction}
        </div>
      </div>

      {topBanner}

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {error}
        </div>
      )}

      <div className="bg-card grid grid-cols-1 gap-4 rounded-lg border border-border p-4 sm:grid-cols-2">
        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          Title (optional)
          <input
            type="text"
            value={title}
            onChange={(e) => handleTitleChange(e.target.value)}
            placeholder="Release checklist"
            className="border-input rounded-md border bg-background px-3 py-2 text-sm text-foreground"
          />
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          Short name
          <input
            type="text"
            value={slug}
            onChange={(e) => handleSlugChange(e.target.value)}
            placeholder="release-checklist"
            className="border-input rounded-md border bg-background px-3 py-2 font-mono text-sm text-foreground"
            required
          />
          {nameError ? (
            <span className="font-normal text-destructive">{nameError}</span>
          ) : (
            <span className="text-muted-foreground font-normal">
              Synced with frontmatter <code className="font-mono">name</code> (max 64 chars).
            </span>
          )}
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground sm:col-span-2">
          When should an agent use this skill?
          <input
            type="text"
            value={description}
            onChange={(e) => handleDescriptionChange(e.target.value)}
            placeholder="Steps to verify, tag, and announce a release."
            className="border-input rounded-md border bg-background px-3 py-2 text-sm text-foreground"
            required
          />
          {descriptionError ? (
            <span className="font-normal text-destructive">{descriptionError}</span>
          ) : (
            <span className="text-muted-foreground font-normal">
              Synced with frontmatter <code className="font-mono">description</code> (max 1024
              chars).
            </span>
          )}
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground sm:col-span-2">
          SKILL.md
          <textarea
            value={content}
            onChange={(e) => handleContentChange(e.target.value)}
            rows={14}
            placeholder={
              '# Release checklist\n\n1. Check CI is green on main.\n2. Tag the release and post the summary.'
            }
            className="border-input rounded-md border bg-background p-3 font-mono text-xs leading-relaxed text-foreground"
            required
          />
          {mainOverLimit ? (
            <span className="font-normal text-destructive">
              SKILL.md is {Math.ceil(mainBytes / 1024)} KB. It can be up to 64 KB: move some detail
              into another file.
            </span>
          ) : (
            <span className="text-muted-foreground font-normal">Up to 64 KB.</span>
          )}
        </label>

        {importSupported && (
          <SkillFilesSection
            mainContent={content}
            rows={fileRows}
            disabled={saving}
            onChange={(next) => {
              setFileRows(next);
              setDirty(true);
              setSaved(false);
            }}
          />
        )}
      </div>

      <div className="flex items-center justify-between gap-3">
        <div>{footerLeft}</div>
        <div className="flex items-center gap-2">
          {saved && <span className="text-muted-foreground text-xs">Saved</span>}
          <Button type="submit" size="sm" disabled={saving || !formValid}>
            {saving ? 'Saving…' : submitLabel}
          </Button>
        </div>
      </div>
    </form>
  );
}
