"""What a route answers when the organization directory doesn't make a
change, or creating an organization there is refused: shared by the routes
that create organizations and change their members."""

from __future__ import annotations

import logging

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from switch_core.config import SwitchConfig
from switch_core.organization_directory import (
    DirectoryError,
    DirectoryRefusal,
    DirectorySignInRequired,
)

logger = logging.getLogger(__name__)

# Why the operator can't create one where the directory makes organizations:
# it makes one per person, as their own, so one made with the operator's sign-in
# would be the operator's.
OPERATOR_CANNOT_CREATE = (
    "Organizations here are created in the account every Switch product shares, "
    "one per person, by the person who owns it when they first sign in. An "
    "operator can't create one for them."
)

# Why someone who already belongs to an organization in the shared account
# can't create one: the members service would make them a second, which can't
# be deleted, and each person has one organization in every product sharing it.
IN_AN_ORGANIZATION_ALREADY = (
    "You're already in an organization in your organization's account. Switch "
    "Rooms opens it for you once it's connected here: ask its admin, or sign "
    "in again if you've just been added."
)
# The members service answered with an organization the creator made before
# and is no longer in.
NOT_IN_IT_ANY_MORE = (
    "You're no longer a member of the organization you created in your "
    "organization's account. Ask its admin to add you back."
)
# `directory_failed`'s outcome once the members service has answered: the
# organization is there, and creating it again connects the same one.
CONNECT_IT_AGAIN = "Try again to connect it: trying again connects the same one."


class LicenseFirst(Exception):
    """Creating an organization before accepting the current license, where
    organizations are created in the account every Switch product shares. The
    routes that create one answer it with `response()`."""

    def __init__(self, config: SwitchConfig) -> None:
        where = (
            f"Open {config.dashboard_base_url} to read and accept it."
            if config.dashboard_base_url
            else "Open the Switch dashboard to read and accept it."
        )
        super().__init__(
            "Accept the Switch license before setting up your organization: "
            "nothing is created in your organization's account until you have. "
            f"{where}"
        )

    def response(self) -> JSONResponse:
        """409 with `detail` the sentence, as every client already reads it,
        and `code` beside it, which a client that can show the license
        (`gateway/license_acceptance.py`) acts on."""
        return JSONResponse(
            status_code=409,
            content={"detail": str(self), "code": "license_first", "retryable": False},
        )


def directory_sign_in_required(
    error: DirectorySignInRequired,
    *,
    workos_organization_id: str | None,
    outcome: str,
    access_ended: bool,
) -> HTTPException:
    """403 the dashboard tells apart by its `error`: it sends the person
    through the sign-in again, to the directory's organization when there is
    one (`organization_id`) so that its own way of signing in applies, and
    back to do it again (`gateway/admin_tokens.py`). With `access_ended`,
    part of a change was made already, so the dashboard says so before it
    sends them anywhere."""
    return HTTPException(
        status_code=403,
        detail={
            "error": "directory_sign_in_required",
            "message": f"{error.message} {outcome}",
            "access_ended": access_ended,
            "organization_id": workos_organization_id,
        },
    )


def directory_failed(error: DirectoryError, outcome: str) -> HTTPException:
    """The answer when the organization directory did not make a change: 409
    when it refused by its own rules, 503 when it could not be reached, with
    its reason and `outcome`, what that leaves in Switch."""
    logger.warning(
        "The organization directory did not make a change: %s", error.message
    )
    return HTTPException(
        status_code=409 if isinstance(error, DirectoryRefusal) else 503,
        detail=" ".join(part for part in (error.message, outcome) if part),
    )


# `directory_failed`'s outcome for a change that had written nothing yet.
NOTHING_CHANGED = "Nothing was changed."
