import { LIST_PAGE_WIDTH, ListToolbar } from '@switch-console/chat-ui/components/list-toolbar';
import { ServerPage, ServerTableEmpty } from '@switch-console/chat-ui/components/server-page';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@switch-console/chat-ui/primitives/dropdown-menu';
import { SegmentedControl } from '@switch-console/chat-ui/primitives/segmented-control';
import { useQuery } from '@tanstack/react-query';
import {
  ChevronDown,
  FileText,
  Library,
  Link2,
  Package,
  Pencil,
  Plus,
  Shapes,
  Sparkles,
  Upload,
} from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useState } from 'react';
import type { GuardResult, ViewDefinition } from '@renderer/app/view-registry';
import { homeRedirect } from '@renderer/features/switch-servers/home-target';
import { ServerStatusPill } from '@renderer/features/switch-servers/server-presentation';
import { ServerSectionTitlebar } from '@renderer/features/switch-servers/server-section-titlebar';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { administersWorkspaceInScope } from '@renderer/features/switch-servers/workspace-admin';
import { WorkspaceAvatar } from '@renderer/features/workspaces/workspace-avatar';
import { breadcrumbTitle } from '@renderer/features/workspaces/workspace-title';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { FilterSelect } from '@renderer/lib/components/filter-select';
import { Titlebar } from '@renderer/lib/components/titlebar/Titlebar';
import { TitlebarBreadcrumb } from '@renderer/lib/components/titlebar/titlebar-breadcrumb';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate, useParams } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { SearchInput } from '@renderer/lib/ui/search-input';
import {
  serverSupportsSkills,
  serverSupportsSkillsImport,
  serverSupportsSkillsSharing,
} from '@shared/core/switch-servers/gateway-compatibility';
import type { LibraryItem, LibraryKind } from '@shared/core/switch-servers/library';
import { LibraryCard } from './library-card';
import {
  filterLibraryItems,
  KIND_TEXT,
  libraryPermissions,
  NO_LIBRARY_FILTER,
  offeredLibraryFilter,
  typeOptions,
} from './library-model';
import { libraryItemsKey } from './library-queries';
import { ReferenceTypesPanel } from './reference-types';
import { skillDetailQueryOptions } from './skill-queries';
import { type SkillPageOrigin, SkillsPanel } from './skills-panel';

function useViewParams() {
  return useParams('library').params;
}

const LibraryTitlebar = observer(function LibraryTitlebar() {
  const { serverId, kind, skillId } = useViewParams();
  const { navigate } = useNavigate();
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const serverDeclaration = switchServersStore.statusFor(serverId)?.user?.server;
  const skillsSupported =
    useFeatureFlags(serverId).skills === true && serverSupportsSkills(serverDeclaration);
  const onSkillDetail = skillsSupported && kind === 'skills' && Boolean(skillId);
  const skillQuery = useQuery(skillDetailQueryOptions(workspaceId, skillId, onSkillDetail));

  if (!onSkillDetail) {
    return <ServerSectionTitlebar serverId={serverId} icon={Library} label="Resources" />;
  }

  const server = switchServersStore.servers.find((s) => s.id === serverId);
  const serverTitle = server ? breadcrumbTitle(server) : null;
  const goTo = (nextKind: LibraryTab) => {
    void appState.navigation.whenLeaveAllowed('library', { serverId, kind: nextKind }, () => {
      navigate('library', { serverId, kind: nextKind });
    });
  };

  return (
    <Titlebar
      leftSlot={
        <TitlebarBreadcrumb
          crumbs={[
            {
              key: 'server',
              icon: serverTitle && <WorkspaceAvatar name={serverTitle} size="sm" active />,
              label: serverTitle ?? 'Workspace',
              maxWidthClassName: 'max-w-40',
            },
            {
              key: 'resources',
              icon: <Library className="size-3.5 shrink-0" />,
              label: 'Resources',
              onClick: () => goTo('references'),
            },
            {
              key: 'skills',
              icon: <Sparkles className="size-3.5 shrink-0" />,
              label: 'Skills',
              onClick: () => goTo('skills'),
            },
            {
              key: 'skill',
              label: skillQuery.data?.title ?? 'Skill',
              maxWidthClassName: 'max-w-64',
            },
          ]}
        />
      }
      rightSlot={
        server && (
          <div className="mr-1 flex items-center gap-1.5">
            <ServerStatusPill server={server} />
          </div>
        )
      }
    />
  );
});

const KINDS = [
  { value: 'references', label: 'References', icon: Link2 },
  { value: 'documents', label: 'Documents', icon: FileText },
  { value: 'skills', label: 'Skills', icon: Sparkles },
  { value: 'packages', label: 'Packages', icon: Package },
  { value: 'types', label: 'Reference types', icon: Shapes },
] as const satisfies readonly { value: LibraryTab; label: string; icon: typeof Link2 }[];

/** The page's tabs: each kind of item, skills, and the types references take. */
export type LibraryTab = LibraryKind | 'skills' | 'types';

const SCOPES = [
  { value: 'all', label: 'All' },
  { value: 'mine', label: 'Mine' },
] as const;

/**
 * The workspace's resources (the gateway's word; "library" in the code): the
 * references and documents anyone may attach to
 * a room, as cards. Each opens a page to change it, see the rooms it is in and
 * attach it to more.
 */
const LibraryPanel = observer(function LibraryPanel() {
  const { serverId, kind: initialKind, skillId, fromAgent } = useViewParams();
  const { navigate } = useNavigate();
  const showNew = useShowModal('newLibraryItemModal');
  const showDelete = useShowModal('deleteLibraryItemModal');
  const showType = useShowModal('referenceTypeModal');
  const serverDeclaration = switchServersStore.statusFor(serverId)?.user?.server;
  const skillsFlag = useFeatureFlags(serverId).skills;
  const skillsSupported = skillsFlag === true && serverSupportsSkills(serverDeclaration);
  const skillsImportSupported =
    skillsFlag === true && serverSupportsSkillsImport(serverDeclaration);
  const skillsSharingSupported =
    skillsFlag === true && serverSupportsSkillsSharing(serverDeclaration);
  const offeredKinds = skillsSupported ? KINDS : KINDS.filter((k) => k.value !== 'skills');
  const [tab, setTab] = useState<LibraryTab>(
    initialKind === 'skills' && !skillsSupported ? 'references' : (initialKind ?? 'references')
  );
  const [skillCreateNonce, setSkillCreateNonce] = useState(0);
  const [skillImportNonce, setSkillImportNonce] = useState(0);
  const [skillResetNonce, setSkillResetNonce] = useState(0);
  const [skillQuery, setSkillQuery] = useState('');
  // Coming back from an item's page lands on that item's kind.
  useEffect(() => {
    if (initialKind) {
      setTab(initialKind === 'skills' && !skillsSupported ? 'references' : initialKind);
    }
  }, [initialKind, skillsSupported]);
  const activeTab: LibraryTab = tab === 'skills' && !skillsSupported ? 'references' : tab;
  const onTypes = activeTab === 'types';
  const onSkills = activeTab === 'skills';
  // The items query and its words follow the tab; types and skills read their own.
  const kind: LibraryKind = onTypes || onSkills ? 'references' : activeTab;
  const [filter, setFilter] = useState(NO_LIBRARY_FILTER);
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const viewer = {
    id: switchServersStore.statusFor(serverId)?.user?.id ?? null,
    isAdmin: administersWorkspaceInScope(serverId),
  };
  const items = useQuery({
    queryKey: libraryItemsKey(workspaceId ?? '', kind),
    queryFn: () => rpc.workspaces.listLibraryItems({ workspaceId: workspaceId as string, kind }),
    enabled: workspaceId !== null && !onTypes && !onSkills,
  });
  const text = KIND_TEXT[kind];
  const all = items.data ?? [];
  const types = kind === 'references' ? typeOptions(all) : [];
  // A type applies only while it is on offer: not on Documents, and not once
  // the last reference of that type is gone (the filter would hide everything
  // with no option showing it is on), as the Rooms filters do.
  const applied = offeredLibraryFilter(filter, types);
  const shown = filterLibraryItems(all, applied, viewer.id);
  const filtering = applied.mineOnly || applied.query.trim() !== '' || applied.type !== null;

  const open = (item: LibraryItem) =>
    navigate('libraryItem', { serverId, kind: item.kind, itemId: item.id });
  const create = () => {
    if (workspaceId === null) return;
    if (onSkills) {
      void appState.navigation.whenLeaveAllowed('library', { serverId, kind: 'skills' }, () => {
        setSkillCreateNonce((n) => n + 1);
      });
    } else if (onTypes) showType({ workspaceId, editing: null });
    else showNew({ workspaceId, kind, onSuccess: (created: LibraryItem) => open(created) });
  };
  const listLabel = onSkills ? 'skills' : onTypes ? 'reference types' : text.title.toLowerCase();

  // Skill detail pages drop the Resources title and tabs; the breadcrumb says where you are.
  if (onSkills && skillId && workspaceId !== null) {
    return (
      <div className="flex h-full min-h-0 flex-1 flex-col overflow-y-auto px-8 py-6">
        <div className="mx-auto w-full max-w-[1280px]">
          <SkillsPanel
            serverId={serverId}
            workspaceId={workspaceId}
            skillId={skillId}
            createNonce={skillCreateNonce}
            importNonce={skillImportNonce}
            resetNonce={skillResetNonce}
            supportsImport={skillsImportSupported}
            sharing={skillsSharingSupported}
            mineOnly={filter.mineOnly}
            onMineOnlyChange={(mineOnly) => setFilter({ ...filter, mineOnly })}
            query={skillQuery}
            onQueryChange={setSkillQuery}
            fromAgent={fromAgent}
          />
        </div>
      </div>
    );
  }

  return (
    <ServerPage
      width={LIST_PAGE_WIDTH}
      title="Resources"
      description={
        skillsSupported
          ? 'References, documents, skills, and collections for your agents and rooms.'
          : 'References, documents, and collections for your agents and rooms.'
      }
      action={
        onSkills && skillsImportSupported ? (
          <DropdownMenu>
            <DropdownMenuTrigger
              render={
                <Button size="sm" disabled={workspaceId === null}>
                  <Plus className="size-4" />
                  New skill
                  <ChevronDown className="size-3.5" />
                </Button>
              }
            />
            <DropdownMenuContent align="end" className="w-max whitespace-nowrap">
              <DropdownMenuItem onClick={create}>
                <Pencil className="size-4" />
                Write a skill
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => {
                  if (workspaceId === null) return;
                  void appState.navigation.whenLeaveAllowed(
                    'library',
                    { serverId, kind: 'skills' },
                    () => {
                      setSkillImportNonce((n) => n + 1);
                    }
                  );
                }}
              >
                <Upload className="size-4" />
                Import…
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : (
          <Button size="sm" disabled={workspaceId === null} onClick={create}>
            <Plus className="size-4" />
            {onSkills ? 'New skill' : onTypes ? 'New reference type' : `New ${text.noun}`}
          </Button>
        )
      }
    >
      {workspaceId === null ? (
        <ServerTableEmpty>
          This server has no workspace yet, so its resources cannot be read.
        </ServerTableEmpty>
      ) : (
        <div className="flex flex-col gap-4">
          <SegmentedControl
            ariaLabel={
              skillsSupported
                ? 'References, documents, skills, packages or reference types'
                : 'References, documents, packages or reference types'
            }
            value={tab}
            onChange={(next) => {
              if (next === tab) return;
              void appState.navigation.whenLeaveAllowed('library', { serverId, kind: next }, () => {
                setTab(next);
                if (skillId) navigate('library', { serverId, kind: next });
              });
            }}
            onReselect={(current) => {
              if (current !== 'skills') return;
              void appState.navigation.whenLeaveAllowed(
                'library',
                { serverId, kind: 'skills' },
                () => {
                  setSkillResetNonce((n) => n + 1);
                  if (skillId) navigate('library', { serverId, kind: 'skills' });
                }
              );
            }}
            options={offeredKinds}
            className="w-max"
          />
          {!onSkills && (
            <ListToolbar
              scope={
                viewer.id !== null && (
                  <SegmentedControl
                    ariaLabel={`Whose ${listLabel}`}
                    value={filter.mineOnly ? 'mine' : 'all'}
                    onChange={(next) => setFilter({ ...filter, mineOnly: next === 'mine' })}
                    options={SCOPES}
                  />
                )
              }
              search={
                <SearchInput
                  containerClassName="w-full"
                  className="h-8"
                  value={filter.query}
                  onChange={(e) => setFilter({ ...filter, query: e.target.value })}
                  placeholder={`Search ${listLabel}…`}
                  aria-label={`Search ${listLabel} by name and description`}
                />
              }
              filters={
                tab === 'references' &&
                types.length > 0 && (
                  <FilterSelect
                    label="Type"
                    anyLabel="Any type"
                    value={applied.type}
                    options={types}
                    onChange={(type) => setFilter({ ...filter, type })}
                  />
                )
              }
            />
          )}
          {tab === 'documents' && (
            // The server keeps an agent's room documents out of this list, which
            // surprises someone who knows one exists: say where it is.
            <p className="text-xs text-foreground-muted">
              Documents an agent writes in a room belong to that room, so they aren’t listed here.
              Find them in the room’s Resources tab.
            </p>
          )}
          {onSkills ? (
            <SkillsPanel
              serverId={serverId}
              workspaceId={workspaceId}
              skillId={skillId ?? null}
              createNonce={skillCreateNonce}
              importNonce={skillImportNonce}
              resetNonce={skillResetNonce}
              supportsImport={skillsImportSupported}
              sharing={skillsSharingSupported}
              mineOnly={filter.mineOnly}
              onMineOnlyChange={(mineOnly) => setFilter({ ...filter, mineOnly })}
              query={skillQuery}
              onQueryChange={setSkillQuery}
              fromAgent={fromAgent}
            />
          ) : onTypes ? (
            <ReferenceTypesPanel workspaceId={workspaceId} viewerId={viewer.id} filter={filter} />
          ) : items.isPending ? (
            <p className="py-2 text-sm text-foreground-muted">Loading…</p>
          ) : items.isError ? (
            <div className="flex flex-col items-start gap-2 rounded-[11px] border border-border px-4 py-4">
              <p className="text-sm text-foreground-muted">
                {failureText(items.error, `Could not read the ${text.title.toLowerCase()}.`)}
              </p>
              <Button size="sm" variant="outline" onClick={() => void items.refetch()}>
                Try again
              </Button>
            </div>
          ) : shown.length === 0 ? (
            filtering ? (
              <p className="py-2 text-sm text-foreground-muted">
                {applied.mineOnly && all.length > 0 && !applied.query.trim() && !applied.type
                  ? `None of these ${text.title.toLowerCase()} are yours.`
                  : `No ${text.noun} matches.`}
              </p>
            ) : (
              <div className="flex flex-col items-start gap-3 rounded-[11px] border border-dashed border-border px-4 py-5">
                <p className="text-sm text-foreground-muted">{text.none}</p>
                <Button size="sm" variant="outline" onClick={create}>
                  <Plus className="size-3.5" />
                  New {text.noun}
                </Button>
              </div>
            )
          ) : (
            <div
              role="list"
              aria-label={text.title}
              className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-[14px]"
            >
              {shown.map((item) => (
                <div role="listitem" key={item.id}>
                  <LibraryCard
                    item={item}
                    viewerId={viewer.id}
                    showYours={!filter.mineOnly}
                    onOpen={() => open(item)}
                    onDelete={
                      libraryPermissions(item, viewer).canDelete
                        ? () => showDelete({ workspaceId, item })
                        : null
                    }
                  />
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </ServerPage>
  );
});

export const libraryView = {
  WrapView: ({
    children,
  }: {
    children: React.ReactNode;
    serverId: string;
    kind?: LibraryTab;
    skillId?: string;
    /** The agent a kept copy's page was opened from, to go back to. */
    fromAgent?: SkillPageOrigin;
  }) => <>{children}</>,
  TitlebarSlot: LibraryTitlebar,
  MainPanel: LibraryPanel,
  canActivate: (params: unknown): GuardResult => {
    const serverId =
      typeof params === 'object' && params !== null
        ? (params as { serverId?: unknown }).serverId
        : undefined;
    if (typeof serverId !== 'string') return homeRedirect();
    return { ok: true };
  },
} satisfies ViewDefinition<{
  serverId: string;
  kind?: LibraryTab;
  skillId?: string;
  fromAgent?: SkillPageOrigin;
}>;
