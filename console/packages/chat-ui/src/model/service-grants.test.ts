import { describe, expect, it } from 'vitest';
import {
  accountChangedNote,
  grantCardNote,
  grantStands,
  grantedRepositoryIds,
  grantedRepositoryNames,
  onOffGrantBlock,
  onOffGrantNote,
  withheldNotes,
} from './service-grants';

const GITHUB = {
  status: 'connected' as const,
  login: 'ada-gh',
  install_url: 'https://github.com/apps/example/installations/new',
  installations: [
    { id: 7, account: 'example-org', repositories: [{ id: 70, name: 'example-org/project' }] },
  ],
};

describe('a grant made for another account', () => {
  const grant = {
    service: 'example',
    name: 'Example',
    access: 'write' as const,
    resources: {},
    summary: 'On, helper reads and writes Example as you.',
  };

  it('does not stand, and says it must be turned on again', () => {
    expect(grantStands(grant)).toBe(true);
    expect(grantStands({ ...grant, account_changed: false })).toBe(true);
    expect(grantStands({ ...grant, account_changed: true })).toBe(false);
    expect(grantStands(null)).toBe(false);
    expect(accountChangedNote('Example')).toBe(
      'This was granted for another Example account, so it gives no access now. Turn it on again for the account connected now.'
    );
  });

  it('on a card, names only the controls the card has', () => {
    expect(grantCardNote({ ...grant, account_changed: true }, true)).toBe(
      'This was granted for another Example account, so it gives no access now. Change it, or remove it.'
    );
    expect(grantCardNote({ ...grant, account_changed: true }, false)).toBe(
      'This was granted for another Example account, so it gives no access now. Remove it.'
    );
    expect(grantCardNote(grant, true)).toBe(grant.summary);
  });
});

describe('GitHub grant helpers', () => {
  it('names the granted repositories, by id once they are out of sight', () => {
    const resources = { installation_id: 7, repository_ids: [70, 71] };
    expect(grantedRepositoryNames(GITHUB, resources)).toEqual([
      'example-org/project',
      'repository 71',
    ]);
    expect(grantedRepositoryNames(undefined, resources)).toEqual([
      'repository 70',
      'repository 71',
    ]);
  });

  it('reads only numeric repository ids', () => {
    expect(grantedRepositoryIds({ repository_ids: [1, 'two', 3] })).toEqual([1, 3]);
    expect(grantedRepositoryIds({})).toEqual([]);
  });
});

describe('turning an on/off grant on', () => {
  const service = {
    name: 'Example',
    status: 'connected' as const,
    unavailable_reason: null,
    workspace_enabled: true,
  };

  it('is allowed for a connected service the workspace has on, or with no workspace switch', () => {
    expect(onOffGrantBlock(service, false)).toBeNull();
    expect(onOffGrantBlock({ ...service, workspace_enabled: null }, false)).toBeNull();
  });

  it('is blocked with the workspace reason while the workspace has it off', () => {
    expect(onOffGrantBlock({ ...service, workspace_enabled: false }, false)).toEqual({
      reason:
        'Example is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.',
      blocksOn: true,
    });
  });

  it('still lets a grant be turned off, saying why it does nothing now', () => {
    expect(onOffGrantBlock({ ...service, workspace_enabled: false }, true)).toMatchObject({
      blocksOn: false,
    });
  });

  it("puts the server's reason before the workspace's", () => {
    expect(
      onOffGrantBlock(
        { ...service, unavailable_reason: 'Maintenance', workspace_enabled: false },
        false
      )
    ).toEqual({ reason: 'Maintenance', blocksOn: true });
  });

  it('sends a service nobody connected to Connectors', () => {
    expect(onOffGrantBlock({ ...service, status: 'not_connected' }, false)).toEqual({
      reason: 'To turn Example on, first connect it from Connectors.',
      blocksOn: true,
    });
  });
});

describe('the note on an on/off grant', () => {
  it('says a longer-lived token may keep working, and promises nothing of disconnecting', () => {
    const note = onOffGrantNote('helper', {
      name: 'Example',
      token_lifetime: 8 * 3600,
      key: null,
      grant_levels: false,
      levels_from_vendor: false,
    });
    expect(note).toContain(
      'A token already handed out may keep working at Example until it expires, up to 8 hours after it was handed out.'
    );
    expect(note).not.toContain('disconnect');
  });

  it('says what Read and Read and write offer where the grant has a level', () => {
    const note = onOffGrantNote('helper', {
      name: 'Stripe',
      token_lifetime: 3600,
      key: null,
      grant_levels: true,
      levels_from_vendor: false,
    });
    expect(note).toContain('With Read it is offered only the tools that look things up');
    expect(note).not.toContain('everything your Stripe connection allows');
  });

  it('says the vendor’s own labels decide the levels where they do', () => {
    const note = onOffGrantNote('helper', {
      name: 'Stripe',
      token_lifetime: 3600,
      key: null,
      grant_levels: true,
      levels_from_vendor: true,
    });
    expect(note).toContain(
      "When enabled, helper accesses Stripe on your behalf. Permissions follow Stripe's tool classifications, with additional restrictions from Switch. Disabling access takes effect within one minute."
    );
  });

  it('says nothing of a token that lives an hour at most', () => {
    expect(
      onOffGrantNote('helper', {
        name: 'Example',
        token_lifetime: 3600,
        key: null,
        grant_levels: false,
        levels_from_vendor: false,
      })
    ).not.toContain('A token');
  });
});

describe('what a grant goes without', () => {
  const issues = { permission: 'issues', level: 'write' as const };

  it('names the App owner and its settings where the App does not ask for it', () => {
    expect(
      withheldNotes({
        withheld_permissions: [
          {
            ...issues,
            given: null,
            missing_from: 'app',
            account: 'example-org',
            url: 'https://github.com/organizations/example-org/settings/apps/example-switch',
          },
        ],
      })
    ).toEqual([
      {
        short: 'No Issues for now',
        text: "No Issues for now: the Switch GitHub App doesn't ask for it yet. Its owner, example-org, adds it in the App's settings on GitHub. The agent gets it within about ten minutes of that.",
        link: {
          label: 'App settings',
          url: 'https://github.com/organizations/example-org/settings/apps/example-switch',
        },
      },
    ]);
  });

  it("names the installation's account and page where the installation has not accepted it", () => {
    const [note] = withheldNotes({
      withheld_permissions: [
        {
          ...issues,
          given: 'read',
          missing_from: 'installation',
          account: 'example-org',
          url: 'https://github.com/organizations/example-org/settings/installations/7',
        },
      ],
    });
    expect(note?.short).toBe('Issues is read-only for now');
    expect(note?.text).toBe(
      'Issues is read-only for now: example-org has accepted only Read for the Switch GitHub App. An owner of example-org accepts more on GitHub. The agent gets it within about ten minutes of that.'
    );
    expect(note?.link).toEqual({
      label: 'Review on GitHub',
      url: 'https://github.com/organizations/example-org/settings/installations/7',
    });
  });

  it('says it could not tell, with no link, where Switch could not read the App', () => {
    expect(
      withheldNotes({
        withheld_permissions: [
          { ...issues, given: null, missing_from: null, account: null, url: null },
        ],
      })
    ).toEqual([
      {
        short: 'No Issues for now',
        text: "No Issues for now. Switch couldn't tell whether the Switch GitHub App or its installation lacks it; ask whoever runs Switch.",
        link: null,
      },
    ]);
  });

  it('says nothing for a grant with everything, or from a server that does not say', () => {
    expect(withheldNotes({ withheld_permissions: [] })).toEqual([]);
    expect(withheldNotes({})).toEqual([]);
  });
});
