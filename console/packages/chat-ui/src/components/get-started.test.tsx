import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  type GetStartedFrame,
  type GetStartedFrameProps,
  MeetBuddyScreen,
  PROVIDER_ASK_ID,
  PROVIDERS_AFTER_S,
  ProviderScreen,
  SettingUpScreen,
} from './get-started';

afterEach(cleanup);

/** A frame that draws what it is handed plainly, and keeps the props of its last draw. */
function recordingFrame() {
  const seen: GetStartedFrameProps[] = [];
  const Frame: GetStartedFrame = (props) => {
    seen.push(props);
    return (
      <div data-step={props.step}>
        {props.lines.map((line) => (
          <p key={line}>{line}</p>
        ))}
        {props.children !== null && <main>{props.children}</main>}
        <footer>{props.actions}</footer>
      </div>
    );
  };
  return { Frame, last: () => seen.at(-1)! };
}

describe('MeetBuddyScreen', () => {
  it('is the dashboard’s Meet switch-buddy: buddy’s own lines, the last carried on to the providers', () => {
    const { Frame, last } = recordingFrame();
    render(
      <MeetBuddyScreen Frame={Frame} firstName="Max" here="Console" actions={null}>
        <p>card</p>
      </MeetBuddyScreen>
    );
    expect(last()).toMatchObject({
      step: 'meet',
      title: 'Meet switch-buddy',
      carriedLineId: null,
      lastLineId: PROVIDER_ASK_ID,
      cardDelay: 0,
      leaving: false,
    });
    expect(last().lines[0]).toBe('Hey Max! I’ll be your assistant for everything Switch Rooms.');
    expect(last().lines[1]).toContain('or right here in Console.');
    expect(screen.getByText('card')).toBeTruthy();
  });

  it('draws no card when there is nothing to put in it', () => {
    const { Frame } = recordingFrame();
    const { container } = render(
      <MeetBuddyScreen Frame={Frame} firstName={null} here="the dashboard" actions={null}>
        {null}
      </MeetBuddyScreen>
    );
    expect(container.querySelector('main')).toBeNull();
  });
});

describe('ProviderScreen', () => {
  it('opens afresh as the first page: buddy asks, with no Back', () => {
    const { Frame, last } = recordingFrame();
    render(
      <ProviderScreen Frame={Frame} firstPage onBack={vi.fn()} onSkip={vi.fn()} retry={null}>
        <p>cards</p>
      </ProviderScreen>
    );
    expect(last()).toMatchObject({
      step: 'providers',
      title: 'Set up an AI provider',
      lines: ['To start things off, let’s set up an AI provider for me!'],
      carriedLineId: null,
      cardDelay: 0,
    });
    expect(screen.queryByText('Back')).toBeNull();
    expect(screen.getByText('Skip for now')).toBeTruthy();
  });

  it('carries buddy’s line on from Meet switch-buddy, with Back, and Try again where set', () => {
    const { Frame, last } = recordingFrame();
    const onBack = vi.fn();
    const retry = vi.fn();
    render(
      <ProviderScreen
        Frame={Frame}
        firstPage={false}
        onBack={onBack}
        onSkip={vi.fn()}
        retry={retry}
      >
        <p>cards</p>
      </ProviderScreen>
    );
    expect(last()).toMatchObject({ carriedLineId: PROVIDER_ASK_ID, cardDelay: PROVIDERS_AFTER_S });
    fireEvent.click(screen.getByText('Back'));
    fireEvent.click(screen.getByText('Try again'));
    expect(onBack).toHaveBeenCalledTimes(1);
    expect(retry).toHaveBeenCalledTimes(1);
  });
});

describe('SettingUpScreen', () => {
  const stages = [
    { label: 'Getting Switch Cloud ready', state: 'done' as const },
    { label: 'Connecting Claude Code', state: 'current' as const },
    { label: 'Finalizing your buddy', state: 'next' as const },
  ];

  it('ticks the stages under buddy’s lines, with what else it needs below', () => {
    const { Frame, last } = recordingFrame();
    render(
      <SettingUpScreen
        Frame={Frame}
        done={false}
        leaving={false}
        lines={['Great choice!']}
        stages={stages}
        note={null}
        actions={null}
      >
        <p>sign in here</p>
      </SettingUpScreen>
    );
    expect(last()).toMatchObject({ step: 'setup', title: 'Setting up switch-buddy' });
    expect(screen.getByRole('status', { name: 'Setting up switch-buddy…' })).toBeTruthy();
    expect(screen.getByText('Connecting Claude Code')).toBeTruthy();
    expect(screen.getByText('sign in here')).toBeTruthy();
  });

  it('says it is ready with no card once done', () => {
    const { Frame, last } = recordingFrame();
    const { container } = render(
      <SettingUpScreen
        Frame={Frame}
        done
        leaving
        lines={['Everything is set up, let’s start!']}
        stages={stages}
        note={null}
        actions={null}
      >
        <p>sign in here</p>
      </SettingUpScreen>
    );
    expect(last()).toMatchObject({ step: 'ready', leaving: true });
    expect(container.querySelector('main')).toBeNull();
  });
});
