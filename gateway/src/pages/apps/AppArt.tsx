import { Box, type SxProps, type Theme } from "@mui/material";
import { LayoutGrid } from "lucide-react";
import { useEffect, useState } from "react";
import { pluginsClient } from "../../data/clients";
import { type AppEntry, type TileColor, tileColor } from "./appModel";

const TILES: Record<TileColor, { background: string; ink: string }> = {
  pink: { background: "#F7CFD1", ink: "#8C4A50" },
  green: { background: "#DDF5D3", ink: "#4B7A3C" },
  blue: { background: "#D5E8F7", ink: "#3D6A8F" },
  yellow: { background: "#F8E9BF", ink: "#86691C" },
  lilac: { background: "#E4DAF7", ink: "#62499A" },
};

/** The app's cover image as an object URL, once read; null while it is not, or where it has none. */
function useCover(app: Pick<AppEntry, "slug" | "about">): string | null {
  const [url, setUrl] = useState<string | null>(null);
  const { slug } = app;
  const { hasCover } = app.about;
  useEffect(() => {
    if (!hasCover) {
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
  }, [slug, hasCover]);
  return url;
}

/**
 * The picture an app goes by: its cover image, or, where it has none, a tile
 * in its colour with a glyph. It fills the box its `sx` gives it.
 */
export default function AppArt({
  app,
  glyph,
  sx,
}: {
  app: Pick<AppEntry, "slug" | "about">;
  /** The glyph's size in pixels. */
  glyph: number;
  sx?: SxProps<Theme>;
}) {
  const cover = useCover(app);
  const tile = TILES[tileColor(app)];
  return (
    <Box
      aria-hidden
      sx={{
        position: "relative",
        overflow: "hidden",
        bgcolor: tile.background,
        color: tile.ink,
        display: "grid",
        placeItems: "center",
        ...sx,
      }}
    >
      {cover ? (
        <Box
          component="img"
          src={cover}
          alt=""
          sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "cover" }}
        />
      ) : (
        <LayoutGrid size={glyph} strokeWidth={1.4} style={{ opacity: 0.6 }} />
      )}
    </Box>
  );
}
