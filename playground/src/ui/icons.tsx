import type { SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

function svg(size: number, props: SVGProps<SVGSVGElement>, children: React.ReactNode) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" aria-hidden="true" {...props}>
      {children}
    </svg>
  );
}

const stroke = { stroke: "currentColor", strokeWidth: 1.5, strokeLinecap: "round", strokeLinejoin: "round" } as const;

export const Logo = ({ size = 22, ...props }: IconProps) => (
  <svg width={size} height={size} viewBox="0 0 22 22" fill="none" aria-hidden="true" {...props}>
    <rect x="2" y="2" width="18" height="18" rx="5" stroke="currentColor" strokeWidth="2" />
    <path d="M7 14.5 11 7l4 7.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);
export const Plus = ({ size = 14, ...props }: IconProps) => svg(size, props, <path d="M8 2v12M2 8h12" {...stroke} strokeWidth={2} />);
export const Moon = ({ size = 16, ...props }: IconProps) =>
  svg(size, props, <path d="M13.5 9.5A6 6 0 0 1 6.5 2.5a6 6 0 1 0 7 7Z" fill="currentColor" />);
export const Sun = ({ size = 16, ...props }: IconProps) =>
  svg(
    size,
    props,
    <>
      <circle cx="8" cy="8" r="3" {...stroke} />
      <path d="M8 1v1.5M8 13.5V15M1 8h1.5M13.5 8H15M3 3l1 1M12 12l1 1M3 13l1-1M12 4l1-1" {...stroke} />
    </>,
  );
export const Chevron = ({ size = 10, ...props }: IconProps) => (
  <svg width={size} height={size} viewBox="0 0 10 10" aria-hidden="true" {...props}>
    <path d="M3 1l4 4-4 4" stroke="currentColor" strokeWidth="1.6" fill="none" strokeLinecap="round" />
  </svg>
);
export const At = ({ size = 16, ...props }: IconProps) =>
  svg(
    size,
    props,
    <>
      <circle cx="8" cy="8" r="2.6" {...stroke} />
      <path d="M10.6 5.4v3.4a1.6 1.6 0 0 0 3.2 0V8A5.8 5.8 0 1 0 11 12.9" {...stroke} />
    </>,
  );
export const ArrowUp = ({ size = 14, ...props }: IconProps) => svg(size, props, <path d="M8 13V3M4 7l4-4 4 4" {...stroke} strokeWidth={2} />);
export const Reload = ({ size = 16, ...props }: IconProps) =>
  svg(size, props, <path d="M13 8a5 5 0 1 1-1.5-3.6M13 2.5v3h-3" {...stroke} />);
export const External = ({ size = 16, ...props }: IconProps) =>
  svg(size, props, <path d="M9 3h4v4M13 3 7.5 8.5M11 9.5V13H3V5h3.5" {...stroke} />);
export const Trash = ({ size = 14, ...props }: IconProps) =>
  svg(size, props, <path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5M7 7v4M9 7v4" {...stroke} />);
export const Close = ({ size = 16, ...props }: IconProps) => svg(size, props, <path d="M4 4l8 8M12 4l-8 8" {...stroke} />);
export const More = ({ size = 16, ...props }: IconProps) =>
  svg(
    size,
    props,
    <>
      <circle cx="3.5" cy="8" r="1.2" fill="currentColor" />
      <circle cx="8" cy="8" r="1.2" fill="currentColor" />
      <circle cx="12.5" cy="8" r="1.2" fill="currentColor" />
    </>,
  );
export const Stop = ({ size = 12, ...props }: IconProps) => svg(size, props, <rect x="4" y="4" width="8" height="8" rx="1.5" fill="currentColor" />);
export const Gear = ({ size = 16, ...props }: IconProps) =>
  svg(
    size,
    props,
    <>
      <circle cx="8" cy="8" r="2.2" {...stroke} />
      <path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1" {...stroke} />
    </>,
  );
