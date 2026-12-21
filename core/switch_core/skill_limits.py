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
    # Skills attached to one room (`room_user_skills`).
    max_skills_per_room: int = 16
    # What one agent gets of its rooms' skills, across its active rooms:
    # distinct skills, and rooms that give it any. Past either the rest are
    # listed `over_count`, never refused (`room_skills.resolve_room_skills`).
    max_room_skills_per_agent: int = 32
    max_skill_rooms_per_agent: int = 1_000
    max_import_decompressed_bytes: int = 50 * 1024 * 1024
    max_import_archive_members: int = 5_000
    max_concurrent_imports: int = 4
    max_frontmatter_bytes: int = 8 * 1024
    max_frontmatter_depth: int = 16
    max_title_chars: int = 200

    @property
    def import_body_max_bytes(self) -> int:
        return self.upload_max_bytes + SKILL_IMPORT_BODY_OVERHEAD_BYTES

    def validate(self, *, request_max_bytes: int | None = None) -> None:
        """Cross-check skill limits so they cannot contradict each other."""
        for name, value in (
            ("SKILL_MAX_PER_ROOM", self.max_skills_per_room),
            ("SKILL_MAX_ROOM_SKILLS_PER_AGENT", self.max_room_skills_per_agent),
            ("SKILL_MAX_SKILL_ROOMS_PER_AGENT", self.max_skill_rooms_per_agent),
        ):
            if value < 1:
                raise ValueError(f"{name} ({value}) must be at least 1.")
        if self.max_skills_per_room > self.max_room_skills_per_agent:
            raise ValueError(
                f"SKILL_MAX_PER_ROOM ({self.max_skills_per_room}) must not exceed "
                f"SKILL_MAX_ROOM_SKILLS_PER_AGENT ({self.max_room_skills_per_agent}), "
                "or a full room could never reach an agent."
            )
        if self.max_skill_bytes > self.max_total_bytes:
            raise ValueError(
                f"SKILL_MAX_BYTES ({self.max_skill_bytes}) must not exceed "
                f"SKILL_MAX_TOTAL_BYTES ({self.max_total_bytes})."
            )
        if self.max_file_bytes > self.max_total_bytes:
            raise ValueError(
                f"SKILL_MAX_FILE_BYTES ({self.max_file_bytes}) must not exceed "
                f"SKILL_MAX_TOTAL_BYTES ({self.max_total_bytes})."
            )
        if self.max_total_bytes > self.upload_max_bytes:
            raise ValueError(
                f"SKILL_MAX_TOTAL_BYTES ({self.max_total_bytes}) must not exceed "
                f"SKILL_UPLOAD_MAX_BYTES ({self.upload_max_bytes})."
            )
        if self.upload_max_bytes > self.max_import_decompressed_bytes:
            raise ValueError(
                f"SKILL_UPLOAD_MAX_BYTES ({self.upload_max_bytes}) must not exceed "
                f"the decompressed archive cap ({self.max_import_decompressed_bytes})."
            )
        if request_max_bytes is not None and self.max_total_bytes >= request_max_bytes:
            raise ValueError(
                f"SKILL_MAX_TOTAL_BYTES ({self.max_total_bytes}) must be smaller than "
                f"REQUEST_MAX_BYTES ({request_max_bytes}) so JSON create/PATCH requests fit."
            )

    def as_dict(self) -> dict[str, int]:
        return {
            "upload_max_bytes": self.upload_max_bytes,
            "max_skill_bytes": self.max_skill_bytes,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_extra_files": self.max_extra_files,
            "max_skills_per_agent": self.max_skills_per_agent,
            "max_skills_per_room": self.max_skills_per_room,
            "max_room_skills_per_agent": self.max_room_skills_per_agent,
            "max_skill_rooms_per_agent": self.max_skill_rooms_per_agent,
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
