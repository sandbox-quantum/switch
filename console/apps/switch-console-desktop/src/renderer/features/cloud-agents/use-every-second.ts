import { useEffect, useState } from 'react';

/** Draws the caller again every second while `active`, so a wait's clock moves on. */
export function useEverySecond(active: boolean): void {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setTick((tick) => tick + 1), 1000);
    return () => clearInterval(timer);
  }, [active]);
}
