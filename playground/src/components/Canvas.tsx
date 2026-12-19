import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

export type Device = "desktop" | "tablet" | "phone";

/** The page's size on the board, as each device shows it. */
export const DEVICE_SIZE: Record<Device, { width: number; height: number }> = {
  desktop: { width: 1280, height: 820 },
  tablet: { width: 768, height: 1024 },
  phone: { width: 390, height: 844 },
};

const MIN_ZOOM = 0.1;
const MAX_ZOOM = 4;
const MARGIN = 48;

type View = { x: number; y: number; zoom: number };

const clamp = (zoom: number) => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoom));

/**
 * The drafting board: the page floats on it at its device size, fitted to
 * the board's width (scroll to see the rest of it), and the
 * board zooms (pinch, or Ctrl/⌘ and scroll, or the buttons) and pans
 * (scroll, drag the board, or hold space and drag anywhere, over the page
 * too). While panning, a sheet over the page keeps the frame from taking the
 * pointer.
 */
export function Canvas({ device, children }: { device: Device; children: ReactNode }) {
  const viewport = useRef<HTMLDivElement>(null);
  const [view, setView] = useState<View>({ x: 0, y: 0, zoom: 1 });
  const [space, setSpace] = useState(false);
  const [dragging, setDragging] = useState<{ x: number; y: number; from: View } | null>(null);
  const size = DEVICE_SIZE[device];

  const fit = useCallback(() => {
    const box = viewport.current?.getBoundingClientRect();
    if (!box) return;
    const zoom = clamp(Math.min((box.width - MARGIN * 2) / size.width, 1));
    setView({ zoom, x: (box.width - size.width * zoom) / 2, y: Math.max(MARGIN, (box.height - size.height * zoom) / 2) });
  }, [size.width, size.height]);

  const zoomAt = useCallback((next: number, at?: { x: number; y: number }) => {
    const box = viewport.current?.getBoundingClientRect();
    if (!box) return;
    const point = at ?? { x: box.width / 2, y: box.height / 2 };
    setView((held) => {
      const zoom = clamp(next);
      const scale = zoom / held.zoom;
      return { zoom, x: point.x - (point.x - held.x) * scale, y: point.y - (point.y - held.y) * scale };
    });
  }, []);

  useLayoutEffect(fit, [fit]);
  useEffect(() => {
    const element = viewport.current;
    if (!element) return;
    const observer = new ResizeObserver(() => fit());
    observer.observe(element);
    return () => observer.disconnect();
  }, [fit]);

  useEffect(() => {
    const element = viewport.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const box = element.getBoundingClientRect();
      if (event.ctrlKey || event.metaKey) {
        setView((held) => {
          const zoom = clamp(held.zoom * Math.exp(-event.deltaY * 0.01));
          const scale = zoom / held.zoom;
          const x = event.clientX - box.left;
          const y = event.clientY - box.top;
          return { zoom, x: x - (x - held.x) * scale, y: y - (y - held.y) * scale };
        });
      } else {
        setView((held) => ({ ...held, x: held.x - event.deltaX, y: held.y - event.deltaY }));
      }
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, []);

  useEffect(() => {
    const typing = (target: EventTarget | null) =>
      target instanceof HTMLElement && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName));
    const down = (event: KeyboardEvent) => {
      if (event.code === "Space" && !typing(event.target)) {
        event.preventDefault();
        setSpace(true);
      }
    };
    const up = (event: KeyboardEvent) => {
      if (event.code === "Space") setSpace(false);
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
    };
  }, []);

  useEffect(() => {
    if (!dragging) return;
    const move = (event: PointerEvent) =>
      setView({ ...dragging.from, x: dragging.from.x + event.clientX - dragging.x, y: dragging.from.y + event.clientY - dragging.y });
    const stop = () => setDragging(null);
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
    return () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
    };
  }, [dragging]);

  const startDrag = (event: React.PointerEvent) => {
    if (event.button !== 0 && event.button !== 1) return;
    event.preventDefault();
    setDragging({ x: event.clientX, y: event.clientY, from: view });
  };

  return (
    <div
      className={`viewport${space || dragging ? " panning" : ""}${dragging ? " dragging" : ""}`}
      ref={viewport}
      onPointerDown={(event) => {
        // The board itself pans; over the page, only with space held (the sheet below takes the pointer then).
        if (event.target === event.currentTarget || space) startDrag(event);
      }}
    >
      <div
        className="world"
        style={{ width: size.width, height: size.height, transform: `translate(${view.x}px, ${view.y}px) scale(${view.zoom})` }}
      >
        {children}
        {(space || dragging) && <div className="pan-sheet" onPointerDown={startDrag} />}
      </div>
      <div className="zoom-bar" role="group" aria-label="Zoom">
        <button className="icon-btn" aria-label="Zoom out" title="Zoom out" onClick={() => zoomAt(view.zoom / 1.25)}>
          −
        </button>
        <button className="zoom-level" aria-label="Zoom to 100%" title="Zoom to 100%" onClick={() => zoomAt(1)}>
          {Math.round(view.zoom * 100)}%
        </button>
        <button className="icon-btn" aria-label="Zoom in" title="Zoom in" onClick={() => zoomAt(view.zoom * 1.25)}>
          +
        </button>
        <button className="zoom-fit" aria-label="Fit to width" title="Fit to width" onClick={fit}>
          Fit
        </button>
      </div>
    </div>
  );
}
