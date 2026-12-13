import { ArrowDown, X } from "lucide-react";
import type { WorkflowHandoffSpec } from "../model/workflow-types";

export interface HandoffPillProps {
  handoff: WorkflowHandoffSpec;
  active?: boolean;
  onClick?: () => void;
  onRemove?: () => void;
}

/**
 * Quiet vertical connector and pill between two rooms in a Spotlight Canvas stack.
 */
export function HandoffPill({ handoff, active = false, onClick, onRemove }: HandoffPillProps) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        padding: "4px 0",
      }}
    >
      <div
        aria-hidden
        style={{
          width: 1,
          height: 12,
          background: "var(--sw-border, rgba(27,24,23,0.16))",
        }}
      />
      <div
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 4,
          maxWidth: "100%",
          padding: onRemove ? "4px 6px 4px 12px" : "5px 12px",
          borderRadius: 999,
          border: active
            ? "1px solid var(--sw-primary, #0e90bf)"
            : "1px solid var(--sw-border, rgba(27,24,23,0.14))",
          background: "var(--sw-card, #ffffff)",
          fontSize: 12,
          fontWeight: 500,
          color: "var(--sw-foreground, #1b1817)",
        }}
      >
        <button
          type="button"
          onClick={onClick}
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            border: "none",
            background: "transparent",
            padding: 0,
            font: "inherit",
            color: "inherit",
            cursor: onClick ? "pointer" : "default",
            textAlign: "left",
            minWidth: 0,
            overflowWrap: "anywhere",
          }}
        >
          {active && (
            <span
              aria-label="Handoff active"
              style={{
                width: 7,
                height: 7,
                borderRadius: 999,
                background: "var(--sw-success, #15803d)",
              }}
            />
          )}
          <ArrowDown size={12} aria-hidden />
          <span>{handoff.label}</span>
        </button>
        {onRemove && (
          <button
            type="button"
            aria-label={`Remove handoff ${handoff.label}`}
            title="Remove handoff"
            onClick={(e) => {
              e.stopPropagation();
              onRemove();
            }}
            style={{
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              width: 18,
              height: 18,
              borderRadius: 999,
              border: "none",
              background: "transparent",
              color: "inherit",
              opacity: 0.52,
              cursor: "pointer",
              padding: 0,
            }}
          >
            <X size={11} aria-hidden />
          </button>
        )}
      </div>
      <div
        aria-hidden
        style={{
          width: 1,
          height: 12,
          background: "var(--sw-border, rgba(27,24,23,0.16))",
        }}
      />
    </div>
  );
}
