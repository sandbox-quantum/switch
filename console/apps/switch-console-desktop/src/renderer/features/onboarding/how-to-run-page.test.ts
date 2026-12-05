import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { type CloudChoiceState, HowToRunPage } from './how-to-run-page';

vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc: {} }));

function render(cloud: CloudChoiceState): string {
  return renderToStaticMarkup(
    createElement(HowToRunPage, {
      cloud,
      onBack: () => {},
      onLocal: () => {},
      onExternal: () => {},
    })
  );
}

const OPEN: CloudChoiceState = {
  kind: 'open',
  url: 'https://cloud.example.com',
  connecting: false,
  error: null,
  onConnect: () => {},
};

/** The text of each badge beside the Cloud's title, in the order drawn. */
function cloudBadges(html: string): string[] {
  const title = html.indexOf('Switch Cloud</span>');
  // The description follows the title row.
  const titleRow = html.slice(title, html.indexOf('<span class="block', title));
  return [...titleRow.matchAll(/rounded-full[^>]*>([^<]+)<\/span>/g)].map((match) => match[1]!);
}

describe('How do you want to run Switch Rooms?', () => {
  it('puts Switch Cloud above the two ways of running it yourself', () => {
    const html = render(OPEN);
    const cloud = html.indexOf('Switch Cloud');
    expect(cloud).toBeGreaterThan(-1);
    expect(cloud).toBeLessThan(html.indexOf('On this computer'));
    expect(cloud).toBeLessThan(html.indexOf('Join an existing server'));
  });

  it('puts Switch Cloud last while it cannot be chosen, so the working choices come first', () => {
    const closed = render({ kind: 'closed' });
    expect(closed.indexOf('Switch Cloud')).toBeGreaterThan(closed.indexOf('On this computer'));
    const failed = render({ kind: 'failed', headline: 'Could not read the Cloud.', detail: null });
    expect(failed.indexOf('Switch Cloud')).toBeGreaterThan(failed.indexOf('On this computer'));
  });

  it('calls an open Switch Cloud a beta, between its name and Recommended', () => {
    expect(cloudBadges(render(OPEN))).toEqual(['Beta', 'Recommended']);
  });

  it('calls Switch Cloud no beta while it is coming soon', () => {
    expect(cloudBadges(render({ kind: 'closed' }))).toEqual(['Coming soon']);
  });

  it('calls Switch Cloud no beta while it is unavailable', () => {
    const html = render({ kind: 'failed', headline: 'Could not read the Cloud.', detail: null });
    expect(cloudBadges(html)).toEqual(['Unavailable']);
  });

  it('calls Switch Cloud no beta while it is still being read', () => {
    expect(cloudBadges(render({ kind: 'reading' }))).toEqual([]);
  });
});
