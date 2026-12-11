/**
 * `useObserved`: MobX state read from a hook re-renders the component using it,
 * even when that component is not an observer. It stands in for
 * mobx-react-lite 4's `useObserver`, which navigation, modals and the command
 * palette are built on.
 */
import { observable, onBecomeObserved, onBecomeUnobserved, runInAction } from 'mobx';
import { act, Component, type ReactNode, StrictMode, useLayoutEffect, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useObserved } from '@renderer/lib/hooks/use-observed';

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('useObserved', () => {
  it('re-renders a plain component when what it read changes', () => {
    const store = observable({ view: 'home' });
    let renders = 0;
    function View() {
      renders++;
      return <span>{useObserved(() => store.view)}</span>;
    }

    act(() => root.render(<View />));
    expect(container.textContent).toBe('home');
    const before = renders;

    act(() => {
      runInAction(() => (store.view = 'rooms'));
    });
    expect(container.textContent).toBe('rooms');
    expect(renders).toBe(before + 1);
  });

  it('leaves the component alone when something it did not read changes', () => {
    const store = observable({ view: 'home', other: 0 });
    let renders = 0;
    function View() {
      renders++;
      return <span>{useObserved(() => store.view)}</span>;
    }

    act(() => root.render(<View />));
    const before = renders;
    act(() => {
      runInAction(() => store.other++);
    });
    expect(renders).toBe(before);
  });

  it('follows what the read depends on now, not on the first render', () => {
    const params = observable.map<string, string>({ a: 'one', b: 'two' });
    let pick: (key: string) => void = () => {};
    function View() {
      const [key, setKey] = useState('a');
      pick = setKey;
      return <span>{useObserved(() => params.get(key))}</span>;
    }

    act(() => root.render(<View />));
    act(() => pick('b'));
    expect(container.textContent).toBe('two');

    act(() => {
      runInAction(() => params.set('b', 'TWO'));
    });
    expect(container.textContent).toBe('TWO');
  });

  it('catches a change a child makes before the hook has subscribed', () => {
    const store = observable({ count: 0 });
    function Child() {
      // Children's layout effects run before their parent's.
      useLayoutEffect(() => {
        runInAction(() => (store.count = 1));
      }, []);
      return null;
    }
    function View() {
      const value = useObserved(() => store.count);
      return (
        <span>
          {value}
          <Child />
        </span>
      );
    }

    act(() => root.render(<View />));
    expect(container.textContent).toBe('1');
  });

  it('does not loop on a read that returns a fresh object each time', () => {
    const store = observable({ view: 'home' });
    let renders = 0;
    function View() {
      renders++;
      const { view } = useObserved(() => ({ view: store.view }));
      return <span>{view}</span>;
    }

    act(() => root.render(<View />));
    expect(renders).toBeLessThanOrEqual(2);
    act(() => {
      runInAction(() => (store.view = 'rooms'));
    });
    expect(container.textContent).toBe('rooms');
  });

  it('does not loop on a read that returns fresh functions each time', () => {
    const store = observable({ items: ['a', 'b'] });
    let renders = 0;
    function View() {
      renders++;
      const actions = useObserved(() => store.items.map((id) => ({ id, run: () => id })));
      return <span>{actions.map((a) => a.run()).join(',')}</span>;
    }

    act(() => root.render(<View />));
    expect(renders).toBeLessThanOrEqual(2);
    act(() => {
      runInAction(() => store.items.push('c'));
    });
    expect(container.textContent).toBe('a,b,c');
    expect(renders).toBeLessThanOrEqual(4);
  });

  it('keeps what it observes observed across re-renders, and lets go on unmount', () => {
    const store = observable({ view: 'home' });
    const events: string[] = [];
    onBecomeObserved(store, 'view', () => events.push('observed'));
    onBecomeUnobserved(store, 'view', () => events.push('unobserved'));
    let bump: () => void = () => {};
    function View() {
      const [, setN] = useState(0);
      bump = () => setN((n) => n + 1);
      return <span>{useObserved(() => store.view)}</span>;
    }

    act(() => root.render(<View />));
    act(() => bump());
    act(() => bump());
    expect(events).toEqual(['observed']);

    act(() => root.render(<span />));
    expect(events).toEqual(['observed', 'unobserved']);
  });

  it('keeps following changes under strict mode', () => {
    const store = observable({ view: 'home' });
    function View() {
      return <span>{useObserved(() => store.view)}</span>;
    }

    act(() =>
      root.render(
        <StrictMode>
          <View />
        </StrictMode>
      )
    );
    expect(container.textContent).toBe('home');
    act(() => {
      runInAction(() => (store.view = 'rooms'));
    });
    expect(container.textContent).toBe('rooms');
  });

  it('throws what the read throws, so an error boundary catches it', () => {
    const store = observable({ ok: true });
    class Boundary extends Component<{ children: ReactNode }, { error: string | null }> {
      state = { error: null as string | null };
      static getDerivedStateFromError(error: Error) {
        return { error: error.message };
      }
      render() {
        return this.state.error ?? this.props.children;
      }
    }
    function View() {
      const ok = useObserved(() => {
        if (!store.ok) throw new Error('broken');
        return store.ok;
      });
      return <span>{String(ok)}</span>;
    }

    act(() =>
      root.render(
        <Boundary>
          <View />
        </Boundary>
      )
    );
    expect(container.textContent).toBe('true');
    const quiet = vi.spyOn(console, 'error').mockImplementation(() => {});
    act(() => {
      runInAction(() => (store.ok = false));
    });
    quiet.mockRestore();
    expect(container.textContent).toBe('broken');
  });
});
