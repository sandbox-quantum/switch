import { ArrowDown } from "lucide-react";
import type { WorkflowHandoffSpec } from "../model/workflow-types";

export interface HandoffPillProps {
  handoff: WorkflowHandoffSpec;
  active?: boolean;
  onClick?: () => void;
}

/**
 * Quiet vertical connector and pill between two rooms in a Spotlight Canvas stack.
 */
export function HandoffPill({ handoff, active = false, onClick }: HandoffPillProps) {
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
      <button
        type="button"
        onClick={onClick}
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 6,
          padding: "5px 12px",
          borderRadius: 999,
          border: active
            ? "1px solid var(--sw-primary, #0e90bf)"
            : "1px solid var(--sw-border, rgba(27,24,23,0.14))",
          background: "var(--sw-card, #ffffff)",
          fontSize: 12,
          fontWeight: 500,
          cursor: onClick ? "pointer" : "default",
          color: "var(--sw-foreground, #1b1817)",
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
