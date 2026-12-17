import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Input } from '@switch-console/chat-ui/primitives/input';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@switch-console/chat-ui/primitives/popover';
import { useQueryClient } from '@tanstack/react-query';
import { Loader2, Plus } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import { invalidateSkills, isSkillNotFound } from './skill-queries';
import { attachSuccessToast, ownerAndUpdated } from './skill-sharing-model';
import { type AttachTargetRow, useAttachTargets } from './use-attach-targets';

type SkillChipSkill = Pick<
  LibrarySkillSummary,
  | 'id'
  | 'slug'
  | 'title'
  | 'canEdit'
  | 'ownerName'
  | 'ownerInWorkspace'
  | 'updatedAt'
  | 'hasScripts'
>;

/**
 * "+ Attach" shortcut chip in a skill's Attached agents card. Attaches one
 * agent per tap using the same call, row states, and old-controller warning as
 * the multi-agent picker.
 */
export function SkillAttachChip({
  serverId,
  workspaceId,
  skill,
  onAttached,
  onGone,
  onOpenPicker,
}: {
  serverId: string;
  workspaceId: string;
  skill: SkillChipSkill;
  onAttached: () => void;
  onGone: () => void;
  onOpenPicker: () => void;
}) {
  const queryClient = useQueryClient();
  const showAddAgentModal = useShowModal('addAgentModal');
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [attachingId, setAttachingId] = useState<string | null>(null);
  const [rowError, setRowError] = useState<Readonly<Record<string, string>>>({});
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const targets = useAttachTargets(serverId, workspaceId, skill, { enabled: open });
  const unattached = targets.rows.filter((row) => row.block?.kind !== 'attached');
  const allAlreadyAttached =
    targets.rows.length > 0 &&
    unattached.length === 0 &&
    targets.rows.every((row) => !row.isPending);
  const showSearch = targets.agents.length > 8;
  const term = search.trim().toLowerCase();
  const visibleRows = term
    ? unattached.filter((row) => row.label.toLowerCase().includes(term))
    : unattached;

  const handleOpenChange = (next: boolean) => {
    if (attachingId !== null) return;
    setOpen(next);
    if (!next) {
      setSearch('');
      setRowError({});
    }
  };

  const attachOne = async (row: AttachTargetRow) => {
    if (attachingId !== null || row.block !== null || row.isPending) return;
    const agentId = row.agent.agentId;
    setAttachingId(agentId);
    setRowError((prev) => {
      if (!(agentId in prev)) return prev;
      const copy = { ...prev };
      delete copy[agentId];
      return copy;
    });
    try {
      await rpc.workspaces.attachAgentSkill({ workspaceId, agentId, skillId: skill.id });
      // Notify and close before invalidating queries: when attached agents go
      // from 0 to 1, the page switches from the empty-state chip slot to
      // SkillAgentChips's trailing slot and remounts this component mid-refetch.
      toast(
        attachSuccessToast([
          {
            label: row.label,
            controllerSupportsSkills: row.agent.controllerSupportsSkills,
            machine: row.agent.machine,
          },
        ])
      );
      if (mountedRef.current) {
        setAttachingId(null);
        setOpen(false);
        setSearch('');
        setRowError({});
      }
      onAttached();
      void invalidateSkills(queryClient, workspaceId);
    } catch (err) {
      if (isSkillNotFound(err)) {
        if (skill.canEdit) {
          toast({ title: 'This skill was deleted.' });
        }
        if (mountedRef.current) {
          setAttachingId(null);
          setOpen(false);
        }
        onGone();
        void invalidateSkills(queryClient, workspaceId);
        return;
      }
      if (!mountedRef.current) return;
      setRowError((prev) => ({
        ...prev,
        [agentId]: failureText(err, 'Could not attach the skill.'),
      }));
      setAttachingId(null);
    }
  };

  const now = new Date();
  return (
    <Popover open={open} onOpenChange={handleOpenChange}>
      <PopoverTrigger
        type="button"
        aria-label="Attach to an agent"
        className="inline-flex items-center gap-1 rounded-md border border-dashed border-border px-2.5 py-1 text-xs text-foreground-muted transition-colors hover:border-foreground-muted hover:text-foreground"
      >
        <Plus className="size-3.5" />
        Attach
      </PopoverTrigger>
      <PopoverContent align="start" className="w-80 gap-2 p-3">
        {(!skill.canEdit || skill.hasScripts) && (
          <p className="border-b border-border pb-2 text-xs text-foreground-muted">
            {skill.canEdit ? (
              <>
                Yours · <strong className="font-medium text-foreground">includes scripts</strong>.
                Changes you save reach these agents automatically.
              </>
            ) : (
              <>
                By {ownerAndUpdated(skill, now)}
                {skill.hasScripts && (
                  <>
                    {' · '}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
                . Updates reach these agents automatically.
              </>
            )}
          </p>
        )}

        {targets.isError ? (
          <Alert variant="destructive">
            <AlertDescription>
              {failureText(targets.error, 'Could not read your agents.')}
            </AlertDescription>
          </Alert>
        ) : targets.isPending ? (
          <p className="py-1 text-xs text-foreground-muted">Loading your agents…</p>
        ) : targets.agents.length === 0 ? (
          <div className="flex flex-col items-start gap-2 py-1">
            <p className="text-xs text-foreground-muted">
              You don&apos;t have any agents in this workspace yet.
            </p>
            <Button
              type="button"
              size="sm"
              onClick={() => {
                setOpen(false);
                showAddAgentModal({ entryPoint: 'skill_page', machine: null });
              }}
            >
              <Plus className="size-3.5" />
              New agent
            </Button>
          </div>
        ) : allAlreadyAttached ? (
          <p className="py-1 text-xs text-foreground-muted">
            All your agents already have this skill.
          </p>
        ) : (
          <>
            {showSearch && (
              <Input
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="Filter agents…"
                aria-label="Filter agents"
                disabled={attachingId !== null}
                className="h-7 text-xs"
              />
            )}
            {visibleRows.length === 0 ? (
              <p className="py-1 text-xs text-foreground-muted">No matching agents.</p>
            ) : (
              <ul
                aria-label="Your agents"
                className="flex max-h-60 flex-col gap-0.5 overflow-y-auto"
              >
                {visibleRows.map((row) => {
                  const saving = attachingId === row.agent.agentId;
                  const disabled = attachingId !== null || row.block !== null || row.isPending;
                  const error = rowError[row.agent.agentId];
                  return (
                    <li key={row.agent.agentId} className="flex flex-col gap-0.5">
                      <button
                        type="button"
                        disabled={disabled}
                        onClick={() => void attachOne(row)}
                        className="hover:bg-muted/60 flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-xs text-foreground transition-colors disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:bg-transparent"
                      >
                        <span className="min-w-0 truncate">{row.label}</span>
                        {saving || row.isPending ? (
                          <Loader2 className="size-3.5 shrink-0 animate-spin text-foreground-muted" />
                        ) : row.block ? (
                          <span className="shrink-0 text-[11px] text-foreground-muted">
                            {row.block.text}
                          </span>
                        ) : row.warning ? (
                          <span className="shrink-0 text-[11px] text-amber-800 emdark:text-amber-300">
                            needs an update
                          </span>
                        ) : null}
                      </button>
                      {error && <p className="px-2 text-[11px] text-destructive">{error}</p>}
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}

        {targets.agents.length > 0 && !allAlreadyAttached && (
          <div className="border-t border-border pt-2">
            <button
              type="button"
              disabled={attachingId !== null}
              onClick={() => {
                setOpen(false);
                onOpenPicker();
              }}
              className="text-xs font-medium text-foreground-muted hover:text-foreground disabled:opacity-50"
            >
              Attach to several…
            </button>
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}
