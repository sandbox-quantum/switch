import type { PieChart, SeriesChart } from '@switch-console/switch-client/contracts/ui-spec';
import { cn } from '../model/cn';

/**
 * A card's Chart drawn as plain SVG: grouped bars, lines, areas, or a pie.
 * Series take the categorical slots in order; a legend names them when there
 * are two or more (a pie's segments always), and every mark carries its value
 * as a hover title. Text keeps the text colours, never a series'.
 */

/** The categorical slots, light and dark, in their validated order. */
const SLOTS = [
  {
    fill: 'fill-[#2a78d6] dark:fill-[#3987e5]',
    stroke: 'stroke-[#2a78d6] dark:stroke-[#3987e5]',
    swatch: 'bg-[#2a78d6] dark:bg-[#3987e5]',
  },
  {
    fill: 'fill-[#eb6834] dark:fill-[#d95926]',
    stroke: 'stroke-[#eb6834] dark:stroke-[#d95926]',
    swatch: 'bg-[#eb6834] dark:bg-[#d95926]',
  },
  {
    fill: 'fill-[#1baf7a] dark:fill-[#199e70]',
    stroke: 'stroke-[#1baf7a] dark:stroke-[#199e70]',
    swatch: 'bg-[#1baf7a] dark:bg-[#199e70]',
  },
  {
    fill: 'fill-[#eda100] dark:fill-[#c98500]',
    stroke: 'stroke-[#eda100] dark:stroke-[#c98500]',
    swatch: 'bg-[#eda100] dark:bg-[#c98500]',
  },
  {
    fill: 'fill-[#e87ba4] dark:fill-[#d55181]',
    stroke: 'stroke-[#e87ba4] dark:stroke-[#d55181]',
    swatch: 'bg-[#e87ba4] dark:bg-[#d55181]',
  },
  {
    fill: 'fill-[#008300] dark:fill-[#008300]',
    stroke: 'stroke-[#008300] dark:stroke-[#008300]',
    swatch: 'bg-[#008300] dark:bg-[#008300]',
  },
  {
    fill: 'fill-[#6250d6] dark:fill-[#9085e9]',
    stroke: 'stroke-[#6250d6] dark:stroke-[#9085e9]',
    swatch: 'bg-[#6250d6] dark:bg-[#9085e9]',
  },
  {
    fill: 'fill-[#e34948] dark:fill-[#e66767]',
    stroke: 'stroke-[#e34948] dark:stroke-[#e66767]',
    swatch: 'bg-[#e34948] dark:bg-[#e66767]',
  },
] as const;

/**
 * Past the eight slots a series takes one again, dashed where it is a line so
 * the two still differ; the legend names every one.
 */
const slot = (index: number) => SLOTS[index % SLOTS.length];
const repeats = (index: number) => index >= SLOTS.length;

const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const compact = new Intl.NumberFormat(undefined, {
  notation: 'compact',
  maximumFractionDigits: 1,
});

const WIDTH = 480;
const HEIGHT = 240;
const BAR_MAX = 24;
const GAP = 2;

/** Round ticks covering `[min, max]`, about `count` steps of 1, 2, 2.5 or 5 times a power of ten. */
export function niceTicks(min: number, max: number, count = 4): number[] {
  const low = Math.min(min, max);
  const high = max === min ? min + 1 : Math.max(min, max);
  const raw = (high - low) / count;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * magnitude).find((s) => s >= raw) ?? raw;
  const first = Math.floor(low / step) * step;
  const last = Math.ceil(high / step) * step;
  const ticks: number[] = [];
  for (let i = 0; first + i * step <= last + step / 1e6; i++)
    ticks.push(Number((first + i * step).toPrecision(12)));
  return ticks;
}

/** A bar from `base` to `end` (y), `w` wide at `x`, rounded 4px at its data end only. */
function barPath(x: number, base: number, end: number, w: number): string {
  const r = Math.min(4, w / 2, Math.abs(base - end));
  if (end <= base)
    return `M${x},${base}V${end + r}Q${x},${end} ${x + r},${end}H${x + w - r}Q${x + w},${end} ${x + w},${end + r}V${base}Z`;
  return `M${x},${base}V${end - r}Q${x},${end} ${x + r},${end}H${x + w - r}Q${x + w},${end} ${x + w},${end - r}V${base}Z`;
}

/** `text` cut to about what fits in `width` units at the axis font. */
function fit(text: string, width: number): string {
  const chars = Math.max(3, Math.floor(width / 6));
  return text.length > chars ? `${text.slice(0, chars - 1)}…` : text;
}

function Legend({ names }: { names: string[] }) {
  return (
    <ul className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-foreground-muted">
      {names.map((name, index) => (
        <li key={name} className="flex items-center gap-1.5">
          <span aria-hidden className={cn('size-2 shrink-0 rounded-full', slot(index).swatch)} />
          {name}
        </li>
      ))}
    </ul>
  );
}

function SeriesPlot({ chart, title }: { chart: SeriesChart; title: string }) {
  const values = chart.series.flatMap((series) => series.values);
  const fromZero = chart.type !== 'line';
  const ticks = niceTicks(
    Math.min(...values, ...(fromZero ? [0] : [])),
    Math.max(...values, ...(fromZero ? [0] : []))
  );
  const lowTick = ticks[0];
  const highTick = ticks[ticks.length - 1];
  const left = chart.yLabel ? 56 : 40;
  const bottom = chart.xLabel ? 40 : 24;
  const top = 10;
  const right = 10;
  const plotW = WIDTH - left - right;
  const plotH = HEIGHT - top - bottom;
  const y = (value: number) => top + plotH - ((value - lowTick) / (highTick - lowTick)) * plotH;
  const band = plotW / chart.categories.length;
  const center = (index: number) => left + band * index + band / 2;
  const base = y(Math.min(Math.max(0, lowTick), highTick));
  const count = chart.series.length;
  const barW = Math.max(
    2,
    Math.min(BAR_MAX, (Math.min(band * 0.8, count * (BAR_MAX + GAP)) - (count - 1) * GAP) / count)
  );
  const groupW = count * barW + (count - 1) * GAP;
  return (
    <svg
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      role="img"
      aria-label={title}
      className="h-auto w-full overflow-visible"
    >
      {ticks.map((tick) => (
        <g key={tick}>
          <line
            x1={left}
            x2={WIDTH - right}
            y1={y(tick)}
            y2={y(tick)}
            className="stroke-border"
            strokeWidth={1}
          />
          <text
            x={left - 6}
            y={y(tick)}
            textAnchor="end"
            dominantBaseline="middle"
            className="fill-foreground-muted text-[10px]"
          >
            {compact.format(tick)}
          </text>
        </g>
      ))}
      {chart.categories.map((category, index) => (
        <text
          key={category}
          x={center(index)}
          y={top + plotH + 14}
          textAnchor="middle"
          className="fill-foreground-muted text-[10px]"
        >
          <title>{category}</title>
          {fit(category, band)}
        </text>
      ))}
      {chart.xLabel && (
        <text
          x={left + plotW / 2}
          y={HEIGHT - 4}
          textAnchor="middle"
          className="fill-foreground-muted text-[11px]"
        >
          {chart.xLabel}
        </text>
      )}
      {chart.yLabel && (
        <text
          transform={`translate(12 ${top + plotH / 2}) rotate(-90)`}
          textAnchor="middle"
          className="fill-foreground-muted text-[11px]"
        >
          {chart.yLabel}
        </text>
      )}
      {chart.type === 'bar'
        ? chart.series.map((series, s) =>
            series.values.map((value, c) => (
              <path
                key={`${series.name}:${chart.categories[c]}`}
                d={barPath(center(c) - groupW / 2 + s * (barW + GAP), base, y(value), barW)}
                className={slot(s).fill}
              >
                <title>{`${series.name} · ${chart.categories[c]}: ${number.format(value)}`}</title>
              </path>
            ))
          )
        : chart.series.map((series, s) => {
            const points = series.values.map((value, c) => [center(c), y(value)] as const);
            const line = points.map(([px, py]) => `${px},${py}`).join(' ');
            return (
              <g key={series.name}>
                {chart.type === 'area' && (
                  <polygon
                    points={`${points[0][0]},${base} ${line} ${points[points.length - 1][0]},${base}`}
                    className={cn(slot(s).fill, 'opacity-10')}
                  />
                )}
                <polyline
                  points={line}
                  fill="none"
                  strokeWidth={2}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                  strokeDasharray={repeats(s) ? '6 4' : undefined}
                  className={slot(s).stroke}
                />
                {points.map(([px, py], c) => (
                  <circle
                    key={chart.categories[c]}
                    cx={px}
                    cy={py}
                    r={4}
                    strokeWidth={2}
                    className={cn(slot(s).fill, 'stroke-background')}
                  >
                    <title>{`${series.name} · ${chart.categories[c]}: ${number.format(series.values[c])}`}</title>
                  </circle>
                ))}
              </g>
            );
          })}
    </svg>
  );
}

function PiePlot({ chart, title }: { chart: PieChart; title: string }) {
  const total = chart.segments.reduce((sum, segment) => sum + segment.value, 0);
  const r = 90;
  const c = 100;
  let angle = -Math.PI / 2;
  const point = (a: number) => `${c + r * Math.cos(a)},${c + r * Math.sin(a)}`;
  return (
    <div className="flex flex-wrap items-center gap-4">
      <svg viewBox="0 0 200 200" role="img" aria-label={title} className="size-40 shrink-0">
        {chart.segments.map((segment, index) => {
          const share = segment.value / total;
          const start = angle;
          angle += share * 2 * Math.PI;
          const label = `${segment.label}: ${number.format(segment.value)} (${Math.round(share * 100)}%)`;
          if (share >= 0.9999)
            return (
              <circle key={segment.label} cx={c} cy={c} r={r} className={slot(index).fill}>
                <title>{label}</title>
              </circle>
            );
          return (
            <path
              key={segment.label}
              d={`M${c},${c}L${point(start)}A${r},${r} 0 ${share > 0.5 ? 1 : 0} 1 ${point(angle)}Z`}
              strokeWidth={2}
              strokeLinejoin="round"
              className={cn(slot(index).fill, 'stroke-background')}
            >
              <title>{label}</title>
            </path>
          );
        })}
      </svg>
      <ul className="flex min-w-0 flex-col gap-1 text-xs text-foreground-muted">
        {chart.segments.map((segment, index) => (
          <li key={segment.label} className="flex items-center gap-1.5">
            <span aria-hidden className={cn('size-2 shrink-0 rounded-full', slot(index).swatch)} />
            <span className="text-foreground">{segment.label}</span>
            <span>
              {number.format(segment.value)} · {Math.round((segment.value / total) * 100)}%
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function CardChart({ title, chart }: { title: string; chart: PieChart | SeriesChart }) {
  return (
    <figure className="flex flex-col gap-2">
      <figcaption className="text-xs font-medium text-foreground">{title}</figcaption>
      {chart.type === 'pie' ? (
        <PiePlot chart={chart} title={title} />
      ) : (
        <>
          <SeriesPlot chart={chart} title={title} />
          {chart.series.length > 1 && <Legend names={chart.series.map((series) => series.name)} />}
        </>
      )}
    </figure>
  );
}
