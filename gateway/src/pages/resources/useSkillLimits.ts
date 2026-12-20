import { useEffect, useState } from "react";
import { skillsClient } from "../../data/clients";
import { DEFAULT_SKILL_LIMITS, type SkillLimits } from "./skillFiles";

/**
 * Fetch the server's configured skill limits from `GET /gateway/skills/limits`,
 * falling back to `DEFAULT_SKILL_LIMITS` until loaded or if unavailable.
 */
export function useSkillLimits(enabled = true): SkillLimits {
  const [limits, setLimits] = useState<SkillLimits>(DEFAULT_SKILL_LIMITS);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    void skillsClient.limits()
      .then((res) => {
        if (cancelled) return;
        setLimits({
          uploadMaxBytes: res.upload_max_bytes,
          maxSkillBytes: res.max_skill_bytes,
          maxFileBytes: res.max_file_bytes,
          maxTotalBytes: res.max_total_bytes,
          maxExtraFiles: res.max_extra_files,
          maxSkillsPerAgent: res.max_skills_per_agent,
        });
      })
      .catch(() => {
        // Keep DEFAULT_SKILL_LIMITS fallback.
      });
    return () => {
      cancelled = true;
    };
  }, [enabled]);

  return limits;
}
