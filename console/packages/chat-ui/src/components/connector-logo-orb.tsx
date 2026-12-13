import { Lock, Plug, Trash2 } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import type {
  ConnectorStatusView,
  ConnectorTier,
  WorkflowConnectorResourceItem,
  WorkflowConnectorResourcesView,
} from "../model/workflow-types";

const TIERS: { id: ConnectorTier; label: string }[] = [
  { id: "off", label: "Off" },
  { id: "read", label: "Read" },
  { id: "write", label: "Write" },
  { id: "destructive", label: "Destructive" },
];

export interface ConnectorLogoOrbProps {
  service: string;
  label?: string;
  tier: ConnectorTier;
  scope?: string | null;
  status?: ConnectorStatusView;
  isSandbox?: boolean;
  disabled?: boolean;
  /** Optional renderer for the real vendor logo mark (e.g. Gateway's BrandTile). */
  renderLogo?: (service: string, size: number) => ReactNode;
  onChangeTier?: (tier: ConnectorTier) => void;
  onChangeScope?: (scope: string) => void;
  onRemoveConnector?: () => void;
  onConnectService?: (service: string) => void;
  loadResources?: (service: string) => Promise<WorkflowConnectorResourcesView>;
}

function defaultMonogram(slug: string): string {
  return slug
    .split("-")
    .map((part) => part[0]?.toUpperCase() ?? "")
    .join("")
    .slice(0, 2);
}

function prettyName(slug: string): string {
  const known: Record<string, string> = {
    github: "GitHub",
    pagerduty: "PagerDuty",
    datadog: "Datadog",
    notion: "Notion",
    linear: "Linear",
    sentry: "Sentry",
  };
  if (known[slug]) return known[slug];
  return slug
    .split("-")
    .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : ""))
    .join(" ");
}

/**
 * Silent connector logo orb acting as both status anchor and tier popover.
 *
 * Enforces the two-level model visually: when an account is linked with a
 * Read-only ceiling, Write and Destructive options are locked with plain copy.
 */
export function ConnectorLogoOrb({
  service,
  label,
  tier,
  scope,
  status,
  isSandbox = true,
  disabled = false,
  renderLogo,
  onChangeTier,
  onChangeScope,
  onRemoveConnector,
  onConnectService,
  loadResources,
}: ConnectorLogoOrbProps) {
  const [open, setOpen] = useState(false);
  const [scopeDraft, setScopeDraft] = useState(scope ?? "");
  const [resources, setResources] = useState<WorkflowConnectorResourceItem[]>([]);
  const [resourcesLoading, setResourcesLoading] = useState(false);
  const [resourcesLoaded, setResourcesLoaded] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const displayName = label ?? prettyName(service);
  const connected = status?.connected === true;
  const ceiling = status?.ceiling ?? null;
  const readOnlyCeiling = connected && ceiling === "read";
  const dryRun = status?.dry_run ?? (isSandbox && (!connected || tier === "write" || tier === "destructive"));

  useEffect(() => {
    setScopeDraft(scope ?? "");
  }, [scope]);

  useEffect(() => {
    if (!open || !connected || !loadResources || resourcesLoaded) return;
    let cancelled = false;
    setResourcesLoading(true);
    loadResources(service)
      .then((res) => {
        if (!cancelled) {
          setResources(res.items ?? []);
          setResourcesLoaded(true);
        }
      })
      .catch(() => {
        if (!cancelled) setResourcesLoaded(true);
      })
      .finally(() => {
        if (!cancelled) setResourcesLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, connected, loadResources, service, resourcesLoaded]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const isOff = tier === "off";
  const ringStyle = isOff
    ? "1px solid var(--sw-border, rgba(27,24,23,0.12))"
    : connected
      ? "1px solid var(--sw-border, rgba(27,24,23,0.18))"
      : "1.5px dashed var(--sw-border, rgba(27,24,23,0.28))";

  return (
    <div ref={rootRef} style={{ position: "relative", display: "inline-flex" }}>
      <button
        type="button"
        aria-label={`${displayName} connector (${tier}${connected ? ", connected" : ", sample data"})`}
        aria-expanded={open}
        disabled={disabled}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((prev) => !prev);
        }}
        style={{
          position: "relative",
          width: 34,
          height: 34,
          borderRadius: 999,
          border: ringStyle,
          background: "var(--sw-card, #ffffff)",
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          cursor: disabled ? "default" : "pointer",
          opacity: isOff ? 0.45 : 1,
          padding: 0,
        }}
        title={`${displayName} · ${tier}${dryRun ? " (Sample data · Dry-run)" : ""}`}
      >
        {renderLogo ? (
          renderLogo(service, 20)
        ) : (
          <span style={{ fontSize: 11, fontWeight: 600 }}>{defaultMonogram(service)}</span>
        )}
        {!isOff && (
          <span
            aria-hidden
            style={{
              position: "absolute",
              right: -1,
              bottom: -1,
              width: 9,
              height: 9,
              borderRadius: 999,
              border: "1.5px solid var(--sw-card, #ffffff)",
              background: connected
                ? "var(--sw-success, #15803d)"
                : "var(--sw-warning, #b45309)",
            }}
          />
        )}
      </button>

      {open && (
        <div
          role="dialog"
          aria-label={`${displayName} access settings`}
          onClick={(e) => e.stopPropagation()}
          style={{
            position: "absolute",
            top: 40,
            right: 0,
            zIndex: 50,
            width: 304,
            maxWidth: "calc(100vw - 32px)",
            padding: 14,
            borderRadius: 14,
            border: "1px solid var(--sw-border, rgba(27,24,23,0.14))",
            background: "var(--sw-popover, #ffffff)",
            color: "var(--sw-popover-foreground, #1b1817)",
            boxShadow: "0 16px 40px rgba(27, 24, 23, 0.16)",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              {renderLogo ? renderLogo(service, 22) : <strong>{defaultMonogram(service)}</strong>}
              <div>
                <div style={{ fontSize: 13.5, fontWeight: 600 }}>{displayName}</div>
                <div style={{ fontSize: 11.5, opacity: 0.72 }}>
                  {connected
                    ? `${status?.external_identity || "Connected"} · ${ceiling === "read" ? "Read-only limit" : "Read & Write limit"}`
                    : "Not connected · Sample data"}
                </div>
              </div>
            </div>
            {scope && (
              <span
                title={scope}
                style={{
                  fontSize: 11,
                  padding: "2px 8px",
                  borderRadius: 999,
                  background: "var(--sw-muted, #f6f4f0)",
                  whiteSpace: "nowrap",
                  maxWidth: 128,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  flexShrink: 0,
                }}
              >
                {scope}
              </span>
            )}
          </div>

          <p style={{ margin: "10px 0 8px", fontSize: 11.5, lineHeight: 1.45, opacity: 0.78 }}>
            Account access sets the maximum limit for this connector; this room narrows Read, Write, or Destructive within it.
          </p>

          <div
            role="group"
            aria-label={`${displayName} permission tier`}
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
              gap: 4,
              padding: 3,
              borderRadius: 10,
              background: "var(--sw-muted, #f6f4f0)",
            }}
          >
            {TIERS.map((option) => {
              const lockedByCeiling =
                readOnlyCeiling && (option.id === "write" || option.id === "destructive");
              const active = tier === option.id;
              return (
                <button
                  key={option.id}
                  type="button"
                  disabled={lockedByCeiling || !onChangeTier}
                  aria-pressed={active}
                  onClick={() => {
                    if (!lockedByCeiling && onChangeTier) {
                      onChangeTier(option.id);
                    }
                  }}
                  style={{
                    border: "none",
                    borderRadius: 8,
                    padding: "6px 4px",
                    fontSize: 11.5,
                    fontWeight: active ? 600 : 500,
                    cursor: lockedByCeiling ? "not-allowed" : "pointer",
                    background: active ? "var(--sw-card, #ffffff)" : "transparent",
                    opacity: lockedByCeiling ? 0.45 : 1,
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    gap: 3,
                  }}
                >
                  {lockedByCeiling && <Lock size={10} aria-hidden />}
                  {option.label}
                </button>
              );
            })}
          </div>

          {readOnlyCeiling && (
            <div
              style={{
                marginTop: 8,
                fontSize: 11.5,
                lineHeight: 1.4,
                padding: "6px 8px",
                borderRadius: 8,
                background: "var(--sw-warning-muted, rgba(180,83,9,0.1))",
              }}
            >
              Write and Destructive are locked by your Read-only account access. Reconnect {displayName} with Write access to unlock.
            </div>
          )}

          {isSandbox && dryRun && !isOff && (
            <div
              style={{
                marginTop: 8,
                fontSize: 11.5,
                lineHeight: 1.4,
                padding: "6px 8px",
                borderRadius: 8,
                background: "var(--sw-muted, #f6f4f0)",
              }}
            >
              {connected
                ? "Sandbox safety: Write and Destructive actions run in dry-run mode until you go live."
                : "Running on Sample data in Sandbox. Connect before going live."}
            </div>
          )}

          {onChangeScope && (
            <div style={{ marginTop: 10 }}>
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  fontSize: 11.5,
                  fontWeight: 500,
                  marginBottom: 4,
                  opacity: 0.78,
                }}
              >
                <span>
                  {service === "github" ? "Repository scope (optional)" : "Target scope (optional)"}
                </span>
                {scope && (
                  <button
                    type="button"
                    onClick={() => {
                      setScopeDraft("");
                      onChangeScope("");
                    }}
                    style={{
                      border: "none",
                      background: "transparent",
                      fontSize: 11,
                      opacity: 0.72,
                      cursor: "pointer",
                      padding: 0,
                      textDecoration: "underline",
                    }}
                  >
                    Clear
                  </button>
                )}
              </div>

              {resources.length > 0 && (
                <select
                  aria-label={`Choose ${displayName} scope`}
                  value={resources.some((r) => r.label === scopeDraft) ? scopeDraft : ""}
                  onChange={(e) => {
                    const picked = e.target.value;
                    if (!picked) return;
                    setScopeDraft(picked);
                    onChangeScope(picked);
                  }}
                  style={{
                    width: "100%",
                    marginBottom: 6,
                    padding: "6px 8px",
                    borderRadius: 8,
                    border: "1px solid var(--sw-border, rgba(27,24,23,0.16))",
                    background: "var(--sw-card, #ffffff)",
                    color: "var(--sw-foreground, #1b1817)",
                    fontSize: 12,
                  }}
                >
                  <option value="">
                    {resourcesLoading
                      ? "Loading..."
                      : `Pick from your ${displayName} account...`}
                  </option>
                  {resources.map((item) => (
                    <option key={item.id} value={item.label}>
                      {item.label}
                    </option>
                  ))}
                </select>
              )}

              <div style={{ display: "flex", gap: 6 }}>
                <input
                  type="text"
                  aria-label={`${displayName} scope`}
                  value={scopeDraft}
                  onChange={(e) => setScopeDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      onChangeScope(scopeDraft.trim());
                    }
                  }}
                  placeholder={service === "github" ? "owner/repo (optional)" : "Scope (optional)"}
                  style={{
                    flex: 1,
                    minWidth: 0,
                    padding: "5px 8px",
                    borderRadius: 8,
                    border: "1px solid var(--sw-border, rgba(27,24,23,0.16))",
                    background: "var(--sw-card, #ffffff)",
                    color: "var(--sw-foreground, #1b1817)",
                    fontSize: 12,
                  }}
                />
                <button
                  type="button"
                  disabled={scopeDraft.trim() === (scope ?? "")}
                  onClick={() => onChangeScope(scopeDraft.trim())}
                  style={{
                    padding: "0 10px",
                    borderRadius: 8,
                    border: "1px solid var(--sw-border, rgba(27,24,23,0.18))",
                    background: "var(--sw-muted, #f6f4f0)",
                    color: "var(--sw-foreground, #1b1817)",
                    fontSize: 11.5,
                    fontWeight: 600,
                    cursor: scopeDraft.trim() === (scope ?? "") ? "default" : "pointer",
                    opacity: scopeDraft.trim() === (scope ?? "") ? 0.45 : 1,
                  }}
                >
                  Save
                </button>
              </div>
            </div>
          )}

          {!connected && onConnectService && (
            <button
              type="button"
              onClick={() => {
                setOpen(false);
                onConnectService(service);
              }}
              style={{
                marginTop: 10,
                width: "100%",
                height: 32,
                borderRadius: 999,
                border: "none",
                background: "var(--sw-primary, #1b1817)",
                color: "var(--sw-primary-foreground, #fefdfc)",
                fontSize: 12,
                fontWeight: 600,
                cursor: "pointer",
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                gap: 6,
              }}
            >
              <Plug size={13} aria-hidden />
              Connect {displayName}
            </button>
          )}

          {onRemoveConnector && (
            <div
              style={{
                marginTop: 10,
                paddingTop: 8,
                borderTop: "1px solid var(--sw-border, rgba(27,24,23,0.08))",
                display: "flex",
                justifyContent: "flex-end",
              }}
            >
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  onRemoveConnector();
                }}
                style={{
                  border: "none",
                  background: "transparent",
                  color: "var(--sw-destructive, #dc2626)",
                  fontSize: 11.5,
                  fontWeight: 500,
                  cursor: "pointer",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 4,
                  padding: "2px 4px",
                }}
              >
                <Trash2 size={11} aria-hidden /> Remove from room
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
