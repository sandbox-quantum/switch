// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { type UISpec, uiSpecSchema } from '@switch-console/switch-client/contracts/ui-spec';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { withChatHost } from '../testing';
import { niceTicks } from '../ui/card-chart';
import { MessageCard } from './message-card';

afterEach(cleanup);

const SPEC: UISpec = uiSpecSchema.parse({
  root: 'card',
  elements: {
    card: {
      type: 'Card',
      props: { title: 'Weekly deploys', subtitle: 'Last 3 weeks' },
      children: ['fields', 'table', 'chart', 'pie', 'divider', 'image', 'actions'],
    },
    fields: { type: 'Fields', props: {}, children: ['f1'] },
    f1: { type: 'Field', props: { label: 'Status', value: 'Passed' }, children: [] },
    table: {
      type: 'Table',
      props: {
        headers: ['Service', 'p95'],
        rows: [['api', '120 ms']],
        align: ['left', 'right'],
        caption: 'From the last hour',
      },
      children: [],
    },
    chart: {
      type: 'Chart',
      props: {
        title: 'Deploys',
        chart: {
          type: 'bar',
          categories: ['W1', 'W2', 'W3'],
          series: [
            { name: 'prod', values: [3, 5, 4] },
            { name: 'staging', values: [8, 6, 9] },
          ],
          yLabel: 'deploys',
        },
      },
      children: [],
    },
    pie: {
      type: 'Chart',
      props: {
        title: 'Share',
        chart: {
          type: 'pie',
          segments: [
            { label: 'api', value: 3 },
            { label: 'web', value: 1 },
          ],
        },
      },
      children: [],
    },
    divider: { type: 'Divider', props: {}, children: [] },
    image: {
      type: 'Image',
      props: { url: 'https://example.com/graph.png', alt: 'Latency graph' },
      children: [],
    },
    actions: { type: 'Actions', props: {}, children: ['ship', 'docs'] },
    ship: {
      type: 'Button',
      props: { id: 'ship', label: 'Ship it', style: 'primary' },
      children: [],
    },
    docs: {
      type: 'LinkButton',
      props: { label: 'Runbook', url: 'https://example.com/runbook' },
      children: [],
    },
  },
});

function draw(props: Partial<Parameters<typeof MessageCard>[0]> = {}, openLink = vi.fn()) {
  const onPress = vi.fn();
  render(
    withChatHost(
      <MessageCard
        spec={SPEC}
        answer={null}
        press={null}
        disabled={false}
        onPress={onPress}
        {...props}
      />,
      { openLink }
    )
  );
  return { onPress, openLink };
}

describe('MessageCard', () => {
  it('draws every element of the spec', () => {
    draw();
    expect(screen.getByText('Weekly deploys')).toBeInTheDocument();
    expect(screen.getByText('Status')).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'p95' })).toHaveClass('text-right');
    expect(screen.getByRole('img', { name: 'Deploys' })).toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Share' })).toBeInTheDocument();
    expect(screen.getByText('staging')).toBeInTheDocument();
    expect(screen.getAllByText('75%', { exact: false }).length).toBeGreaterThan(0);
  });

  it('asks before loading an image from elsewhere', () => {
    draw();
    expect(screen.queryByRole('img', { name: 'Latency graph' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Load image' }));
    expect(screen.getByRole('img', { name: 'Latency graph' })).toHaveAttribute(
      'referrerpolicy',
      'no-referrer'
    );
  });

  it('presses a Button and opens a LinkButton', () => {
    const { onPress, openLink } = draw();
    fireEvent.click(screen.getByRole('button', { name: 'Ship it' }));
    expect(onPress).toHaveBeenCalledWith(expect.objectContaining({ id: 'ship' }));
    fireEvent.click(screen.getByRole('button', { name: 'Runbook' }));
    expect(openLink).toHaveBeenCalledWith('https://example.com/runbook');
  });

  it('takes the Buttons off an answered card and says who pressed what', () => {
    draw({ answer: { by: 'alice', label: 'Ship it' } });
    expect(screen.queryByRole('button', { name: 'Ship it' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Runbook' })).toBeInTheDocument();
    expect(screen.getByText(/alice pressed/)).toBeInTheDocument();
    expect(screen.queryByText(/chose/)).toBeNull();
  });

  it('holds the Buttons while a press waits, and says why one was refused', () => {
    draw({
      press: { requestId: 'r', buttonId: 'ship', state: 'pressing', error: null, failure: null },
    });
    expect(screen.getByRole('button', { name: 'Ship it' })).toBeDisabled();
    cleanup();
    draw({
      press: {
        requestId: 'r',
        buttonId: 'ship',
        state: 'failed',
        error: 'Already answered.',
        failure: 'other',
      },
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Already answered.');
    expect(screen.getByRole('button', { name: 'Ship it' })).toBeEnabled();
  });

  it('says in a toast, once, that only the named people may press, and keeps the card open', () => {
    const toast = vi.fn();
    const press = {
      requestId: 'r',
      buttonId: 'ship',
      state: 'failed' as const,
      error: 'Only Elena can answer this card.',
      failure: 'not-a-presser' as const,
    };
    const card = () =>
      withChatHost(
        <MessageCard spec={SPEC} answer={null} press={press} disabled={false} onPress={vi.fn()} />,
        { toast }
      );
    const { rerender } = render(card());
    rerender(card());
    expect(toast).toHaveBeenCalledTimes(1);
    // The server's sentence alone, so no host runs a title and a description together.
    expect(toast).toHaveBeenCalledWith({
      title: 'Only Elena can answer this card.',
      variant: 'destructive',
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Ship it' })).toBeEnabled();
  });

  it('says a refusal with no reason as one finished sentence', () => {
    const toast = vi.fn();
    render(
      withChatHost(
        <MessageCard
          spec={SPEC}
          answer={null}
          press={{
            requestId: 'r',
            buttonId: 'ship',
            state: 'failed',
            error: null,
            failure: 'not-a-presser',
          }}
          disabled={false}
          onPress={vi.fn()}
        />,
        { toast }
      )
    );
    expect(toast).toHaveBeenCalledWith({
      title: 'You can’t answer this card.',
      variant: 'destructive',
    });
  });
});

describe('niceTicks', () => {
  it('covers the range in round steps', () => {
    expect(niceTicks(0, 9)).toEqual([0, 2.5, 5, 7.5, 10]);
    expect(niceTicks(-3, 5)).toEqual([-4, -2, 0, 2, 4, 6]);
  });
});
