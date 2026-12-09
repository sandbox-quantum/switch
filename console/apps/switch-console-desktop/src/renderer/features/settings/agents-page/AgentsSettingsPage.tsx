import { Card } from '@switch-console/chat-ui/components/detail-card';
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
import { CliAgentsList, type AgentFilter } from './CliAgentsList';
import { DevicesProviders } from './devices-providers';

export const AgentsSettingsPage = observer(function AgentsSettingsPage() {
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
        description="The AI providers on this computer and on your other devices, for your agents: install, sign in and check them here."
      />
      <div className="flex flex-col gap-4 pb-6">
        <DevicesProviders group="cloud" />
        <Card title="This computer">
          {/* The filter and search are this computer's: only its list can be installed from here. */}
          <div className="flex flex-wrap items-center justify-between gap-2">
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
                placeholder="Search providers…"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                containerClassName="w-56"
              />
              <Button
                variant="outline"
                size="icon"
                onClick={() => void handleRefresh()}
                disabled={refreshing}
                aria-label="Check this computer’s providers again"
              >
                <RefreshCw className={refreshing ? 'animate-spin' : ''} />
              </Button>
            </div>
          </div>
          <CliAgentsList searchQuery={searchQuery} filter={filter} onFilterChange={setFilter} />
        </Card>
        <DevicesProviders group="others" />
      </div>
    </>
  );
});
