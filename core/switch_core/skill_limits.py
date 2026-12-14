"""Central, configurable size and count limits for Switch skills.

Every limit enforced across skill validation, zip/folder import, request body
caps, and client upload checks is defined here once and configured through
``Config`` (environment variables).
"""

from __future__ import annotations

from dataclasses import dataclass

# Multipart framing overhead added on top of `upload_max_bytes` for the
# ASGI request body cap (`BodyLimit`).
SKILL_IMPORT_BODY_OVERHEAD_BYTES = 1 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SkillLimits:
    """All configurable skill size and count limits."""

    upload_max_bytes: int = 25 * 1024 * 1024
    max_skill_bytes: int = 64 * 1024
    max_file_bytes: int = 64 * 1024
    max_total_bytes: int = 256 * 1024
    max_extra_files: int = 20
    max_skills_per_agent: int = 16

    @property
    def import_body_max_bytes(self) -> int:
        return self.upload_max_bytes + SKILL_IMPORT_BODY_OVERHEAD_BYTES

    def as_dict(self) -> dict[str, int]:
        return {
            "upload_max_bytes": self.upload_max_bytes,
            "max_skill_bytes": self.max_skill_bytes,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_extra_files": self.max_extra_files,
            "max_skills_per_agent": self.max_skills_per_agent,
        }


DEFAULT_SKILL_LIMITS = SkillLimits()
_active_limits: SkillLimits = DEFAULT_SKILL_LIMITS


def get_skill_limits() -> SkillLimits:
    """Return the active skill limits (configured from `Config` at startup)."""
    return _active_limits


def set_skill_limits(limits: SkillLimits) -> None:
    """Install the active skill limits for this process."""
    global _active_limits
    _active_limits = limits
