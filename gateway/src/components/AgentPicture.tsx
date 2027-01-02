import { agentInitials, resolveAgentAvatarSrc } from "@switch-console/chat-ui/model/agent-avatar";
import { isBuddyIconUrl } from "@switch-console/chat-ui/model/switch-buddy";
import { useLayoutEffect, useRef, useState } from "react";

/** switch-buddy's picture as the dashboard ships it (`public/switch-buddy.png`). */
const BUDDY_PICTURE = "/switch-buddy.png";

/**
 * The picture to load for an agent, or null for its initials. switch-buddy's
 * template picture is drawn from the dashboard's own copy, as Console draws it
 * from its bundled one, so the buddy has its current face whatever the
 * address it names serves.
 */
export function agentPictureSrc(iconUrl: string | null, name: string, thirdParty: boolean | null): string | null {
  return isBuddyIconUrl(iconUrl) ? BUDDY_PICTURE : resolveAgentAvatarSrc(iconUrl, name, thirdParty);
}

/**
 * An agent's picture, or its initials. A generated avatar, drawn from the
 * agent's name by an outside service, is loaded only where the server allows
 * it (`thirdParty`), as Console and the messaging apps do; until the server
 * says (null), initials.
 */
export default function AgentPicture({
  name,
  iconUrl,
  size,
  thirdParty,
}: {
  name: string;
  iconUrl: string | null;
  size: number;
  thirdParty: boolean | null;
}) {
  const src = agentPictureSrc(iconUrl, name, thirdParty);
  const [failed, setFailed] = useState<string | null>(null);
  const [loaded, setLoaded] = useState<string | null>(null);
  const imgRef = useRef<HTMLImageElement>(null);

  useLayoutEffect(() => {
    const img = imgRef.current;
    if (src !== null && img?.complete && img.naturalWidth > 0) {
      setLoaded(src);
    }
  }, [src]);
  const shape = "inline-flex shrink-0 items-center justify-center rounded-full";
  const fontSize = Math.max(8, Math.round(size * 0.4));
  if (src === null || failed === src)
    return (
      <span
        className={`${shape} bg-background-2 font-medium text-foreground-muted`}
        style={{ width: size, height: size, fontSize }}
        title={name}
      >
        {agentInitials(name)}
      </span>
    );
  const ready = loaded === src;
  return (
    <span
      className={`${shape} relative overflow-hidden ${ready ? "" : "bg-background-2 font-medium text-foreground-muted"}`}
      style={{ width: size, height: size, fontSize }}
      title={ready ? undefined : name}
    >
      {!ready && agentInitials(name)}
      <img
        ref={imgRef}
        src={src}
        alt=""
        width={size}
        height={size}
        className={`absolute inset-0 size-full rounded-full object-cover ${ready ? "" : "opacity-0"}`}
        onLoad={() => setLoaded(src)}
        onError={() => setFailed(src)}
      />
    </span>
  );
}
