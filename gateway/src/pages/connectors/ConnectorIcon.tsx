import type { ConnectorIconSize } from "@switch-console/chat-ui/contracts/connectors";
import { Plug } from "lucide-react";
import BrandTile from "../../components/connectors/BrandTile";
import { isCustomSlug } from "@switch-console/chat-ui/model/custom-connectors";

/** Pixels for each tile size Switch Console's connector pages draw. */
const PIXELS: Record<ConnectorIconSize, number> = {
  sm: 20,
  md: 36,
  lg: 44,
  xl: 64,
};

/** A connector's logo, as the dashboard draws it, at the shared pages' sizes. */
export default function ConnectorIcon({
  slug,
  name,
  size,
  iconUrl,
}: {
  slug: string;
  name: string;
  size: ConnectorIconSize;
  iconUrl?: string | null;
}) {
  if (isCustomSlug(slug)) return <CustomConnectorIcon slug={slug} name={name} size={PIXELS[size]} iconUrl={iconUrl ?? null} />;
  return <BrandTile slug={slug} name={name} size={PIXELS[size]} />;
}

/** A custom connector's tile: the server's icon, or a plug where it has none. */
export function CustomConnectorIcon({
  slug,
  name,
  size,
  iconUrl,
}: {
  slug: string;
  name: string;
  size: number;
  iconUrl: string | null;
}) {
  return (
    <BrandTile slug={slug} name={name} size={size} logoUrl={iconUrl} fallback={<Plug size={Math.round(size * 0.45)} />} />
  );
}
