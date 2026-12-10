import { ServerTableEmpty } from '@switch-console/chat-ui/components/server-page';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, Bot, Trash2 } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import {
  NEW_SKILL_STARTER,
  parseSkillFrontmatter,
  setFrontmatterKeyInPlace,
  slugifySkillTitle,
  validateSkillDescriptionInput,
  validateSkillNameInput,
} from '@switch-console/chat-ui/model/skill-frontmatter';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { SearchInput } from '@renderer/lib/ui/search-input';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';

export const skillsListKey = (workspaceId: string) => ['library-skills', workspaceId] as const;
export const skillDetailKey = (workspaceId: string, skillId: string) =>
  ['library-skill', workspaceId, skillId] as const;

/**
 * Resources → Skills tab (MVP): list, create, edit and delete your private
 * single-file skills (`SKILL.md`). Multi-file and sharing come after the MVP.
 */
export function SkillsPanel({
  serverId,
  workspaceId,
  skillId,
  createNonce,
}: {
  serverId: string;
  workspaceId: string | null;
  skillId: string | null;
  /** Incremented by the Resources page header's "New skill" button. */
  createNonce: number;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const [query, setQuery] = useState('');
  const [creating, setCreating] = useState(false);
  const lastCreateNonceRef = useRef(0);

  useEffect(() => {
    if (createNonce > lastCreateNonceRef.current) {
      lastCreateNonceRef.current = createNonce;
      setCreating(true);
      if (skillId) navigate('library', { serverId, kind: 'skills' });
    }
  }, [createNonce, navigate, serverId, skillId]);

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

  if (workspaceId === null) return null;

  if (creating) {
    return (
      <SkillEditor
        heading="New skill"
        submitLabel="Create skill"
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

  if (skillId) {
    return (
      <SkillDetailView
        workspaceId={workspaceId}
        skillId={skillId}
        onBack={() => navigate('library', { serverId, kind: 'skills' })}
        onChanged={invalidateAll}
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

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-3">
        <SearchInput
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search skills…"
          containerClassName="max-w-xs"
          className="h-8"
        />
        <span className="text-xs text-muted-foreground">
          Private skills you can attach to your agents.
        </span>
      </div>

      {list.isError ? (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {failureText(list.error, 'Could not load skills.')}
        </div>
      ) : list.isLoading ? (
        <div className="py-10 text-center text-sm text-muted-foreground">Loading skills…</div>
      ) : shown.length === 0 ? (
        <ServerTableEmpty>
          {skills.length === 0
            ? 'No skills yet. Write a reusable skill and attach it to any of your managed agents.'
            : 'No matching skills.'}
        </ServerTableEmpty>
      ) : (
        <div className="overflow-hidden rounded-lg border border-border bg-card">
          <table className="w-full border-collapse text-left text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40 text-xs font-medium text-muted-foreground">
                <th className="px-4 py-2.5">Skill</th>
                <th className="px-4 py-2.5">Description</th>
                <th className="px-4 py-2.5 text-right">Used by</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {shown.map((skill: LibrarySkillSummary) => (
                <tr
                  key={skill.id}
                  onClick={() => navigate('library', { serverId, kind: 'skills', skillId: skill.id })}
                  className="cursor-pointer transition-colors hover:bg-muted/40"
                >
                  <td className="px-4 py-3 align-top">
                    <div className="font-medium text-foreground">{skill.title}</div>
                    <div className="mt-0.5 font-mono text-xs text-muted-foreground">
                      {skill.slug}
                    </div>
                  </td>
                  <td className="px-4 py-3 align-top text-muted-foreground">
                    {skill.description || '—'}
                  </td>
                  <td className="px-4 py-3 text-right align-top text-xs text-muted-foreground">
                    {skill.attachedAgentsCount === 0
                      ? 'Not attached'
                      : `${skill.attachedAgentsCount} ${skill.attachedAgentsCount === 1 ? 'agent' : 'agents'}`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function SkillDetailView({
  workspaceId,
  skillId,
  onBack,
  onChanged,
}: {
  workspaceId: string;
  skillId: string;
  onBack: () => void;
  onChanged: () => Promise<void>;
}) {
  const detail = useQuery({
    queryKey: skillDetailKey(workspaceId, skillId),
    queryFn: () => rpc.workspaces.getSkill({ workspaceId, skillId }),
  });
  const [confirmDelete, setConfirmDelete] = useState(false);

  const remove = useMutation({
    mutationFn: () => rpc.workspaces.deleteSkill({ workspaceId, skillId }),
    onSuccess: async () => {
      await onChanged();
      appState.navigation.setLeaveGuard(null);
      onBack();
    },
  });

  if (detail.isLoading) {
    return <div className="py-10 text-center text-sm text-muted-foreground">Loading skill…</div>;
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
  return (
    <div className="flex flex-col gap-6">
      <SkillEditor
        key={skill.id}
        heading={skill.title}
        submitLabel="Save changes"
        initial={{
          slug: skill.slug,
          title: skill.title,
          description: skill.description,
          content: skill.content,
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

      <div className="rounded-lg border border-border bg-card p-4">
        <h3 className="text-sm font-medium text-foreground">
          Attached agents ({skill.attachedAgents.length})
        </h3>
        {skill.attachedAgents.length === 0 ? (
          <p className="mt-1 text-xs text-muted-foreground">
            Not attached to any agent yet. Open an agent&apos;s Skills section to attach it.
          </p>
        ) : (
          <ul className="mt-2 flex flex-wrap gap-2">
            {skill.attachedAgents.map((agent) => (
              <li
                key={agent.id}
                className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/40 px-2.5 py-1 text-xs text-foreground"
              >
                <Bot className="size-3.5 text-muted-foreground" />
                {agent.displayName || agent.name}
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
    </div>
  );
}

function SkillEditor({
  heading,
  submitLabel,
  initial,
  onBack,
  onSubmit,
  footerLeft,
}: {
  heading: string;
  submitLabel: string;
  initial?: { slug: string; title: string; description: string; content: string };
  onBack: () => void;
  onSubmit: (values: {
    slug: string;
    title: string;
    description: string;
    content: string;
  }) => Promise<void>;
  footerLeft?: React.ReactNode;
}) {
  const [title, setTitle] = useState(initial?.title ?? '');
  const [slug, setSlug] = useState(initial?.slug ?? '');
  const [slugTouched, setSlugTouched] = useState(Boolean(initial?.slug));
  const [description, setDescription] = useState(initial?.description ?? '');
  const [content, setContent] = useState(initial?.content ?? NEW_SKILL_STARTER);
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
  const formValid =
    !validateSkillNameInput(slug) &&
    !validateSkillDescriptionInput(description) &&
    Boolean(content.trim());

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
      setContent((prev) =>
        prev ? setFrontmatterKeyInPlace(prev, 'name', next.trim()) : prev
      );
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
        if (!title.trim() && parsed.name) {
          setTitle(parsed.name);
        }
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
      });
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
        <h2 className="text-base font-semibold text-foreground">{heading}</h2>
      </div>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 rounded-lg border border-border bg-card p-4 sm:grid-cols-2">
        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          Title (optional)
          <input
            type="text"
            value={title}
            onChange={(e) => handleTitleChange(e.target.value)}
            placeholder="Release checklist"
            className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground"
          />
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
          Short name
          <input
            type="text"
            value={slug}
            onChange={(e) => handleSlugChange(e.target.value)}
            placeholder="release-checklist"
            className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm text-foreground"
            required
          />
          {nameError ? (
            <span className="font-normal text-destructive">{nameError}</span>
          ) : (
            <span className="font-normal text-muted-foreground">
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
            className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground"
            required
          />
          {descriptionError ? (
            <span className="font-normal text-destructive">{descriptionError}</span>
          ) : (
            <span className="font-normal text-muted-foreground">
              Synced with frontmatter <code className="font-mono">description</code> (max 1024 chars).
            </span>
          )}
        </label>

        <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground sm:col-span-2">
          SKILL.md
          <textarea
            value={content}
            onChange={(e) => handleContentChange(e.target.value)}
            rows={14}
            placeholder={"---\nname: release-checklist\ndescription: Steps to verify, tag, and announce a release.\n---\n\n# Release checklist\n\n1. Check CI is green on main..."}
            className="rounded-md border border-input bg-background p-3 font-mono text-xs leading-relaxed text-foreground"
            required
          />
        </label>
      </div>

      <div className="flex items-center justify-between gap-3">
        <div>{footerLeft}</div>
        <div className="flex items-center gap-2">
          {saved && <span className="text-xs text-muted-foreground">Saved</span>}
          <Button type="submit" size="sm" disabled={saving || !formValid}>
            {saving ? 'Saving…' : submitLabel}
          </Button>
        </div>
      </div>
    </form>
  );
}
