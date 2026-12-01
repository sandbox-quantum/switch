import { describe, expect, it } from 'vitest';
import { CpuMeter, parseProcStat } from './cpu';

const stat = (user: number, idle: number, iowait = 0) =>
  `cpu  ${user} 0 0 ${idle} ${iowait} 0 0 0 0 0\ncpu0 ${user} 0 0 ${idle} ${iowait} 0 0 0 0 0\nbtime 1\n`;

describe('parseProcStat', () => {
  it('reads busy and total jiffies from the aggregate line', () => {
    expect(parseProcStat('cpu  10 1 4 100 5 2 3 1 7 0\nintr 1\n')).toEqual({
      total: 126,
      busy: 21,
    });
  });

  it('refuses a missing or malformed line', () => {
    expect(parseProcStat('')).toBeNull();
    expect(parseProcStat('cpu0 1 2 3 4 5 6 7 8\n')).toBeNull();
    expect(parseProcStat('cpu  1 2 3\n')).toBeNull();
    expect(parseProcStat('cpu  1 2 3 x 5 6 7 8\n')).toBeNull();
    expect(parseProcStat(`cpu  ${'9'.repeat(21)} 0 0 0 0 0 0 0\n`)).toBeNull();
  });
});

describe('CpuMeter', () => {
  it('gives the busy share since the last reading, never a first-reading guess', async () => {
    const readings = [stat(100, 900), stat(150, 1000, 50), stat(150, 1100), null, stat(10, 10)];
    const meter = new CpuMeter(async () => readings.shift() ?? null);
    expect(await meter.percent()).toBeNull(); // the baseline
    expect(await meter.percent()).toBe(25); // 50 busy of 200
    expect(await meter.percent()).toBe(0);
    expect(await meter.percent()).toBeNull(); // unreadable
    expect(await meter.percent()).toBeNull(); // a new baseline after a gap
  });

  it('gives null when the counters go backwards or do not move', async () => {
    const readings = [stat(100, 900), stat(50, 900), stat(50, 900)];
    const meter = new CpuMeter(async () => readings.shift() ?? null);
    await meter.percent();
    expect(await meter.percent()).toBeNull();
    expect(await meter.percent()).toBeNull();
  });

  it('never reads over 100', async () => {
    const readings = [stat(100, 100), stat(300, 100)];
    const meter = new CpuMeter(async () => readings.shift() ?? null);
    await meter.percent();
    expect(await meter.percent()).toBe(100);
  });
});
