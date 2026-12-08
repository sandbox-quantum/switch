import { Button } from '@switch-console/chat-ui/primitives/button';
import { PageHeader } from '@switch-console/chat-ui/primitives/page-header';
import { ToggleGroup, ToggleGroupItem } from '@switch-console/chat-ui/primitives/toggle-group';
import { useQueryClient } from '@tanstack/react-query';
import { RefreshCw } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import React, { useCallback, useState } from 'react';
import { useAgentInstallationStatuses } from '@renderer/lib/stores/use-agent-installation-statuses';
import { recheckThisComputer } from '@renderer/lib/stores/use-this-computer-report';
import { SearchInput } from '@renderer/lib/ui/search-input';
import { settingsServer } from '../pages/settings-server';
import { CliAgentsList, type AgentFilter } from './CliAgentsList';
import { DevicesProviders } from './devices-providers';

export const AgentsSettingsPage = observer(function AgentsSettingsPage() {
  const { server } = settingsServer();
  const queryClient = useQueryClient();
  const [searchQuery, setSearchQuery] = useState('');
  const [filter, setFilter] = useState<AgentFilter>('all');
  const [refreshing, setRefreshing] = useState(false);
  const { probeAll } = useAgentInstallationStatuses();

  const handleRefresh = useCallback(() => {
    setRefreshing(true);
    // Both checks run again: the controller's report, which the page shows
    // when there is one, and Console's own, which install and update use.
    const controller = recheckThisComputer(queryClient);
    probeAll(undefined, {
      onSettled: () => {
        void Promise.all([
          controller,
          queryClient.invalidateQueries({ queryKey: ['provider-readiness'] }),
        ]).finally(() => setRefreshing(false));
      },
    });
  }, [probeAll, queryClient]);

  return (
    <>
      <PageHeader
        sticky
        title="AI providers"
        description={`The AI providers on this computer and on your other devices, for the agents you run on ${server?.name ?? 'this Switch server'}: install, sign in and check them here.`}
      >
        {/* <DefaultAgentSelector /> */}
        <div className="flex items-center justify-between gap-2">
          <ToggleGroup
            multiple={false}
            value={[filter]}
            onValueChange={([value]) => {
              if (value) setFilter(value as AgentFilter);
            }}
          >
            <ToggleGroupItem value="all">All</ToggleGroupItem>
            <ToggleGroupItem value="installed">Installed</ToggleGroupItem>
            <ToggleGroupItem value="uninstalled">Not installed</ToggleGroupItem>
          </ToggleGroup>
          <div className="flex items-center gap-2">
            <SearchInput
              placeholder="Search agents…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              containerClassName="w-56"
            />
            <Button
              variant="outline"
              size="icon"
              onClick={() => void handleRefresh()}
              disabled={refreshing}
              aria-label="Refresh agent detection"
            >
              <RefreshCw className={refreshing ? 'animate-spin' : ''} />
            </Button>
          </div>
        </div>
      </PageHeader>
      <DevicesProviders group="cloud" />
      <div className="flex flex-col gap-3">
        <h2 className="px-3 pt-4 text-[13px] font-semibold text-foreground">This computer</h2>
        <CliAgentsList searchQuery={searchQuery} filter={filter} onFilterChange={setFilter} />
      </div>
      <DevicesProviders group="others" />
    </>
  );
});
