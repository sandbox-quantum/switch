import { Box, type SxProps, type Theme } from "@mui/material";
import { LayoutGrid } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { pluginsClient } from "../../data/clients";
import { type AppEntry, type TileColor, tileColor } from "./appModel";

export const TILES: Record<TileColor, { background: string; ink: string }> = {
  pink: { background: "#f6cfd0", ink: "#8d3a3d" },
  green: { background: "#dcf5d2", ink: "#3a7426" },
  blue: { background: "#d1eef5", ink: "#1f6f82" },
  yellow: { background: "#f7e9b8", ink: "#7c611a" },
  lilac: { background: "#e2dcf7", ink: "#55469a" },
};

/** The app's cover image as an object URL, once read; null while it is not, or where it has none. */
function useCover(slug: string, cover: string | null): string | null {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (cover === null) {
      setUrl(null);
      return;
    }
    let made: string | null = null;
    let dropped = false;
    pluginsClient
      .cover(slug)
      .then((blob) => {
        if (dropped) return;
        made = URL.createObjectURL(blob);
        setUrl(made);
      })
      .catch((error: unknown) => {
        // The tile's colour stands in for a cover that could not be read.
        console.warn(`Could not read the cover image of app ${slug}`, error);
      });
    return () => {
      dropped = true;
      if (made) URL.revokeObjectURL(made);
    };
  }, [slug, cover]);
  return url;
}

/** A tile in `color`, holding `image` where there is one and a glyph in its corner where there is not. */
export function Tile({
  color,
  image,
  glyph,
  children,
  sx,
}: {
  color: TileColor;
  /** The address of the picture that covers the tile. */
  image: string | null;
  /** The glyph's size in pixels. */
  glyph: number;
  /** What sits on top of the picture, such as a state chip. */
  children?: ReactNode;
  sx?: SxProps<Theme>;
}) {
  const tile = TILES[color];
  const inset = glyph >= 60 ? { right: 18, bottom: 14 } : { right: 12, bottom: 10 };
  return (
    <Box
      sx={[
        { position: "relative", overflow: "hidden", bgcolor: tile.background, color: tile.ink, borderRadius: "18px" },
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      {image ? (
        <Box
          component="img"
          src={image}
          alt=""
          sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "cover" }}
        />
      ) : (
        <Box aria-hidden sx={{ position: "absolute", opacity: 0.55, ...inset }}>
          <LayoutGrid size={glyph} strokeWidth={1.25} />
        </Box>
      )}
      {children && <Box sx={{ position: "absolute", left: 14, top: 14 }}>{children}</Box>}
    </Box>
  );
}

/**
 * The picture an app goes by: its cover image, or, where it has none, a tile
 * in its colour with a glyph. It fills the box its `sx` gives it.
 */
export default function AppArt({
  app,
  glyph,
  children,
  sx,
}: {
  app: Pick<AppEntry, "slug" | "about">;
  glyph: number;
  children?: ReactNode;
  sx?: SxProps<Theme>;
}) {
  const cover = useCover(app.slug, app.about.cover);
  return (
    <Tile color={tileColor(app)} image={cover} glyph={glyph} sx={sx}>
      {children}
    </Tile>
  );
}
