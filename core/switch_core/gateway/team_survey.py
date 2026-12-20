"""The "Tell us about your team" questions, which each person who set up an
organization answers once where the dashboard onboards people
(on a server with cloud machines), right after setting it up. Someone who joined an
organization, by invitation or otherwise, is not asked.

The choices live here and nowhere else: the dashboard draws the questions from
`GET /auth/me/team-survey`, and an answer that is not one of them is refused.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import User
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_session,
    get_user_store,
)
from switch_core.telemetry import emit_safely
from switch_core.telemetry.catalogue import (
    TEAM_SURVEY_COMPANY_SIZES,
    TEAM_SURVEY_ROLES,
    TEAM_SURVEY_USE_CASES,
)

router = APIRouter()

COMPANY_SIZES = ("1-10", "11-50", "51-200", "201-1,000", "1,000+")
ROLES = (
    "AI / ML Engineer",
    "Platform / DevOps",
    "Engineering Leader",
    "Security / Compliance",
    "Other",
)
USE_CASES = (
    "Coding agents for my team",
    "Agents in Slack or Teams",
    "Automating workflows",
    "Support and triage",
    "Internal tools",
    "Other",
)
# "How did you hear about Switch?": optional, so a person may leave it.
HEARD_FROM = (
    "Search engine",
    "Social media",
    "A colleague or friend",
    "GitHub",
    "Slack or Teams app directory",
    "An event or talk",
    "A newsletter or blog",
    "An AI assistant",
    "Other",
)


# Each choice as telemetry reports it: a slug from the catalogue's closed set,
# never the wording, which may change.
COMPANY_SIZE_SLUGS = dict(zip(COMPANY_SIZES, TEAM_SURVEY_COMPANY_SIZES, strict=True))
ROLE_SLUGS = dict(zip(ROLES, TEAM_SURVEY_ROLES, strict=True))
USE_CASE_SLUGS = dict(zip(USE_CASES, TEAM_SURVEY_USE_CASES, strict=True))
HEARD_FROM_SLUGS = dict(
    zip(
        HEARD_FROM,
        (
            "search",
            "social_media",
            "colleague",
            "github",
            "marketplace",
            "event",
            "newsletter_blog",
            "ai_assistant",
            "other",
        ),
        strict=True,
    )
)


def _one_of(choices: tuple[str, ...]) -> Callable[[str], str]:
    def check(value: str) -> str:
        if value not in choices:
            raise ValueError(f"must be one of: {', '.join(choices)}")
        return value

    return check


def _distinct_use_cases(values: list[str]) -> list[str]:
    for value in values:
        _one_of(USE_CASES)(value)
    if len(set(values)) != len(values):
        raise ValueError("lists a use case twice")
    return values


class TeamSurveyAnswers(BaseModel):
    company_size: Annotated[str, AfterValidator(_one_of(COMPANY_SIZES))]
    role: Annotated[str, AfterValidator(_one_of(ROLES))]
    use_cases: Annotated[
        list[str], Field(min_length=1), AfterValidator(_distinct_use_cases)
    ]
    # Asked after the others, and the one a person may leave: answers given
    # before it was asked have none.
    heard_from: Annotated[str, AfterValidator(_one_of(HEARD_FROM))] | None = None


class TeamSurveyChoices(BaseModel):
    company_size: list[str]
    role: list[str]
    use_cases: list[str]
    heard_from: list[str]


class TeamSurveyView(BaseModel):
    choices: TeamSurveyChoices
    answers: TeamSurveyAnswers | None
    answered_at: datetime | None
    # Whether the dashboard asks this person: they created an organization.
    asked: bool


def _view(user: User) -> TeamSurveyView:
    return TeamSurveyView(
        choices=TeamSurveyChoices(
            company_size=list(COMPANY_SIZES),
            role=list(ROLES),
            use_cases=list(USE_CASES),
            heard_from=list(HEARD_FROM),
        ),
        # Read back unchecked: a choice retired since it was given stays as given.
        answers=None
        if user.team_survey is None
        else TeamSurveyAnswers.model_construct(**user.team_survey),
        answered_at=user.team_survey_answered_at,
        asked=user.organizations_created > 0,
    )


@router.get("/auth/me/team-survey")
async def my_team_survey(
    user: Annotated[User, Depends(get_current_user)],
) -> TeamSurveyView:
    """The questions, and the signed-in person's answers if they gave them."""
    return _view(user)


@router.put("/auth/me/team-survey")
async def answer_team_survey(
    answers: TeamSurveyAnswers,
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
) -> TeamSurveyView:
    """Keep the signed-in person's answers, replacing any given before."""
    await user_store.record_team_survey(session, user, answers.model_dump())
    await session.commit()
    chosen = {USE_CASE_SLUGS[use_case] for use_case in answers.use_cases}
    emit_safely(
        current_telemetry(),
        "team_survey_answered",
        {
            "company_size": COMPANY_SIZE_SLUGS[answers.company_size],
            "role": ROLE_SLUGS[answers.role],
            **{f"use_{slug}": slug in chosen for slug in TEAM_SURVEY_USE_CASES},
            "heard_from": (
                "none"
                if answers.heard_from is None
                else HEARD_FROM_SLUGS[answers.heard_from]
            ),
        },
    )
    return _view(user)
