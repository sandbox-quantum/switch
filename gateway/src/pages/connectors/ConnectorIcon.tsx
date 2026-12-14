import type { ConnectorIconSize } from "@switch-console/chat-ui/contracts/connectors";
import BrandTile from "../../components/connectors/BrandTile";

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
}: {
  slug: string;
  name: string;
  size: ConnectorIconSize;
}) {
  return <BrandTile slug={slug} name={name} size={PIXELS[size]} />;
}
